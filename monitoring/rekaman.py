"""
Kondisi hardisk NVR dan status rekam tiap kamera (baca-saja ke NVR Hikvision).

Dijalankan cek_kanal setelah status kamera dibaca, untuk site yang diaktifkan (cek_rekaman --aktifkan):
  GET  /ISAPI/ContentMgmt/Storage        -> daftar hardisk dan kondisinya (tiap 5 menit)
  GET  /ISAPI/ContentMgmt/record/tracks  -> jadwal rekam tiap kanal (tiap 15 menit)
  POST /ISAPI/ContentMgmt/search         -> cari rekaman 1 jam terakhir tiap kanal (tiap 15 menit);
       hanya pencarian, tidak mengubah apa pun. Ini bukti kamera benar-benar merekam.

Urutan keputusan per kanal: ada rekaman baru -> Merekam; kalau tidak ada, penyebabnya dicari berurutan:
kamera mati, hardisk bermasalah, jadwal belum diatur, di luar jam jadwal, rekam saat ada kejadian,
dan terakhir "jadwal ada, tetapi tidak ada rekaman".

Yang tidak bisa dibaca (izin, firmware) tampil sebagai belum bisa dicek, tidak pernah dianggap normal.
"""

import urllib.error
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import timedelta, timezone as dt_timezone

from django.db import transaction
from django.utils import timezone

from . import channels
from . import kamera_terakhir as kt
from .models import ChannelStatus, FeatureScope, HddEvent, RecordingStatus

R = RecordingStatus
STORAGE_PATH = "/ISAPI/ContentMgmt/Storage"
TRACKS_PATH = "/ISAPI/ContentMgmt/record/tracks"

REC_EVERY = timedelta(minutes=15)
SEARCH_WINDOW = timedelta(minutes=60)
RECENT = timedelta(minutes=30)          # rekaman yang berakhir selama ini lalu masih dihitung sedang merekam
NO_ACCESS_PAUSE = timedelta(hours=6)
HDD_FRESH = channels.FRESH_FOR
REC_FRESH = timedelta(minutes=45)

FEATURE, ALL = "rekaman", "semua"

# Status hardisk dari NVR -> kondisi di CMS. Yang tidak ada di sini tampil sebagai tidak dikenali.
HDD_STATES = {
    "ok": R.NORMAL, "normal": R.NORMAL, "idle": R.NORMAL, "sleeping": R.NORMAL,
    "unformatted": R.UNFORMATTED, "uninitialized": R.UNFORMATTED, "formating": R.UNFORMATTED, "formatting": R.UNFORMATTED,
    "error": R.ERROR, "abnormal": R.ERROR, "smartfailed": R.ERROR, "mismatch": R.ERROR,
    "reparing": R.ERROR, "repairing": R.ERROR,
    "notexist": R.MISSING, "offline": R.MISSING, "unrecognizedharddisk": R.MISSING,
}
# Kondisi terburuk yang ditampilkan kalau NVR punya lebih dari satu hardisk.
SEVERITY = [R.MISSING, R.ERROR, R.UNFORMATTED, R.READONLY, R.UNKNOWN, R.NORMAL]

# --- Status rekam per kanal ---
RECORDING, STANDBY, OUTSIDE, SCHEDULED = "recording", "standby", "outside", "scheduled"
NO_SCHEDULE, NO_FOOTAGE, NO_HDD, CAM_DOWN, REC_UNKNOWN = "no_schedule", "no_footage", "no_hdd", "cam_down", "unknown"
REC_TEXT = {  # (judul, keterangan, warna)
    RECORDING: ("Merekam", "", "g"),
    STANDBY: ("Siap merekam", "saat ada kejadian", "g"),
    OUTSIDE: ("Siap merekam", "di luar jam jadwal", "g"),
    SCHEDULED: ("Jadwal aktif", "rekaman belum bisa dipastikan", "n"),
    NO_SCHEDULE: ("Tidak merekam", "jadwal belum diatur", "a"),
    NO_FOOTAGE: ("Tidak merekam", "jadwal ada, rekaman tidak ada", "a"),
    NO_HDD: ("Tidak merekam", "hardisk bermasalah", "r"),
    CAM_DOWN: ("Tidak merekam", "kamera mati", "r"),
    REC_UNKNOWN: ("Rekaman belum bisa dicek", "", "n"),
}
REC_OK = (RECORDING, STANDBY, OUTSIDE)
REC_PROBLEM = (NO_SCHEDULE, NO_FOOTAGE)   # kamera mati dan hardisk punya penanda sendiri

DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
WEEK = 7 * 86400


class ReadError(Exception):
    def __init__(self, state):
        super().__init__(state)
        self.state = state


# --- Hardisk -------------------------------------------------------------------------

def _num(node, name):
    try:
        return int(float(channels._text(node, name)))
    except ValueError:
        return None


def parse_storage(xml_text):
    """[{"id", "status", "state", "capacity_mb", "free_mb"}] dari /ISAPI/ContentMgmt/Storage (hdd dan NAS)."""
    root = ET.fromstring(xml_text)
    if channels._local(root.tag).lower() not in ("storage", "hddlist"):
        raise ReadError(R.UNKNOWN)
    out = []
    for node in root.iter():
        if channels._local(node.tag) not in ("hdd", "nas"):
            continue
        raw = channels._text(node, "status")
        state = HDD_STATES.get(raw.lower().replace(" ", ""), R.UNKNOWN)
        if state == R.NORMAL and channels._text(node, "property").upper() == "RO":
            state = R.READONLY
        out.append({"id": channels._text(node, "id"), "status": raw[:40], "state": state,
                    "capacity_mb": _num(node, "capacity"), "free_mb": _num(node, "freeSpace")})
    return out


def hdd_state(hdds):
    """Satu kondisi untuk NVR: yang terburuk. Tanpa hardisk sama sekali = tidak terbaca."""
    if not hdds:
        return R.MISSING
    return min((h["state"] for h in hdds), key=SEVERITY.index)


# --- Jadwal --------------------------------------------------------------------------

@dataclass
class Schedule:
    enabled: bool
    blocks: list = field(default_factory=list)   # [(detik mulai, detik selesai, mode)] dalam seminggu

    def active(self, start, end):
        """Mode jadwal yang menutup seluruh rentang start..end (jam NVR), atau None."""
        a = start.weekday() * 86400 + start.hour * 3600 + start.minute * 60 + start.second
        b = a + (end - start).total_seconds()
        # Blok disambung kalau berurutan (23.59.59 atau 24.00 ke 00.00 hari berikutnya).
        pos, mode = a, None
        spans = sorted(self.blocks) + [(s + WEEK, e + WEEK, m) for s, e, m in sorted(self.blocks)]
        for s, e, m in spans:
            if s <= pos + 60 and e > pos:
                # Satu saja bagian yang bukan rekam terus berarti tidak wajib ada rekaman.
                mode = m if mode is None or m != "CMR" else mode
                pos = e
                if pos + 60 >= b:
                    return mode
        return None

    @property
    def mode(self):
        modes = {m for _, _, m in self.blocks}
        if modes == {"CMR"}:
            return "terus-menerus"
        if "CMR" in modes:
            return "terus-menerus dan saat ada kejadian"
        if modes == {"MOTION"}:
            return "saat ada gerakan"
        return "saat ada kejadian" if modes else ""


def _seconds(node):
    if node is None:
        return None
    day, tod = channels._text(node, "DayOfWeek").lower(), channels._text(node, "TimeOfDay")
    try:
        h, m, s = (int(float(x)) for x in tod.rstrip("Z").split(":")[:3])
        return DAYS.index(day) * 86400 + h * 3600 + m * 60 + s
    except ValueError:
        return None


def parse_tracks(xml_text):
    """{nomor track: Schedule}. Track 101 = kanal 1 main-stream, 102 = kanal 1 sub-stream."""
    root = ET.fromstring(xml_text)
    out = {}
    for node in root.iter():
        if channels._local(node.tag) != "Track":
            continue
        # id milik Track sendiri, bukan id ScheduleAction di dalamnya.
        own = next((c.text or "" for c in node if channels._local(c.tag) == "id"), "").strip()
        if not own.isdigit():
            continue
        flag = channels._text(node, "enableSchedule") or channels._text(node, "Enable")
        blocks = []
        for act in node.iter():
            if channels._local(act.tag) != "ScheduleAction":
                continue
            if channels._text(act, "Record").lower() == "false":
                continue
            start = _seconds(channels._find(act, "ScheduleActionStartTime"))
            end = _seconds(channels._find(act, "ScheduleActionEndTime"))
            if start is None or end is None:
                continue
            if end <= start:   # Minggu sampai Senin, atau 00.00 sebagai akhir hari
                end += WEEK if end < start - 86400 else 86400
            mode = (channels._text(act, "ActionRecordingMode") or channels._text(node, "DefaultRecordingMode")
                    or "CMR").upper()
            blocks.append((start, end, mode))
        out[int(own)] = Schedule(flag.lower() != "false" and bool(blocks), blocks)
    return out


