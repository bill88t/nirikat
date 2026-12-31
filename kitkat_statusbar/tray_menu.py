"""GTK 4 view of a libdbusmenu client tree."""

import gi

from .gtk_runtime import Gdk, GLib, Gtk, Pango

gi.require_version("Dbusmenu", "0.4")
from gi.repository import Dbusmenu


class TrayMenu:
    def __init__(self, button, bus_name, path):
        self.client = Dbusmenu.Client.new(bus_name, path)
        self.popover = self._popover()
        self.popover.set_parent(button)
        self._handlers = []
        self._idle = 0
        self._closed = False
        self._client_handlers = [
            self.client.connect("root-changed", self._changed),
            self.client.connect("layout-updated", self._changed),
        ]
        self._rebuild()

    @staticmethod
    def _popover():
        popover = Gtk.Popover()
        popover.add_css_class("tray-menu")
        scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER,
                                    max_content_height=480, propagate_natural_height=True,
                                    propagate_natural_width=True)
        popover.rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        scroll.set_child(popover.rows)
        popover.set_child(scroll)
        return popover

    def _changed(self, *_args):
        if not self._closed and not self._idle:
            self._idle = GLib.idle_add(self._rebuild)

    @staticmethod
    def _property(item, name, default=None):
        value = item.property_get_variant(name)
        return value.unpack() if value is not None else default

    def _rebuild(self):
        self._idle = 0
        if self._closed:
            return GLib.SOURCE_REMOVE
        for item, handler in self._handlers:
            item.disconnect(handler)
        self._handlers.clear()
        self._sync(self.client.get_root(), self.popover.rows)
        return GLib.SOURCE_REMOVE

    def _content(self, item):
        content = Gtk.Box(spacing=6, margin_start=6, margin_end=6, height_request=30)
        toggle = self._property(item, "toggle-type")
        if toggle:
            state = self._property(item, "toggle-state", 0)
            mark = "●" if toggle == "radio" else "✓"
            content.append(Gtk.Label(label=mark if state == 1 else "", width_chars=2))
        name = self._property(item, "icon-name")
        if name and Gtk.IconTheme.get_for_display(self.popover.get_display()).has_icon(name):
            content.append(Gtk.Image(icon_name=name, pixel_size=16))
        elif (data := item.property_get_variant("icon-data")) is not None:
            try:
                texture = Gdk.Texture.new_from_bytes(data.get_data_as_bytes())
            except GLib.Error:
                pass  # A broken icon must not make the action inaccessible.
            else:
                content.append(Gtk.Image(paintable=texture, pixel_size=16))
        label = self._property(item, "label", "") or ""
        label = label.replace("__", "\0").replace("_", "").replace("\0", "_")
        content.append(Gtk.Label(label=label, xalign=0, hexpand=True, max_width_chars=48,
                                 ellipsize=Pango.EllipsizeMode.END))
        return content

    def _sync(self, parent, box):
        # AboutToShow can change the menu while it is open. Retain the same
        # buttons and popovers for surviving IDs so the submenu stays mapped.
        existing = {row.menu_id: row for row in box}
        previous = None
        children = ()
        if parent is not None:
            for signal in ("child-added", "child-removed", "child-moved"):
                self._handlers.append((parent, parent.connect(signal, self._changed)))
            children = parent.get_children() or ()
        for item in children:
            self._handlers.append((item, item.connect("property-changed", self._changed)))
            if not self._property(item, "visible", True):
                continue
            if self._property(item, "type", "standard") == "separator":
                kind = Gtk.Separator
            elif item.get_children() or self._property(item, "children-display") == "submenu":
                kind = Gtk.MenuButton
            else:
                kind = Gtk.Button
            key = item.get_id(), kind
            row = existing.pop(key, None)
            if row is None:
                row = kind()
                row.menu_id = key
                if kind is Gtk.MenuButton:
                    submenu = self._popover()
                    submenu.connect("map", lambda popup: popup.item.send_about_to_show(None, None))
                    row.set_direction(Gtk.ArrowType.RIGHT)
                    row.set_always_show_arrow(True)
                    row.set_popover(submenu)
                elif kind is Gtk.Button:
                    row.connect("clicked", self._activate)
                box.insert_child_after(row, previous)
            elif row.get_prev_sibling() != previous:
                box.reorder_child_after(row, previous)
            previous = row
            if kind is not Gtk.Separator:
                row.item = item
                row.set_child(self._content(item))
                row.set_sensitive(self._property(item, "enabled", True))
            if kind is Gtk.MenuButton:
                submenu = row.get_popover()
                submenu.item = item
                self._sync(item, submenu.rows)
        for row in existing.values():
            box.remove(row)

    def _activate(self, button):
        button.item.handle_event("clicked", GLib.Variant("i", 0), 0)
        self.popover.popdown()

    def popup(self):
        root = self.client.get_root()
        if root is not None:
            root.send_about_to_show(None, None)
        self.popover.popup()

    def stop(self):
        if self._closed:
            return
        self._closed = True
        if self._idle:
            GLib.source_remove(self._idle)
            self._idle = 0
        for item, handler in self._handlers:
            item.disconnect(handler)
        self._handlers.clear()
        for handler in self._client_handlers:
            self.client.disconnect(handler)
        self.popover.popdown()
        self.popover.unparent()
        self._sync(None, self.popover.rows)
        self.client = None
