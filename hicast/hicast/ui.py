"""hicast user interface. Two modes, chosen by the user:

* window mode (default): a small window plus the top-bar menu;
* top-bar only: no window, everything from the top-bar menu.

Both views drive one Controller.
"""
from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import GLib, Gtk, Adw # noqa: E402

from . import __version__, audio_route, discovery, updater  # noqa: E402
from .tray import MenuItem, TrayIcon  # noqa: E402
from .streamer import MirrorSession, State, StreamConfig  # noqa: E402

log = logging.getLogger(__name__)

SETTINGS = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "hicast" / "settings.json"

# Fixed "max" stream settings (no quality controls in the UI).
MAX_WIDTH, MAX_HEIGHT = 1920, 1080
MAX_FPS = 60
MAX_BITRATE = 20000  # kbit/s cap
BEST_QUALITY = 18    # sharpest quantizer

SETTINGS_VERSION = 2
# (settings key, label, default, fixed menu id)
OPTIONS = [("cursor", "Show mouse pointer", True, 21), ("touch", "Touch control", False, 22)]
SOUND = [("board", "Sound on the board", 30), ("laptop", "Sound on the laptop", 31)]
# Top-bar menu symbols, put in front of the labels. GNOME's AppIndicator extension draws real item
# icons only at the right end, so plain monochrome characters are used to have them on the left.
# U+FE0E asks for the text (not colour emoji) form.
_T = "\ufe0e"
SYM = {"device": "\U0001F5B5" + _T, "pause": "\u23f8" + _T, "resume": "\u25b6" + _T, "disconnect": "\u23f9" + _T,
       "board": "\U0001F50A" + _T, "laptop": "\U0001F508" + _T, "cursor": "\U0001F5B1" + _T, "touch": "\u261d" + _T,
       "window": "\u2750", "tray": "\u2b12", "quit": "\u23fb"}


def sym(key: str, label: str) -> str:
    return f"{SYM[key]}  {label}"


def load_settings() -> dict:
    try:
        d = json.loads(SETTINGS.read_text())
    except (OSError, ValueError):
        return {"version": SETTINGS_VERSION}
    if d.get("version", 1) < 2:
        d.pop("bitrate", None)
        d["version"] = SETTINGS_VERSION
    return d


def save_settings(d: dict) -> None:
    try:
        SETTINGS.parent.mkdir(parents=True, exist_ok=True)
        SETTINGS.write_text(json.dumps({k: v for k, v in d.items() if k != "test"}, indent=2))
    except OSError as e:
        log.warning("cannot save settings: %s", e)


