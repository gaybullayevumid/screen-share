"""Screen / audio sources as GStreamer pipeline fragments.

* Wayland: xdg-desktop-portal ScreenCast (D-Bus) -> PipeWire fd + node -> pipewiresrc
* X11:     ximagesrc
* Test:    videotestsrc / audiotestsrc
* Audio:   pulsesrc on the monitor of the default output (works with PipeWire's pulse server)
"""
from __future__ import annotations

import logging
import os
import random
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

log = logging.getLogger(__name__)

CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "hicast"
TOKEN_FILE = CONFIG_DIR / "portal_restore_token"
TOKEN_FILE_RD = CONFIG_DIR / "portal_restore_token_remote"   # ScreenCast + RemoteDesktop session


class CaptureError(Exception):
    pass


@dataclass
class VideoSource:
    description: str          # gst-launch fragment producing raw video
    width: int = 0            # native size if known (0 = unknown)
    height: int = 0
    fd: int = -1              # PipeWire fd to keep open / close
    portal: "PortalScreenCast | None" = None
    node: int = 0             # PipeWire node id (portal stream), needed for input injection

    def close(self) -> None:
        if self.fd >= 0:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = -1
        if self.portal:
            self.portal.close()
            self.portal = None


def session_type() -> str:
    if os.environ.get("WAYLAND_DISPLAY") or os.environ.get("XDG_SESSION_TYPE") == "wayland":
        return "wayland"
    if os.environ.get("DISPLAY"):
        return "x11"
    return "none"


# --------------------------------------------------------------------------- portal

