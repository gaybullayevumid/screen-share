"""System tray icon via StatusNotifierItem + com.canonical.dbusmenu, using only Gio.

GTK4 has no tray API; Ubuntu's GNOME shows SNI items through the AppIndicator extension
(ubuntu-appindicators), and KDE/XFCE/Cinnamon support SNI natively.
"""
from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from gi.repository import Gio, GLib

log = logging.getLogger(__name__)

SNI_XML = """
<node>
  <interface name="org.kde.StatusNotifierItem">
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="WindowId" type="i" access="read"/>
    <property name="IconName" type="s" access="read"/>
    <property name="IconThemePath" type="s" access="read"/>
    <property name="OverlayIconName" type="s" access="read"/>
    <property name="AttentionIconName" type="s" access="read"/>
    <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
    <property name="ItemIsMenu" type="b" access="read"/>
    <property name="Menu" type="o" access="read"/>
    <method name="Activate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
    <method name="SecondaryActivate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
    <method name="ContextMenu"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
    <method name="Scroll"><arg type="i" direction="in"/><arg type="s" direction="in"/></method>
    <signal name="NewIcon"/>
    <signal name="NewTitle"/>
    <signal name="NewToolTip"/>
    <signal name="NewStatus"><arg type="s"/></signal>
  </interface>
</node>"""

MENU_XML = """
<node>
  <interface name="com.canonical.dbusmenu">
    <property name="Version" type="u" access="read"/>
    <property name="TextDirection" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconThemePath" type="as" access="read"/>
    <method name="GetLayout">
      <arg type="i" direction="in"/><arg type="i" direction="in"/><arg type="as" direction="in"/>
      <arg type="u" direction="out"/><arg type="(ia{sv}av)" direction="out"/>
    </method>
    <method name="GetGroupProperties">
      <arg type="ai" direction="in"/><arg type="as" direction="in"/><arg type="a(ia{sv})" direction="out"/>
    </method>
    <method name="GetProperty">
      <arg type="i" direction="in"/><arg type="s" direction="in"/><arg type="v" direction="out"/>
    </method>
    <method name="Event">
      <arg type="i" direction="in"/><arg type="s" direction="in"/><arg type="v" direction="in"/><arg type="u" direction="in"/>
    </method>
    <method name="EventGroup">
      <arg type="a(isvu)" direction="in"/><arg type="ai" direction="out"/>
    </method>
    <method name="AboutToShow"><arg type="i" direction="in"/><arg type="b" direction="out"/></method>
    <method name="AboutToShowGroup">
      <arg type="ai" direction="in"/><arg type="ai" direction="out"/><arg type="ai" direction="out"/>
    </method>
    <signal name="ItemsPropertiesUpdated"><arg type="a(ia{sv})"/><arg type="a(ias)"/></signal>
    <signal name="LayoutUpdated"><arg type="u"/><arg type="i"/></signal>
  </interface>
</node>"""

ICON_DIR = str(Path(__file__).resolve().parent / "icons")   # hicast-symbolic.svg etc.
ITEM_PATH = "/StatusNotifierItem"
WATCHER = "org.kde.StatusNotifierWatcher"
MENU_PATH = "/MenuBar"


@dataclass
class MenuItem:
    id: int
    label: str = ""
    enabled: bool = True
    separator: bool = False
    callback: Callable[[], None] | None = None
    toggle: str = ""        # "", "checkmark" or "radio"
    checked: bool = False
    visible: bool = True
    icon: str = ""          # themed icon name; GNOME draws it at the right end of the item

    def props(self) -> dict:
        if self.separator:
            return {"type": GLib.Variant("s", "separator"), "visible": GLib.Variant("b", self.visible)}
        d = {"label": GLib.Variant("s", self.label), "enabled": GLib.Variant("b", self.enabled),
             "visible": GLib.Variant("b", self.visible)}
        if self.icon:
            d["icon-name"] = GLib.Variant("s", self.icon)
        if self.toggle:
            d["toggle-type"] = GLib.Variant("s", self.toggle)
            d["toggle-state"] = GLib.Variant("i", 1 if self.checked else 0)
        return d


