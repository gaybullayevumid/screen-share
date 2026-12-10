#!/usr/bin/env python3
"""Replicates FindDeviceActivity.sendPacket(): EShare/Hisense UDP discovery on port 48689.

Packet: 50 bytes = 5 big-endian int32 [0, 0, 0, len(magic), 0] + magic "Hisense516Pro", zero-padded.
Prints every datagram received on 48689 (passive phase first, then active probe).
"""
import socket, struct, sys, time

PORT = 48689
MAGIC = b"Hisense516Pro"

def build_probe() -> bytes:
    pkt = struct.pack(">5i", 0, 0, 0, len(MAGIC), 0) + MAGIC
    return pkt.ljust(50, b"\0")

def main():
    passive = float(sys.argv[1]) if len(sys.argv) > 1 else 3.0
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    s.bind(("", PORT))
    s.settimeout(0.2)
    seen = {}
    def drain(until):
        while time.time() < until:
            try:
                data, addr = s.recvfrom(2048)
            except socket.timeout:
                continue
            if data == build_probe():
                continue  # our own probe echoed back
            print(f"[{time.strftime('%H:%M:%S')}] {addr[0]}:{addr[1]} len={len(data)}")
            print("   text :", data.decode("utf-8", "replace").replace("\0", "\\0")[:300])
            print("   hex  :", data[:96].hex())
            seen.setdefault(addr[0], data)
    print(f"-- passive listen {passive}s"); drain(time.time() + passive)
    print("-- active probe x3")
    for _ in range(3):
        s.sendto(build_probe(), ("255.255.255.255", PORT)); drain(time.time() + 1.0)
    print("-- devices:", list(seen))

main()