class PortalScreenCast:
    """Minimal synchronous client for org.freedesktop.portal.ScreenCast.

    Must be called from a thread that can iterate the default GLib main context
    (we spin a private loop while waiting for each Request::Response signal).
    """

    BUS = "org.freedesktop.portal.Desktop"
    PATH = "/org/freedesktop/portal/desktop"
    IFACE = "org.freedesktop.portal.ScreenCast"
    IFACE_RD = "org.freedesktop.portal.RemoteDesktop"

    def __init__(self, remote_desktop: bool = False) -> None:
        """remote_desktop=True also asks for pointer/touch control (one combined permission dialog)."""
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.sender = self.bus.get_unique_name()[1:].replace(".", "_")
        self.session_handle: str | None = None
        self.remote_desktop = remote_desktop
        self.devices = 0

    def _token(self, prefix: str) -> str:
        return f"hicast_{prefix}_{random.randint(0, 1 << 30)}"

    def _call_and_wait(self, method: str, sig: str, args: tuple, opts: dict, timeout_s: int = 120,
                       iface: str | None = None) -> dict:
        """Call a portal method whose last argument is an a{sv} options dict and wait for Response."""
        token = self._token(method.lower())
        req_path = f"/org/freedesktop/portal/desktop/request/{self.sender}/{token}"
        result: dict = {}
        loop = GLib.MainLoop()

        def on_response(_conn, _sender, _path, _iface, _signal, params):
            code, results = params.unpack()
            result["code"] = code
            result["results"] = results
            loop.quit()

        sub = self.bus.signal_subscribe(None, "org.freedesktop.portal.Request", "Response",
                                        req_path, None, Gio.DBusSignalFlags.NONE, on_response)

        def on_timeout():
            result.setdefault("code", 99)
            loop.quit()
            return False

        try:
            opts = dict(opts)
            opts["handle_token"] = GLib.Variant("s", token)
            self.bus.call_sync(self.BUS, self.PATH, iface or self.IFACE, method, GLib.Variant(sig, args + (opts,)),
                               None, Gio.DBusCallFlags.NONE, -1, None)
            tid = GLib.timeout_add_seconds(timeout_s, on_timeout)
            loop.run()
            if "code" in result and result["code"] != 99:
                GLib.source_remove(tid)
        finally:
            self.bus.signal_unsubscribe(sub)
        code = result.get("code", 2)
        if code != 0:
            raise CaptureError(f"portal {method} failed or was cancelled (code {code})")
        return result["results"]

    def _version(self, iface: str | None = None) -> int:
        try:
            v = self.bus.call_sync(self.BUS, self.PATH, "org.freedesktop.DBus.Properties", "Get",
                                   GLib.Variant("(ss)", (iface or self.IFACE, "version")),
                                   None, Gio.DBusCallFlags.NONE, -1, None)
            return v.unpack()[0]
        except GLib.Error:
            return 1

    def start(self, cursor: bool = True) -> tuple[int, int, int, int]:
        """Returns (pipewire_fd, node_id, width, height)."""
        version = self._version()
        rd = self.remote_desktop
        rd_version = self._version(self.IFACE_RD) if rd else 0
        token_file = TOKEN_FILE_RD if rd else TOKEN_FILE
        res = self._call_and_wait("CreateSession", "(a{sv})", (), {
            "session_handle_token": GLib.Variant("s", self._token("session")),
        }, iface=self.IFACE_RD if rd else None)
        self.session_handle = res["session_handle"]
        log.debug("portal session %s (screencast v%d, remotedesktop v%d)", self.session_handle, version, rd_version)

        if rd:
            dev_opts = {"types": GLib.Variant("u", 2 | 4)}  # POINTER | TOUCHSCREEN
            if rd_version >= 2:
                dev_opts["persist_mode"] = GLib.Variant("u", 2)
                if token_file.exists():
                    dev_opts["restore_token"] = GLib.Variant("s", token_file.read_text().strip())
            self._call_and_wait("SelectDevices", "(oa{sv})", (self.session_handle,), dev_opts, iface=self.IFACE_RD)

        opts = {
            "types": GLib.Variant("u", 1),          # MONITOR
            "multiple": GLib.Variant("b", False),
        }
        if cursor:
            opts["cursor_mode"] = GLib.Variant("u", 2)  # EMBEDDED
        if version >= 4 and not rd:  # for remote-desktop sessions persistence is set on SelectDevices
            opts["persist_mode"] = GLib.Variant("u", 2)  # persist until revoked
            if token_file.exists():
                opts["restore_token"] = GLib.Variant("s", token_file.read_text().strip())
        self._call_and_wait("SelectSources", "(oa{sv})", (self.session_handle,), opts)

        res = self._call_and_wait("Start", "(osa{sv})", (self.session_handle, ""), {},
                                  iface=self.IFACE_RD if rd else None)
        if "restore_token" in res:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            token_file.write_text(res["restore_token"])
        self.devices = int(res.get("devices", 0)) if rd else 0
        if rd and not (self.devices & 2):
            log.warning("pointer control was not granted (devices=%d)", self.devices)
        streams = res.get("streams") or []
        if not streams:
            raise CaptureError("portal returned no streams")
        node_id, props = streams[0]
        w, h = props.get("size", (0, 0))

        msg = Gio.DBusMessage.new_method_call(self.BUS, self.PATH, self.IFACE, "OpenPipeWireRemote")
        msg.set_body(GLib.Variant("(oa{sv})", (self.session_handle, {})))
        reply, _ = self.bus.send_message_with_reply_sync(msg, Gio.DBusSendMessageFlags.NONE, -1, None)
        if reply.get_message_type() == Gio.DBusMessageType.ERROR:
            raise CaptureError(f"OpenPipeWireRemote: {reply.get_error_name()}")
        fd_list = reply.get_unix_fd_list()
        idx = reply.get_body().unpack()[0]
        fd = fd_list.get(idx)
        log.info("portal stream node=%d size=%dx%d fd=%d", node_id, w, h, fd)
        return fd, node_id, w, h

    # ---- input injection (RemoteDesktop sessions only); async calls keep event order on one connection
    def _notify(self, method: str, sig: str, args: tuple, sync: bool = False) -> None:
        if not self.session_handle:
            return
        params = GLib.Variant(sig, (self.session_handle, {}) + args)
        if sync:
            # Wait for the portal's reply so the compositor has the event before the next one.
            try:
                self.bus.call_sync(self.BUS, self.PATH, self.IFACE_RD, method, params,
                                   None, Gio.DBusCallFlags.NONE, 1000, None)
            except GLib.Error as e:
                log.debug("%s: %s", method, e.message)
            return
        self.bus.call(self.BUS, self.PATH, self.IFACE_RD, method, params,
                      None, Gio.DBusCallFlags.NONE, -1, None, None)

    def pointer_motion_absolute(self, node: int, x: float, y: float, sync: bool = False) -> None:
        self._notify("NotifyPointerMotionAbsolute", "(oa{sv}udd)", (node, x, y), sync)

    def pointer_button(self, button: int, pressed: bool, sync: bool = False) -> None:
        self._notify("NotifyPointerButton", "(oa{sv}iu)", (button, 1 if pressed else 0), sync)

    def pointer_axis(self, dx: float, dy: float, finish: bool = False) -> None:
        """Smooth (finger-source) scroll in pixels; finish=True ends the gesture (enables kinetic scroll)."""
        if not self.session_handle:
            return
        params = GLib.Variant("(oa{sv}dd)", (self.session_handle, {"finish": GLib.Variant("b", finish)}, dx, dy))
        self.bus.call(self.BUS, self.PATH, self.IFACE_RD, "NotifyPointerAxis", params,
                      None, Gio.DBusCallFlags.NONE, -1, None, None)

    def touch_down(self, node: int, slot: int, x: float, y: float) -> None:
        self._notify("NotifyTouchDown", "(oa{sv}uudd)", (node, slot, x, y))

    def touch_motion(self, node: int, slot: int, x: float, y: float) -> None:
        self._notify("NotifyTouchMotion", "(oa{sv}uudd)", (node, slot, x, y))

    def touch_up(self, slot: int) -> None:
        self._notify("NotifyTouchUp", "(oa{sv}u)", (slot,))

    def close(self) -> None:
        if self.session_handle:
            try:
                self.bus.call_sync(self.BUS, self.session_handle, "org.freedesktop.portal.Session", "Close",
                                   None, None, Gio.DBusCallFlags.NONE, -1, None)
            except GLib.Error:
                pass
            self.session_handle = None


