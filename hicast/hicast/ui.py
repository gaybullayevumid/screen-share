"""Tray-only user interface for hicast: everything is controlled from the top-bar menu."""
from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path

from gi.repository import Gio, GLib

from . import audio_route, discovery
from .tray import MenuItem, TrayIcon
from .streamer import MirrorSession, State, StreamConfig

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


class TrayController:
    def __init__(self, args, quit_cb):
        self.args = args
        self.quit_cb = quit_cb
        self.settings = load_settings()
        self.settings.pop("test", None)  # test pattern never persists
        self.session: MirrorSession | None = None
        self.devices: list[discovery.Device] = []
        self.searching = False
        self.status = "Not connected"
        self.tray = TrayIcon("hicast Screen Share", on_activate=self.refresh)
        audio_route.restore(self.settings)  # undo routing left over from a crash

    def start(self) -> bool:
        if not self.tray.start():
            return False
        self._rebuild()
        self.refresh()
        GLib.timeout_add_seconds(15, self._auto_refresh)
        return True

    def _auto_refresh(self) -> bool:
        if not self._streaming():
            self.refresh()
        return True

    # ---- helpers
    def _opt(self, key: str) -> bool:
        default = next(d for k, _l, d, _i in OPTIONS if k == key)
        return bool(self.settings.get(key, default))

    def _sound(self) -> str:
        return self.settings.get("sound") or ("board" if self.settings.get("audio", True) else "laptop")

    def _set_sound(self, where: str) -> None:
        if where == self._sound():
            self._rebuild()
            return
        self.settings["sound"] = where
        save_settings(self.settings)
        if self._streaming():
            self._restart()
        else:
            self._rebuild()

    def _streaming(self) -> bool:
        return bool(self.session and self.session.state not in (State.STOPPED, State.FAILED, State.IDLE))

    def _target(self) -> str:
        return self.settings.get("last_target", "")

    def _target_label(self) -> str:
        t = self._target()
        for d in self.devices:
            if t in (d.ip, d.name):
                return d.name
        return t

    # ---- menu
    # Every item keeps the same id forever: the GNOME AppIndicator extension caches items by id,
    # so reusing an id for a different item leaves stale "ghost" entries in the menu.
    ID_STATUS, ID_SEP1, ID_SEP2, ID_DISCONNECT, ID_SEP3, ID_QUIT, ID_SEP4 = 1, 2, 3, 4, 5, 6, 7
    ID_DEVICE = 100    # + stable per-receiver index

    def _device_id(self, ip: str) -> int:
        ids = self.__dict__.setdefault("_dev_ids", {})
        if ip not in ids:
            ids[ip] = self.ID_DEVICE + len(ids)
        return ids[ip]

    def _rebuild(self) -> None:
        live = self._streaming()
        target = self._target()
        items = [MenuItem(self.ID_STATUS, f"hicast — {self.status}", enabled=False),
                 MenuItem(self.ID_SEP1, separator=True)]
        for d in self.devices:
            items.append(MenuItem(self._device_id(d.ip), d.name, toggle="radio",
                                  checked=live and target in (d.ip, d.name),
                                  callback=lambda d=d: self._select(d)))
        items.append(MenuItem(self.ID_DISCONNECT, "Disconnect", visible=live, callback=self.disconnect))
        items.append(MenuItem(self.ID_SEP2, separator=True))
        for key, label, mid in SOUND:
            items.append(MenuItem(mid, label, toggle="radio", checked=self._sound() == key,
                                  callback=lambda k=key: self._set_sound(k)))
        items.append(MenuItem(self.ID_SEP4, separator=True))
        for key, label, _d, mid in OPTIONS:
            items.append(MenuItem(mid, label, toggle="checkmark", checked=self._opt(key),
                                  callback=lambda k=key: self._toggle(k)))
        items.append(MenuItem(self.ID_SEP3, separator=True))
        items.append(MenuItem(self.ID_QUIT, "Quit", callback=self.quit_cb))
        self.tray.set_items(items)
        icon = "screen-shared-symbolic" if live else "video-display"
        self.tray.set_status(icon, f"hicast — {self.status}")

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
            self._rebuild()  # only touch the menu when the receiver list really changed
        return False

    # ---- actions
    def _select(self, dev: discovery.Device) -> None:
        """Clicking a receiver selects it and starts mirroring to it (switching if already live)."""
        changed = self._target() != dev.ip
        self.settings["last_target"] = dev.ip
        save_settings(self.settings)
        if not self._streaming():
            self.connect()
        elif changed:
            self._restart()
        else:
            self._rebuild()

    def _toggle(self, key: str) -> None:
        self.settings[key] = not self._opt(key)
        save_settings(self.settings)
        if self._streaming():
            self._restart()  # options apply immediately
        else:
            self._rebuild()

    def _config(self) -> StreamConfig:
        return StreamConfig(
            max_width=MAX_WIDTH, max_height=MAX_HEIGHT, fps=MAX_FPS,
            bitrate_kbps=MAX_BITRATE, quality=BEST_QUALITY, encoder="auto",
            source="screen", backend=self.args.backend,
            audio=self._sound() == "board", audio_codec=self.args.audio_codec,
            cursor=self._opt("cursor"), client_name=self.args.name,
            use_host_channel=self.args.host_channel,
            touch=self._opt("touch"), touch_mode=self.args.touch_mode,
        )

    def connect(self) -> None:
        if self._streaming():
            return
        target = self._target()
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
        if self._sound() == "board":
            audio_route.route_to_board(self.settings)  # laptop goes silent, sound only on the board
            save_settings(self.settings)
        else:
            audio_route.restore(self.settings)
        session = MirrorSession(ip, self._config())
        session.on_state = lambda st, msg, s=session: self._on_state(s, st, msg)
        session.on_stats = lambda stats, s=session: self._on_stats(s, stats)
        self.session = session
        session.start()

    def disconnect(self) -> None:
        if self.session:
            self.session.stop()

    def _restart(self) -> None:
        old, self.session = self.session, None
        if old:
            old.stop()
        self.connect()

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
        if state in (State.STOPPED, State.FAILED):
            audio_route.restore(self.settings)
        self._rebuild()

    def _on_stats(self, session, s: dict) -> bool:
        if session is self.session:
            self.tray.set_status(self.tray.icon, f"hicast — {self.status} · {s['size']}")
        return False


def run_ui(args) -> int:
    import signal

    app = Gio.Application(application_id=os.environ.get("HICAST_APP_ID", "io.github.hicast"),
                          flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
    ctl: list[TrayController] = []

    def quit_all(*_a):
        # Clean shutdown (Quit, Ctrl+C, kill): send TEARDOWN to the receiver before exiting.
        for c in ctl:
            c.stop_all()
        if ctl:
            app.release()
        app.quit()
        return False

    def on_activate(a):
        if ctl:  # single instance: launching again just searches for receivers again
            ctl[0].refresh()
            return
        c = TrayController(args, quit_all)
        if not c.start():
            print("hicast: no system tray available (enable the AppIndicator extension), "
                  "or use 'hicast --connect <IP>'")
            return
        ctl.append(c)
        a.hold()

    app.connect("activate", on_activate)
    GLib.unix_signal_add(GLib.PRIORITY_HIGH, signal.SIGINT, quit_all)
    GLib.unix_signal_add(GLib.PRIORITY_HIGH, signal.SIGTERM, quit_all)
    return app.run([])
