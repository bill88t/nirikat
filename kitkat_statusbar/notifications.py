"""In-session freedesktop notification service; never replaces another owner."""

from dataclasses import dataclass
from datetime import datetime
from html import unescape
from itertools import count
import logging
import re
import sys

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib

try:
    gi.require_version("GioUnix", "2.0")
    from gi.repository import GioUnix
except (ImportError, ValueError):
    _DesktopAppInfo = getattr(Gio, "DesktopAppInfo", None)
else:
    # DesktopAppInfo moved from Gio to GioUnix in newer GLib versions.
    _DesktopAppInfo = GioUnix.DesktopAppInfo

NAME = "org.freedesktop.Notifications"
PATH = "/org/freedesktop/Notifications"
BUS = "org.freedesktop.DBus"
CONTROL = "io.github.bill88t.NiriKat.Notifications"
XML = f"""<node><interface name='{NAME}'>
  <method name='GetCapabilities'><arg type='as' direction='out'/></method>
  <method name='Notify'>
    <arg type='s' direction='in'/><arg type='u' direction='in'/><arg type='s' direction='in'/>
    <arg type='s' direction='in'/><arg type='s' direction='in'/><arg type='as' direction='in'/>
    <arg type='a{{sv}}' direction='in'/><arg type='i' direction='in'/><arg type='u' direction='out'/>
  </method>
  <method name='CloseNotification'><arg type='u' direction='in'/></method>
  <method name='GetServerInformation'>
    <arg type='s' direction='out'/><arg type='s' direction='out'/>
    <arg type='s' direction='out'/><arg type='s' direction='out'/>
  </method>
  <signal name='NotificationClosed'><arg type='u'/><arg type='u'/></signal>
  <signal name='ActionInvoked'><arg type='u'/><arg type='s'/></signal>
</interface><interface name='{CONTROL}'>
  <method name='DismissAll'/>
</interface></node>"""


def request_dismiss_all() -> int:
    """Ask the running NiriKat daemon to dismiss notifications without starting it."""
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        bus.call_sync(NAME, PATH, CONTROL, "DismissAll", None, GLib.VariantType.new("()"),
                      Gio.DBusCallFlags.NO_AUTO_START, 1500, None)
    except GLib.Error as error:
        if any(error.matches(Gio.dbus_error_quark(), code) for code in (
            Gio.DBusError.SERVICE_UNKNOWN, Gio.DBusError.NAME_HAS_NO_OWNER,
            Gio.DBusError.UNKNOWN_OBJECT, Gio.DBusError.UNKNOWN_INTERFACE, Gio.DBusError.UNKNOWN_METHOD,
        )):
            return 2
        print(f"NiriKat: could not dismiss notifications: {error.message}", file=sys.stderr)
        return 1
    return 0


@dataclass(frozen=True)
class Notification:
    id: int
    app: str
    icon: str
    summary: str
    body: str
    image: str
    actions: tuple[tuple[str, str], ...]
    received: datetime
    desktop_entry: str = ""
    resident: bool = False


def _icon_from_string(value):
    """Convert a local file or a conservative theme name to a GIcon."""
    if not isinstance(value, str) or not value or len(value) > 1024:
        return None
    if value.startswith("/"):
        return Gio.FileIcon.new(Gio.File.new_for_path(value))
    if value.startswith("file://"):
        file = Gio.File.new_for_uri(value)
        if file.get_path() is not None:
            return Gio.FileIcon.new(file)
        return None
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", value):
        return Gio.ThemedIcon.new(value)
    return None


def _desktop_entry_id(value):
    """Accept only a bounded desktop-file ID, never a path or URI."""
    if not isinstance(value, str) or len(value) > 255:
        return ""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", value):
        return ""
    identifier = value if value.endswith(".desktop") else value + ".desktop"
    return identifier if len(identifier) <= 255 else ""


