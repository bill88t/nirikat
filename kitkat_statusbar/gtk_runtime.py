"""Common GTK 4 initialization for all three NiriKat processes."""

import ctypes
import logging
import os

# Layer shell must interpose Wayland calls before GTK loads libwayland-client.
try:
    ctypes.CDLL("libgtk4-layer-shell.so", mode=ctypes.RTLD_GLOBAL)
except OSError as error:
    raise SystemExit(f"NiriKat needs gtk4-layer-shell: {error}") from error

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Gsk", "4.0")
gi.require_version("Gtk4LayerShell", "1.0")
gi.require_version("Graphene", "1.0")
gi.require_version("GdkPixbuf", "2.0")
gi.require_version("Pango", "1.0")
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, GObject, Graphene, Gsk, Gtk, Pango
from gi.repository import Gtk4LayerShell as GtkLayerShell


_prefer_vulkan = "GSK_RENDERER" not in os.environ


def prepare_window(window: Gtk.Window, *, release_hidden=False) -> None:
    # GSK caches the first renderer preference, not the result: each surface
    # still gets GTK's own GL/Cairo fallbacks if Vulkan fails to initialize.
    if _prefer_vulkan:
        os.environ.setdefault("GSK_RENDERER", "vulkan")
    window.connect_after("realize", _renderer_ready)
    if release_hidden:
        window.release_timer = 0
        window.connect("unmap", _defer_release)
        window.connect("map", _cancel_release)
        window.connect("unrealize", _cancel_release)


def _cancel_release(window: Gtk.Window) -> None:
    if window.release_timer:
        GLib.source_remove(window.release_timer)
        window.release_timer = 0


def _defer_release(window: Gtk.Window) -> None:
    # Unmapping alone retains the renderer and its swapchain. Keep them warm
    # for quick toggles, then release the surface without losing widget state.
    _cancel_release(window)
    window.release_timer = GLib.timeout_add_seconds(5, _release_hidden, window)


def _release_hidden(window: Gtk.Window) -> bool:
    window.release_timer = 0
    if window.get_realized() and not window.get_visible() and not window.get_mapped():
        logging.getLogger(__name__).debug("Releasing hidden surface: %s", window.get_name())
        window.unrealize()
    return GLib.SOURCE_REMOVE


def _renderer_ready(window: Gtk.Window) -> None:
    global _prefer_vulkan
    if _prefer_vulkan:
        # Don't impose NiriKat's preference on unrelated applications we start.
        os.environ.pop("GSK_RENDERER", None)
        _prefer_vulkan = False
    renderer = window.get_renderer()
    if renderer is not None:
        logging.getLogger(__name__).debug("%s renderer: %s", window.get_name(), renderer.__gtype__.name)
