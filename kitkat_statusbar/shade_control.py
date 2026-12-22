"""Session-bus controls independent of the optional notification daemon."""

import sys

from gi.repository import Gio, GLib

NAME = "io.github.bill88t.NiriKat.Shade"
PATH = "/io/github/bill88t/NiriKat/Shade"
XML = f"""<node><interface name='{NAME}'>
  <method name='ToggleNotifications'/>
  <method name='ToggleTray'/>
</interface></node>"""


def serve_shade(toggle) -> int:
    def dispatch(_bus, _sender, _path, _interface, method, _args, invocation):
        invocation.return_value(None)
        GLib.idle_add(toggle, "settings" if method == "ToggleTray" else "notifications")

    def connected(bus, _name):
        node = Gio.DBusNodeInfo.new_for_xml(XML)
        bus.register_object(PATH, node.interfaces[0], dispatch, None, None)

    return Gio.bus_own_name(Gio.BusType.SESSION, NAME, Gio.BusNameOwnerFlags.DO_NOT_QUEUE,
                            connected, None, None)


def request_shade(tray: bool) -> int:
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        bus.call_sync(NAME, PATH, NAME, "ToggleTray" if tray else "ToggleNotifications",
                      None, GLib.VariantType.new("()"), Gio.DBusCallFlags.NO_AUTO_START, 1500, None)
    except GLib.Error as error:
        print(f"NiriKat: shade unavailable: {error.message}", file=sys.stderr)
        return 2
    return 0