@dataclass
class TrayIcon:
    title: str
    on_activate: Callable[[], None]
    on_menu_opened: Callable[[], None] | None = None   # the top-bar menu was opened
    icon: str = "hicast-symbolic"
    items: list[MenuItem] = field(default_factory=list)

    def __post_init__(self):
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.revision = 1
        self.tooltip = self.title
        # The second number must differ between runs: an in-app update restarts hicast with
        # os.execv (same pid), and reusing the old name made GNOME drop the new icon as a duplicate
        # of the vanishing one.
        self.name = f"org.kde.StatusNotifierItem-{os.getpid()}-{time.time_ns() // 1_000_000 % 1_000_000_000}"
        self._reg_ids: list[int] = []
        self._owner_id = 0
        self._watch_id = 0
        self._check_src = 0
        self.available = False

    # ---- lifecycle
    def start(self) -> bool:
        try:
            sni = Gio.DBusNodeInfo.new_for_xml(SNI_XML).interfaces[0]
            menu = Gio.DBusNodeInfo.new_for_xml(MENU_XML).interfaces[0]
            self._reg_ids.append(self.bus.register_object(ITEM_PATH, sni, self._sni_call, self._sni_get, None))
            self._reg_ids.append(self.bus.register_object(MENU_PATH, menu, self._menu_call, self._menu_get, None))
            self._owner_id = Gio.bus_own_name_on_connection(self.bus, self.name, Gio.BusNameOwnerFlags.NONE,
                                                            None, None)
            self._register()
            self.available = True
            log.info("tray icon registered as %s", self.name)
            # The top bar forgets icons now and then (the AppIndicator extension is re-enabled on
            # every screen unlock; an icon whose app was busy at that moment is dropped). Register
            # again whenever the watcher (re)appears, and check every 10 s that we are still listed.
            self._watch_id = Gio.bus_watch_name_on_connection(
                self.bus, WATCHER, Gio.BusNameWatcherFlags.NONE,
                lambda *_a: self._register_async(), None)
            self._check_src = GLib.timeout_add_seconds(10, self._check_registered)
        except GLib.Error as e:
            log.warning("system tray not available (%s); closing the window will keep hicast running "
                        "in the background — run 'hicast' again to show it", e.message)
            self.available = False
        return self.available

    def _register(self) -> None:
        self.bus.call_sync(WATCHER, "/StatusNotifierWatcher", WATCHER, "RegisterStatusNotifierItem",
                           GLib.Variant("(s)", (self.name,)), None, Gio.DBusCallFlags.NONE, 2000, None)

    def _register_async(self) -> None:
        def done(bus, res):
            try:
                bus.call_finish(res)
            except GLib.Error as e:
                log.debug("tray re-register: %s", e.message)

        self.bus.call(WATCHER, "/StatusNotifierWatcher", WATCHER, "RegisterStatusNotifierItem",
                      GLib.Variant("(s)", (self.name,)), None, Gio.DBusCallFlags.NONE, 5000, None, done)

    def _check_registered(self) -> bool:
        def done(bus, res):
            try:
                items = bus.call_finish(res).unpack()[0]
            except GLib.Error:
                return  # no watcher right now; the name watch registers us when it comes back
            # Entries are "<well-known name>" or "<unique name>@<path>", depending on the watcher.
            mine = (self.name, f"{self.bus.get_unique_name()}@{ITEM_PATH}")
            if not any(it in mine or it.startswith(self.name + "@") for it in items):
                log.info("tray icon missing from the top bar; registering again")
                self._register_async()

        self.bus.call(WATCHER, "/StatusNotifierWatcher", "org.freedesktop.DBus.Properties", "Get",
                      GLib.Variant("(ss)", (WATCHER, "RegisteredStatusNotifierItems")),
                      None, Gio.DBusCallFlags.NONE, 5000, None, done)
        return True

    def stop(self) -> None:
        if self._check_src:
            GLib.source_remove(self._check_src)
            self._check_src = 0
        if self._watch_id:
            Gio.bus_unwatch_name(self._watch_id)
            self._watch_id = 0
        for rid in self._reg_ids:
            self.bus.unregister_object(rid)
        self._reg_ids.clear()
        if self._owner_id:
            Gio.bus_unown_name(self._owner_id)
            self._owner_id = 0

    # ---- updates
    def set_items(self, items: list[MenuItem]) -> None:
        self.items = items
        self.revision += 1
        self._emit(MENU_PATH, "com.canonical.dbusmenu", "LayoutUpdated", GLib.Variant("(ui)", (self.revision, 0)))

    def set_status(self, icon: str, tooltip: str) -> None:
        changed_icon = icon != self.icon
        self.icon, self.tooltip = icon, tooltip
        if changed_icon:
            self._emit(ITEM_PATH, "org.kde.StatusNotifierItem", "NewIcon", None)
        self._emit(ITEM_PATH, "org.kde.StatusNotifierItem", "NewToolTip", None)

    def _emit(self, path, iface, signal, params) -> None:
        if not self.available:
            return
        try:
            self.bus.emit_signal(None, path, iface, signal, params)
        except GLib.Error as e:
            log.debug("tray signal %s: %s", signal, e.message)

    # ---- StatusNotifierItem
    def _sni_get(self, _c, _s, _p, _i, prop):
        values = {
            "Category": GLib.Variant("s", "ApplicationStatus"),
            "Id": GLib.Variant("s", "hicast"),
            "Title": GLib.Variant("s", self.title),
            "Status": GLib.Variant("s", "Active"),
            "WindowId": GLib.Variant("i", 0),
            "IconName": GLib.Variant("s", self.icon),
            "IconThemePath": GLib.Variant("s", ICON_DIR),
            "OverlayIconName": GLib.Variant("s", ""),
            "AttentionIconName": GLib.Variant("s", ""),
            "ToolTip": GLib.Variant("(sa(iiay)ss)", (self.icon, [], self.title, self.tooltip)),
            "ItemIsMenu": GLib.Variant("b", False),
            "Menu": GLib.Variant("o", MENU_PATH),
        }
        return values.get(prop)

    def _sni_call(self, _c, _s, _p, _i, method, _params, invocation):
        if method in ("Activate", "SecondaryActivate"):
            GLib.idle_add(lambda: (self.on_activate(), False)[1])
        invocation.return_value(None)

    # ---- dbusmenu
    def _layout(self):
        children = [GLib.Variant("(ia{sv}av)", (it.id, it.props(), [])) for it in self.items]
        return (0, {"children-display": GLib.Variant("s", "submenu")}, children)

    def _menu_get(self, _c, _s, _p, _i, prop):
        return {
            "Version": GLib.Variant("u", 3),
            "TextDirection": GLib.Variant("s", "ltr"),
            "Status": GLib.Variant("s", "normal"),
            "IconThemePath": GLib.Variant("as", []),
        }.get(prop)

    def _find(self, item_id: int) -> MenuItem | None:
        return next((it for it in self.items if it.id == item_id), None)

    def _menu_call(self, _c, _s, _p, _i, method, params, invocation):
        if method == "GetLayout":
            invocation.return_value(GLib.Variant("(u(ia{sv}av))", (self.revision, self._layout())))
        elif method == "GetGroupProperties":
            ids, _names = params.unpack()
            out = [(it.id, it.props()) for it in self.items if not ids or it.id in ids]
            if not ids or 0 in ids:
                out.insert(0, (0, {"children-display": GLib.Variant("s", "submenu")}))
            invocation.return_value(GLib.Variant("(a(ia{sv}))", (out,)))
        elif method == "GetProperty":
            item_id, name = params.unpack()
            it = self._find(item_id)
            val = it.props().get(name) if it else None
            invocation.return_value(GLib.Variant("(v)", (val or GLib.Variant("s", ""),)))
        elif method == "Event":
            item_id, event_id, _data, _ts = params.unpack()
            self._handle_event(item_id, event_id)
            invocation.return_value(None)
        elif method == "EventGroup":
            events = params.unpack()[0]
            for item_id, event_id, _d, _t in events:
                self._handle_event(item_id, event_id)
            invocation.return_value(GLib.Variant("(ai)", ([],)))
        elif method == "AboutToShow":
            invocation.return_value(GLib.Variant("(b)", (False,)))
        elif method == "AboutToShowGroup":
            invocation.return_value(GLib.Variant("(aiai)", ([], [])))
        else:
            invocation.return_dbus_error("org.freedesktop.DBus.Error.UnknownMethod", method)

    def _handle_event(self, item_id: int, event_id: str) -> None:
        if event_id == "opened" and item_id == 0 and self.on_menu_opened:
            GLib.idle_add(lambda: (self.on_menu_opened(), False)[1])
            return
        if event_id != "clicked":
            return
        it = self._find(item_id)
        if it and it.enabled and it.callback:
            GLib.idle_add(lambda: (it.callback(), False)[1])
