"""GTK4 user interface for hicast."""
from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk  # noqa: E402

from . import discovery  # noqa: E402
from .tray import MenuItem, TrayIcon  # noqa: E402
from .streamer import MirrorSession, State, StreamConfig  # noqa: E402

log = logging.getLogger(__name__)

SETTINGS = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "hicast" / "settings.json"
RESOLUTIONS = [("1280×720", 1280, 720), ("1920×1080", 1920, 1080), ("2560×1440", 2560, 1440),
               ("3840×2160", 3840, 2160)]
FPS = [15, 20, 30, 60]
ENCODERS = [("Auto", "auto"), ("Intel/AMD VA-API", "va"), ("VA-API low-power", "valp"), ("x264 (CPU)", "x264")]


SETTINGS_VERSION = 2


def load_settings() -> dict:
    try:
        d = json.loads(SETTINGS.read_text())
    except (OSError, ValueError):
        return {"version": SETTINGS_VERSION}
    if d.get("version", 1) < 2:
        # v1 stored a fixed CBR bitrate (default 6000) that made motion blurry; switch to the new cap.
        d.pop("bitrate", None)
        d["version"] = SETTINGS_VERSION
    return d


def save_settings(d: dict) -> None:
    try:
        SETTINGS.parent.mkdir(parents=True, exist_ok=True)
        SETTINGS.write_text(json.dumps(d, indent=2))
    except OSError as e:
        log.warning("cannot save settings: %s", e)