class Controller:
    def __init__(self, args, quit_cb):
        self.args = args
        self.quit_cb = quit_cb
        self.settings = load_settings()
        self.settings.pop("test", None)  # test pattern never persists
        self.session: MirrorSession | None = None
        self.devices: list[discovery.Device] = []
        self.searching = False
        self.status = "Not connected"
        self.tray = TrayIcon("hicast Screen Share", on_activate=self._on_icon_activated,
                             on_menu_opened=self.check_update_soon)
        self.tray_available = False
        self.listeners: list = []        # called after every state change
        self.stats_listeners: list = []  # called with each stats dict
        self.show_window_cb = None       # set by run_ui
        self.hide_window_cb = None
        # update state: "" | "available" | "installing" | "ready" | "error"
        self.update_state = ""
        self.update_release: updater.Release | None = None
        self.update_msg = ""
        audio_route.restore(self.settings)  # undo routing left over from a crash

    def start(self) -> None:
        self.tray_available = self.tray.start()
        self._rebuild()
        self.refresh()
        GLib.timeout_add_seconds(15, self._auto_refresh)
        GLib.timeout_add_seconds(10, self._check_update_once)        # shortly after start
        GLib.timeout_add_seconds(15 * 60, self._check_update)        # then every 15 minutes

    def _auto_refresh(self) -> bool:
        if not self.streaming():
            self.refresh()
        return True

    # ---- helpers
    def option(self, key: str) -> bool:
        default = next(d for k, _l, d, _i in OPTIONS if k == key)
        return bool(self.settings.get(key, default))

    def sound(self) -> str:
        return self.settings.get("sound") or ("board" if self.settings.get("audio", True) else "laptop")

    def set_sound(self, where: str) -> None:
        if where == self.sound():
            self._rebuild()
            return
        self.settings["sound"] = where
        save_settings(self.settings)
        if self.streaming() and self._audio_device:
            # Live switch: only the output routing changes, the stream keeps running.
            (audio_route.to_board if where == "board" else audio_route.to_laptop)(self.settings)
            self._rebuild()
        elif self.streaming():
            self._restart()  # no pactl: fall back to reconnecting with/without audio
        else:
            self._rebuild()

    def streaming(self) -> bool:
        return bool(self.session and self.session.state not in (State.STOPPED, State.FAILED, State.IDLE))

    def target(self) -> str:
        return self.settings.get("last_target", "")

    def mode(self) -> str:
        return self.settings.get("mode", "window") if self.tray_available else "window"

    def set_mode(self, mode: str) -> None:
        self.settings["mode"] = mode
        save_settings(self.settings)
        self._rebuild()
        if mode == "window":
            self._open_window()
        elif self.hide_window_cb:
            self.hide_window_cb()

    def _target_label(self) -> str:
        """Receiver name for the status line; never the bare IP (the name is remembered when the
        receiver is chosen, since the list is empty after an automatic connect)."""
        t = self.target()
        for d in self.devices:
            if t in (d.ip, d.name):
                return d.name
        return self.settings.get("last_target_name") or "the board"

    # ---- menu
    # Every item keeps the same id forever: the GNOME AppIndicator extension caches items by id,
    # so reusing an id for a different item leaves stale "ghost" entries in the menu.
    ID_STATUS, ID_SEP1, ID_SEP2, ID_DISCONNECT, ID_SEP3, ID_QUIT, ID_SEP4, ID_WINDOW, ID_TRAYONLY, ID_PAUSE, ID_UPDATE = 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11
    ID_DEVICE = 100    # + stable per-receiver index

    def _device_id(self, ip: str) -> int:
        ids = self.__dict__.setdefault("_dev_ids", {})
        if ip not in ids:
            ids[ip] = self.ID_DEVICE + len(ids)
        return ids[ip]

    def _rebuild(self) -> None:
        live = self.streaming()
        target = self.target()
        items = [MenuItem(self.ID_STATUS, f"hicast {__version__} — {self.status}", enabled=False),
                 MenuItem(self.ID_UPDATE, self.update_label(), visible=bool(self.update_state),
                          enabled=self.update_state != "installing", callback=self.update_action),
                 MenuItem(self.ID_SEP1, separator=True)]
        for d in self.devices:
            items.append(MenuItem(self._device_id(d.ip), sym("device", d.name), toggle="radio",
                                  checked=live and target in (d.ip, d.name),
                                  callback=lambda d=d: self._select(d)))
        items.append(MenuItem(self.ID_PAUSE, sym("resume", "Resume (show live screen)") if self.paused
                              else sym("pause", "Pause (freeze the board)"),
                              visible=live, callback=self._pause_from_menu))
        items.append(MenuItem(self.ID_DISCONNECT, sym("disconnect", "Disconnect"), visible=live, callback=self.disconnect))
        items.append(MenuItem(self.ID_SEP2, separator=True))
        for key, label, mid in SOUND:
            items.append(MenuItem(mid, sym(key, label), toggle="radio", checked=self.sound() == key,
                                  callback=lambda k=key: self.set_sound(k)))
        items.append(MenuItem(self.ID_SEP4, separator=True))
        for key, label, _d, mid in OPTIONS:
            items.append(MenuItem(mid, sym(key, label), toggle="checkmark", checked=self.option(key),
                                  callback=lambda k=key: self._toggle(k)))
        items.append(MenuItem(self.ID_SEP3, separator=True))
        items.append(MenuItem(self.ID_WINDOW, sym("window", "Open window"), callback=self._open_window))
        items.append(MenuItem(self.ID_TRAYONLY, sym("tray", "Top bar only (no window)"), toggle="checkmark",
                              checked=self.mode() == "tray",
                              callback=lambda: self.set_mode("window" if self.mode() == "tray" else "tray")))
        items.append(MenuItem(self.ID_QUIT, sym("quit", "Quit"), callback=self.quit_cb))
        if self.tray_available:
            self.tray.set_items(items)
            icon = "hicast-live-symbolic" if live else "hicast-symbolic"
            self.tray.set_status(icon, f"hicast — {self.status}")
        for cb in self.listeners:
            cb()

    def _open_window(self) -> None:
        if self.show_window_cb:
            self.show_window_cb()

    # ---- discovery
    def refresh(self) -> None:
        if self.searching:
            return
        self.searching = True

        def work():
            try:
                devs = discovery.discover(3.0)
            except OSError as e:
                log.error("discovery: %s", e)
                devs = []
            GLib.idle_add(self._show_devices, devs)

        threading.Thread(target=work, daemon=True).start()

    def _show_devices(self, devs) -> bool:
        self.searching = False
        if [(d.name, d.ip) for d in devs] != [(d.name, d.ip) for d in self.devices]:
            self.devices = devs
            for d in devs:  # learn the name of a receiver chosen by IP / before names were saved
                if self.target() == d.ip and self.settings.get("last_target_name") != d.name:
                    self.settings["last_target_name"] = d.name
                    save_settings(self.settings)
            if self.session and self.session.state == State.STREAMING:
                self._on_state(self.session, self.session.state, "")  # status text with the name
            else:
                self._rebuild()  # only touch the menu when the receiver list really changed
        return False

    # ---- actions
    def _select(self, dev: discovery.Device) -> None:
        """Clicking a receiver selects it and starts mirroring to it (switching if already live)."""
        changed = self.target() != dev.ip
        self.settings["last_target"] = dev.ip
        self.settings["last_target_name"] = dev.name
        save_settings(self.settings)
        if not self.streaming():
            self.connect()
        elif changed:
            self._restart()
        else:
            self._rebuild()

    def set_target(self, dev: discovery.Device) -> None:
        """Window mode: choose a receiver; Connect starts mirroring (switches at once if already live)."""
        if self.target() == dev.ip:
            return
        self.settings["last_target"] = dev.ip
        self.settings["last_target_name"] = dev.name
        save_settings(self.settings)
        if self.streaming():
            self._restart()
        else:
            self._rebuild()

    def set_option(self, key: str, value: bool) -> None:
    
        print("set_option:", key, value)
    
        if self.option(key) != value:
            self._toggle(key)

    def _toggle(self, key: str) -> None:  
        self.settings[key] = not self.option(key)
        save_settings(self.settings)
        if self.streaming():
            self._restart()  # options apply immediately
        else:
            self._rebuild()

    _audio_device = ""  # null-sink monitor captured while mirroring ("" = routing unavailable)

    def _config(self) -> StreamConfig:
        return StreamConfig(
            max_width=MAX_WIDTH, max_height=MAX_HEIGHT, fps=MAX_FPS,
            bitrate_kbps=MAX_BITRATE, quality=BEST_QUALITY, encoder="auto",
            source="screen", backend=self.args.backend,
            audio=bool(self._audio_device) or self.sound() == "board", audio_codec=self.args.audio_codec,
            audio_device=self._audio_device,
            cursor=self.option("cursor"), client_name=self.args.name,
            use_host_channel=self.args.host_channel,
            touch=self.option("touch"), touch_mode=self.args.touch_mode,
            scroll_speed=float(self.settings.get("scroll_speed", 0.2)),
        )

    def connect(self) -> None:
        if self.streaming():
            return
        target = self.target()
        if not target:
            return
        ip = target
        if len(target) == 8 and (target.isdigit() or target.isalpha()):
            try:
                ip = discovery.code_to_ip(target)
            except ValueError as e:
                self.status = str(e)
                self._rebuild()
                return
        # Always send the null sink's monitor; the sound choice only decides what plays into it.
        self._audio_device = audio_route.prepare(self.settings)
        save_settings(self.settings)
        if self.sound() == "board":
            audio_route.to_board(self.settings)  # laptop goes silent, sound only on the board
        else:
            audio_route.to_laptop(self.settings)
        session = MirrorSession(ip, self._config())
        session.set_paused(self.paused)  # a restart (option change) keeps the pause
        session.on_state = lambda st, msg, s=session: self._on_state(s, st, msg)
        session.on_stats = lambda stats, s=session: self._on_stats(s, stats)
        self.session = session
        session.start()

    paused = False

    def toggle_pause(self, from_past: bool = True) -> None:
        """Freeze the board on the last picture while you keep working on the laptop, or resume."""
        if not self.streaming():
            return
        self.paused = not self.paused
        self.session.set_paused(self.paused, from_past)
        self._on_state(self.session, self.session.state, "")

    def _pause_from_menu(self) -> None:
        """Top bar menu: freeze on the screen *after* the menu has closed.

        Freezing on the 2-3 s old snapshot is not enough here: if the menu stayed open longer than
        that, the old snapshot already shows it, and the board keeps showing the open menu.
        """
        if self.paused:
            self.toggle_pause()
            return
        GLib.timeout_add(700, lambda: (self.paused or self.toggle_pause(from_past=False), False)[1])

    def disconnect(self) -> None:
        if self.session:
            self.session.stop()

    def _restart(self) -> None:
        old, self.session = self.session, None
        if old:
            old.stop()
        self.connect()

    # ---- updates
    def _check_update_once(self) -> bool:
        self._check_update()
        return False

    def _on_icon_activated(self) -> None:
        self.refresh()
        self.check_update_soon()

    def check_update_soon(self) -> None:
        """Opportunistic check (top-bar menu opened, window opened), at most once a minute.

        The answer arrives while the menu is open: the update item then appears in it.
        """
        if time.monotonic() - self._last_update_check >= 60:
            self._check_update()

    _last_update_check = -1e9

    def _check_update(self) -> bool:
        if self.update_state in ("installing", "ready"):
            return True
        self._last_update_check = time.monotonic()

        def work():
            try:
                rel = updater.check()
            except updater.UpdateError as e:
                log.info("%s", e)  # offline etc.: stay quiet, try again later
                return
            if rel:
                GLib.idle_add(self._update_found, rel)

        threading.Thread(target=work, daemon=True).start()
        return True

    def _update_found(self, rel) -> bool:
        if self.update_state not in ("installing", "ready"):
            self.update_release, self.update_state, self.update_msg = rel, "available", ""
            log.info("update available: %s", rel.version)
            self._rebuild()
        return False

    def update_label(self) -> str:
        v = self.update_release.version if self.update_release else ""
        return {"available": f"⬆ Update to {v}",
                "installing": f"Updating to {v}…",
                "ready": f"⟳ Restart to finish update ({v})",
                "error": f"Update failed: {self.update_msg} — click to retry"}.get(self.update_state, "")

    def update_action(self) -> None:
        if self.update_state in ("available", "error") and self.update_release:
            self._install_update()
        elif self.update_state == "ready":
            threading.Timer(5.0, updater.restart).start()  # restart even if teardown blocks
            self.stop_all()
            updater.restart()

    def _install_update(self) -> None:
        rel = self.update_release
        self.update_state = "installing"
        self._rebuild()

        def work():
            try:
                updater.install(rel)
                GLib.idle_add(self._update_done, "")
            except updater.UpdateError as e:
                GLib.idle_add(self._update_done, str(e))

        threading.Thread(target=work, daemon=True).start()

    def _update_done(self, err: str) -> bool:
        self.update_state, self.update_msg = ("error", err) if err else ("ready", "")
        if err:
            log.warning("%s", err)
        self._rebuild()
        return False

    def stop_all(self) -> None:
        if self.session:
            self.session.stop()
        audio_route.restore(self.settings)
        self.tray.stop()

    # ---- session callbacks
    def _on_state(self, session, state: State, msg: str) -> None:
        if session is not self.session:
            return
        self.status = {State.CONNECTING: "Connecting…", State.STREAMING: f"Mirroring to {self._target_label()}",
                       State.RECONNECTING: "Reconnecting…", State.STOPPED: "Not connected",
                       State.FAILED: f"Failed {msg}".strip()}.get(state, state.value)
        if state == State.STREAMING and self.paused:
            label = self._target_label()
            self.status = f"Paused — {label[:1].upper() + label[1:]} shows a still picture"
        if state in (State.STOPPED, State.FAILED):
            self.paused = False
            audio_route.restore(self.settings)
        self._rebuild()

    def _on_stats(self, session, s: dict) -> bool:
        if session is self.session:
            if self.tray_available:
                self.tray.set_status(self.tray.icon, f"hicast — {self.status} · {s['size']}")
            for cb in self.stats_listeners:
                cb(s)
        return False