def notification_gicons(item: Notification, *, prefer_image: bool = False):
    """Yield icon candidates in priority order; callers check availability.

    Call outside the D-Bus method handler: desktop application lookup may do I/O.
    Only the shade requests the rich notification image ahead of the app icon.
    """
    if prefer_image:
        icon = _icon_from_string(item.image)
        if icon is not None:
            yield icon
    icon = _icon_from_string(item.icon)
    if icon is not None:
        yield icon

    desktop_id = item.desktop_entry
    if desktop_id and _DesktopAppInfo is not None:
        try:
            info = _DesktopAppInfo.new(desktop_id)
        except TypeError:
            # PyGObject raises for a NULL constructor result when the entry is missing.
            info = None
        if info is not None:
            icon = info.get_icon()
            if icon is not None:
                yield icon

    app = item.app.strip()
    if not app or len(app) > 256:
        return
    # Match exact application names or desktop IDs, never substrings: unrelated
    # applications can otherwise acquire each other's icons.
    app_key = app.casefold()
    for info in Gio.AppInfo.get_all():
        identifier = info.get_id() or ""
        stem = identifier[:-8] if identifier.endswith(".desktop") else identifier
        if app_key not in (info.get_name().casefold(), stem.casefold()):
            continue
        icon = info.get_icon()
        if icon is not None:
            yield icon

    icon = _icon_from_string(app)
    if icon is not None and not app.startswith(("/", "file://")):
        yield icon


