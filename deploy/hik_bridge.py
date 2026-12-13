#!/usr/bin/env python3
"""
Penghubung live view lewat port SDK Hikvision (port iVMS, 8000 + nomor router).

Dijalankan oleh relay go2rtc (sumber "exec:") saat ada yang menonton, dan berhenti
saat penonton terakhir pergi. Memakai SDK resmi Hikvision (HCNetSDK, Linux 64-bit) yang
dipasang di /opt/hcnetsdk/lib dengan: sudo outlet23-live --pasang-sdk "<link unduhan>".

  hik_bridge.py --host 157.15.139.5 --port 8061 --channel 1 --output rtsp://127.0.0.1:8554/...
  hik_bridge.py --host 157.15.139.5 --port 8061 --check      # uji login saja, lalu keluar
  hik_bridge.py --host 157.15.139.5 --port 8061 --channel 1 --output /tmp/uji.ts --seconds 8   # uji video ke file

Login memakai akun lihat-saja (NVR_MONITOR_USER / NVR_MONITOR_PASSWORD dari
/etc/outlet23/nvr-monitor.env), satu kali per pemutaran; login gagal = langsung berhenti,
tidak dicoba ulang (supaya IP server tidak dikunci NVR). Tidak ada perintah yang mengubah NVR.
Video: sub-stream, data MPEG-PS dari SDK diteruskan ke ffmpeg (-c copy, tanpa encode ulang).
"""

import argparse
import ctypes
import os
import signal
import subprocess
import sys
import threading
import time
from ctypes import (CFUNCTYPE, POINTER, Structure, byref, c_char, c_int, c_long, c_ubyte,
                    c_uint, c_uint16, c_void_p, create_string_buffer)

SDK_DIR = os.environ.get("HCNETSDK_DIR", "/opt/hcnetsdk/lib")
FFMPEG = os.environ.get("FFMPEG", "ffmpeg")
IDLE_LIMIT = 20  # detik tanpa data -> berhenti

ERRORS = {1: "password salah", 7: "tidak bisa terhubung ke NVR", 10: "waktu habis", 23: "tidak didukung",
          153: "akun dikunci NVR sementara", 47: "akun tidak ada", 152: "nama akun salah"}


class LoginInfo(Structure):  # NET_DVR_USER_LOGIN_INFO
    _fields_ = [("sDeviceAddress", c_char * 129), ("byUseTransport", c_ubyte), ("wPort", c_uint16),
                ("sUserName", c_char * 64), ("sPassword", c_char * 64), ("cbLoginResult", c_void_p),
                ("pUser", c_void_p), ("bUseAsynLogin", c_int), ("byProxyType", c_ubyte), ("byUseUTCTime", c_ubyte),
                ("byLoginMode", c_ubyte), ("byHttps", c_ubyte), ("iProxyID", c_int), ("byVerifyMode", c_ubyte),
                ("byRes3", c_ubyte * 119)]


class PreviewInfo(Structure):  # NET_DVR_PREVIEWINFO
    _fields_ = [("lChannel", c_int), ("dwStreamType", c_uint), ("dwLinkMode", c_uint), ("hPlayWnd", c_void_p),
                ("bBlocked", c_uint), ("bPassbackRecord", c_uint), ("byPreviewMode", c_ubyte),
                ("byStreamID", c_ubyte * 32), ("byProtoType", c_ubyte), ("byRes1", c_ubyte),
                ("byVideoCodingType", c_ubyte), ("dwDisplayBufNum", c_uint), ("byNPQMode", c_ubyte),
                ("byRecvMetaData", c_ubyte), ("byDataType", c_ubyte), ("byRes", c_ubyte * 213)]


class SdkPath(Structure):  # NET_DVR_LOCAL_SDK_PATH
    _fields_ = [("sPath", c_char * 256), ("byRes", c_ubyte * 128)]


DATA_CB = CFUNCTYPE(None, c_long, c_uint, POINTER(c_ubyte), c_uint, c_void_p)


def die(msg, code=1):
    print(f"hik_bridge: {msg}", file=sys.stderr, flush=True)
    sys.exit(code)


