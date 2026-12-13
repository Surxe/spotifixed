"""A stand-in for the desktop's system tray, run as its own process.

    python -I tests/support/fake_tray_host.py

It owns ``org.kde.StatusNotifierWatcher`` on the session bus in the environment, as
Plasma's tray does, and accepts ``RegisterStatusNotifierItem``. It prints ``ready`` once
it owns its name, then one JSON line for each item that registers, then one for each
command it is sent on stdin, one per line, played against the last item registered:

* ``props``                 the item's properties a tray reads (icon sizes, not pixels)
* ``layout``                ``AboutToShow`` on the menu, then its items as ``GetLayout``
                            gives them: ``{"id", "label", "enabled", "visible", ...}``
* ``click <label>``         a click on the menu item with that label
* ``activate``, ``secondary``, ``scroll <delta>``   a left click, middle click or wheel
"""

from __future__ import annotations

import json
import sys
import threading

from gi.repository import Gio, GLib

NAME = "org.kde.StatusNotifierWatcher"
PATH = "/StatusNotifierWatcher"
ITEM = "org.kde.StatusNotifierItem"
MENU = "com.canonical.dbusmenu"

XML = f"""
<node>
  <interface name="{NAME}">
    <method name="RegisterStatusNotifierItem">
      <arg type="s" name="service" direction="in"/>
    </method>
  </interface>
</node>
"""

registered: list[str] = []
connection: Gio.DBusConnection


def say(value: object) -> None:
    print(json.dumps(value), flush=True)


def call(path: str, interface: str, method: str, args: GLib.Variant | None, reply: str | None):
    result = connection.call_sync(
        registered[-1], path, interface, method, args,
        GLib.VariantType(reply) if reply else None, Gio.DBusCallFlags.NONE, 5000, None,
    )  # fmt: skip
    return result.unpack() if result is not None else None


def prop(name: str):
    (value,) = call(
        "/StatusNotifierItem", "org.freedesktop.DBus.Properties", "Get",
        GLib.Variant("(ss)", (ITEM, name)), "(v)",
    )  # fmt: skip
    return value


def menu_path() -> str:
    return prop("Menu")


def layout() -> list[dict]:
    call(menu_path(), MENU, "AboutToShow", GLib.Variant("(i)", (0,)), "(b)")
    _revision, (_root, _props, children) = call(
        menu_path(), MENU, "GetLayout", GLib.Variant("(iias)", (0, -1, [])), "(u(ia{sv}av))"
    )
    return [{"id": number, **props} for number, props, _children in children]


def command(line: str) -> object:
    verb, _, rest = line.partition(" ")
    if verb == "props":
        return {
            "Id": prop("Id"),
            "Title": prop("Title"),
            "Category": prop("Category"),
            "ItemIsMenu": prop("ItemIsMenu"),
            "Menu": prop("Menu"),
            "icon_sizes": [[w, h, len(data)] for w, h, data in prop("IconPixmap")],
        }
    if verb == "layout":
        return layout()
    if verb == "click":
        number = next(item["id"] for item in layout() if item.get("label") == rest)
        call(
            menu_path(), MENU, "Event",
            GLib.Variant("(isvu)", (number, "clicked", GLib.Variant("s", ""), 0)), None,
        )  # fmt: skip
        return {"clicked": rest}
    if verb in ("activate", "secondary"):
        method = "Activate" if verb == "activate" else "SecondaryActivate"
        call("/StatusNotifierItem", ITEM, method, GLib.Variant("(ii)", (0, 0)), None)
        return {verb: True}
    if verb == "scroll":
        call(
            "/StatusNotifierItem", ITEM, "Scroll",
            GLib.Variant("(is)", (int(rest), "vertical")), None,
        )  # fmt: skip
        return {"scrolled": int(rest)}
    return {"error": f"unknown command {line!r}"}


def commands() -> None:
    for line in sys.stdin:
        try:
            say(command(line.strip()))
        except GLib.Error as exc:
            say({"error": exc.message})


def method_call(_conn, sender, _path, _iface, method, params, invocation) -> None:
    (service,) = params.unpack()
    registered.append(service)
    invocation.return_value(None)
    say({"registered": service, "sender": sender})


def main() -> None:
    global connection
    connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    info = Gio.DBusNodeInfo.new_for_xml(XML).interfaces[0]
    connection.register_object(PATH, info, method_call, None, None)
    loop = GLib.MainLoop()

    def acquired(*_args) -> None:
        print("ready", flush=True)
        threading.Thread(target=commands, daemon=True).start()

    Gio.bus_own_name_on_connection(
        connection, NAME, Gio.BusNameOwnerFlags.NONE, acquired, lambda *_a: loop.quit()
    )
    loop.run()


if __name__ == "__main__":
    main()