class NotificationDaemon:
    def __init__(self, changed, *, transient_timeout_ms: int):
        self.changed = changed
        self.transient_timeout_ms = transient_timeout_ms
        self.items: dict[int, Notification] = {}
        self._expiry_sources: dict[int, int] = {}
        self.ids = count(1)
        self.bus = None
        self.registration = 0
        self.control_registration = 0
        self.available = False
        self.node = Gio.DBusNodeInfo.new_for_xml(XML)
        try:
            self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            result = self._bus_call("RequestName", GLib.Variant("(su)", (NAME, 4)))
            if result.unpack() != (1,):
                print(f"nirikat-bar: {NAME} already owned; built-in notifications disabled", file=sys.stderr)
                return
            self.available = True
            self.registration = self.bus.register_object(PATH, self.node.interfaces[0], self._call, None, None)
            logging.getLogger(__name__).debug("registered notification object %s (id=%s)", PATH, self.registration)
        except GLib.Error as error:
            self.close()
            print(f"nirikat-bar: notification service unavailable: {error.message}", file=sys.stderr)
            return
        try:
            self.control_registration = self.bus.register_object(
                PATH, self.node.interfaces[1], self._control_call, None, None,
            )
        except GLib.Error as error:
            print(f"nirikat-bar: notification control unavailable: {error.message}", file=sys.stderr)

    def _bus_call(self, method, parameters):
        return self.bus.call_sync(BUS, "/org/freedesktop/DBus", BUS, method, parameters,
                                  None, Gio.DBusCallFlags.NONE, 1500, None)

    def _call(self, _bus, _sender, _path, _interface, method, parameters, invocation):
        match method:
            case "GetCapabilities":
                invocation.return_value(GLib.Variant("(as)", (["actions", "body", "persistence"],)))
            case "GetServerInformation":
                invocation.return_value(GLib.Variant("(ssss)", ("NiriKat", "NiriKat", "unknown", "1.2")))
            case "Notify":
                app, replaces, icon, summary, body, actions, hints, timeout = parameters.unpack()
                identifier = replaces if replaces in self.items else next(self.ids)
                image = hints.get("image-path", hints.get("image_path", ""))
                desktop_entry = _desktop_entry_id(hints.get("desktop-entry", ""))
                item = Notification(
                    identifier, app[:256], icon[:1024], summary[:1024],
                    unescape(re.sub(r"</?(?:b|i|u|a)(?:\s[^>]*)?>", "", body))[:8192],
                    image[:1024] if isinstance(image, str) else "",
                    tuple(zip(actions[::2], actions[1::2]))[:8], datetime.now(), desktop_entry,
                    resident=hints.get("resident") is True,
                )
                if item.resident or hints.get("urgency") == 2:  # Critical notifications stay until closed.
                    timeout = 0
                elif timeout == -1 and hints.get("transient") is True:
                    timeout = self.transient_timeout_ms
                self._cancel_expiry(identifier)
                self.items[identifier] = item
                invocation.return_value(GLib.Variant("(u)", (identifier,)))
                GLib.idle_add(self._deferred_changed, item, timeout)
            case "CloseNotification":
                identifier, = parameters.unpack()
                # Invalidate the ID now; only the GTK refresh can wait until idle.
                if not self._remove(identifier, reason=3):
                    invocation.return_dbus_error("org.freedesktop.DBus.Error.InvalidArgs", "")
                    return
                invocation.return_value(None)
                GLib.idle_add(self._deferred_changed, None)

    def _control_call(self, _bus, _sender, _path, _interface, _method, _parameters, invocation):
        invocation.return_value(None)
        # Snapshot existing cards; don't dismiss later arrivals or replacements.
        GLib.idle_add(self.dismiss_all, tuple(self.items.values()))

    def _deferred_changed(self, item: Notification | None, timeout: int = 0) -> bool:
        if not self.available:
            return GLib.SOURCE_REMOVE
        if item is None:
            self.changed(None)
        elif self.items.get(item.id) is item:
            # A replacement can reuse the ID before the first display callback.
            if timeout > 0:
                self._expiry_sources[item.id] = GLib.timeout_add(timeout, self._expire, item)
            self.changed(item.id)
        return GLib.SOURCE_REMOVE

    def _cancel_expiry(self, identifier: int) -> None:
        source = self._expiry_sources.pop(identifier, None)
        if source is not None:
            GLib.source_remove(source)

    def _expire(self, item: Notification) -> bool:
        if self.items.get(item.id) is item:
            self._expiry_sources.pop(item.id, None)
            self.dismiss(item.id, reason=1)
        return GLib.SOURCE_REMOVE

    def _signal(self, name, parameters):
        if self.available:
            self.bus.emit_signal(None, PATH, NAME, name, parameters)

    def _remove(self, identifier: int, reason: int) -> bool:
        if self.items.pop(identifier, None) is None:
            return False
        self._cancel_expiry(identifier)
        self._signal("NotificationClosed", GLib.Variant("(uu)", (identifier, reason)))
        return True

    def dismiss(self, identifier: int, reason: int = 2) -> None:
        if self._remove(identifier, reason):
            self.changed(None)

    def dismiss_all(self, items: tuple[Notification, ...] | None = None) -> bool:
        if items is None:
            items = tuple(self.items.values())
        closed = False
        for item in items:
            if self.items.get(item.id) is item:
                self._remove(item.id, reason=2)
                closed = True
        if closed:
            self.changed(None)
        return GLib.SOURCE_REMOVE

    def invoke(self, identifier: int, action: str) -> None:
        item = self.items.get(identifier)
        if item and any(key == action for key, _ in item.actions):
            self._signal("ActionInvoked", GLib.Variant("(us)", (identifier, action)))
            if not item.resident:
                self.dismiss(identifier)

    def close(self) -> None:
        for source in self._expiry_sources.values():
            GLib.source_remove(source)
        self._expiry_sources.clear()
        if self.bus is not None and self.control_registration:
            self.bus.unregister_object(self.control_registration)
            self.control_registration = 0
        if self.registration:
            self.bus.unregister_object(self.registration)
            self.registration = 0
        if self.available:
            self.available = False
            try:
                self._bus_call("ReleaseName", GLib.Variant("(s)", (NAME,)))
            except GLib.Error:
                pass
        self.items.clear()