def load_sdk():
    lib_path = os.path.join(SDK_DIR, "libhcnetsdk.so")
    if not os.path.exists(lib_path):
        die(f"SDK belum dipasang ({lib_path} tidak ada). Jalankan: sudo outlet23-live --pasang-sdk \"<link>\"")
    sdk = ctypes.CDLL(lib_path)
    path = SdkPath()
    path.sPath = SDK_DIR.encode()
    sdk.NET_DVR_SetSDKInitCfg(2, byref(path))  # lokasi HCNetSDKCom
    for kind, name in ((3, "libcrypto.so.1.1"), (4, "libssl.so.1.1")):
        p = os.path.join(SDK_DIR, name)
        if os.path.exists(p):
            sdk.NET_DVR_SetSDKInitCfg(kind, create_string_buffer(p.encode()))
    if not sdk.NET_DVR_Init():
        die("SDK gagal dimulai")
    log_dir = os.environ.get("HIK_SDK_LOG")
    if log_dir:  # uji: catatan SDK ke folder ini
        sdk.NET_DVR_SetLogToFile(3, create_string_buffer(log_dir.encode()), 0)
    sdk.NET_DVR_SetConnectTime(5000, 1)
    sdk.NET_DVR_SetReconnect(10000, 0)
    return sdk


def login(sdk, host, port, creds=None):
    user, pw = creds or (os.environ.get("NVR_MONITOR_USER", ""), os.environ.get("NVR_MONITOR_PASSWORD", ""))
    if not user or not pw:
        die("akun monitor belum diatur (sudo outlet23-nvr-monitor)")
    info = LoginInfo()
    info.sDeviceAddress = host.encode()
    info.wPort = port
    info.sUserName = user.encode()
    info.sPassword = pw.encode()
    dev = (c_ubyte * 1024)()  # NET_DVR_DEVICEINFO_V40 (ruang lebih)
    uid = sdk.NET_DVR_Login_V40(byref(info), dev)
    if uid < 0:
        err = sdk.NET_DVR_GetLastError()
        sdk.NET_DVR_Cleanup()
        die(f"login gagal: {ERRORS.get(err, 'kode ' + str(err))}")
    serial = bytes(dev[0:48]).split(b"\0")[0].decode("ascii", "replace")
    ip_chans = dev[55] + 256 * dev[68]
    start_d = dev[66] or 1
    return uid, serial, ip_chans, start_d


def _open(sdk, uid, channel, stream_type, cb):
    pv = PreviewInfo()
    pv.lChannel = channel
    pv.dwStreamType = stream_type  # 0 = main, 1 = sub
    pv.dwLinkMode = 0              # TCP
    pv.bBlocked = 1
    return sdk.NET_DVR_RealPlay_V40(uid, byref(pv), cb, None)


