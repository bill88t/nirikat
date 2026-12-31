"""Fullscreen application drawer and a small, line-preserving dmenu picker."""

import argparse
import logging
from pathlib import Path
import signal
import sys
import threading

from .gtk_runtime import Gdk, Gio, GLib, Gtk, GtkLayerShell, Pango, prepare_window
from .config import load_config


# Minimum slot dimensions in GTK logical pixels; spread any remainder evenly.
_CELL_WIDTH = 112
_CELL_HEIGHT = 88
_ICON_SIZE = 48
_MENU_OWNER = "io.github.bill88t.NiriKat.ActiveMenu"


_APP_CSS = """
.drawer.apps { background: rgba(0, 0, 0, 0.90); }
.drawer.apps viewport, .drawer.apps stack { background: transparent; }
.drawer.apps .app-header {
    background: rgba(18, 18, 18, 0.82); padding: 0 12px;
    border-bottom: 1px solid %(accent)s;
}
.drawer.apps .app-title {
    color: %(foreground)s; font-weight: bold; font-size: 14px;
    padding: 4px 24px 0; border-bottom: 4px solid %(accent)s;
}
.drawer.apps .launcher-search, .drawer.apps button {
    color: %(foreground)s; background: none; box-shadow: none; text-shadow: none;
    border: 0; border-radius: 0;
    padding: 0; min-height: 0; min-width: 0;
}
.drawer.apps .launcher-search {
    margin: 7px 0; padding: 0 6px; border-bottom: 2px solid #666;
}
.drawer.apps .launcher-search:focus-within { border-color: %(accent)s; }
.drawer.apps .launcher-search placeholder { color: #bdbdbd; }
.drawer.apps button:hover { background: alpha(%(accent)s, 0.16); }
.drawer.apps button:active { background: alpha(%(accent)s, 0.38); }
.drawer.apps button:focus { outline: 1px solid %(accent)s; outline-offset: -1px; }
.drawer.apps button:disabled { opacity: 0.28; }
.drawer.apps .app-button label {
    font-size: 13px; font-weight: normal; text-shadow: none;
    padding: 0 4px;
}
.drawer.apps .page-dot {
    min-width: 8px; min-height: 8px; border-radius: 5px; background: #777;
}
.drawer.apps .page-dot.current { background: %(accent)s; }
"""


def _capture_keys(widget, callback):
    keys = Gtk.EventControllerKey()
    keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
    keys.connect("key-pressed", callback)
    widget.add_controller(keys)


