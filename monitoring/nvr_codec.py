"""
Ubah sub-stream kamera di NVR Hikvision ke H.264 dari server, lewat ISAPI, tanpa membuka web NVR
satu per satu. Dipakai oleh perintah konsol `substream_h264` (sudo outlet23-h264).

Browser hanya bisa memutar live video H.264 dengan andal. Sub-stream (kanal x02) yang masih
H.265 atau memakai Smart Codec (H.264+/H.265+) diubah ke H.264 biasa. Resolusi, bitrate, dan
frame rate tidak diubah.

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
_H265P = re.compile(r"<H265Profile>[^<]*</H265Profile>")


def _local(tag):
    return tag.rsplit("}", 1)[-1]


def substream_ids(list_xml):
    """Id sub-stream (102, 202, ...) dari daftar /ISAPI/Streaming/channels."""
    root = ET.fromstring(list_xml)
    ids = []
    for node in root.iter():
        if _local(node.tag) == "StreamingChannel":
            sid = channels._text(node, "id")
            if sid.isdigit() and sid.endswith("02") and len(sid) >= 3:
                ids.append(int(sid))
    return sorted(set(ids))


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


def summary(res):
    """Kalimat singkat hasil fix_substreams untuk pesan di website dan audit."""
    if not res.ok:
        return f"sub-stream belum diubah ({res.message})"
    changed = sum(1 for r in res.rows if r.changed)
    failed = sum(1 for r in res.rows if r.error)
    text = f"{changed} sub-stream diubah ke H.264" if changed else "semua sub-stream sudah H.264"
    return text + (f", {failed} gagal diubah" if failed else "")


def fix_substreams(address, admin_creds, apply=False):
    base = f"http://{address}"
    opener = channels._opener(base, admin_creds)
    try:
        ids = substream_ids(_request(opener, base + LIST_PATH))
    except AdminRejected:
        return NvrResult(False, "login admin ditolak", admin_rejected=True)
    except (NvrError, ET.ParseError, OSError) as e:
        return NvrResult(False, f"daftar stream tidak terbaca ({e})")
    if not ids:
        return NvrResult(False, "tidak ada sub-stream yang ditemukan")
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
        if not needs_change(xml_text) or not apply:
            continue
        try:
            reply = _request(opener, url, method="PUT", body=to_h264(xml_text))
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
