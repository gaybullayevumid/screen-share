"""EShare (Hisense Hi投屏) mirroring protocol: control channels and stream framing.

Everything here is derived from the decompiled Android client; see analysis/PROTOCOL.md.

  TCP 8121   legacy text "auth" channel            (LegacyChannel)       §3.1
  TCP 57395  JSON host channel + heartbeat          (HostChannel)         §3.2
  TCP 51040  RTSP-like session, binary-plist bodies (RtspSession)         §3.3
  TCP 51030  H.264 Annex-B with 128-byte headers    (VideoChannel)        §4
  UDP <port> AAC frames with a 12-byte RTP header   (AudioChannel)        §5
"""
from __future__ import annotations

import json
import logging
import plistlib
import socket
import struct
import threading
import time

log = logging.getLogger(__name__)

PORT_LEGACY = 8121
PORT_HOST = 57395
PORT_RTSP = 51040
PORT_VIDEO = 51030

VIDEO_TYPE_CODEC_CONFIG = 256  # SPS + PPS
VIDEO_TYPE_FRAME = 257

# AirPlay-style audio format codes (PROTOCOL.md §5). The Android client always uses AAC-ELD.
AUDIO_FORMAT_AAC_ELD_44100_2 = 0x01000000
AUDIO_FORMAT_AAC_LC_44100_2 = 0x00400000  # ASSUMPTION: never sent by the original client

CLIENT_VERSION_NAME = "hicast-linux-0.1"
CLIENT_VERSION_CODE = 1


class ProtocolError(Exception):
    pass


def _connect(ip: str, port: int, timeout: float) -> socket.socket:
    s = socket.create_connection((ip, port), timeout=timeout)
    s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    return s


# --------------------------------------------------------------------------- 8121

class LegacyChannel:
    """TCP 8121. The Android client sends 'auth' right after connecting (DeviceConnectionHelper.auth)."""

    def __init__(self, ip: str, timeout: float = 3.0):
        self.ip = ip
        self.timeout = timeout
        self.sock: socket.socket | None = None

    def open(self, http_port: int = 8888, home: str = "/home") -> None:
        self.sock = _connect(self.ip, PORT_LEGACY, self.timeout)
        self.sock.settimeout(0.5)
        msg = f"auth\r\n{home} {http_port} onelong\r\n\r\n"
        self.sock.sendall(msg.encode())
        log.debug("8121 -> %r", msg)

    def close(self) -> None:
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None


# --------------------------------------------------------------------------- 57395

class HostChannel:
    """TCP 57395 JSON channel. Sends reportClientInfo once, then {"heartbeat": n} every second.

    on_message(dict) is called for each parsed reply (replyHeartbeat, disconnectClient, ...).
    """

    def __init__(self, ip: str, client_name: str, on_message=None, timeout: float = 2.0):
        self.ip = ip
        self.client_name = client_name
        self.on_message = on_message
        self.timeout = timeout
        self.sock: socket.socket | None = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_reply = 0.0
        self.state: dict = {}

    def _send_recv(self, obj: dict, wait: float = 0.5) -> str | None:
        with self._lock:
            if not self.sock:
                return None
            data = json.dumps(obj, separators=(",", ":")) + "\r\n"
            self.sock.sendall(data.encode())
            log.debug("57395 -> %s", data.strip())
            if wait <= 0:
                return None
            self.sock.settimeout(wait)
            try:
                reply = self.sock.recv(4096)
            except socket.timeout:
                return None
            if not reply:
                raise ConnectionError("57395 closed by receiver")
            text = reply.decode("utf-8", "replace").strip()
            log.debug("57395 <- %s", text)
            return text

    def _dispatch(self, text: str | None) -> None:
        if not text:
            return
        self.last_reply = time.monotonic()
        for line in text.replace("}{", "}\n{").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                obj = {"raw": line}
            if isinstance(obj, dict):
                self.state.update(obj)
                if self.on_message:
                    self.on_message(obj)

    def open(self) -> None:
        self.sock = _connect(self.ip, PORT_HOST, self.timeout)
        info = {
            "reportClientInfo": "N",
            "clientName": self.client_name,
            "clientType": 1,  # Android value; desktop value UNKNOWN (PROTOCOL.md §8)
            "isTouchable": 0,
            "versionName": CLIENT_VERSION_NAME,
            "versionCode": CLIENT_VERSION_CODE,
        }
        self._dispatch(self._send_recv(info))
        self._stop.clear()
        self._thread = threading.Thread(target=self._heartbeat_loop, name="hicast-heartbeat", daemon=True)
        self._thread.start()

    def _heartbeat_loop(self) -> None:
        count = 0
        while not self._stop.wait(1.0):
            try:
                reply = self._send_recv({"heartbeat": count})
            except OSError as e:
                log.warning("heartbeat failed: %s", e)
                if self.on_message:
                    self.on_message({"_error": str(e)})
                return
            if reply:
                count = 0
                self._dispatch(reply)
            else:
                count += 1

    def request_cast(self) -> None:
        self._send_recv({"requestCast": 8}, wait=0)

    def close(self) -> None:
        self._stop.set()
        if self.sock:
            try:
                self._send_recv({"disconnect": "disconnect"}, wait=0)
            except OSError:
                pass
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=2)