class Drawer:
    def __init__(self, application, config, rows=None, select=None, prompt=None, nth=None, *, compact=False):
        self.application = application
        self.rows = rows
        self.nth = nth
        self.result = None
        if rows is None:
            # Overlap desktop-file I/O with window and widget construction.
            self._closed = False
            threading.Thread(target=self._load_apps, daemon=True).start()
        self.window = Gtk.ApplicationWindow(application=application)
        prepare_window(self.window)
        self.window.set_title("NiriKat Launcher")
        self.window.set_decorated(False)
        if compact:
            self.window.set_size_request(340, -1)
            self.window.set_resizable(False)
        else:
            self.window.set_default_size(800, 600)
        _capture_keys(self.window, self._key)
        self.layer = GtkLayerShell.is_supported()
        if self.layer:
            GtkLayerShell.init_for_window(self.window)
            GtkLayerShell.set_layer(self.window, GtkLayerShell.Layer.OVERLAY)
            if not compact:
                for edge in (GtkLayerShell.Edge.TOP, GtkLayerShell.Edge.BOTTOM,
                             GtkLayerShell.Edge.LEFT, GtkLayerShell.Edge.RIGHT):
                    GtkLayerShell.set_anchor(self.window, edge, True)
            GtkLayerShell.set_exclusive_zone(self.window, -1)
            # The compositor releases the keyboard grab when the surface unmaps.
            GtkLayerShell.set_keyboard_mode(self.window, GtkLayerShell.KeyboardMode.EXCLUSIVE)
        elif not compact:
            print("NiriKat: layer shell unsupported; using a fullscreen window", file=sys.stderr)
            self.window.fullscreen()

        bar = config["bar"]
        # Escape strings before inserting them into CSS.
        font = str(bar.get("font", "Roboto")).replace("\\", "\\\\").replace('"', '\\"')
        foreground = str(bar.get("foreground", "#f5f5f5"))
        accent = str(bar.get("accent", "#33b5e5"))
        css = ('.drawer { background: rgba(0,0,0,0.86); color: %s; font-family: "%s"; } '
               '.drawer .launcher-search, .drawer button.launcher-close '
               '{ border-radius: 2px; } '
               '.drawer button { color: %s; } .drawer button:focus { outline: 2px solid %s; } '
               '.drawer.compact { background: #262626; border: 1px solid #191919; } '
               '.drawer.compact list { background: transparent; } '
               '.drawer.compact row { border-bottom: 1px solid #3e3e3e; border-radius: 0; } '
               % (foreground, font, foreground, accent))
        if rows is None:
            css += _APP_CSS % {"foreground": foreground, "accent": accent}
            self.window.add_css_class("apps")
        provider = Gtk.CssProvider()
        provider.load_from_string(css)
        Gtk.StyleContext.add_provider_for_display(self.window.get_display(), provider,
                                                   Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self.window.add_css_class("drawer")
        if compact:
            self.window.add_css_class("compact")
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        if rows is not None:
            outer.set_spacing(12)
            margin = 8 if compact else 20
            outer.set_margin_start(margin)
            outer.set_margin_end(margin)
            outer.set_margin_top(margin)
            outer.set_margin_bottom(margin)
        self.window.set_child(outer)
        header = Gtk.Box(spacing=10)
        outer.append(header)
        placeholder = prompt or ("Choose an item" if rows is not None else "Search apps")
        self.entry = Gtk.SearchEntry(placeholder_text=placeholder, hexpand=rows is not None)
        self.entry.add_css_class("launcher-search")
        self.entry.connect("changed", self._refresh)
        self.entry.connect("activate", self._entry_activate)
        _capture_keys(self.entry, self._entry_key)
        if rows is None:
            header.add_css_class("app-header")
            title = Gtk.Label(label="APPS", halign=Gtk.Align.START, hexpand=True)
            title.add_css_class("app-title")
            header.append(title)
            self.entry.set_width_chars(16)
        header.append(self.entry)
        close = Gtk.Button(label="✕")
        close.add_css_class("launcher-close")
        close.set_tooltip_text("Close")
        close.set_size_request(48, 48)
        close.connect("clicked", lambda *_: self.window.destroy())
        header.append(close)
        self.error = Gtk.Label(wrap=True, visible=False)
        outer.append(self.error)
        if rows is None:
            self.apps = []
            self.matches = []
            self.page = self.page_count = 0
            self.columns = self.page_size = 0
            self.buttons = {}
            self._app_buttons = {}
            self._icon_tick = 0
            self._layout_pending = False
            self.window.connect("unrealize", self._drawer_destroyed)
            # Only the empty sizing child contributes to the minimum. The old
            # grid must not prevent the drawer from shrinking during rotation.
            area = Gtk.Overlay(vexpand=True)
            area.set_margin_start(12)
            area.set_margin_end(12)
            area.set_margin_top(8)
            sizing = Gtk.DrawingArea()
            sizing.connect("resize", self._grid_allocated)
            area.set_child(sizing)
            self.stack = Gtk.Stack()
            _capture_keys(self.stack, self._grid_key)
            self._theme = Gtk.IconTheme.get_for_display(self.window.get_display())
            self._theme_handler = self._theme.connect("changed", self._icons_changed)
            self.window.connect("notify::scale-factor", self._icons_changed)
            area.add_overlay(self.stack)
            area.set_clip_overlay(self.stack, True)
            outer.append(area)
            outer.append(self._make_pager())
            self.gesture = Gtk.GestureDrag()
            self.stack.add_controller(self.gesture)
            self.gesture.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
            self._pressed_app = None
            self._drag_active = False
            self.gesture.connect("drag-begin", self._drag_begin)
            self.gesture.connect("drag-update", self._drag_update)
            self.gesture.connect("drag-end", self._drag_end)
            self.gesture.connect("cancel", self._drag_cancel)
        else:
            scroll = Gtk.ScrolledWindow()
            scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            scroll.set_vexpand(True)
            if compact:
                scroll.set_min_content_height(120)
                scroll.set_max_content_height(380)
                scroll.set_propagate_natural_height(True)
            self.listbox = Gtk.ListBox()
            self.listbox.set_selection_mode(Gtk.SelectionMode.SINGLE)
            self.listbox.connect("row-activated", self._row_activated)
            scroll.set_child(self.listbox)
            outer.append(scroll)
            self.select = select
        self._refresh()
        self.window.present()
        self.entry.grab_focus()

    def _make_pager(self):
        # Reserve one strip even when a search has only one page.
        footer = Gtk.Box(halign=Gtk.Align.CENTER, height_request=48)
        self.previous = Gtk.Button.new_from_icon_name("go-previous-symbolic")
        self.next = Gtk.Button.new_from_icon_name("go-next-symbolic")
        for button, step, name in ((self.previous, -1, "Previous page"), (self.next, 1, "Next page")):
            button.set_size_request(48, 48)
            button.set_focus_on_click(False)
            button.set_tooltip_text(name)
            button.get_child().set_pixel_size(24)
            button.update_property([Gtk.AccessibleProperty.LABEL], [name])
            button.connect("clicked", lambda _, delta=step: self._show_page(self.page + delta))
        footer.append(self.previous)
        self.dots = []
        # Slide a bounded set of targets along long page lists on narrow displays.
        for slot in range(7):
            button = Gtk.Button()
            button.set_size_request(32, 48)
            button.set_focus_on_click(False)
            button.connect("clicked", lambda _, i=slot: self._show_page(self.first_dot + i))
            dot = Gtk.Box(halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
            dot.add_css_class("page-dot")
            button.set_child(dot)
            footer.append(button)
            self.dots.append(button)
        footer.append(self.next)
        return footer

    def _update_pager(self):
        self.previous.set_visible(self.page_count > 1)
        self.next.set_visible(self.page_count > 1)
        self.previous.set_sensitive(self.page > 0)
        self.next.set_sensitive(self.page + 1 < self.page_count)
        count = len(self.dots)
        self.first_dot = max(0, min(self.page - count // 2, self.page_count - count))
        for slot, button in enumerate(self.dots):
            page = self.first_dot + slot
            button.set_visible(page < self.page_count)
            if page >= self.page_count:
                continue
            name = f"Page {page + 1} of {self.page_count}"
            button.set_tooltip_text(name)
            button.update_property([Gtk.AccessibleProperty.LABEL], [name])
            dot = button.get_child()
            if page == self.page:
                dot.add_css_class("current")
            else:
                dot.remove_css_class("current")

    def _drawer_destroyed(self, *_):
        self._closed = True
        self._stop_icons()
        self._theme.disconnect(self._theme_handler)

    def _load_apps(self):
        try:
            apps = []
            for app in Gio.AppInfo.get_all():
                if app.should_show():
                    name = app.get_display_name()
                    apps.append((name.casefold(), name, app))
            apps.sort(key=lambda entry: entry[0])
        except Exception as error:
            GLib.idle_add(self._app_load_failed, str(error))
            return
        GLib.idle_add(self._apps_loaded, apps)

    def _app_load_failed(self, message):
        if not self._closed:
            self.error.set_text(message)
            self.error.set_visible(True)
        return False

    def _apps_loaded(self, apps):
        if not self._closed:
            self.apps = apps
            self._refresh()
        return False

    def _display(self, row):
        if self.nth == 2:
            columns = row.split(b"\t", 2)
            row = columns[1] if len(columns) > 1 else b""
        return row.decode("utf-8", errors="replace").replace("\0", "\ufffd")

    def _refresh(self, *_):
        query = self.entry.get_text().casefold()
        if self.rows is not None:
            while (child := self.listbox.get_row_at_index(0)) is not None:
                self.listbox.remove(child)
            selected = None
            for row in self.rows:
                text = self._display(row)
                if query not in text.casefold():
                    continue
                item = Gtk.ListBoxRow()
                item.original = row
                label = Gtk.Label(label=text, xalign=0)
                label.set_ellipsize(Pango.EllipsizeMode.END)
                label.set_margin_start(12)
                label.set_margin_end(12)
                label.set_margin_top(10)
                label.set_margin_bottom(10)
                item.set_child(label)
                self.listbox.append(item)
                matches = self.select is not None and self.select in (row.decode("utf-8", errors="replace"), text)
                if selected is None or matches:
                    selected = item
                    if matches:
                        self.select = None
            if selected:
                self.listbox.select_row(selected)
            return
        matches = [(name, app) for folded, name, app in self.apps if query in folded]
        if self.page == 0 and self.buttons and matches == self.matches:
            return
        self.matches = matches
        self._reset_pages()

    def _grid_allocated(self, area, _width, _height):
        # Defer changing the stack's children until GTK finishes allocating them.
        if not self._layout_pending:
            self._layout_pending = True
            GLib.idle_add(self._resize_grid, area)

    def _resize_grid(self, area):
        self._layout_pending = False
        if self._closed:
            return False
        width, height = area.get_width(), area.get_height()
        if width <= 1 or height <= 1:
            return False
        columns = max(1, width // _CELL_WIDTH)
        page_size = columns * max(1, height // _CELL_HEIGHT)
        if (columns, page_size) == (self.columns, self.page_size):
            return False
        # Keep the focused app (or the first visible one) on screen after reflow.
        current = self.buttons.get(self.page, [])
        focused = self.window.get_focus()
        anchor = self.page * self.page_size
        if focused in current:
            anchor += current.index(focused)
        self.columns, self.page_size = columns, page_size
        self._reset_pages(anchor, focused in current)
        return False

    def _reset_pages(self, anchor=0, focus=False):
        self._drag_cancel()
        self._stop_icons()
        self.buttons.clear()
        while (child := self.stack.get_first_child()) is not None:
            self.stack.remove(child)
        self.page_count = (len(self.matches) + self.page_size - 1) // self.page_size if self.page_size else 0
        if not self.page_count:
            self.page = 0
            self._update_pager()
            return
        page, index = divmod(anchor, self.page_size)
        self._show_page(page, focus, index)

    def _app_button(self, name, app):
        # A filter or rotation changes the slot, not the app or its icon.
        button = self._app_buttons.get(app)
        if button is not None:
            if (grid := button.get_parent()) is not None:
                grid.remove(button)
            return button

        button = Gtk.Button(hexpand=True, vexpand=True, tooltip_text=name)
        button.add_css_class("app-button")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, valign=Gtk.Align.CENTER)
        # Reserve the icon's space so labels and tap targets never move as it loads.
        button.image = Gtk.Image(pixel_size=_ICON_SIZE, height_request=_ICON_SIZE)
        box.append(button.image)
        box.append(Gtk.Label(label=name, single_line_mode=True, ellipsize=Pango.EllipsizeMode.END,
                             max_width_chars=14))
        button.set_child(box)
        button.connect("clicked", self._launch, app)
        self._app_buttons[app] = button
        return button

    def _add_app_page(self, page):
        start = page * self.page_size
        grid = Gtk.Grid(column_homogeneous=True, row_homogeneous=True)
        page_buttons = []
        for index, (name, app) in enumerate(self.matches[start:start + self.page_size]):
            button = self._app_button(name, app)
            grid.attach(button, index % self.columns, index // self.columns, 1, 1)
            page_buttons.append(button)
        # GTK collapses empty tracks. One spacer per missing row or column is enough.
        for column in range(len(page_buttons), self.columns):
            grid.attach(Gtk.Box(), column, 0, 1, 1)
        used_rows = (len(page_buttons) + self.columns - 1) // self.columns
        for row in range(used_rows, self.page_size // self.columns):
            grid.attach(Gtk.Box(), 0, row, 1, 1)
        self.buttons[page] = page_buttons
        self.stack.add_named(grid, str(page))

    def _stop_icons(self):
        if self._icon_tick:
            self.stack.remove_tick_callback(self._icon_tick)
            self._icon_tick = 0

    def _icons_changed(self, *_):
        if not self._closed:
            for button in self._app_buttons.values():
                button.image.clear()
            self._queue_icons()

    def _queue_icons(self):
        self._stop_icons()
        start = self.page * self.page_size
        pending = [(button.image, self.matches[start + i][1])
                   for i, button in enumerate(self.buttons.get(self.page, ()))
                   if button.image.get_paintable() is None]
        if not pending:
            return

        scale = self.stack.get_scale_factor()
        direction = self.stack.get_direction()
        fallback = Gio.ThemedIcon.new("application-x-executable")
        batch = []

        def tick(_widget, _clock, *_args):
            # Snapshotting an unfinished icon can block on GTK's loader. Give
            # each batch a frame's head start, painting just labels on frame one.
            for image, paintable in batch:
                image.set_from_paintable(paintable)
            batch.clear()
            if not pending:
                self._icon_tick = 0
                return GLib.SOURCE_REMOVE
            count = 2 * self.columns
            for image, app in pending[:count]:
                paintable = self._theme.lookup_by_gicon(app.get_icon() or fallback, _ICON_SIZE,
                                                        scale, direction, Gtk.IconLookupFlags.PRELOAD)
                batch.append((image, paintable))
            del pending[:count]
            return GLib.SOURCE_CONTINUE

        self._icon_tick = self.stack.add_tick_callback(tick)

    def _show_page(self, page, focus=False, index=0):
        if not self.page_count:
            return
        page = max(0, min(page, self.page_count - 1))
        if page != self.page or page not in self.buttons:
            if page not in self.buttons:
                self._add_app_page(page)
            # Lazy insertion order isn't necessarily the direction of travel.
            transition = (Gtk.StackTransitionType.SLIDE_LEFT if page > self.page
                          else Gtk.StackTransitionType.SLIDE_RIGHT)
            self.stack.set_visible_child_full(str(page), transition)
            self.page = page
            self._update_pager()
            self._queue_icons()
        if focus:
            self.buttons[page][min(index, len(self.buttons[page]) - 1)].grab_focus()

    def _drag_begin(self, gesture, x, y):
        target = self.stack.pick(x, y, Gtk.PickFlags.DEFAULT)
        while target is not None and target != self.stack and not isinstance(target, Gtk.Button):
            target = target.get_parent()
        self._pressed_app = target if target in self.buttons.get(self.page, ()) else None
        # GtkButton claims its press before a drag can cross a threshold.
        # Claim in capture instead; a short release activates the same button.
        self._drag_active = gesture.set_state(Gtk.EventSequenceState.CLAIMED)

    def _drag_update(self, _gesture, dx, dy):
        if max(abs(dx), abs(dy)) > 12:
            self._pressed_app = None

    def _drag_cancel(self, *_):
        self._pressed_app = None
        self._drag_active = False

    def _drag_end(self, _gesture, dx, dy):
        button, active = self._pressed_app, self._drag_active
        self._drag_cancel()
        if not active:
            return
        if abs(dx) > 60 and abs(dx) > abs(dy):
            self._show_page(self.page + (1 if dx < 0 else -1))
        elif button is not None and button.get_mapped() and max(abs(dx), abs(dy)) <= 12:
            button.emit("clicked")

    def _grid_key(self, _keys, keyval, _code, _state):
        delta = {Gdk.KEY_Left: -1, Gdk.KEY_Right: 1,
                 Gdk.KEY_Up: -self.columns, Gdk.KEY_Down: self.columns}.get(keyval)
        if delta is None:
            return False
        current = self.buttons.get(self.page, ())
        focused = self.window.get_focus()
        if focused not in current:
            return False
        index = self.page * self.page_size + current.index(focused)
        target = max(0, min(index + delta, len(self.matches) - 1))
        page, slot = divmod(target, self.page_size)
        self._show_page(page, True, slot)
        return True

    def _entry_key(self, _keys, keyval, _code, _state):
        if keyval == Gdk.KEY_Down:
            if self.rows is None:
                self._show_page(self.page, True)
            else:
                row = self.listbox.get_selected_row()
                if row:
                    row.grab_focus()
            return True
        return False

    def _key(self, _keys, keyval, _code, _state):
        if keyval == Gdk.KEY_Escape:
            self.window.destroy()
            return True
        if self.rows is None and keyval in (Gdk.KEY_Page_Up, Gdk.KEY_Page_Down):
            focus = self.window.get_focus()
            searching = focus == self.entry or (focus is not None and focus.is_ancestor(self.entry))
            self._show_page(self.page + (1 if keyval == Gdk.KEY_Page_Down else -1), not searching)
            return True
        return False

    def _entry_activate(self, *_):
        if self.rows is None:
            if self.buttons:
                self.buttons[self.page][0].emit("clicked")
        else:
            row = self.listbox.get_selected_row()
            if row:
                self._row_activated(self.listbox, row)

    def _row_activated(self, box, row):
        self.result = row.original
        self.window.destroy()

    def _launch(self, button, app):
        try:
            context = Gdk.Display.get_default().get_app_launch_context()
            context.set_timestamp(Gdk.CURRENT_TIME)
            if not app.launch([], context):
                raise RuntimeError("The application did not start")
        except (GLib.Error, RuntimeError) as error:
            self.error.set_text(str(error))
            self.error.set_visible(True)
            return
        self.window.destroy()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="NiriKat app drawer, picker and power menu")
    parser.add_argument("-d", "--debug", action="store_true", help="report the window renderer on stderr")
    parser.add_argument("--config", type=Path, default=Path(__file__).resolve().parent.parent / "config.toml")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dmenu", action="store_true", help="pick one line of input")
    mode.add_argument("--power-menu", action="store_true", help="open the power menu")
    mode.add_argument("--notifications", action="store_true", help="toggle the notification shade")
    mode.add_argument("--tray", action="store_true", help="toggle the Quick Settings tray")
    mode.add_argument("--dismiss-notifications", action="store_true", help="dismiss the bar's current notifications")
    parser.add_argument("--compact", action="store_true", help="show a centered, non-fullscreen picker")
    parser.add_argument("--toggle", action="store_true", help="close an already open toggleable picker")
    parser.add_argument("--with-nth", type=int, choices=[2])
    parser.add_argument("--select")
    parser.add_argument("--prompt")
    args = parser.parse_args(argv)
    if args.debug:
        logging.basicConfig(level=logging.DEBUG)
    if not args.dmenu and (args.compact or args.toggle or args.with_nth is not None
                           or args.select is not None or args.prompt is not None):
        parser.error("--compact, --toggle, --with-nth, --select and --prompt require --dmenu")
    if args.notifications or args.tray:
        from .shade_control import request_shade

        return request_shade(args.tray)
    if args.dismiss_notifications:
        from .notifications import request_dismiss_all

        return request_dismiss_all()
    try:
        config = load_config(args.config)
    except (OSError, ValueError) as error:
        print(f"NiriKat: {error}", file=sys.stderr)
        return 1
    rows = [line.removesuffix(b"\n") for line in sys.stdin.buffer] if args.dmenu else None
    if rows == []:
        return 1
    local_picker = args.dmenu and not args.toggle
    flags = Gio.ApplicationFlags.NON_UNIQUE if local_picker else Gio.ApplicationFlags.FLAGS_NONE
    suffix = "PowerMenu" if args.power_menu else "Picker" if args.dmenu else "Launcher"
    app = Gtk.Application(application_id=f"io.github.bill88t.NiriKat.{suffix}", flags=flags)
    drawer: Drawer | None = None
    power = None
    failed = False
    owner_id = 0
    held = False

    def release_hold():
        nonlocal held
        if held:
            held = False
            app.release()

    def close_menu():
        window = app.get_active_window()
        if window is not None:
            window.destroy()
        app.quit()
        release_hold()

    def acquired(_connection, _name):
        nonlocal drawer, power, failed
        try:
            if args.power_menu:
                from .power_menu import PowerMenu

                power = PowerMenu(app, config)
            else:
                drawer = Drawer(app, config, rows, args.select, args.prompt, args.with_nth, compact=args.compact)
        except Exception as error:
            print(f"NiriKat: {error}", file=sys.stderr)
            failed = True
            close_menu()
        finally:
            release_hold()

    def lost(connection, _name):
        nonlocal failed
        if connection is None and held:
            print("NiriKat: session bus unavailable; cannot open menu", file=sys.stderr)
            failed = True
        close_menu()

    def activate(application):
        nonlocal owner_id, held, failed
        if owner_id:
            # Keep same-shortcut toggling, even during asynchronous startup.
            close_menu()
            return
        application.hold()
        held = True
        # All menu modes share the lease, including local stdin pickers. A
        # replacement closes the old menu without activating its selection.
        flags = (Gio.BusNameOwnerFlags.ALLOW_REPLACEMENT | Gio.BusNameOwnerFlags.REPLACE
                 | Gio.BusNameOwnerFlags.DO_NOT_QUEUE)
        try:
            owner_id = Gio.bus_own_name(Gio.BusType.SESSION, _MENU_OWNER, flags, None, acquired, lost)
        except Exception as error:
            print(f"NiriKat: could not claim menu ownership: {error}", file=sys.stderr)
            failed = True
            close_menu()

    app.connect("activate", activate)
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    try:
        status = app.run([sys.argv[0]])
    finally:
        if owner_id:
            Gio.bus_unown_name(owner_id)
        release_hold()
    if failed or status:
        return status or 1
    if power is not None and power.command is not None:
        import subprocess

        try:
            subprocess.run(power.command, check=True, timeout=5)
        except (OSError, subprocess.SubprocessError) as error:
            print(f"NiriKat: power action failed: {error}", file=sys.stderr)
            return 1
    if args.dmenu:
        if drawer is None or drawer.result is None:
            return 1
        sys.stdout.buffer.write(drawer.result + b"\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
