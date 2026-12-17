"""
Ubah codec stream kamera di NVR Hikvision dari server, lewat ISAPI, tanpa membuka web NVR
satu per satu. Dipakai oleh perintah konsol `substream_h264` (sudo outlet23-h264) dan form
"Atur codec NVR" / "Login ulang NVR" di website.

- Sub-stream (kanal x02) untuk live video: browser hanya bisa memutar H.264 dengan andal, jadi
  sub-stream yang masih H.265 atau memakai Smart Codec (H.264+/H.265+) diubah ke H.264 biasa.
- Main-stream (kanal x01) untuk rekaman: diubah ke H.265+ (H.265 dengan Smart Codec) supaya file
  rekaman jauh lebih kecil dan hard disk NVR menyimpan rekaman lebih lama. Kamera yang tidak punya
  Smart Codec diubah ke H.265 biasa.

Resolusi, bitrate, dan frame rate tidak diubah.

Password admin hanya dipakai di memori. Login ditolak -> berhenti di NVR itu (sekali coba saja).
"""

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

from . import channels
from .nvr_admin import AdminRejected, NvrError, _request, _status_text

LIST_PATH = "/ISAPI/Streaming/channels"
_CODEC = re.compile(r"(<videoCodecType>)([^<]*)(</videoCodecType>)")
_SMART = re.compile(r"(<SmartCodec[^>]*>\s*<enabled>)(true)(</enabled>)", re.I)
_SMART_ANY = re.compile(r"(<SmartCodec[^>]*>\s*<enabled>)(true|false)(</enabled>)", re.I)
_H265P = re.compile(r"<H265Profile>[^<]*</H265Profile>")
_H264P = re.compile(r"<H264Profile>[^<]*</H264Profile>")
SUB, MAIN = "sub", "main"


def _local(tag):
    return tag.rsplit("}", 1)[-1]


def stream_ids(list_xml, suffix):
    """Id stream dengan akhiran tertentu ("01" main, "02" sub) dari daftar /ISAPI/Streaming/channels."""
    root = ET.fromstring(list_xml)
    ids = []
    for node in root.iter():
        if _local(node.tag) == "StreamingChannel":
            sid = channels._text(node, "id")
            if sid.isdigit() and sid.endswith(suffix) and len(sid) >= 3:
                ids.append(int(sid))
    return sorted(set(ids))


def substream_ids(list_xml):
    """Id sub-stream (102, 202, ...)."""
    return stream_ids(list_xml, "02")


def mainstream_ids(list_xml):
    """Id main-stream (101, 201, ...)."""
    return stream_ids(list_xml, "01")


def read_codec(xml_text):
    """(codec, smart_codec_aktif) dari XML satu StreamingChannel."""
    m = _CODEC.search(xml_text)
    return (m.group(2).strip() if m else ""), bool(_SMART.search(xml_text))


def needs_change(xml_text):
    codec, smart = read_codec(xml_text)
    return codec.upper() != "H.264" or smart


def to_h264(xml_text):
    """XML yang sama dengan codec H.264 dan Smart Codec mati. Elemen lain tidak disentuh."""
    out = _CODEC.sub(lambda m: m.group(1) + "H.264" + m.group(3), xml_text, count=1)
    out = _SMART.sub(lambda m: m.group(1) + "false" + m.group(3), out)
    if _H265P.search(out):
        out = _H265P.sub("" if "<H264Profile>" in out else "<H264Profile>Main</H264Profile>", out, count=1)
    return out


def has_smart(xml_text):
    """Kamera ini punya pengaturan Smart Codec (H.264+/H.265+)."""
    return bool(_SMART_ANY.search(xml_text))


def needs_h265plus(xml_text):
    codec, smart = read_codec(xml_text)
    return codec.upper() != "H.265" or (has_smart(xml_text) and not smart)