# --------------------------------------------------------------------------- 51040

class RtspResponse:
    def __init__(self, status_line: str, headers: dict[str, str], body: bytes):
        self.status_line = status_line
        self.headers = headers
        self.body = body

    def plist(self) -> dict | None:
        if self.body.startswith(b"bplist") or self.body.startswith(b"<?xml"):
            try:
                return plistlib.loads(self.body)
            except Exception:  # noqa: BLE001 - receiver data, be tolerant
                return None
        return None

    def json(self) -> dict | None:
        if not self.body:
            return None
        try:
            obj = json.loads(self.body.decode("utf-8", "replace"))
            return obj if isinstance(obj, dict) else None
        except ValueError:
            return None

    def __repr__(self) -> str:
        return f"<RtspResponse {self.status_line!r} {self.headers} body={len(self.body)}B>"


class RtspSession:
    """TCP 51040 session control (MirrorRtspProtocol)."""

    def __init__(self, ip: str, timeout: float = 5.0):
        self.ip = ip
        self.timeout = timeout
        self.sock: socket.socket | None = None
        self.cseq = 0
        self._buf = b""
        self._lock = threading.Lock()

    def connect(self) -> None:
        self.sock = _connect(self.ip, PORT_RTSP, self.timeout)
        self.sock.settimeout(self.timeout)

    def close(self) -> None:
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None

    # -- low level
    def _read_response(self) -> RtspResponse:
        assert self.sock
        while b"\r\n\r\n" not in self._buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("51040 closed by receiver")
            self._buf += chunk
        head, self._buf = self._buf.split(b"\r\n\r\n", 1)
        lines = head.decode("utf-8", "replace").split("\r\n")
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip()] = v.strip()
        length = int(headers.get("Content-Length", "0") or 0)
        while len(self._buf) < length:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("51040 closed while reading body")
            self._buf += chunk
        body, self._buf = self._buf[:length], self._buf[length:]
        resp = RtspResponse(lines[0], headers, body)
        log.debug("51040 <- %r", resp)
        return resp

    def request(self, method: str, body: bytes = b"", extra_headers: dict[str, str] | None = None) -> RtspResponse:
        with self._lock:
            if not self.sock:
                raise ConnectionError("not connected")
            self.cseq += 1
            hdr = f"{method} rtsp://{self.ip} RTSP/1.0\r\nCSeq: {self.cseq}\r\n"
            for k, v in (extra_headers or {}).items():
                hdr += f"{k}: {v}\r\n"
            hdr += f"Content-Length: {len(body)}\r\n\r\n"
            log.debug("51040 -> %s %s", hdr.replace("\r\n", " | "), f"+{len(body)}B" if body else "")
            self.sock.sendall(hdr.encode() + body)
            return self._read_response()

    # -- high level
    def setup_video(self, client_name: str, android_version: int = 30) -> RtspResponse:
        streams = {"streams": [{
            "type": 110,
            "androdstream": True,
            "dataPort": 0,
            "controlPort": 0,
            "androidVersion": android_version,
            "machine_name": client_name.encode("utf-8"),  # NSData with UTF-8 bytes
        }]}
        return self.request("SETUP", plistlib.dumps(streams, fmt=plistlib.FMT_BINARY))

    def setup_audio(self, audio_format: int = AUDIO_FORMAT_AAC_ELD_44100_2) -> int:
        """Returns the UDP data port the receiver listens on, or 0."""
        streams = {"streams": [{"type": 96, "audioFormat": audio_format}]}
        resp = self.request("SETUP", plistlib.dumps(streams, fmt=plistlib.FMT_BINARY))
        pl = resp.plist() or {}
        try:
            port = int(pl["streams"][0].get("dataPort", 0))
        except (KeyError, IndexError, TypeError, AttributeError):
            port = 0
        log.info("audio SETUP -> port %d (%s)", port, pl)
        return port

    def options(self, feedback: bool = False) -> RtspResponse:
        return self.request("OPTIONS", extra_headers={"AndroidFeedBack": "1" if feedback else "0"})

    def teardown(self) -> None:
        streams = {"streams": [{"type": 110, "dataPort": 0, "controlPort": 0}]}
        try:
            self.request("TEARDOWN", plistlib.dumps(streams, fmt=plistlib.FMT_BINARY))
        except OSError as e:
            log.debug("teardown: %s", e)