# --- Keputusan per kanal ----------------------------------------------------------------

def decide(online, footage, sched, hdd_ok, local_now):
    """Status rekam satu kanal.

    footage: True/False = rekaman baru ada/tidak ada, None = pencarian tidak bisa dilakukan.
    sched: Schedule, None = jadwal tidak terbaca. local_now: jam NVR (tanpa zona).
    """
    if not online:
        return CAM_DOWN
    if footage:
        return RECORDING
    if hdd_ok is False:
        return NO_HDD
    if sched is None:
        return REC_UNKNOWN
    if not sched.enabled:
        return NO_SCHEDULE
    if footage is None:
        return SCHEDULED
    mode = sched.active(local_now - SEARCH_WINDOW, local_now)
    if mode is None:
        return OUTSIDE
    return NO_FOOTAGE if mode == "CMR" else STANDBY


# --- Membaca NVR ------------------------------------------------------------------------

@dataclass
class ReadResult:
    state: str = ""            # kondisi hardisk; "" = NVR putus di tengah jalan, jangan disimpan
    hdds: list = field(default_factory=list)
    channels: dict = None      # {kanal: (status, mode)}, None = tidak dicek kali ini
    raw: dict = field(default_factory=dict)
    notes: list = field(default_factory=list)


def _fetch(opener, base, path):
    try:
        with opener.open(base + path, timeout=channels.TIMEOUT) as r:
            return r.read(3_000_000).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise ReadError(R.NO_ACCESS) from e
        if e.code in (400, 404, 405, 501):
            raise ReadError(R.UNSUPPORTED) from e
        raise ReadError(R.UNKNOWN) from e
    except (urllib.error.URLError, OSError) as e:
        raise ReadError("") from e


def _footage(opener, base, channel, now, offset):
    """True kalau ada rekaman kanal ini yang berakhir dalam RECENT terakhir (main-stream, lalu sub-stream)."""
    for track in (channel * 100 + 1, channel * 100 + 2):
        body = kt.search_body(track, now - SEARCH_WINDOW, now, offset)
        with kt._request(opener, base + kt.SEARCH_PATH, body, "POST") as r:
            found = kt.parse_search(r.read(2_000_000), offset)
        if any(end >= now - RECENT for _, end, _ in found):
            return True
    return False


def read(address, creds, online, with_recording=True, now=None):
    """Baca satu NVR. online: {kanal: True/False}. Aman di thread (tanpa database)."""
    now = now or timezone.now()
    base = f"http://{address}"
    opener = channels._opener(base, creds)
    res = ReadResult()
    try:
        res.raw["storage"] = _fetch(opener, base, STORAGE_PATH)
        res.hdds = parse_storage(res.raw["storage"])
        res.state = hdd_state(res.hdds)
    except ReadError as e:
        res.state = e.state
        if e.state in ("", R.NO_ACCESS):
            return res   # NVR putus, atau akun ditolak: jangan mengulang login di alamat lain
    except ET.ParseError:
        res.state = R.UNKNOWN
    if not with_recording:
        return res

    tracks = None
    try:
        res.raw["tracks"] = _fetch(opener, base, TRACKS_PATH)
        tracks = parse_tracks(res.raw["tracks"])
    except ReadError as e:
        if e.state == "":
            return res
        res.notes.append(f"jadwal rekam tidak terbaca ({e.state})")
    except ET.ParseError:
        res.notes.append("jadwal rekam tidak dikenali")

    offset, can_search = timedelta(hours=7), True
    try:
        offset = kt.device_offset(opener, base, now)
    except kt.ClipError as e:
        if e.status != 401:
            return res
        can_search = False
    usable = any(h["state"] == R.NORMAL for h in res.hdds)
    hdd_ok = usable if res.state in R.PROBLEMS or usable else None
    local_now = now.astimezone(dt_timezone.utc).replace(tzinfo=None) + offset
    out = {}
    for ch, up in sorted(online.items()):
        footage = None
        if up and can_search:
            try:
                footage = _footage(opener, base, ch, now, offset)
            except kt.ClipError as e:
                res.notes.append(f"pencarian rekaman CH{ch}: {e}")
                if "tidak bisa dihubungi" in str(e):
                    return res   # putus di tengah jalan: hasil setengah tidak disimpan
                if e.status in (401, 403):
                    can_search = False
            except ET.ParseError:
                res.notes.append(f"pencarian rekaman CH{ch}: jawaban tidak dikenali")
        sched = None
        if tracks is not None:
            pair = [tracks[t] for t in (ch * 100 + 1, ch * 100 + 2) if t in tracks]
            sched = next((s for s in pair if s.enabled), pair[0] if pair else None)   # tidak ada di daftar: belum bisa dicek
        out[ch] = (decide(up, footage, sched, hdd_ok, local_now), sched.mode if sched and sched.enabled else "")
    res.channels = out
    return res