def raw_dump(sdk, uid, start_d, a):
    """Uji: coba beberapa cara membuka video, cetak jumlah data per tipe dan byte awalnya.

    Data mentah cara pertama yang berhasil disimpan ke file a.raw.
    """
    channel = start_d + a.channel - 1
    out = open(a.raw, "wb")
    saved = {"done": False}
    secs = a.seconds or 5
    variants = [("sub-stream, callback biasa", 1, "v40"), ("main stream, callback biasa", 0, "v40"),
                ("sub-stream, callback standar (RTP)", 1, "std")]
    if a.only:
        variants = variants[:a.only]
    for label, stream_type, mode in variants:
        stats, first = {}, {}

        def on_data(handle, kind, buf, size, user):
            data = ctypes.string_at(buf, size) if size else b""
            n, b = stats.get(kind, (0, 0))
            stats[kind] = (n + 1, b + size)
            first.setdefault(kind, data[:24])
            if kind != 1 and not saved["done"]:
                out.write(data)

        cb = DATA_CB(on_data)
        handle = _open(sdk, uid, channel, stream_type, cb if mode == "v40" else None)
        if handle < 0:
            err = sdk.NET_DVR_GetLastError()
            print(f"[{label}] gagal dibuka: {ERRORS.get(err, 'kode ' + str(err))}", flush=True)
            continue
        if mode == "std":
            if not sdk.NET_DVR_SetStandardDataCallBack(handle, cb, 0):
                print(f"[{label}] callback standar ditolak: kode {sdk.NET_DVR_GetLastError()}", flush=True)
        time.sleep(secs)
        err = sdk.NET_DVR_GetLastError()
        sdk.NET_DVR_StopRealPlay(handle)
        if not stats:
            print(f"[{label}] tidak ada data (kode terakhir SDK {err})", flush=True)
            continue
        for kind in sorted(stats):
            n, b = stats[kind]
            print(f"[{label}] tipe data {kind}: {n} kali, {b} byte, awal {first[kind].hex()}", flush=True)
        if any(k != 1 for k in stats):
            saved["done"] = True
    sdk.NET_DVR_Logout(uid)
    sdk.NET_DVR_Cleanup()
    out.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", required=True)
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--channel", type=int, default=1)
    ap.add_argument("--output")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--seconds", type=int, default=0, help="berhenti setelah N detik (untuk uji)")
    ap.add_argument("--raw", help="uji: simpan data mentah dari SDK ke file (tanpa ffmpeg) dan tampilkan ringkasannya")
    ap.add_argument("--only", type=int, default=0, help="uji: hanya N cara pertama")
    ap.add_argument("--user", help="uji: nama akun lain (password dibaca dari stdin, tidak disimpan)")
    a = ap.parse_args()

    creds = None
    if a.user:  # uji sekali pakai: password dari stdin, tidak ditulis ke mana pun
        creds = (a.user, sys.stdin.readline().rstrip("\n"))
    sdk = load_sdk()
    uid, serial, ip_chans, start_d = login(sdk, a.host, a.port, creds)
    if a.user:
        print(f"Login SDK sebagai {a.user} OK")
    if a.check:
        print(f"Login SDK OK · {ip_chans} kanal IP (mulai {start_d}) · SN {serial}")
        sdk.NET_DVR_Logout(uid)
        sdk.NET_DVR_Cleanup()
        return
    if a.raw:
        return raw_dump(sdk, uid, start_d, a)
    if not a.output:
        die("--output wajib diisi")

    if a.output.startswith("rtsp://"):
        out_args = ["-rtsp_transport", "tcp", "-f", "rtsp", a.output]
    else:  # uji: simpan ke file
        out_args = ["-y", "-f", "mpegts", a.output]
    ff = subprocess.Popen([FFMPEG, "-hide_banner", "-loglevel", "error", "-fflags", "+genpts",
                           "-probesize", "5000000", "-analyzeduration", "5000000", "-f", "mpeg", "-i", "pipe:0",
                           "-map", "0:v:0", "-c", "copy"] + out_args, stdin=subprocess.PIPE)
    print(f"hik_bridge: kanal {a.channel} (SDK {start_d + a.channel - 1}) dibuka", file=sys.stderr, flush=True)
    t_start = time.monotonic()
    state = {"last": time.monotonic(), "broken": False}
    lock = threading.Lock()

    def on_data(handle, kind, buf, size, user):
        if kind != 2 or size == 0 or state["broken"]:  # 1 = header Hikvision (dilewati), 2 = data video
            return
        try:
            with lock:
                ff.stdin.write(ctypes.string_at(buf, size))
            state["last"] = time.monotonic()
        except (BrokenPipeError, ValueError, OSError):
            state["broken"] = True

    cb = DATA_CB(on_data)
    pv = PreviewInfo()
    pv.lChannel = start_d + a.channel - 1
    pv.dwStreamType = 1  # sub-stream
    pv.dwLinkMode = 0    # TCP
    pv.bBlocked = 1
    handle = sdk.NET_DVR_RealPlay_V40(uid, byref(pv), cb, None)
    stop = {"now": False}

    def cleanup(*_):
        stop["now"] = True

    signal.signal(signal.SIGTERM, cleanup)
    signal.signal(signal.SIGINT, cleanup)
    code = 0
    if handle < 0:
        err = sdk.NET_DVR_GetLastError()
        print(f"hik_bridge: video gagal dibuka: {ERRORS.get(err, 'kode ' + str(err))}", file=sys.stderr)
        code = 1
    else:
        while not stop["now"] and not state["broken"] and ff.poll() is None:
            if a.seconds and time.monotonic() - t_start > a.seconds:
                break
            if time.monotonic() - state["last"] > IDLE_LIMIT:
                print("hik_bridge: tidak ada data video, berhenti", file=sys.stderr)
                code = 1
                break
            time.sleep(0.5)
        sdk.NET_DVR_StopRealPlay(handle)
        if state["broken"] or ff.poll() not in (None, 0):
            print("hik_bridge: ffmpeg berhenti (lihat pesan ffmpeg di atas)", file=sys.stderr)
            code = 1
    sdk.NET_DVR_Logout(uid)
    sdk.NET_DVR_Cleanup()
    try:
        ff.stdin.close()
    except OSError:
        pass
    try:
        ff.wait(timeout=3)
    except subprocess.TimeoutExpired:
        ff.kill()
    sys.exit(code)


if __name__ == "__main__":
    main()