# --------------------------------------------------------------------------- 51030

def ntp_fields(ms: int) -> tuple[int, int]:
    """(fraction, seconds) as MirrorNtpTime.setTime(ms) computes them."""
    sec = (ms // 1000) & 0xFFFFFFFF
    frac = int(((ms % 1000) / 1000.0) * 4294967296.0) & 0xFFFFFFFF
    return frac, sec


def video_header(payload_len: int, ptype: int, ms: int) -> bytes:
    frac, sec = ntp_fields(ms)
    hdr = struct.pack("<IHHII", payload_len, ptype, 0, frac, sec)
    return hdr.ljust(128, b"\0")


class VideoChannel:
    """TCP 51030: 128-byte little-endian header + H.264 Annex-B payload."""

    def __init__(self, ip: str, port: int = PORT_VIDEO, timeout: float = 5.0):
        self.ip = ip
        self.port = port
        self.timeout = timeout
        self.sock: socket.socket | None = None
        self.bytes_sent = 0

    def connect(self) -> None:
        self.sock = _connect(self.ip, self.port, self.timeout)
        self.sock.settimeout(3.0)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1 << 20)

    def send(self, payload: bytes, ptype: int, ms: int) -> None:
        if not self.sock:
            raise ConnectionError("video channel closed")
        self.sock.sendall(video_header(len(payload), ptype, ms) + payload)
        self.bytes_sent += 128 + len(payload)

    def close(self) -> None:
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None


# --------------------------------------------------------------------------- audio UDP

class AudioChannel:
    """UDP AAC frames with the 12-byte header from MirrorAudioEncoder.sendAudioData."""

    def __init__(self, ip: str, port: int, samples_per_frame: int = 480):
        self.addr = (ip, port)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.seq = 0
        self.ts = 0
        self.spf = samples_per_frame

    def send(self, frame: bytes) -> None:
        # 0x80, PT 96, seq (BE16), timestamp (BE32), bytes 01 00 00 00 as in the Android client.
        # The original always sends timestamp 0; we send an increasing one (ASSUMPTION: harmless).
        hdr = struct.pack(">BBHI", 0x80, 96, self.seq & 0xFFFF, self.ts & 0xFFFFFFFF) + b"\x01\x00\x00\x00"
        self.sock.sendto(hdr + frame, self.addr)
        self.seq = (self.seq + 1) & 0xFFFF
        self.ts += self.spf

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


# --------------------------------------------------------------------------- H.264 helpers

def split_nals(data: bytes) -> list[bytes]:
    """Split an Annex-B buffer into NAL units (without start codes)."""
    out = []
    i, n = 0, len(data)
    starts = []
    while i < n - 3:
        if data[i] == 0 and data[i + 1] == 0:
            if data[i + 2] == 1:
                starts.append((i, i + 3))
                i += 3
                continue
            if data[i + 2] == 0 and i + 3 < n and data[i + 3] == 1:
                starts.append((i, i + 4))
                i += 4
                continue
        i += 1
    for k, (_s, body) in enumerate(starts):
        end = starts[k + 1][0] if k + 1 < len(starts) else n
        nal = data[body:end]
        if nal:
            out.append(nal)
    return out


def annexb(nals: list[bytes]) -> bytes:
    return b"".join(b"\x00\x00\x00\x01" + n for n in nals)


