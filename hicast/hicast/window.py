"""Optional GTK4 window ("window mode"). It is a second view of the same Controller as the top-bar menu."""
from __future__ import annotations

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import GLib, Gtk, Adw  # noqa: E402

from . import __version__  # noqa: E402


class HicastWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application, ctl):
        super().__init__(application=app, title="Screen Share")
        self.ctl = ctl
        self._syncing = False
        self._shown_devices: list = []
        self.set_default_size(400, 460)

        header = Adw.HeaderBar()
        header.set_show_end_title_buttons(True)
        toolbar_view = Adw.ToolbarView()
        toolbar_view.add_top_bar(header)

        refresh = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Search for receivers")
        refresh.connect("clicked", lambda *_: ctl.refresh())
        header.pack_start(refresh)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, 
            margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)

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
        sound = Adw.ToggleGroup()
        sound.connect("notify::active-name", lambda b, params: self._ui(ctl.set_sound, b.get_active_name()))
        self.board_toggle = Adw.Toggle()
        self.board_toggle.set_name("board")
        self.board_toggle.set_label("On Board")
        self.computer_toggle = Adw.Toggle()
        self.computer_toggle.set_name("laptop")
        self.computer_toggle.set_label("On Computer")
        sound.add(self.board_toggle)
        sound.add(self.computer_toggle)
        box.append(sound)

        interact_list = Gtk.ListBox()
        interact_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        interact_list.add_css_class("boxed-list")
        self.cursor_sr = Adw.SwitchRow(title="Show Mouse Pointer")
        self.cursor_sr.connect("notify::active", lambda b, params: self._ui(ctl.set_option, "cursor", b.get_active()))
        self.touch_sr = Adw.SwitchRow(title="Enable Touch Control")
        self.touch_sr.set_subtitle("Touches on the board will control this computer")
        self.touch_sr.connect("notify::active", lambda b, params: self._ui(ctl.set_option, "touch", b.get_active()))
        self.tray_sr = Adw.SwitchRow(title="Show Top Bar only")
        self.tray_sr.set_active(False)
        self.tray_sr.set_tooltip_text("hicast runs only from the top-bar menu; open this window again from there")
        self.tray_sr.connect("notify::active", lambda b, params: self._ui(self._set_mode, b.get_active()))
        for w in (self.cursor_sr, self.touch_sr, self.tray_sr):
            interact_list.append(w)
        box.append(interact_list)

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
        box.append(self.status)

        # Version in the bottom-right corner.
        self.version = Gtk.Label(label=f"v{__version__}", xalign=1, halign=Gtk.Align.END)
        self.version.add_css_class("dim-label")
        self.version.add_css_class("caption")
        box.append(self.version)
        
        toolbar_view.set_content(box)

        self.set_content(toolbar_view)

        self.connect("close-request", self._on_close)
        self.sync()

    @staticmethod
    def _title(text: str) -> Gtk.Label:
        lbl = Gtk.Label(xalign=0)
        lbl.set_markup(f"<b>{GLib.markup_escape_text(text)}</b>")
        return lbl

    def _ui(self, fn, *args) -> None:
        """Run a controller action for a user change (not for our own sync())."""
        
        print("_ui is running")
        print(*args)
        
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

            (self.board_toggle if c.sound() == "board" else self.computer_toggle).set_enabled(True)
            self.cursor_sr.set_active(c.option("cursor"))
            self.touch_sr.set_active(c.option("touch"))            
            self.tray_sr.set_active(c.mode() == "tray")
            self.tray_sr.set_sensitive(c.tray_available)

            live = c.streaming()
            self.connect_btn.set_label("Disconnect" if live else "Connect")
            for cls in ("suggested-action", "destructive-action"):
                self.connect_btn.remove_css_class(cls)
            self.connect_btn.add_css_class("destructive-action" if live else "suggested-action")
            self.connect_btn.set_sensitive(live or len(self._shown_devices) > 0)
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
        finally:
            self._syncing = False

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