def run_ui(args) -> int:
    import signal

    from .window import HicastWindow

    app = Adw.Application(application_id=os.environ.get("HICAST_APP_ID", "io.github.hicast"))
    state: dict = {}

    def use_own_icons(_app):
        from gi.repository import Gdk
        display = Gdk.Display.get_default()
        if display:
            Gtk.IconTheme.get_for_display(display).add_search_path(str(Path(__file__).resolve().parent / "icons"))
        Adw.Window.set_default_icon_name("hicast")

    app.connect("startup", use_own_icons)
    try:
        updater.ensure_launcher_icon()
    except OSError as e:
        log.debug("launcher icon: %s", e)

    def quit_all(*_a):
        # Clean shutdown (Quit, Ctrl+C, kill): send TEARDOWN to the receiver before exiting.
        # Safety net: if tearing down GStreamer/PipeWire ever blocks, exit anyway after 5 s.
        threading.Timer(5.0, lambda: os._exit(0)).start()
        if "ctl" in state:
            state["ctl"].stop_all()
            app.release()
        app.quit()
        return False

    def window() -> HicastWindow:
        if "win" not in state:
            w = HicastWindow(app, state["ctl"])
            state["ctl"].listeners.append(w.sync)
            state["win"] = w
        return state["win"]

    def on_activate(a):
        if "ctl" in state:  # single instance: launching again opens the window (window mode)
            state["ctl"].check_update_soon()
            if state["ctl"].mode() == "window":
                window().show_window()
            else:
                state["ctl"].refresh()
            return
        ctl = Controller(args, quit_all)
        state["ctl"] = ctl
        ctl.show_window_cb = lambda: (window().show_window(), ctl.check_update_soon())
        ctl.hide_window_cb = lambda: state["win"].set_visible(False) if "win" in state else None
        a.hold()  # keep running while the window is hidden
        ctl.start()
        if ctl.mode() == "window":
            window().show_window()
        elif not ctl.tray_available:
            window().show_window()

    app.connect("activate", on_activate)
    GLib.unix_signal_add(GLib.PRIORITY_HIGH, signal.SIGINT, quit_all)
    GLib.unix_signal_add(GLib.PRIORITY_HIGH, signal.SIGTERM, quit_all)
    rc = app.run([])
    # Python's own shutdown can block forever on GStreamer/PipeWire threads (seen: a quit hicast
    # lingering with no window or icon). Everything is already torn down here, so exit hard.
    logging.shutdown()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(rc)
