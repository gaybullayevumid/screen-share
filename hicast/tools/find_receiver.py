# This script allows to search for EShare devices in the network. Because not
# all devices will send back the MAGIC name, as suggested in the protocol.
# You can proof this by installing the ESharePro test version on an Android
# device - there it's 'EShare516Pro'.

import socket
import struct
import time

PORT = 48689
MAGIC = b"Hisense516Pro"
PROBE = (struct.pack(">5i", 0, 0, 0, len(MAGIC), 0) + MAGIC).ljust(50, b"\0")

sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)

try:
    sock.bind(("", PORT))
except OSError as exc:
    print(f"Port {PORT} not available ({exc}); switching to a free port.")
    sock.bind(("", 0))

sock.settimeout(0.2)
print(f"Searching on UDP-Port {PORT}; local answering port: {sock.getsockname()[1]}")
print("Search is running for 60 seconds. Receiver and sender must be in the same WIFI network.")

end = time.monotonic() + 8
next_probe = 0

try:
    while time.monotonic() < end:
        now = time.monotonic()
        if now >= next_probe:
            try:
                sock.sendto(PROBE, ("255.255.255.255", PORT))
            except OSError as exc:
                print(f"Send failed: {exc}")
            next_probe = now + 0.7

        try:
            data, (ip, source_port) = sock.recvfrom(2048)
        except socket.timeout:
            continue

        if data == PROBE:
            continue

        text = data.decode("utf-8", errors="replace").rstrip("\0").strip()
        print(f"\nAnswer from {ip}:{source_port}")
        print(f"Text: {text!r}")
        print(f"Raw data (Hex): {data.hex()}")

finally:
    sock.close()
