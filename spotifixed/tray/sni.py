"""A system tray icon and its menu, over the system GObject bindings and nothing else.

A tray icon on a Linux desktop is a ``StatusNotifierItem``: an object on the session bus
that the desktop's tray (the ``StatusNotifierWatcher``, which KDE Plasma runs, and GNOME
only with an extension) is told about and then draws. Its menu is a second object, in
the ``com.canonical.dbusmenu`` format, which the tray reads and draws itself. Neither
needs a toolkit: GTK 4 has no tray support at all, and the library that offers one for
GTK 3 is a system package this keeps us from needing.

The tray reads the menu with ``GetLayout`` and calls ``AboutToShow`` each time it opens
it, which is when the :class:`~spotifixed.tray.menu.Menu` asks its owner to bring the
items up to date. A click on
an item arrives as ``Event`` with the id ``clicked``.

The watcher may come and go (Plasma restarting, say), so the item registers again each
time it appears.
"""

from __future__ import annotations

import contextlib
import os
import signal
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

from .menu import Menu  # noqa: E402

WATCHER_NAME = "org.kde.StatusNotifierWatcher"
WATCHER_PATH = "/StatusNotifierWatcher"
ITEM_INTERFACE = "org.kde.StatusNotifierItem"
ITEM_PATH = "/StatusNotifierItem"
MENU_INTERFACE = "com.canonical.dbusmenu"
MENU_PATH = "/MenuBar"

_ITEM_XML = f"""
<node>
  <interface name="{ITEM_INTERFACE}">
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="WindowId" type="i" access="read"/>
    <property name="IconName" type="s" access="read"/>
    <property name="IconPixmap" type="a(iiay)" access="read"/>
    <property name="IconThemePath" type="s" access="read"/>
    <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
    <property name="ItemIsMenu" type="b" access="read"/>
    <property name="Menu" type="o" access="read"/>
    <method name="ContextMenu">
      <arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/>
    </method>
    <method name="Activate">
      <arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/>
    </method>
    <method name="SecondaryActivate">
      <arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/>
    </method>
    <method name="Scroll">
      <arg name="delta" type="i" direction="in"/>
      <arg name="orientation" type="s" direction="in"/>
    </method>
    <signal name="NewTitle"/>
    <signal name="NewIcon"/>
    <signal name="NewToolTip"/>
    <signal name="NewStatus"><arg name="status" type="s"/></signal>
  </interface>
</node>
"""

_MENU_XML = f"""
<node>
  <interface name="{MENU_INTERFACE}">
    <property name="Version" type="u" access="read"/>
    <property name="TextDirection" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconThemePath" type="as" access="read"/>
    <method name="GetLayout">
      <arg name="parentId" type="i" direction="in"/>
      <arg name="recursionDepth" type="i" direction="in"/>
      <arg name="propertyNames" type="as" direction="in"/>
      <arg name="revision" type="u" direction="out"/>
      <arg name="layout" type="(ia{{sv}}av)" direction="out"/>
    </method>
    <method name="GetGroupProperties">
      <arg name="ids" type="ai" direction="in"/>
      <arg name="propertyNames" type="as" direction="in"/>
      <arg name="properties" type="a(ia{{sv}})" direction="out"/>
    </method>
    <method name="GetProperty">
      <arg name="id" type="i" direction="in"/>
      <arg name="name" type="s" direction="in"/>
      <arg name="value" type="v" direction="out"/>
    </method>
    <method name="Event">
      <arg name="id" type="i" direction="in"/>
      <arg name="eventId" type="s" direction="in"/>
      <arg name="data" type="v" direction="in"/>
      <arg name="timestamp" type="u" direction="in"/>
    </method>
    <method name="EventGroup">
      <arg name="events" type="a(isvu)" direction="in"/>
      <arg name="idErrors" type="ai" direction="out"/>
    </method>
    <method name="AboutToShow">
      <arg name="id" type="i" direction="in"/>
      <arg name="needUpdate" type="b" direction="out"/>
    </method>
    <method name="AboutToShowGroup">
      <arg name="ids" type="ai" direction="in"/>
      <arg name="updatesNeeded" type="ai" direction="out"/>
      <arg name="idErrors" type="ai" direction="out"/>
    </method>
    <signal name="ItemsPropertiesUpdated">
      <arg name="updatedProps" type="a(ia{{sv}})"/>
      <arg name="removedProps" type="a(ias)"/>
    </signal>
    <signal name="LayoutUpdated">
      <arg name="revision" type="u"/>
      <arg name="parent" type="i"/>
    </signal>
  </interface>
</node>
"""


