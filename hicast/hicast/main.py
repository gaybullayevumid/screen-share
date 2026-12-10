"""hicast entry point: GTK UI by default, CLI with --list / --connect."""
from __future__ import annotations

import argparse
import logging
import signal
import socket
import sys

from . import __version__


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="hicast", description="Mirror the Ubuntu screen to Hisense / EShare receivers.")
    p.add_argument("--version", action="version", version=f"hicast {__version__}")
    p.add_argument("-v", "--verbose", action="count", default=0, help="more logging (-vv for protocol dumps)")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--list", action="store_true", help="discover receivers and exit")
    g.add_argument("--connect", metavar="IP|NAME|CODE", help="mirror to a receiver (IP, discovered name, or 8-char code)")
    p.add_argument("--timeout", type=float, default=3.0, help="discovery time in seconds (default 3)")
    p.add_argument("--test-pattern", action="store_true", help="send videotestsrc instead of the screen")
    p.add_argument("--backend", choices=["auto", "wayland", "x11"], default="auto", help="screen capture backend")
    p.add_argument("--no-audio", action="store_true", help="do not send audio")
    p.add_argument("--audio-test", action="store_true", help="send a 440 Hz tone instead of desktop audio")
    p.add_argument("--audio-codec", choices=["eld", "lc"], default="eld", help="AAC-ELD (like the original) or AAC-LC")
    p.add_argument("--width", type=int, default=1920, help="max width (default 1920)")
    p.add_argument("--height", type=int, default=1080, help="max height (default 1080)")
    p.add_argument("--fps", type=int, default=30)
    p.add_argument("--bitrate", type=int, default=20000, help="max video bitrate in kbit/s (default 20000)")
    p.add_argument("--quality", type=int, default=21, help="x264 quality (CRF): 18 sharpest .. 28 softest (default 21)")
    p.add_argument("--encoder", choices=["auto", "x264", "va", "valp"], default="auto")
    p.add_argument("--no-cursor", action="store_true", help="hide the mouse pointer")
    p.add_argument("--name", default=socket.gethostname(), help="name shown on the receiver")
    p.add_argument("--host-channel", action="store_true",
                   help="also open the 57395 JSON channel (needed only for moderator mode)")
    p.add_argument("--touch", action="store_true", help="let touches on the receiver control this computer")
    p.add_argument("--touch-mode", choices=["pointer", "touch"], default="pointer",
                   help="inject touches as mouse clicks/drags (default) or as touchscreen events")
    p.add_argument("--no-reconnect", action="store_true", help="exit instead of reconnecting on errors")
    p.add_argument("--duration", type=float, default=0, help="stop after N seconds (testing)")
    return p


def setup_logging(level: int) -> None:
    lvl = logging.WARNING if level == 0 else logging.INFO if level == 1 else logging.DEBUG
    logging.basicConfig(level=lvl, format="%(asctime)s.%(msecs)03d %(levelname)-7s %(name)s: %(message)s",
                        datefmt="%H:%M:%S")


def resolve_target(target: str, timeout: float) -> str:
    from . import discovery
    try:
        socket.inet_aton(target)
        if target.count(".") == 3:
            return target
    except OSError:
        pass
    if len(target) == 8 and (target.isdigit() or target.isalpha()):
        try:
            return discovery.code_to_ip(target)
        except ValueError:
            pass
    for dev in discovery.discover(timeout):
        if dev.name.lower() == target.lower():
            return dev.ip
    raise SystemExit(f"receiver '{target}' not found")


def cmd_list(args) -> int:
    from . import discovery
    devices = discovery.discover(args.timeout)
    if not devices:
        print("No receivers found. Is the receiver on and on the same network? (UDP 48689 must not be blocked)")
        return 1
    print(f"{'NAME':<20} {'IP':<15} DETAILS")
    for d in devices:
        print(f"{d.name:<20} {d.ip:<15} ctrl={d.port} features=0x{d.features:x}")
    return 0


def cmd_connect(args) -> int:
    import gi
    gi.require_version("GLib", "2.0")
    from gi.repository import GLib

    from .streamer import MirrorSession, State, StreamConfig

    ip = resolve_target(args.connect, args.timeout)
    cfg = StreamConfig(
        max_width=args.width, max_height=args.height, fps=args.fps, bitrate_kbps=args.bitrate, quality=args.quality,
        encoder=args.encoder, source="test" if args.test_pattern else "screen", backend=args.backend,
        audio=not args.no_audio, audio_test=args.audio_test, audio_codec=args.audio_codec,
        cursor=not args.no_cursor, client_name=args.name, use_host_channel=args.host_channel,
        touch=args.touch, touch_mode=args.touch_mode, reconnect=not args.no_reconnect,
    )
    loop = GLib.MainLoop()
    rc = {"code": 0}

    def on_state(state, msg):
        print(f"[{state.value}] {msg}", flush=True)
        if state == State.FAILED:
            rc["code"] = 2
            loop.quit()
        elif state == State.STOPPED:
            loop.quit()

    def on_stats(stats):
        if args.verbose:
            logging.getLogger("hicast.stats").info("%s", stats)
        return False

    session = MirrorSession(ip, cfg, on_state, on_stats)

    def shutdown(*_a):
        print("\nstopping…", flush=True)
        session.stop()
        return False

    GLib.unix_signal_add(GLib.PRIORITY_HIGH, signal.SIGINT, shutdown)
    GLib.unix_signal_add(GLib.PRIORITY_HIGH, signal.SIGTERM, shutdown)
    if args.duration > 0:
        GLib.timeout_add(int(args.duration * 1000), shutdown)
    GLib.idle_add(lambda: (session.start(), False)[1])
    loop.run()
    return rc["code"]


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    setup_logging(args.verbose)
    if args.list:
        return cmd_list(args)
    if args.connect:
        return cmd_connect(args)
    from .ui import run_ui
    return run_ui(args)


if __name__ == "__main__":
    sys.exit(main())
