"""Receiver discovery for Hisense / EShare screen-share receivers.

Protocol (see analysis/PROTOCOL.md §1, source FindDeviceActivity.sendPacket):
  * UDP broadcast to 255.255.255.255:48689 from local port 48689.
  * 50-byte probe: five big-endian int32 [0, 0, 0, len(magic), 0] + b"Hisense516Pro", zero padded.
  * Reply (ASCII): "Hisense516Pro:<name>:<ctrlPort>:<speakerPort>:<x>:sn=0x<features>:<y>"
"""
from __future__ import annotations

import ipaddress
import logging
import socket
import struct
import time
from dataclasses import dataclass, field

log = logging.getLogger(__name__)

DISCOVERY_PORT = 48689
MAGIC = b"Hisense516Pro"


@dataclass
class Device:
    name: str
    ip: str
    port: int = 8121
    speaker_port: int = 25123
    features: int = 0
    raw: str = ""
    extra: list[str] = field(default_factory=list)

    @property
    def is_server_pro(self) -> bool:
        """Bit 20 of the feature word: receiver expects the 57395 JSON host channel."""
        return bool((self.features >> 20) & 1)

    def __str__(self) -> str:
        return f"{self.name:<20} {self.ip:<15} port={self.port} features=0x{self.features:x}"


def build_probe() -> bytes:
    pkt = struct.pack(">5i", 0, 0, 0, len(MAGIC), 0) + MAGIC
    return pkt.ljust(50, b"\0")


def parse_reply(data: bytes, ip: str) -> Device | None:
    text = data.decode("utf-8", "replace").rstrip("\0").strip()
    if not text.startswith((MAGIC.decode(), "ECloudBox516Pro:")):
        return None
    parts = text.split(":")
    if len(parts) < 4:
        return None
    features = 0
    for p in parts[4:]:
        if p.startswith("sn=0x"):
            try:
                features = int(p[5:], 16)
            except ValueError:
                pass

    def _int(s: str, default: int) -> int:
        try:
            return int(s)
        except ValueError:
            return default

    return Device(
        name=parts[1],
        ip=ip,
        port=_int(parts[2], 8121),
        speaker_port=_int(parts[3], 25123),
        features=features,
        raw=text,
        extra=parts[4:],
    )


def discover(timeout: float = 3.0, broadcast: str = "255.255.255.255",
             interval: float = 0.7) -> list[Device]:
    """Broadcast probes for `timeout` seconds and return the unique devices that replied."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if hasattr(socket, "SO_REUSEPORT"):
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    try:
        s.bind(("", DISCOVERY_PORT))
    except OSError as e:
        # Port taken by another app: fall back to an ephemeral port (receivers reply to the source port).
        log.warning("cannot bind UDP %d (%s), using an ephemeral port", DISCOVERY_PORT, e)
        s.bind(("", 0))
    s.settimeout(0.1)
    probe = build_probe()
    found: dict[str, Device] = {}
    end = time.monotonic() + timeout
    next_probe = 0.0
    try:
        while time.monotonic() < end:
            now = time.monotonic()
            if now >= next_probe:
                try:
                    s.sendto(probe, (broadcast, DISCOVERY_PORT))
                except OSError as e:
                    log.error("broadcast failed: %s", e)
                next_probe = now + interval
            try:
                data, (ip, _port) = s.recvfrom(2048)
            except socket.timeout:
                continue
            if data == probe:
                continue
            dev = parse_reply(data, ip)
            if dev and ip not in found:
                log.debug("reply from %s: %s", ip, dev.raw)
                found[ip] = dev
    finally:
        s.close()
    return sorted(found.values(), key=lambda d: d.name)


def probe_ip(ip: str, timeout: float = 1.5) -> Device | None:
    """Unicast probe to a single receiver (does not disturb other devices)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        s.bind(("", DISCOVERY_PORT))
    except OSError:
        s.bind(("", 0))
    s.settimeout(0.3)
    end = time.monotonic() + timeout
    try:
        while time.monotonic() < end:
            s.sendto(build_probe(), (ip, DISCOVERY_PORT))
            try:
                data, (src, _) = s.recvfrom(2048)
            except socket.timeout:
                continue
            if src == ip:
                dev = parse_reply(data, ip)
                if dev:
                    return dev
    finally:
        s.close()
    return None


# ---- "PIN" / letter codes: these only encode an IP address (PROTOCOL.md §2) ----

def local_ip(target: str = "192.168.0.1") -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((target, 9))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def code_to_ip(code: str) -> str:
    """Convert the 8-digit or 8-letter code shown on the receiver to its IPv4 address."""
    code = code.strip().upper()
    if len(code) != 8:
        raise ValueError("code must have 8 characters")
    if code.isdigit():
        v = 57395 ^ (99999999 - int(code))
        own = local_ip().split(".")
        if own[0] == "172":
            return f"{own[0]}.{own[1]}.{own[2]}.1"
        return f"{own[0]}.{(v >> 16) & 255}.{(v >> 8) & 255}.{v & 255}"
    if code.isalpha():
        n = 0
        for ch in code:
            n = n * 26 + (ord(ch) - 65)
        return str(ipaddress.IPv4Address((208827064575 - n) % (1 << 32)))
    raise ValueError("code must be all digits or all letters")