class TrayError(Exception):
    """The tray icon could not be put up. The message ends a sentence."""


def _variants(properties: Mapping[str, str | bool | int]) -> dict[str, GLib.Variant]:
    """A menu item's properties as the variants dbusmenu sends them."""
    codes = {str: "s", bool: "b", int: "i"}
    return {name: GLib.Variant(codes[type(value)], value) for name, value in properties.items()}


def _layout(menu: Menu) -> GLib.Variant:
    children = [
        GLib.Variant("(ia{sv}av)", (number, _variants(menu.properties(number)), []))
        for number in range(1, len(menu.items) + 1)
    ]
    root = (0, _variants(menu.properties(0)), children)
    return GLib.Variant("(u(ia{sv}av))", (menu.revision, root))


def icon_pixmaps(
    svg: Path, sizes: Sequence[int] = (22, 32, 48, 64)
) -> list[tuple[int, int, bytes]]:
    """``svg`` drawn at each size, as the ARGB32 big-endian pixels an item's icon is sent as.

    A drawn icon, rather than a file path, is what every tray shows the same way.
    """
    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import GdkPixbuf

    pixmaps = []
    for size in sizes:
        pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_size(str(svg), size, size)
        if not pixbuf.get_has_alpha():
            pixbuf = pixbuf.add_alpha(False, 0, 0, 0)
        width, height, stride = pixbuf.get_width(), pixbuf.get_height(), pixbuf.get_rowstride()
        raw = pixbuf.get_pixels()
        rgba = b"".join(raw[row * stride : row * stride + width * 4] for row in range(height))
        argb = bytearray(len(rgba))
        argb[0::4], argb[1::4], argb[2::4], argb[3::4] = (
            rgba[3::4], rgba[0::4], rgba[1::4], rgba[2::4],
        )  # fmt: skip
        pixmaps.append((width, height, bytes(argb)))
    return pixmaps