# --- Menyimpan --------------------------------------------------------------------------

def save(site, res, now=None):
    now = now or timezone.now()
    if not res.state:
        return None
    with transaction.atomic():
        row = R.objects.filter(site=site).first()
        new = res.state
        if row is None:
            row = R(site=site, hdd_state=new, hdd_since=now)
            if new in R.PROBLEMS:
                HddEvent.objects.create(site=site, state=new, started_at=now)
        elif new == row.hdd_state:
            row.pending_state = ""
        elif new in R.PROBLEMS and row.pending_state != new:
            row.pending_state = new   # sekali saja belum dianggap (mis. NVR baru menyala)
        else:
            row.hdd_state, row.hdd_since, row.pending_state = new, now, ""
            if new in R.PROBLEMS or new == R.NORMAL:
                HddEvent.objects.filter(site=site, ended_at__isnull=True).update(ended_at=now)
            if new in R.PROBLEMS:
                HddEvent.objects.create(site=site, state=new, started_at=now)
        row.hdds, row.checked_at = res.hdds, now
        row.next_try_at = now + NO_ACCESS_PAUSE if new == R.NO_ACCESS else None
        if res.channels is not None:
            row.rec_checked_at = now
            for c in ChannelStatus.objects.filter(site=site, channel__in=res.channels):
                state, mode = res.channels[c.channel]
                if c.rec_state != state:
                    c.rec_state, c.rec_since = state, now
                c.rec_mode = mode
                c.save(update_fields=["rec_state", "rec_mode", "rec_since"])
        row.save()
    return row


# --- Aktif bertahap -----------------------------------------------------------------------

def scope():
    """"semua", atau himpunan nomor router yang dicek."""
    text = FeatureScope.objects.filter(name=FEATURE).values_list("routers", flat=True).first() or ""
    return ALL if text == ALL else {int(x) for x in text.split(",") if x}


def set_scope(value):
    text = ALL if value == ALL else ",".join(str(n) for n in sorted(value))
    FeatureScope.objects.update_or_create(name=FEATURE, defaults={"routers": text})


def check_all(creds, reader=read, now=None, workers=8):
    """Baca semua site yang aktif dan NVR-nya baru saja terbaca. Mengembalikan jumlah site yang tersimpan."""
    from . import nvr_login

    now = now or timezone.now()
    wanted = scope()
    if not wanted:
        return 0
    jobs = []
    for site in channels.pilot_sites().select_related("channel_poll", "recording"):
        if wanted != ALL and site.router_number not in wanted:
            continue
        poll = getattr(site, "channel_poll", None)
        if not poll or not poll.ok or now - poll.checked_at > channels.FRESH_FOR:
            continue
        row = getattr(site, "recording", None)
        if row and row.next_try_at and row.next_try_at > now:
            continue
        # Jeda 1 menit: timer 5 menit tidak selalu tepat.
        due = (row is None or row.rec_checked_at is None or bool(row.pending_state)
               or now - row.rec_checked_at >= REC_EVERY - timedelta(minutes=1))
        online = dict(ChannelStatus.objects.filter(site=site).values_list("channel", "online"))
        jobs.append((site, nvr_login.creds_for(site, creds), online, due))
    if not jobs:
        return 0
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(jobs)))) as ex:
        results = list(ex.map(lambda j: reader(j[0].probe_target, j[1], j[2], with_recording=j[3]), jobs))
    return sum(1 for (site, *_), res in zip(jobs, results) if save(site, res, now) is not None)


