"""Optional GTK4 window ("window mode"). It is a second view of the same Controller as the top-bar menu."""
from __future__ import annotations

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk  # noqa: E402

from . import __version__  # noqa: E402


class HicastWindow(Gtk.ApplicationWindow):
    def __init__(self, app: Gtk.Application, ctl):
        super().__init__(application=app, title="hicast — Screen Share")
        self.ctl = ctl
        self._syncing = False
        self._shown_devices: list = []
        self.set_default_size(400, 460)

        header = Gtk.HeaderBar()
        refresh = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Search for receivers")
        refresh.connect("clicked", lambda *_: ctl.refresh())
        header.pack_start(refresh)
        self.set_titlebar(header)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin_top=12, margin_bottom=12,
                      margin_start=12, margin_end=12)
        self.set_child(box)

        self.update_btn = Gtk.Button(visible=False)
        self.update_btn.add_css_class("suggested-action")
        self.update_btn.connect("clicked", lambda *_: ctl.update_action())
        box.append(self.update_btn)

        box.append(self._title("Receivers"))
        self.listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        self.listbox.add_css_class("boxed-list")
        self.listbox.connect("row-selected", self._on_row_selected)
        scroller = Gtk.ScrolledWindow(min_content_height=110, vexpand=True)
        scroller.set_child(self.listbox)
        box.append(scroller)

        box.append(self._title("Sound"))
        sound = Gtk.Box(spacing=12)
        self.board_rb = Gtk.CheckButton(label="On the board")
        self.laptop_rb = Gtk.CheckButton(label="On the laptop", group=self.board_rb)
        self.board_rb.connect("toggled", lambda b: self._ui(b.get_active() and ctl.set_sound, "board"))
        self.laptop_rb.connect("toggled", lambda b: self._ui(b.get_active() and ctl.set_sound, "laptop"))
        sound.append(self.board_rb)
        sound.append(self.laptop_rb)
        box.append(sound)

        self.cursor_cb = Gtk.CheckButton(label="Show mouse pointer")
        self.cursor_cb.connect("toggled", lambda b: self._ui(ctl.set_option, "cursor", b.get_active()))
        self.touch_cb = Gtk.CheckButton(label="Touch control: touches on the board control this computer")
        self.touch_cb.connect("toggled", lambda b: self._ui(ctl.set_option, "touch", b.get_active()))
        self.tray_cb = Gtk.CheckButton(label="Top bar only (no window)")
        self.tray_cb.set_tooltip_text("hicast runs only from the top-bar menu; open this window again from there")
        self.tray_cb.connect("toggled", lambda b: self._ui(self._set_mode, b.get_active()))
        for w in (self.cursor_cb, self.touch_cb, self.tray_cb):
            box.append(w)

        buttons = Gtk.Box(spacing=8, homogeneous=True)
        self.pause_btn = Gtk.Button(label="Pause")
        self.pause_btn.set_tooltip_text("Freeze the board on your last picture; keep working on the laptop")
        self.pause_btn.connect("clicked", self._on_pause_clicked)
        self.connect_btn = Gtk.Button(label="Connect", hexpand=True)
        self.connect_btn.connect("clicked", self._on_connect_clicked)
        buttons.append(self.pause_btn)
        buttons.append(self.connect_btn)
        box.append(buttons)

        self.status = Gtk.Label(xalign=0, wrap=True)
        self.stats = Gtk.Label(xalign=0, wrap=True)
        self.stats.add_css_class("dim-label")
        box.append(self.status)
        box.append(self.stats)

        # Version in the bottom-right corner.
        self.version = Gtk.Label(label=f"v{__version__}", xalign=1, halign=Gtk.Align.END)
        self.version.add_css_class("dim-label")
        self.version.add_css_class("caption")
        box.append(self.version)

        self.connect("close-request", self._on_close)
        self.sync()

    @staticmethod
    def _title(text: str) -> Gtk.Label:
        lbl = Gtk.Label(xalign=0)
        lbl.set_markup(f"<b>{GLib.markup_escape_text(text)}</b>")
        return lbl

    def _ui(self, fn, *args) -> None:
        """Run a controller action for a user change (not for our own sync())."""
        if not self._syncing and fn:
            fn(*args)

    # ---- controller -> window
    def sync(self) -> None:
        c = self.ctl
        self._syncing = True
        try:
            devs = [(d.name, d.ip) for d in c.devices]
            if devs != self._shown_devices:
                self._shown_devices = devs
                while (row := self.listbox.get_row_at_index(0)) is not None:
                    self.listbox.remove(row)
                for d in c.devices:
                    self.listbox.append(Gtk.Label(label=d.name, xalign=0, margin_top=6, margin_bottom=6,
                                                  margin_start=6))
                if not c.devices:
                    lbl = Gtk.Label(label="Searching for receivers…", margin_top=6, margin_bottom=6)
                    self.listbox.append(lbl)
                    self.listbox.get_row_at_index(0).set_selectable(False)
            target = c.target()
            sel = next((i for i, d in enumerate(c.devices) if target in (d.ip, d.name)), None)
            self.listbox.select_row(self.listbox.get_row_at_index(sel) if sel is not None else None)

            (self.board_rb if c.sound() == "board" else self.laptop_rb).set_active(True)
            self.cursor_cb.set_active(c.option("cursor"))
            self.touch_cb.set_active(c.option("touch"))
            self.tray_cb.set_active(c.mode() == "tray")
            self.tray_cb.set_sensitive(c.tray_available)

            live = c.streaming()
            self.connect_btn.set_label("Disconnect" if live else "Connect")
            for cls in ("suggested-action", "destructive-action"):
                self.connect_btn.remove_css_class(cls)
            self.connect_btn.add_css_class("destructive-action" if live else "suggested-action")
            self.connect_btn.set_sensitive(live or bool(target))
            self.pause_btn.set_visible(live)
            self.pause_btn.set_label("Resume" if c.paused else "Pause")
            if c.paused:
                self.pause_btn.add_css_class("suggested-action")
            else:
                self.pause_btn.remove_css_class("suggested-action")
            self.status.set_text(c.status)
            self.update_btn.set_visible(bool(c.update_state))
            self.update_btn.set_label(c.update_label())
            self.update_btn.set_sensitive(c.update_state != "installing")
            if not live:
                self.stats.set_text("")
        finally:
            self._syncing = False

    def show_stats(self, s: dict) -> None:
        self.stats.set_text(f"{s['size']} · {s['frames']} frames · {s['kbytes'] // 1024} MiB sent · "
                            f"encode {s['encode_ms']} ms")

    # ---- window -> controller
    def _on_row_selected(self, _lb, row) -> None:
        if self._syncing or row is None or row.get_index() >= len(self.ctl.devices):
            return
        self.ctl.set_target(self.ctl.devices[row.get_index()])

    def _on_pause_clicked(self, _btn) -> None:
        if self.ctl.paused:
            self.ctl.toggle_pause()
            return
        # Get the window out of the picture first, then freeze on the screen behind it.
        self.minimize()
        GLib.timeout_add(700, lambda: (self.ctl.toggle_pause(from_past=False), False)[1])

    def _on_connect_clicked(self, _btn) -> None:
        if self.ctl.streaming():
            self.ctl.disconnect()
        else:
            self.ctl.connect()

    def _set_mode(self, tray_only: bool) -> None:
        self.ctl.set_mode("tray" if tray_only else "window")
        if tray_only:
            self.set_visible(False)  # from now on hicast lives in the top bar only

    def show_window(self) -> None:
        self.set_visible(True)
        self.present()

    def _on_close(self, *_a) -> bool:
        if self.ctl.tray_available:
            self.set_visible(False)  # keep mirroring; the top-bar menu stays
            return True
        self.ctl.quit_cb()  # no top bar to come back to: closing the window quits
        return True