class TrayIcon:
    """The item and its menu on ``connection``, registered with the tray while it is there.

    ``on_activate`` is a left click on the icon, ``on_secondary`` a middle click, and
    ``on_scroll`` gets +1 or -1 for each notch scrolled up or down over it. Callbacks run
    on the GLib main loop. ``on_no_tray`` is called once if no tray has turned up a few
    seconds after :meth:`start`.
    """

    def __init__(
        self,
        connection: Gio.DBusConnection,
        *,
        app_id: str,
        title: str,
        pixmaps: list[tuple[int, int, bytes]],
        menu: Menu,
        on_activate: Callable[[], None],
        on_secondary: Callable[[], None] = lambda: None,
        on_scroll: Callable[[int], None] = lambda _steps: None,
        on_no_tray: Callable[[], None] = lambda: None,
    ) -> None:
        self._connection = connection
        self._app_id = app_id
        self._title = title
        self._pixmaps = pixmaps
        self.menu = menu
        self._on_activate = on_activate
        self._on_secondary = on_secondary
        self._on_scroll = on_scroll
        self._on_no_tray = on_no_tray
        self._scrolled = 0  # wheel units not yet a whole notch
        self._registrations: list[int] = []
        self._watch = 0
        self._registered = False
        self.bus_name = f"org.kde.StatusNotifierItem-{os.getpid()}-1"

    # ------------------------------- lifetime ------------------------------ #

    def start(self) -> None:
        item_info = Gio.DBusNodeInfo.new_for_xml(_ITEM_XML).interfaces[0]
        menu_info = Gio.DBusNodeInfo.new_for_xml(_MENU_XML).interfaces[0]
        try:
            self._registrations = [
                self._connection.register_object(
                    ITEM_PATH, item_info, self._item_call, self._item_property
                ),
                self._connection.register_object(
                    MENU_PATH, menu_info, self._menu_call, self._menu_property
                ),
            ]
            self._connection.call_sync(
                "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
                "RequestName", GLib.Variant("(su)", (self.bus_name, 4)),  # 4: do not queue
                GLib.VariantType("(u)"), Gio.DBusCallFlags.NONE, 5000, None,
            )  # fmt: skip
        except GLib.Error as exc:
            raise TrayError(
                f"the tray icon could not be put on the session bus ({exc.message})"
            ) from exc
        self._watch = Gio.bus_watch_name_on_connection(
            self._connection, WATCHER_NAME, Gio.BusNameWatcherFlags.NONE,
            self._watcher_appeared, self._watcher_vanished,
        )  # fmt: skip
        GLib.timeout_add_seconds(5, self._check_shown)

    def close(self) -> None:
        if self._watch:
            Gio.bus_unwatch_name(self._watch)
            self._watch = 0
        for registration in self._registrations:
            self._connection.unregister_object(registration)
        self._registrations = []

    def _watcher_appeared(self, connection, _name, _owner) -> None:
        connection.call(
            WATCHER_NAME, WATCHER_PATH, WATCHER_NAME, "RegisterStatusNotifierItem",
            GLib.Variant("(s)", (self.bus_name,)), None, Gio.DBusCallFlags.NONE, 5000,
            None, self._registered_reply,
        )  # fmt: skip

    def _registered_reply(self, connection: Gio.DBusConnection, result: Gio.AsyncResult) -> None:
        try:
            connection.call_finish(result)
            self._registered = True
        except GLib.Error as exc:
            Gio.DBusError.strip_remote_error(exc)
            print(f"spotifixed: the tray refused the icon: {exc.message}", flush=True)

    def _watcher_vanished(self, _connection, _name) -> None:
        self._registered = False

    def _check_shown(self) -> bool:
        if not self._registered:
            self._on_no_tray()
        return False  # once

    def _emit_layout(self) -> None:
        self._connection.emit_signal(
            None, MENU_PATH, MENU_INTERFACE, "LayoutUpdated",
            GLib.Variant("(ui)", (self.menu.revision, 0)),
        )  # fmt: skip

    # --------------------------------- item -------------------------------- #

    def _item_property(self, _conn, _sender, _path, _iface, name: str) -> GLib.Variant | None:
        values: dict[str, GLib.Variant] = {
            "Category": GLib.Variant("s", "ApplicationStatus"),
            "Id": GLib.Variant("s", self._app_id),
            "Title": GLib.Variant("s", self._title),
            "Status": GLib.Variant("s", "Active"),
            "WindowId": GLib.Variant("i", 0),
            "IconName": GLib.Variant("s", ""),
            "IconPixmap": GLib.Variant("a(iiay)", self._pixmaps),
            "IconThemePath": GLib.Variant("s", ""),
            "ToolTip": GLib.Variant("(sa(iiay)ss)", ("", [], self._title, "")),
            "ItemIsMenu": GLib.Variant("b", False),
            "Menu": GLib.Variant("o", MENU_PATH),
        }
        return values.get(name)

    def _item_call(self, _conn, _sender, _path, _iface, method, params, invocation) -> None:
        if method == "Activate":
            self._on_activate()
        elif method == "SecondaryActivate":
            self._on_secondary()
        elif method == "Scroll":
            delta, orientation = params.unpack()
            if orientation.lower() == "vertical":
                self._scroll(delta)
        invocation.return_value(None)

    def _scroll(self, delta: int) -> None:
        # A mouse wheel sends 120 a notch; a touchpad sends small amounts that add up.
        self._scrolled += delta
        steps = int(self._scrolled / 120)
        if steps:
            self._scrolled -= steps * 120
            self._on_scroll(steps)

    # --------------------------------- menu -------------------------------- #

    def _menu_property(self, _conn, _sender, _path, _iface, name: str) -> GLib.Variant | None:
        values: dict[str, GLib.Variant] = {
            "Version": GLib.Variant("u", 3),
            "TextDirection": GLib.Variant("s", "ltr"),
            "Status": GLib.Variant("s", "normal"),
            "IconThemePath": GLib.Variant("as", []),
        }
        return values.get(name)

    def _menu_call(self, _conn, _sender, _path, _iface, method, params, invocation) -> None:
        args: Any = params.unpack()
        menu = self.menu
        if method == "GetLayout":
            invocation.return_value(_layout(menu))
        elif method == "GetGroupProperties":
            ids = args[0] or range(len(menu.items) + 1)
            found = [(number, _variants(menu.properties(number))) for number in ids]
            invocation.return_value(GLib.Variant("(a(ia{sv}))", (found,)))
        elif method == "GetProperty":
            number, name = args
            value = menu.properties(number).get(name)
            if value is None:
                invocation.return_dbus_error(
                    "com.canonical.dbusmenu.Error.UnknownProperty", f"no property {name}"
                )
                return
            invocation.return_value(GLib.Variant("(v)", (_variants({name: value})[name],)))
        elif method == "Event":
            number, event, _data, _timestamp = args
            invocation.return_value(None)
            if event == "clicked":
                menu.click(number)
        elif method == "EventGroup":
            (events,) = args
            invocation.return_value(GLib.Variant("(ai)", ([],)))
            for number, event, _data, _timestamp in events:
                if event == "clicked":
                    menu.click(number)
        elif method == "AboutToShow":
            changed = args[0] == 0 and menu.refresh()
            invocation.return_value(GLib.Variant("(b)", (changed,)))
            if changed:
                self._emit_layout()
        elif method == "AboutToShowGroup":
            changed = 0 in args[0] and menu.refresh()
            invocation.return_value(GLib.Variant("(aiai)", ([0] if changed else [], [])))
            if changed:
                self._emit_layout()
        else:
            invocation.return_dbus_error(
                "org.freedesktop.DBus.Error.UnknownMethod", f"no method {method}"
            )