# --- Tampilan --------------------------------------------------------------------------------

def size_text(mb):
    if not mb:
        return ""
    tb = mb / 1024 / 1024
    # Hardisk 2 TB terbaca sekitar 1,82 TB; tampilkan ukuran yang tertulis di hardisk.
    if tb >= 0.85:
        return f"{round(mb * 1.048576 / 1_000_000)} TB"
    return f"{round(mb * 1.048576 / 1000)} GB"


def capacity_text(hdds):
    return " + ".join(filter(None, (size_text(h.get("capacity_mb")) for h in hdds)))


def channel_view(row):
    """Untuk kartu kamera: {"title", "note", "cls", "problem"} atau None kalau belum pernah dicek."""
    if row.rec_state not in REC_TEXT:
        return None
    # Status kamera dibaca lebih sering daripada status rekam, jadi kamera yang baru mati langsung ikut.
    state = CAM_DOWN if not row.online else row.rec_state
    if state == CAM_DOWN and row.online:
        return None   # kamera baru pulih, tunggu pengecekan rekaman berikutnya
    title, note, cls = REC_TEXT[state]
    if state in (RECORDING, STANDBY) and row.rec_mode:
        note = row.rec_mode
    return {"title": title, "note": note, "cls": cls, "problem": state in REC_PROBLEM, "state": state}


def _names(rows, alias):
    out = []
    for r in rows:
        name = alias.get(r.channel) or r.name
        out.append(f"CH{r.channel}" + (f" {name}" if name else ""))
    return ", ".join(out)


def summarize(row, chans, alias=None, now=None):
    """Ringkasan satu site untuk dashboard, detail, dan daftar; None kalau belum pernah dicek."""
    if row is None:
        return None
    now = now or timezone.now()
    alias = alias or {}
    fresh = now - row.checked_at <= HDD_FRESH
    # Akun ditolak hanya dicoba lagi tiap beberapa jam, jadi umurnya mengikuti jeda itu.
    if row.hdd_state == R.NO_ACCESS:
        fresh = bool(row.next_try_at and now <= row.next_try_at + HDD_FRESH)
    rec_fresh = bool(row.rec_checked_at and now - row.rec_checked_at <= REC_FRESH)
    views = [(c, channel_view(c)) for c in chans] if rec_fresh else []
    known = [(c, v) for c, v in views if v and v["state"] not in (REC_UNKNOWN, SCHEDULED)]
    ok = sum(1 for _, v in known if v["state"] in REC_OK)
    reasons, bad = [], []
    for state in REC_PROBLEM:
        rows = [c for c, v in known if v["state"] == state]
        if rows:
            bad += rows
            reasons.append(f"{_names(rows, alias)}: {REC_TEXT[state][1]}")
    lost = [c for c, v in known if v["state"] == NO_HDD]
    if lost:
        who = "Semua kamera" if len(lost) == len(chans) else _names(lost, alias)
        reasons.insert(0, f"{who}: hardisk {row.get_hdd_state_display().lower()}")
    down = [c for c, v in known if v["state"] == CAM_DOWN]
    hdd_bad = fresh and row.hdd_problem
    since = row.hdd_since if hdd_bad else min((c.rec_since for c in bad if c.rec_since), default=None)
    return {
        "fresh": fresh, "hdd_state": row.hdd_state, "hdd_label": row.get_hdd_state_display(),
        "hdd_ok": fresh and row.hdd_state == R.NORMAL, "hdd_bad": hdd_bad,
        "capacity": capacity_text(row.hdds),
        "ok": ok, "known": len(known), "total": len(chans),
        "all_known": bool(chans) and len(known) == len(chans),
        "bad": len(bad), "reasons": reasons, "down": _names(down, alias), "since": since, "checked_at": row.checked_at,
        "rec_checked_at": row.rec_checked_at,
        "problem": hdd_bad or bool(bad),
    }


