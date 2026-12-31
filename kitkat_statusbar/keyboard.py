"""Navbar-owned Wayland keyboard. The control pipe is also the lifetime lease."""

from __future__ import annotations

import argparse
import logging
import os
from pathlib import Path
import select
import signal
import stat

from setproctitle import setproctitle

from .gtk_runtime import GLib, Gtk, GtkLayerShell, prepare_window

from .config import load_config
from .keyboard_input import KeyboardInput
from .keyboard_view import KeyboardView


class Keyboard:
    def __init__(self, options: dict) -> None:
        self.options = options
        self.active = False
        self.partial = b""
        self.loop = GLib.MainLoop()
        window = self.window = Gtk.Window()
        prepare_window(window, release_hidden=True)
        window.set_name("nirikat-keyboard")
        window.set_decorated(False)
        GtkLayerShell.init_for_window(window)
        GtkLayerShell.set_namespace(window, "nirikat-keyboard")
        # The OVERLAY navbar reserves the outer edge first. Reserve only our
        # own height on TOP; adding a navbar margin would count it twice.
        GtkLayerShell.set_layer(window, GtkLayerShell.Layer.TOP)
        GtkLayerShell.set_keyboard_mode(window, GtkLayerShell.KeyboardMode.NONE)
        for edge in (GtkLayerShell.Edge.BOTTOM, GtkLayerShell.Edge.LEFT, GtkLayerShell.Edge.RIGHT):
            GtkLayerShell.set_anchor(window, edge, True)
        GtkLayerShell.auto_exclusive_zone_enable(window)
        window.connect("map", self._resize)
        window.connect("close-request", self._close_request)
        self.monitors = window.get_display().get_monitors()
        self.monitors_handler = self.monitors.connect("items-changed", self._resize)
        self.monitor = None
        self.monitor_handler = None
        self.view = KeyboardView(options, self._send, self.hide)
        window.set_child(self.view)
        self.input = KeyboardInput(self._activation)

    def _close_request(self, *_args):
        self.loop.quit()
        return True

    def _resize(self, *_args) -> None:
        display = self.window.get_display()
        surface = self.window.get_surface()
        monitor = display.get_monitor_at_surface(surface) if surface else None
        monitor = monitor or self.monitors.get_item(0)
        if monitor is None:
            return
        if monitor != self.monitor:
            if self.monitor is not None and self.monitor_handler is not None:
                self.monitor.disconnect(self.monitor_handler)
            self.monitor = monitor
            self.monitor_handler = monitor.connect("notify::geometry", self._resize)
        geom = monitor.get_geometry()
        if min(geom.width, geom.height) <= 1:
            return
        height = self.options["landscape_height" if geom.width > geom.height else "height"]
        limit = int(geom.height * self.options["max_height_percent"] / 100)
        height = max(1, min(height, limit))
        self.window.set_size_request(-1, height)
        self.window.set_default_size(-1, height)

    def _send(self, key: str, modifiers: tuple = ()) -> None:
        if self.window.get_mapped():
            self.input.send(key, modifiers)

    def _activation(self, active: bool, purpose: str) -> None:
        self.view.set_purpose(purpose)
        # Content updates must not undo a manual show or dismissal.
        if active != self.active:
            self.active = active
            self._visible(active)

    def hide(self) -> None:
        self._visible(False)

    def _visible(self, visible: bool) -> None:
        if visible == self.window.get_visible():
            return
        if visible:
            self._resize()
            first_map = not self.window.get_realized()
            self.window.set_visible(True)
            if first_map:
                # Unlike later shows, the initial map has no redraw from reset().
                GLib.idle_add(self._redraw_first_map)
        else:
            self.view.reset()
            self.window.set_visible(False)

    def _redraw_first_map(self) -> bool:
        if self.view.get_mapped():
            self.view.queue_draw()
        return GLib.SOURCE_REMOVE

    def _control(self, _source, condition) -> bool:
        if condition & (GLib.IO_HUP | GLib.IO_ERR | GLib.IO_NVAL):
            self.loop.quit()
            return GLib.SOURCE_REMOVE
        try:
            data = os.read(0, 4096)
        except BlockingIOError:
            return GLib.SOURCE_CONTINUE
        except OSError:
            data = b""
        if not data:
            self.loop.quit()
            return GLib.SOURCE_REMOVE
        lines = (self.partial + data).split(b"\n")
        self.partial = lines.pop()
        visible = self.window.get_visible()
        for line in lines:
            if line == b"toggle":
                visible = not visible
            elif line in (b"show", b"hide"):
                visible = line == b"show"
        try:
            self._visible(visible)
        except Exception:
            logging.exception("Keyboard visibility change failed")
        return GLib.SOURCE_CONTINUE

    def run(self) -> None:
        os.set_blocking(0, False)
        watch = GLib.io_add_watch(0, GLib.PRIORITY_DEFAULT,
                                 GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR | GLib.IO_NVAL, self._control)
        try:
            self.loop.run()
        finally:
            self.view.reset()
            self.input.close()
            if GLib.MainContext.default().find_source_by_id(watch):
                GLib.source_remove(watch)
            self.monitors.disconnect(self.monitors_handler)
            if self.monitor is not None and self.monitor_handler is not None:
                self.monitor.disconnect(self.monitor_handler)
            self.window.destroy()


def main(argv: list[str] | None = None) -> int:
    setproctitle("nirikat-keyboard")
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    parser = argparse.ArgumentParser(description="NiriKat navbar keyboard")
    parser.add_argument("--config", type=Path, default=Path("/etc/kitkat-statusbar/config.toml"))
    parser.add_argument("-d", "--debug", action="store_true", help="report renderer and keyboard diagnostics")
    args = parser.parse_args(argv)
    if args.debug:
        logging.basicConfig(level=logging.DEBUG)
    if not stat.S_ISFIFO(os.fstat(0).st_mode):
        parser.error("requires the navbar control pipe on stdin")
    try:
        config = load_config(args.config)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    Gtk.init()
    if not GtkLayerShell.is_supported():
        parser.error("a Wayland compositor with layer-shell support is required")
    # A quick navbar off/on can close this session during GTK startup.
    lease = select.poll()
    lease.register(0, select.POLLHUP | select.POLLERR)
    if lease.poll(0):
        return 0
    options = config["keyboard"].copy()
    options["interaction_timeout_ms"] = config["shade"]["interaction_timeout_ms"]
    Keyboard(options).run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