def to_h265plus(xml_text):
    """XML yang sama dengan codec H.265 dan Smart Codec nyala (kalau kamera punya). Elemen lain tidak disentuh."""
    out = _CODEC.sub(lambda m: m.group(1) + "H.265" + m.group(3), xml_text, count=1)
    out = _SMART_ANY.sub(lambda m: m.group(1) + "true" + m.group(3), out)
    if _H264P.search(out):
        out = _H264P.sub("" if "<H265Profile>" in out else "<H265Profile>Main</H265Profile>", out, count=1)
    return out


# Per jenis stream: (akhiran id, perlu diubah?, ubah XML, nama target)
TARGETS = {
    SUB: ("02", needs_change, to_h264, "H.264"),
    MAIN: ("01", needs_h265plus, to_h265plus, "H.265+"),
}


@dataclass
class ChannelResult:
    stream: int
    before: str
    after: str = ""
    changed: bool = False
    error: str = ""


@dataclass
class NvrResult:
    ok: bool
    message: str = ""
    admin_rejected: bool = False
    rows: list = field(default_factory=list)


def _label(codec, smart):
    return (codec or "?") + (" + Smart Codec" if smart else "")


def summary(res, kind=SUB):
    """Kalimat singkat hasil fix_substreams / fix_mainstreams untuk pesan di website dan audit."""
    name = "main-stream" if kind == MAIN else "sub-stream"
    target = TARGETS[kind][3]
    if not res.ok:
        return f"{name} belum diubah ({res.message})"
    changed = sum(1 for r in res.rows if r.changed)
    failed = sum(1 for r in res.rows if r.error)
    text = f"{changed} {name} diubah ke {target}" if changed else f"semua {name} sudah {target}"
    if kind == MAIN:
        plain = sum(1 for r in res.rows if not r.error and r.after == "H.265")
        if plain:
            text += f" ({plain} kamera tidak mendukung H.265+, memakai H.265 biasa)"
    return text + (f", {failed} gagal diubah" if failed else "")


def fix_substreams(address, admin_creds, apply=False):
    return fix_streams(address, admin_creds, SUB, apply=apply)


def fix_mainstreams(address, admin_creds, apply=False):
    return fix_streams(address, admin_creds, MAIN, apply=apply)


def fix_streams(address, admin_creds, kind, apply=False):
    suffix, needs, convert, _target = TARGETS[kind]
    name = "main-stream" if kind == MAIN else "sub-stream"
    base = f"http://{address}"
    opener = channels._opener(base, admin_creds)
    try:
        ids = stream_ids(_request(opener, base + LIST_PATH), suffix)
    except AdminRejected:
        return NvrResult(False, "login admin ditolak", admin_rejected=True)
    except (NvrError, ET.ParseError, OSError) as e:
        return NvrResult(False, f"daftar stream tidak terbaca ({e})")
    if not ids:
        return NvrResult(False, f"tidak ada {name} yang ditemukan")
    res = NvrResult(True)
    for sid in ids:
        url = f"{base}{LIST_PATH}/{sid}"
        try:
            xml_text = _request(opener, url)
        except AdminRejected:
            return NvrResult(False, "login admin ditolak", admin_rejected=True, rows=res.rows)
        except (NvrError, OSError) as e:
            res.rows.append(ChannelResult(sid, "?", error=str(e)))
            continue
        before = _label(*read_codec(xml_text))
        row = ChannelResult(sid, before, after=before)
        res.rows.append(row)
        if not needs(xml_text) or not apply:
            continue
        try:
            reply = _request(opener, url, method="PUT", body=convert(xml_text))
            status = _status_text(reply)
            if status and status.lower() not in ("ok", "rebootrequired", "reboot required"):
                row.error = status
                continue
            row.after = _label(*read_codec(_request(opener, url)))
            row.changed = row.after != before
        except AdminRejected:
            row.error = "akun admin tidak boleh mengubah pengaturan"
        except (NvrError, OSError) as e:
            row.error = str(e)
    return res
