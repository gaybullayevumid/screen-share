#!/usr/bin/env python3
"""Minimal fake EShare receiver for offline testing of hicast (localhost only).

Implements: TCP 51040 (SETUP/OPTIONS/TEARDOWN, bplist), TCP 51030 (128-byte header + H.264),
UDP audio port. Optionally writes the received H.264 elementary stream to a file so it can be
played with `ffplay out.h264` or `gst-launch-1.0 filesrc location=out.h264 ! h264parse ! avdec_h264 ! autovideosink`.
"""
import argparse
import plistlib
import socket
import struct
import threading
import time

AUDIO_PORT = 43999
stats = {"video_frames": 0, "config": 0, "audio": 0, "bytes": 0}


def rtsp_server(stall_after: int):
    srv = socket.socket(); srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 51040)); srv.listen(1)
    while True:
        c, a = srv.accept(); print("rtsp client", a)
        buf = b""
        try:
            while True:
                while b"\r\n\r\n" not in buf:
                    d = c.recv(4096)
                    if not d:
                        raise ConnectionError
                    buf += d
                head, buf = buf.split(b"\r\n\r\n", 1)
                lines = head.decode().split("\r\n")
                hdr = dict(l.split(": ", 1) for l in lines[1:] if ": " in l)
                n = int(hdr.get("Content-Length", 0))
                while len(buf) < n:
                    buf += c.recv(4096)
                body, buf = buf[:n], buf[n:]
                method = lines[0].split()[0]
                out_body, extra = b"", ""
                if method == "SETUP":
                    pl = plistlib.loads(body)
                    st = pl["streams"][0]
                    print("SETUP", st)
                    if st.get("type") == 96:
                        out_body = plistlib.dumps({"streams": [{"type": 96, "dataPort": AUDIO_PORT}]}, fmt=plistlib.FMT_BINARY)
                    else:
                        out_body = plistlib.dumps({"streams": [{"type": 110, "dataPort": 51030}], "feature": "1",
                                                   "Framerate": "60", "casting_win_width": "3840",
                                                   "casting_win_height": "2160", "format": "video:h264"},
                                                  fmt=plistlib.FMT_BINARY)
                elif method == "OPTIONS":
                    extra = f"Video-Audio: {stats['video_frames']}-{stats['audio']}\r\n"
                    out_body = b'{"idr_req":"0","feature":"1","casting_win_width":"3840","casting_win_height":"2160"}'
                elif method == "TEARDOWN":
                    print("TEARDOWN")
                resp = f"RTSP/1.0 200 OK\r\nCSeq: {hdr.get('CSeq')}\r\n{extra}Content-Length: {len(out_body)}\r\n\r\n"
                c.sendall(resp.encode() + out_body)
        except (ConnectionError, OSError):
            print("rtsp closed")
        c.close()


def video_server(out_path, stall_after: int):
    srv = socket.socket(); srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 51030)); srv.listen(1)
    while True:
        c, a = srv.accept(); print("video client", a)
        f = open(out_path, "wb") if out_path else None
        try:
            while True:
                hdr = b""
                while len(hdr) < 128:
                    d = c.recv(128 - len(hdr))
                    if not d:
                        raise ConnectionError
                    hdr += d
                ln, typ, _z, frac, sec = struct.unpack("<IHHII", hdr[:16])
                data = b""
                while len(data) < ln:
                    d = c.recv(min(65536, ln - len(data)))
                    if not d:
                        raise ConnectionError
                    data += d
                if typ == 256:
                    stats["config"] += 1
                else:
                    stats["video_frames"] += 1
                stats["bytes"] += ln
                if not data.startswith(b"\x00\x00\x00\x01"):
                    print("WARNING: payload is not Annex-B")
                if f:
                    f.write(data)
                if stall_after and stats["video_frames"] >= stall_after:
                    print("simulating a stalled receiver"); time.sleep(3600)
        except (ConnectionError, OSError):
            print("video closed")
        if f:
            f.close()


def audio_server():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.bind(("127.0.0.1", AUDIO_PORT))
    while True:
        d, _ = s.recvfrom(2048)
        stats["audio"] += 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", help="write received H.264 to this file")
    ap.add_argument("--stall-after", type=int, default=0, help="stop reading video after N frames")
    a = ap.parse_args()
    for t in (lambda: rtsp_server(a.stall_after), lambda: video_server(a.out, a.stall_after), audio_server):
        threading.Thread(target=t, daemon=True).start()
    while True:
        time.sleep(2)
        print("stats", stats, flush=True)


if __name__ == "__main__":
    main()