def split_access_unit(au: bytes) -> tuple[bytes | None, bytes | None, bool]:
    """Split an encoder access unit into (sps+pps, frame, is_idr) the way MediaCodec emits them.

    AUD (9) and SEI (6) NALs are dropped; MediaCodec does not emit them by default.
    """
    cfg, frame, idr = [], [], False
    for nal in split_nals(au):
        t = nal[0] & 0x1F
        if t in (7, 8):
            cfg.append(nal)
        elif t in (6, 9):
            continue
        else:
            if t == 5:
                idr = True
            frame.append(nal)
    return (annexb(cfg) if cfg else None, annexb(frame) if frame else None, idr)


# --------------------------------------------------------------------------- 52020 touch-back

PORT_TOUCH = 52020
TOUCH_W, TOUCH_H = 1280, 720   # receiver coordinates are normalised to 1280x720 (MirrorReverseControl)
TOUCH_DOWN, TOUCH_UP, TOUCH_MOVE = 0, 1, 2
# Android MotionEvent codes for a second finger (the low byte; the high byte is the finger index).
# The vendor sender only handles 0-2, so whether a board sends these is unconfirmed: unusual
# messages are logged (see TouchChannel) to find out.
TOUCH_POINTER_DOWN, TOUCH_POINTER_UP = 5, 6


class TouchChannel:
    """TCP 52020: the receiver sends '\\r\\n'-separated JSON {"mouse_action","x","y"} (strings or ints).

    on_event(action, fx, fy) gets normalised coordinates 0..1. Runs its own reader thread.
    The receiver only sends events when OPTIONS carries 'AndroidFeedBack: 1'.
    """

    def __init__(self, ip: str, on_event, on_raw=None):
        self.ip = ip
        self.on_event = on_event
        self.on_raw = on_raw
        self.sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._seen: set = set()   # unusual message shapes already logged

    def open(self) -> None:
        self.sock = _connect(self.ip, PORT_TOUCH, 5.0)
        self.sock.settimeout(1.0)
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="hicast-touch", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        buf = b""
        while not self._stop.is_set() and self.sock:
            try:
                data = self.sock.recv(4096)
            except socket.timeout:
                continue
            except OSError as e:
                log.debug("touch channel: %s", e)
                return
            if not data:
                log.info("touch channel closed by receiver")
                return
            if self.on_raw:
                self.on_raw(data)
            buf += data
            # Messages are JSON objects, normally separated by CRLF; be tolerant of '}{'.
            buf = buf.replace(b"}{", b"}\r\n{")
            *lines, buf = buf.split(b"\r\n")
            if buf.strip().endswith(b"}"):
                lines.append(buf)
                buf = b""
            for line in lines:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                    action = int(obj["mouse_action"])
                    shape = (action, tuple(sorted(k for k in obj if k not in ("mouse_action", "x", "y"))))
                    if (action not in (0, 1, 2) or shape[1]) and shape not in self._seen:
                        self._seen.add(shape)  # learn what the board sends for multi-finger touches
                        log.info("touch: new message kind %r", line[:200])
                    fx = min(max(int(obj["x"]) / TOUCH_W, 0.0), 1.0)
                    fy = min(max(int(obj["y"]) / TOUCH_H, 0.0), 1.0)
                except (ValueError, KeyError, TypeError) as e:
                    log.debug("touch: unparsed %r (%s)", line[:200], e)
                    continue
                try:
                    self.on_event(action, fx, fy)
                except Exception:  # noqa: BLE001 - never kill the reader
                    log.exception("touch handler failed")

    def close(self) -> None:
        self._stop.set()
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=2)


# --------------------------------------------------------------------------- 52030 preemption

PORT_PREEMPT = 52030


class PreemptionWatch:
    """TCP 52030 (MirrorPreemptionClient): the receiver sends 'STOP_MIRROR' when another sender
    takes over the screen. The original client then stops auto-reconnecting."""

    def __init__(self, ip: str, on_stop):
        self.ip = ip
        self.on_stop = on_stop
        self.sock: socket.socket | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def open(self) -> None:
        self.sock = _connect(self.ip, PORT_PREEMPT, 5.0)
        self.sock.settimeout(1.0)
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="hicast-preempt", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set() and self.sock:
            try:
                data = self.sock.recv(512)
            except socket.timeout:
                continue
            except OSError:
                return
            if not data:
                return
            log.debug("52030 <- %r", data[:200])
            if b"STOP_MIRROR" in data:
                self.on_stop()

    def close(self) -> None:
        self._stop.set()
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None