def run(
    build: Callable[[Callable[[], None], Callable[[str], None]], Any], *, title: str, icon: Path
) -> bool:
    """Show the tray icon until Quit is chosen or SIGINT or SIGTERM. True when Quit was chosen.

    ``build(quit, open_uri)`` makes the application the icon stands for: something with a
    ``menu``, and ``open_page``, ``play_pause`` and ``volume(steps)`` for the clicks and
    scrolls on the icon itself.
    """
    try:
        connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    except GLib.Error as exc:
        raise TrayError(f"there is no desktop session to show it in ({exc.message})") from exc
    loop = GLib.MainLoop()
    chosen: list[bool] = []

    def quit() -> None:
        chosen.append(True)
        loop.quit()

    def open_uri(uri: str) -> None:
        try:
            Gio.AppInfo.launch_default_for_uri(uri, None)
        except GLib.Error as exc:
            print(f"spotifixed: could not open {uri}: {exc.message}", file=sys.stderr, flush=True)

    def no_tray() -> None:
        print(
            "spotifixed: nothing has shown the tray icon yet; this desktop may have no "
            "system tray (KDE Plasma has one; GNOME needs an extension)",
            file=sys.stderr,
            flush=True,
        )

    app = build(quit, open_uri)
    try:
        pixmaps = icon_pixmaps(icon)
    except (GLib.Error, ValueError) as exc:
        raise TrayError(f"its icon could not be drawn ({exc})") from exc
    tray = TrayIcon(
        connection, app_id="spotifixed", title=title, pixmaps=pixmaps, menu=app.menu,
        on_activate=app.open_page, on_secondary=app.play_pause, on_scroll=app.volume,
        on_no_tray=no_tray,
    )  # fmt: skip
    for number in (signal.SIGINT, signal.SIGTERM):
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, number, lambda: loop.quit() or False)
    tray.start()
    try:
        loop.run()
    finally:
        with contextlib.suppress(GLib.Error):  # the desktop may be going away too
            tray.close()
    return bool(chosen)


def notify(app_name: str, summary: str, body: str, *, icon: Path) -> None:
    """Show one desktop notification. Raises :class:`TrayError` when there is no one to show it."""
    try:
        connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        connection.call_sync(
            "org.freedesktop.Notifications", "/org/freedesktop/Notifications",
            "org.freedesktop.Notifications", "Notify",
            GLib.Variant("(susssasa{sv}i)", (
                app_name, 0, str(icon), summary, body, [],
                {"desktop-entry": GLib.Variant("s", "spotifixed")}, -1,
            )),
            GLib.VariantType("(u)"), Gio.DBusCallFlags.NONE, 5000, None,
        )  # fmt: skip
    except GLib.Error as exc:
        raise TrayError(f"the notification could not be shown ({exc.message})") from exc