def dashboard_dict(s, disk=None):
    """Bentuk JSON untuk dashboard, atau None kalau tidak ada yang bisa ditampilkan.

    disk: ringkasan smart.summaries() site ini. Hardisk yang masih merekam tetapi kesehatannya sudah
    rendah (di bawah smart.DASHBOARD_BELOW) juga dihitung bermasalah.
    """
    from . import smart

    if s is None or not s["fresh"]:
        return None
    since = timezone.localtime(s["since"]).strftime("%d-%m %H.%M") if s["since"] else ""
    if s["hdd_ok"]:
        hdd = "HDD normal"
    elif s["hdd_bad"]:
        hdd = f"HDD {s['hdd_label'].lower()}"
    else:
        hdd = "HDD belum bisa dicek"
    health = disk["health"] if disk else None
    weak = None
    if health and health.percent < smart.DASHBOARD_BELOW and not s["hdd_bad"]:
        hdd = f"HDD kesehatan {health.percent}%"
        weak = {"title": health.title, "bad": health.level == "bad",
                "read_label": timezone.localtime(disk["read_at"]).strftime("%d-%m")}
    return {
        "hdd": hdd, "hdd_ok": s["hdd_ok"], "hdd_bad": s["hdd_bad"], "hdd_title": s["hdd_label"],
        "ok": s["ok"], "known": s["known"], "total": s["total"], "bad": s["bad"],
        "problem": s["problem"] or bool(weak), "hdd_weak": weak,
        "reasons": s["reasons"], "since_label": since,
    }


def summaries(sites, now=None):
    """{site.pk: ringkasan} untuk banyak site sekaligus (sedikit query)."""
    from .models import ChannelAlias

    rows = {r.site_id: r for r in R.objects.filter(site__in=sites)}
    chans, alias = {}, {}
    for c in ChannelStatus.objects.filter(site_id__in=rows).order_by("channel"):
        chans.setdefault(c.site_id, []).append(c)
    for a in ChannelAlias.objects.filter(site_id__in=rows):
        alias.setdefault(a.site_id, {})[a.channel] = a.name
    return {pk: summarize(r, chans.get(pk, []), alias.get(pk), now) for pk, r in rows.items()}


FILTERS = [("semua", "Semua"), ("hardisk", "Hardisk bermasalah"), ("mulai", "Hardisk mulai rusak"),
           ("kamera", "Kamera tidak merekam"),
           ("normal", "Normal"), ("lain", "Belum bisa dicek")]


def _key(site, s, nvr_status):
    if not site.channel_check:
        return "lain", "Belum dicek (cek kamera belum aktif)"
    if nvr_status == "offline":
        return "lain", "NVR offline"
    if s is None:
        return "lain", "Belum dicek"
    if not s["fresh"]:
        return "lain", "Data lama, NVR tidak terbaca"
    if s["hdd_bad"]:
        return "hardisk", ""
    if s["bad"]:
        return "kamera", ""
    if not s["hdd_ok"]:
        return "lain", f"Belum bisa dicek: {s['hdd_label']}"
    if not s["all_known"]:
        return "lain", ""   # hardisk normal, tetapi rekaman belum semua bisa dipastikan
    return "normal", ""


def overview(sites, snap, now=None):
    """Baris halaman Hardisk & Rekaman (yang bermasalah di atas) dan jumlah per kategori."""
    from . import smart

    data = summaries(sites, now)
    disks = smart.summaries(sites, {pk: s["hdd_state"] for pk, s in data.items()}, now)
    out = []
    for site in sites:
        s = data.get(site.pk)
        st = snap.statuses.get(site.pk) if snap else None
        nvr = "inactive" if not site.is_active else (st.status if st else "")
        key, text = _key(site, s, nvr)
        if not text and not s["all_known"]:
            left = s["total"] - s["known"]
            s["reasons"].append(f"{left} kamera belum bisa dicek" if s["known"] else "Rekaman belum bisa dicek")
        if not text and s["down"]:
            s["reasons"].append(f"{s['down']}: kamera mati")   # masalah kamera, tidak dihitung masalah rekaman
        disk = disks.get(site.pk) if not text else None
        # Satu site bisa masuk dua kategori: hardisk mulai rusak dan sekaligus ada kamera yang tidak merekam.
        keys = {key}
        if key != "hardisk" and disk and disk["health"] and disk["health"].failing:
            keys = (keys - {"normal"}) | {"mulai"}
            key = "mulai"
        out.append({"site": site, "s": s, "nvr": nvr, "key": key, "keys": keys, "text": text, "disk": disk})
    rank = {"hardisk": 0, "mulai": 1, "kamera": 2, "lain": 3, "normal": 4}
    out.sort(key=lambda r: (rank[r["key"]], r["site"].router_number))
    counts = {k: sum(1 for r in out if k in r["keys"]) for k in rank}
    counts["semua"] = len(out)
    return out, counts