# --------------------------------------------------------------------------- video sources

def test_source(pattern: str = "smpte") -> VideoSource:
    return VideoSource(
        f"videotestsrc is-live=true pattern={pattern} ! "
        "timeoverlay halignment=left valignment=top font-desc=\"Sans 48\" shaded-background=true"
    )


def x11_source(display: str | None = None) -> VideoSource:
    disp = f" display-name={display}" if display else ""
    return VideoSource(f"ximagesrc use-damage=false show-pointer=true{disp}")


def wayland_source(cursor: bool = True, remote_desktop: bool = False) -> VideoSource:
    portal = PortalScreenCast(remote_desktop=remote_desktop)
    fd, node, w, h = portal.start(cursor=cursor)
    desc = f"pipewiresrc fd={fd} path={node} do-timestamp=true always-copy=true"
    if _has_property("pipewiresrc", "keepalive-time"):
        desc += " keepalive-time=500"  # repeat last frame when the screen is static
    return VideoSource(desc, w, h, fd, portal, node)


def screen_source(backend: str = "auto", cursor: bool = True, remote_desktop: bool = False) -> VideoSource:
    if backend == "auto":
        backend = session_type()
    if backend == "wayland":
        return wayland_source(cursor, remote_desktop)
    if backend == "x11":
        return x11_source()
    raise CaptureError("no graphical session found (set --backend)")


def _has_property(element: str, prop: str) -> bool:
    gi.require_version("Gst", "1.0")
    from gi.repository import Gst
    Gst.init(None)
    f = Gst.ElementFactory.find(element)
    if not f:
        return False
    e = f.create(None)
    return e is not None and e.find_property(prop) is not None


# --------------------------------------------------------------------------- audio sources

def default_monitor() -> str | None:
    """Name of the monitor source of the default output, e.g. 'alsa_output....monitor'."""
    if shutil.which("pactl"):
        try:
            sink = subprocess.run(["pactl", "get-default-sink"], capture_output=True, text=True,
                                  timeout=3).stdout.strip()
            if sink:
                return sink + ".monitor"
        except (OSError, subprocess.SubprocessError):
            pass
    return None


def audio_source(test: bool = False, device: str = "") -> str:
    if test:
        return "audiotestsrc is-live=true wave=sine freq=440 volume=0.3"
    # "@DEFAULT_MONITOR@" is resolved by PulseAudio / pipewire-pulse to the monitor of the
    # current default output, so we capture what the speakers play (not the microphone).
    mon = device or default_monitor() or "@DEFAULT_MONITOR@"
    return f"pulsesrc device={mon} do-timestamp=true buffer-time=40000 latency-time=10000"