class HicastWindow(Gtk.ApplicationWindow):
    def __init__(self, app: Gtk.Application, args):
        super().__init__(application=app, title="hicast — Screen Share")
        self.set_default_size(460, 620)
        self.args = args
        self.session: MirrorSession | None = None
        self.devices: list[discovery.Device] = []
        self.settings = load_settings()

        header = Gtk.HeaderBar()
        self.refresh_btn = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Search for receivers")
        self.refresh_btn.connect("clicked", lambda *_: self.refresh())
        header.pack_start(self.refresh_btn)
        self.set_titlebar(header)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin_top=12, margin_bottom=12,
                      margin_start=12, margin_end=12)
        self.set_child(box)

        box.append(self._title("Receivers"))
        self.listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        self.listbox.add_css_class("boxed-list")
        self.listbox.connect("row-selected", self._on_row_selected)
        scroller = Gtk.ScrolledWindow(min_content_height=140, vexpand=True)
        scroller.set_child(self.listbox)
        box.append(scroller)
        self.spinner = Gtk.Spinner()
        box.append(self.spinner)

        manual = Gtk.Box(spacing=6)
        self.target_entry = Gtk.Entry(hexpand=True,
                                      placeholder_text="IP address or 8-character code shown on the screen")
        self.target_entry.set_text(self.settings.get("last_target", ""))
        manual.append(self.target_entry)
        box.append(manual)

        box.append(self._title("Quality"))
        grid = Gtk.Grid(column_spacing=10, row_spacing=6)
        self.res_dd = Gtk.DropDown.new_from_strings([r[0] for r in RESOLUTIONS])
        self.res_dd.set_selected(self.settings.get("res", 1))
        self.fps_dd = Gtk.DropDown.new_from_strings([str(f) for f in FPS])
        self.fps_dd.set_selected(self.settings.get("fps", 2))
        self.bitrate = Gtk.SpinButton.new_with_range(2000, 60000, 1000)
        self.bitrate.set_value(self.settings.get("bitrate", 20000))
        self.quality = Gtk.DropDown.new_from_strings(["Sharpest (18)", "High (21)", "Balanced (24)", "Low bandwidth (27)"])
        self.quality.set_selected(self.settings.get("quality", 1))
        self.enc_dd = Gtk.DropDown.new_from_strings([e[0] for e in ENCODERS])
        self.enc_dd.set_selected(self.settings.get("encoder", 0))
        self.audio_cb = Gtk.CheckButton(label="Send audio", active=self.settings.get("audio", True))
        self.cursor_cb = Gtk.CheckButton(label="Show mouse pointer", active=self.settings.get("cursor", True))
        self.test_cb = Gtk.CheckButton(label="Test pattern instead of screen", active=False)
        self.touch_cb = Gtk.CheckButton(label="Touch control: touches on the board control this computer",
                                        active=self.settings.get("touch", False))
        rows = [("Max resolution", self.res_dd), ("Frame rate", self.fps_dd), ("Quality", self.quality), ("Max bitrate (kbit/s)", self.bitrate),
                ("Encoder", self.enc_dd)]
        for i, (label, widget) in enumerate(rows):
            grid.attach(Gtk.Label(label=label, xalign=0), 0, i, 1, 1)
            grid.attach(widget, 1, i, 1, 1)
        grid.attach(self.audio_cb, 0, len(rows), 2, 1)
        grid.attach(self.cursor_cb, 0, len(rows) + 1, 2, 1)
        grid.attach(self.test_cb, 0, len(rows) + 2, 2, 1)
        grid.attach(self.touch_cb, 0, len(rows) + 3, 2, 1)
        box.append(grid)

        self.connect_btn = Gtk.Button(label="Connect")
        self.connect_btn.add_css_class("suggested-action")
        self.connect_btn.connect("clicked", self._on_connect_clicked)
        box.append(self.connect_btn)

        self.status = Gtk.Label(label="Idle", xalign=0, wrap=True)
        self.stats = Gtk.Label(label="", xalign=0, wrap=True)
        self.stats.add_css_class("dim-label")
        box.append(self.status)
        box.append(self.stats)

        self.connect("close-request", self._on_close)
        self.refresh()

    @staticmethod
    def _title(text: str) -> Gtk.Label:
        lbl = Gtk.Label(xalign=0)
        lbl.set_markup(f"<b>{GLib.markup_escape_text(text)}</b>")
        return lbl

    # ---- discovery
    def refresh(self) -> None:
        self.refresh_btn.set_sensitive(False)
        self.spinner.start()

        def work():
            try:
                devs = discovery.discover(3.0)
            except OSError as e:
                log.error("discovery: %s", e)
                devs = []
            GLib.idle_add(self._show_devices, devs)

        threading.Thread(target=work, daemon=True).start()

    def _show_devices(self, devs: list[discovery.Device]) -> bool:
        self.spinner.stop()
        self.refresh_btn.set_sensitive(True)
        self.devices = devs
        while (row := self.listbox.get_row_at_index(0)) is not None:
            self.listbox.remove(row)
        for d in devs:
            lbl = Gtk.Label(xalign=0, margin_top=6, margin_bottom=6, margin_start=6)
            lbl.set_markup(f"<b>{GLib.markup_escape_text(d.name)}</b>  <small>{d.ip}</small>")
            self.listbox.append(lbl)
        if not devs:
            self.listbox.append(Gtk.Label(label="No receivers found — press refresh or type an IP below",
                                          margin_top=6, margin_bottom=6))
        last = self.settings.get("last_target")
        for i, d in enumerate(devs):
            if last in (d.ip, d.name):
                self.listbox.select_row(self.listbox.get_row_at_index(i))
        return False

    def _on_row_selected(self, _lb, row) -> None:
        if row is not None and row.get_index() < len(self.devices):
            self.target_entry.set_text(self.devices[row.get_index()].ip)

    # ---- connect / disconnect
    def _config(self) -> StreamConfig:
        _, w, h = RESOLUTIONS[self.res_dd.get_selected()]
        return StreamConfig(
            max_width=w, max_height=h, fps=FPS[self.fps_dd.get_selected()],
            bitrate_kbps=int(self.bitrate.get_value()), quality=(18, 21, 24, 27)[self.quality.get_selected()],
            encoder=ENCODERS[self.enc_dd.get_selected()][1],
            source="test" if self.test_cb.get_active() else "screen", backend=self.args.backend,
            audio=self.audio_cb.get_active(), audio_codec=self.args.audio_codec,
            cursor=self.cursor_cb.get_active(), client_name=self.args.name,
            use_host_channel=self.args.host_channel,
            touch=self.touch_cb.get_active(), touch_mode=self.args.touch_mode,
        )

    def _on_connect_clicked(self, _btn) -> None:
        if self.session and self.session.state not in (State.STOPPED, State.FAILED, State.IDLE):
            self.session.stop()
            return
        target = self.target_entry.get_text().strip()
        if not target:
            self.status.set_text("Select a receiver or type its IP address.")
            return
        ip = target
        if len(target) == 8 and (target.isdigit() or target.isalpha()):
            try:
                ip = discovery.code_to_ip(target)
            except ValueError as e:
                self.status.set_text(str(e))
                return
        self.settings.update(last_target=target, res=self.res_dd.get_selected(), fps=self.fps_dd.get_selected(),
                             bitrate=int(self.bitrate.get_value()), quality=self.quality.get_selected(),
                             encoder=self.enc_dd.get_selected(),
                             audio=self.audio_cb.get_active(), cursor=self.cursor_cb.get_active(),
                             touch=self.touch_cb.get_active())
        save_settings(self.settings)
        self.session = MirrorSession(ip, self._config(), self._on_state, self._on_stats)
        self.connect_btn.set_label("Disconnect")
        self.connect_btn.remove_css_class("suggested-action")
        self.connect_btn.add_css_class("destructive-action")
        self.session.start()

    # ---- tray
    def attach_tray(self, tray: TrayIcon, quit_cb) -> None:
        self.tray = tray
        self.quit_cb = quit_cb
        self._update_tray("Idle")

    def _streaming(self) -> bool:
        return bool(self.session and self.session.state not in (State.STOPPED, State.FAILED, State.IDLE))

    def _update_tray(self, status_text: str) -> None:
        tray = getattr(self, "tray", None)
        if not tray or not tray.available:
            return
        live = self._streaming()
        target = self.settings.get("last_target", "")
        items = [
            MenuItem(1, f"hicast — {status_text}", enabled=False),
            MenuItem(2, separator=True),
            MenuItem(3, "Show window", callback=self.show_window),
            MenuItem(4, "Disconnect" if live else (f"Connect to {target}" if target else "Connect"),
                     enabled=live or bool(target), callback=lambda: self._on_connect_clicked(None)),
            MenuItem(5, separator=True),
            MenuItem(6, "Quit (disconnect and exit)", callback=self.quit_cb),
        ]
        tray.set_items(items)
        tray.set_status("screen-shared-symbolic" if live else "video-display", f"hicast — {status_text}")

    def show_window(self) -> None:
        self.set_visible(True)
        self.present()

    def _on_state(self, state: State, msg: str) -> None:
        text = {State.CONNECTING: "Connecting…", State.STREAMING: "Mirroring",
                State.RECONNECTING: "Reconnecting…", State.STOPPED: "Stopped",
                State.FAILED: "Failed"}.get(state, state.value)
        self.status.set_text(f"{text} {msg}".strip())
        if state in (State.STOPPED, State.FAILED):
            self.connect_btn.set_label("Connect")
            self.connect_btn.remove_css_class("destructive-action")
            self.connect_btn.add_css_class("suggested-action")
            self.stats.set_text("")
        self._update_tray(text)

    def _on_stats(self, s: dict) -> bool:
        self.stats.set_text(f"{s['size']} · {s['frames']} frames · {s['kbytes'] // 1024} MiB sent · "
                            f"encode {s['encode_ms']} ms · receiver {s.get('rx', '?')}")
        return False

    def _on_close(self, *_a) -> bool:
        # Closing the window only hides it: mirroring continues until Disconnect (window or tray).
        self.set_visible(False)
        tray = getattr(self, "tray", None)
        if not (tray and tray.available):
            log.info("window hidden; run 'hicast' again to show it")
        return True  # do not destroy the window


def run_ui(args) -> int:
    import signal

    app = Gtk.Application(application_id=os.environ.get("HICAST_APP_ID", "io.github.hicast"))
    windows: list[HicastWindow] = []
    tray_box: list[TrayIcon] = []

    def quit_all(*_a):
        # Clean shutdown (tray Quit, Ctrl+C, kill): send TEARDOWN to the receiver before exiting.
        for w in windows:
            if w.session:
                w.session.stop()
        for t in tray_box:
            t.stop()
        app.release()
        app.quit()
        return False

    def on_activate(a):
        if windows:  # single instance: a second launch just shows the existing window
            windows[0].show_window()
            return
        w = HicastWindow(a, args)
        windows.append(w)
        a.hold()  # keep running when the window is hidden
        tray = TrayIcon("hicast Screen Share", on_activate=w.show_window)
        tray.start()
        tray_box.append(tray)
        w.attach_tray(tray, quit_all)
        w.present()

    app.connect("activate", on_activate)
    GLib.unix_signal_add(GLib.PRIORITY_HIGH, signal.SIGINT, quit_all)
    GLib.unix_signal_add(GLib.PRIORITY_HIGH, signal.SIGTERM, quit_all)
    return app.run([])
