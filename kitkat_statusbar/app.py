"""NiriKat's GTK 4/Wayland status bar and pull-down shade."""

from __future__ import annotations

import argparse
from datetime import datetime
import getpass
import logging
import json
import os
import pwd
import math
import re
from pathlib import Path
import signal
import subprocess
import sys
import time

from setproctitle import setproctitle

from .gtk_runtime import Gdk, GdkPixbuf, Gio, GLib, Gtk, GtkLayerShell, Pango, prepare_window
from .bar_widgets import ModeIcon, NavigationButton, MotionBox, ShadeScene
from .config import load_config
from .metrics import NetworkRateSampler, format_rate
from .interactions import is_pull_down, is_pull_up, should_sync_volume_readback
from .niri_events import NiriFullscreenMonitor
from .notifications import Notification, NotificationDaemon, notification_gicons
from .radios import BLUETOOTH_QUERY, NETWORK_QUERY, bluetooth_state, network_radio_states, run_radio
from .shade_control import serve_shade
from .ticker import NotificationTicker
from .tray import StatusNotifierHost, StatusNotifierTray


def _run(argv: list[str], timeout: float = 1.0) -> str:
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def _network_bytes() -> tuple[str | None, int, int]:
    try:
        with Path("/proc/net/route").open(encoding="ascii") as route_file:
            routes = [line.split() for line in route_file.readlines()[1:]]
        default = next((row[0] for row in routes if row[1] == "00000000" and int(row[3], 16) & 1), None)
        with Path("/proc/net/dev").open(encoding="ascii") as dev_file:
            for line in dev_file.readlines()[2:]:
                name, counters = line.split(":", 1)
                if name.strip() == default:
                    values = [int(value) for value in counters.split()]
                    return default, values[0], values[8]
    except (OSError, ValueError, StopIteration):
        pass
    return None, 0, 0


def _battery_state() -> tuple[int, bool] | None:
    for supply in sorted(Path("/sys/class/power_supply").glob("*/")):
        try:
            kind = (supply / "type").read_text(encoding="ascii").strip()
            if kind != "Battery":
                continue
            present = supply / "present"
            if present.is_file() and present.read_text(encoding="ascii").strip() == "0":
                continue
            capacity = int((supply / "capacity").read_text(encoding="ascii"))
            status = (supply / "status").read_text(encoding="ascii").strip()
            return max(0, min(100, capacity)), status == "Charging"
        except (OSError, ValueError):
            continue
    return None


def _battery_pixbuf(level: int, charging: bool) -> GdkPixbuf.Pixbuf:
    width, height = 8, 12
    fill = (level * 10 + 50) // 100
    bolt = {(4, 3), (3, 4), (4, 4), (2, 5), (3, 5), (4, 5), (5, 5),
            (4, 6), (5, 6), (3, 7), (4, 7), (3, 8)}
    pixels = bytearray()
    for y in range(height):
        for x in range(width):
            if charging and (x, y) in bolt:
                pixels.extend((20, 20, 20, 255))
            elif (y == 0 and 2 <= x <= 5) or y == 1 or y >= height - fill:
                pixels.extend((255, 255, 255, 255))
            elif y >= 2:
                pixels.extend((255, 255, 255, 86))
            else:
                pixels.extend((0, 0, 0, 0))
    return GdkPixbuf.Pixbuf.new_from_bytes(
        GLib.Bytes.new(bytes(pixels)), GdkPixbuf.Colorspace.RGB, True, 8, width, height, width * 4,
    )


def _memory_text() -> str:
    values: dict[str, int] = {}
    try:
        for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
            name, value = line.split(":", 1)
            if name in {"MemTotal", "MemAvailable"}:
                values[name] = int(value.split()[0])
        total, available = values["MemTotal"], values["MemAvailable"]
        return f"RAM  {(total - available) * 100 // total}%  ({(total - available) // 1024}/{total // 1024} MB)"
    except (OSError, ValueError, KeyError, ZeroDivisionError):
        return "RAM  unavailable"


class KeyboardChild:
    """Serialize navbar sessions: release the input method before starting another."""

    def __init__(self, config_path: Path | None) -> None:
        self.argv = ["nirikat-keyboard"]
        # A checkout run should exercise its own keyboard, not an installed copy.
        if Path(__file__).resolve().parents[1] == Path.cwd():
            self.argv = [sys.executable, "-m", "kitkat_statusbar.keyboard"]
        if logging.getLogger(__name__).isEnabledFor(logging.DEBUG):
            self.argv.append("--debug")
        if config_path is not None:
            self.argv.extend(["--config", str(config_path)])
        self.child = None
        self.enabled = self.stopping = self.writing = False
        self.pending = False
        self.exited = False
        self.restart_after_stop = False
        self.retry_available = False
        self.generation = 0

    def enable(self, *_args) -> None:
        if not self.enabled:
            self.retry_available = True
        self.enabled = True
        if self.child is not None:
            if self.stopping:
                self.restart_after_stop = True
            return
        try:
            self.child = Gio.Subprocess.new(self.argv, Gio.SubprocessFlags.STDIN_PIPE)
        except GLib.Error as error:
            logging.critical("Cannot start keyboard: %s", error)
            return
        self.child.wait_async(None, self._exited)
        self._flush()

    def disable(self, *_args) -> None:
        self.enabled = self.pending = False
        self.generation += 1
        self.restart_after_stop = self.retry_available = False
        self._stop()

    def _stop(self) -> None:
        if self.child is not None and not self.stopping:
            self.stopping = True
            if not self.writing:
                self.child.get_stdin_pipe().close_async(GLib.PRIORITY_DEFAULT, None, None)

            def timeout(child):
                if child is self.child:
                    child.force_exit()
                return GLib.SOURCE_REMOVE

            GLib.timeout_add_seconds(2, timeout, self.child)

    def _exited(self, child, result) -> None:
        child.wait_finish(result)
        self.exited = True
        # A failed write must be accounted for before deciding whether to restart.
        if not self.writing:
            self._finish_exit()

    def _finish_exit(self) -> None:
        restart = self.enabled and (self.restart_after_stop or self.retry_available)
        # A new navbar session gets its own retry; an automatic retry consumes it.
        if restart and not self.restart_after_stop:
            self.retry_available = False
        self.child = None
        self.stopping = self.writing = self.exited = False
        self.restart_after_stop = False
        if restart:
            self.enable()

    def toggle(self) -> None:
        if not self.enabled:
            return
        self.pending = not self.pending
        self.retry_available = True
        if self.child is None:
            self.enable()
        else:
            self._flush()

    def _flush(self) -> None:
        if self.stopping or self.writing or not self.pending:
            return
        self.pending = False
        self.writing = True
        stream = self.child.get_stdin_pipe()
        stream.write_bytes_async(GLib.Bytes.new(b"toggle\n"), GLib.PRIORITY_DEFAULT, None,
                                 self._written, (self.child, self.generation))

    def _written(self, stream, result, context) -> None:
        child, generation = context
        try:
            written = stream.write_bytes_finish(result)
        except GLib.Error as error:
            written = 0
            logging.error("Keyboard pipe failed: %s", error)
        if child is self.child:
            if written != len(b"toggle\n"):
                # Disable invalidates writes from the previous navbar session.
                if self.enabled and generation == self.generation:
                    self.pending = not self.pending
                if not self.exited:
                    self._stop()
            self.writing = False
            if self.exited:
                self._finish_exit()
            elif self.stopping:
                stream.close_async(GLib.PRIORITY_DEFAULT, None, None)
            else:
                self._flush()


class TopBar:
    """The layer surface, widgets and gestures belonging to one monitor."""

    def __init__(self, app: KitKatBar, monitor: Gdk.Monitor) -> None:
        self.app = app
        self.monitor = monitor
        self.geometry_handler = monitor.connect("notify::geometry", app._monitor_resized)
        config = app.config
        self.window = Gtk.Window()
        prepare_window(self.window)
        self.window.set_decorated(False)
        # A non-resizable Wayland window clamps the compositor's width to its contents.
        self.window.set_name("kitkat-status-bar")
        app._layer(self.window, GtkLayerShell.Layer.OVERLAY, exclusive=True)
        GtkLayerShell.set_monitor(self.window, monitor)
        self.window.set_size_request(-1, config["bar"]["height"])
        self.drag = app._edge_drag(self.window)

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        row.set_margin_start(4)
        row.set_margin_end(4)
        self.window.set_child(row)
        self.notification_strip = Gtk.Stack(hhomogeneous=False, hexpand=True)
        self.notification_icons = Gtk.Box(spacing=4)
        ticker = Gtk.Box(spacing=4)
        self.ticker_icon = Gtk.Box()
        options = config["notifications"]
        self.ticker_id = None
        self.ticker = NotificationTicker(options["ticker_ms"], options["ticker_animation_ms"], self.stop_ticker)
        ticker.append(self.ticker_icon)
        ticker.append(self.ticker)
        self.notification_strip.add_named(self.notification_icons, "icons")
        self.notification_strip.add_named(ticker, "ticker")
        row.append(self.notification_strip)
        self.network_label = app._label("")
        row.append(self.network_label)
        self.language_label = app._label("")
        row.append(self.language_label)
        self.set_language(app.language)
        self.battery_icon = Gtk.Image()
        self.battery_icon.set_pixel_size(15)
        self.clock_label = app._label("")
        self.mute_icon = Gtk.Image.new_from_icon_name("audio-volume-muted-symbolic")
        self.mute_icon.set_pixel_size(15)
        self.mute_icon.set_tooltip_text("Audio muted")
        self.mute_icon.set_visible(app.audio_muted and config["features"].get("volume", True))
        self.tray = None
        if app.tray_host is not None:
            # Tray sits to the left of the status icons, framed
            # by separators; the separators hide while the tray is empty.
            self.tray = StatusNotifierTray(app.tray_host)
            tray_group = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
            self.tray_separators = []
            for first in (True, False):
                separator = Gtk.Separator(orientation=Gtk.Orientation.VERTICAL)
                separator.add_css_class("kitkat-separator")
                self.tray_separators.append(separator)
                tray_group.append(separator)
                if first:
                    tray_group.append(self.tray)
            self.tray_handler = self.tray.connect("items-changed", self._update_tray_separators)
            self._update_tray_separators()
            row.append(tray_group)
        row.append(self.mute_icon)
        row.append(self.battery_icon)
        row.append(self.clock_label)
        self.update_notifications(None)

    def _update_tray_separators(self, *_args) -> None:
        for separator in self.tray_separators:
            separator.set_visible(self.tray.get_first_child() is not None)

    def set_language(self, label: str) -> None:
        self.language_label.set_text(label)
        self.language_label.set_visible(bool(label))
        self.network_label.set_margin_end(3 if label else 0)

    def update_notifications(self, identifier: int | None) -> None:
        daemon = self.app.notification_daemon
        if daemon is None:
            return
        for child in list(self.notification_icons):
            self.notification_icons.remove(child)
        limit = self.app.config["notifications"].get("max_icons", 8)
        items = list(reversed(daemon.items.values()))
        for item in items[:limit]:
            icon = self.app._notification_image(item, 16)
            icon.set_tooltip_text(item.summary or item.app)
            self.notification_icons.append(icon)
        if len(items) > limit:
            self.notification_icons.append(self.app._label(f"+{len(items) - limit}"))

        item = daemon.items.get(identifier) if identifier is not None else None
        if item is not None and not self.app.shown and self.window.get_mapped() and self.ticker.hold_ms > 0:
            self.ticker_id = item.id
            for child in list(self.ticker_icon):
                self.ticker_icon.remove(child)
            self.ticker_icon.append(self.app._notification_image(item, 16))
            message = "\n".join(part for part in (item.summary or item.app, item.body) if part)
            self.notification_strip.set_visible_child_name("ticker")
            if not self.ticker.play(message):
                self.stop_ticker()
        elif self.ticker_id is not None and self.ticker_id not in daemon.items:
            self.stop_ticker()

    def stop_ticker(self) -> None:
        self.ticker.stop()
        self.ticker_id = None
        self.notification_strip.set_visible_child_name("icons")

    def close(self) -> None:
        self.monitor.disconnect(self.geometry_handler)
        self.app._drag_cancel(self.drag, None)
        self.app._end_input(self.drag)
        self.ticker.stop()
        if self.tray is not None:
            self.tray.disconnect(self.tray_handler)
            self.tray.stop()
        self.window.destroy()


class KitKatBar:
    def __init__(self, config: dict, config_path: Path | None = None) -> None:
        self.config = config
        self.keyboard = KeyboardChild(config_path)
        logging.getLogger(__name__).debug("constructing status bar; features=%s", config.get("features", {}))
        self.display = Gdk.Display.get_default()
        self.monitors = self.display.get_monitors()
        self.bars: dict[Gdk.Monitor, TopBar] = {}
        self.tray_host = StatusNotifierHost() if config["features"]["tray"] else None
        self.sampler = NetworkRateSampler()
        self.previous_cpu: tuple[int, int] | None = None
        self.battery_readout = None
        self.language = ""
        self.shown = False
        self.nav_shown = False
        self.volume_adjusting = False
        self.popup_timer = 0
        self.active_popup = None
        self._input_sources = {}
        self._guarded_controls = set()
        self._custom_tiles = []
        self._swipe_resets = {}
        self.audio_muted = False
        self._audio_pending = self._audio_dirty = self._brightness_pending = False
        self._audio_monitor = None
        self._audio_closed = False
        self.shade_monitor: Gdk.Monitor | None = None
        self.shade_progress = 0.0
        self.shade_geometry_timer = 0
        self.slide_timer = 0
        self.flip_timer = 0
        self.panel_height = 1
        self._panel_position = None
        self._panel_side = "center"
        self._pulling = False
        self._blank_pulling = False
        self._radio_polled_at = 0.0
        self._radio_state: dict[str, bool | None] = dict(wifi=None, bluetooth=None, airplane=None)
        self._radio_pending = set()
        self._radio_holds = []

        self.shade = Gtk.Window()
        prepare_window(self.shade, release_hidden=True)
        self.shade.set_decorated(False)
        self.shade.set_hide_on_close(True)
        self.shade.set_name("kitkat-notification-shade")
        self._layer(self.shade, GtkLayerShell.Layer.OVERLAY, exclusive=False)
        GtkLayerShell.set_anchor(self.shade, GtkLayerShell.Edge.BOTTOM, True)
        keys = Gtk.EventControllerKey()
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._shade_key)
        self.shade.add_controller(keys)
        self.shade.connect("map", lambda *_: self._place_panel())
        self._build_shade()
        self._build_navbar()
        self.shade.connect("unmap", self._stop_animations)
        options = config["notifications"]
        self.notification_daemon = (
            NotificationDaemon(self._notifications_changed, transient_timeout_ms=options["transient_timeout_ms"])
            if config["features"]["notifications"] else None
        )
        self.fs_monitor = NiriFullscreenMonitor(
            self._apply_outputs,
            self._language_readback if config["features"].get("keyboard_layout", True) else None,
        )
        self._apply_style()
        self.monitor_handler = self.monitors.connect("items-changed", self._monitors_changed)
        if config["features"].get("volume", True):
            self._watch_audio()
        self._sync_bars()
        logging.getLogger(__name__).debug("initial status refresh returned; installing refresh timer")
        self.refresh_id = GLib.timeout_add(config.get("refresh", {}).get("status_ms", 1000), self._refresh)
        self.shade_owner = serve_shade(self._toggle_shade)

    def close(self) -> None:
        GLib.source_remove(self.refresh_id)
        Gio.bus_unown_name(self.shade_owner)
        self.monitors.disconnect(self.monitor_handler)
        self._stop_audio_monitor()
        self.fs_monitor.stop()
        if self.notification_daemon is not None:
            self.notification_daemon.close()
        self.keyboard.disable()
        self.shade.set_visible(False)
        for bar in self.bars.values():
            bar.close()
        self.bars.clear()
        if self.tray_host is not None:
            self.tray_host.stop()
        self._dismiss_slider()
        self.volume_popover.unparent()
        self.brightness_popover.unparent()
        self.shade_scene.detach()
        self.shade.destroy()
        self.navbar.destroy()

    def _language_readback(self, name: str) -> None:
        self.language = "EN" if "English" in name else "GR" if "Greek" in name else ""
        for bar in self.bars.values():
            bar.set_language(self.language)

    @staticmethod
    def _layer(window: Gtk.Window, layer: GtkLayerShell.Layer, exclusive: bool) -> None:
        GtkLayerShell.init_for_window(window)
        GtkLayerShell.set_layer(window, layer)
        GtkLayerShell.set_anchor(window, GtkLayerShell.Edge.TOP, True)
        GtkLayerShell.set_anchor(window, GtkLayerShell.Edge.LEFT, True)
        GtkLayerShell.set_anchor(window, GtkLayerShell.Edge.RIGHT, True)
        GtkLayerShell.set_keyboard_mode(window, GtkLayerShell.KeyboardMode.ON_DEMAND if not exclusive else GtkLayerShell.KeyboardMode.NONE)
        if exclusive:
            GtkLayerShell.auto_exclusive_zone_enable(window)
        else:
            GtkLayerShell.set_exclusive_zone(window, -1)

    @staticmethod
    def _label(text: str, css_class: str = "") -> Gtk.Label:
        label = Gtk.Label(label=text)
        label.set_xalign(0)
        if css_class:
            label.add_css_class(css_class)
        return label

    def _build_shade(self) -> None:
        panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        panel.add_css_class("shade-panel")
        self.shade_panel = panel
        self.shade_scene = ShadeScene(panel, self._panel_rect)
        self.shade.set_child(self.shade_scene)

        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        header.add_css_class("shade-header")
        panel.append(header)
        self.time_label = self._label("", "shade-time")
        self.date_label = self._label("", "shade-date")
        header.append(self.time_label)
        self.date_label.set_hexpand(True)
        self.date_label.set_ellipsize(Pango.EllipsizeMode.END)
        header.append(self.date_label)
        self.mode_button = Gtk.Button()
        self.mode_icon = ModeIcon()
        self.mode_button.set_child(self.mode_icon)
        self._connect_action(self.mode_button, "clicked", self._flip_page)
        self.clear_button = Gtk.Button()
        self.clear_button.set_visible(False)
        clear_path = Path(__file__).parent / "assets" / "ic_notify_clear_normal.png"
        clear_image = Gtk.Image.new_from_file(str(clear_path))
        clear_image.set_pixel_size(32)
        self.clear_button.set_child(clear_image)
        self.clear_button.set_tooltip_text("Clear all notifications")
        self.clear_button.set_sensitive(False)
        self._connect_action(self.clear_button, "clicked", self._clear_notifications)
        header.append(self.clear_button)
        header.append(self.mode_button)

        self.pages = Gtk.Stack()
        self.page_frame = MotionBox(self.pages)
        self.page_frame.set_vexpand(True)
        panel.append(self.page_frame)
        self.pages.set_transition_type(Gtk.StackTransitionType.NONE)
        self.flip_active = False
        self.flip_target = "settings"
        settings_scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.pages.add_named(settings_scroll, "settings")
        tiles = Gtk.Grid(column_spacing=2, row_spacing=2, column_homogeneous=True, row_homogeneous=True,
                         margin_top=6, margin_bottom=6, margin_start=6, margin_end=6, valign=Gtk.Align.START)
        self.tiles = tiles
        settings_scroll.set_child(tiles)
        self.volume_tile = Gtk.Button(label="Volume\n—")
        self.brightness_tile = Gtk.Button(label="Brightness\n—")
        self.cpu_tile = self._label("CPU")
        self.ram_tile = self._label("RAM")
        self.vram_tile = self._label("VRAM")
        self.nav_toggle = Gtk.ToggleButton(label="Navigation\nOff")
        user = getpass.getuser()
        try:
            user = pwd.getpwnam(user).pw_gecos.partition(",")[0] or user
        except KeyError:
            pass
        self.owner_tile = self._label(user)
        self.battery_tile = self._label("Battery\n—")
        self.wifi_tile = Gtk.Button(label="Wi-Fi\n—")
        self.bluetooth_tile = Gtk.Button(label="Bluetooth\n—")
        self.airplane_tile = Gtk.Button(label="Airplane mode\n—")
        self.settings_tile = Gtk.Button(label="Settings")
        options = self.config.get("quick_settings", {})
        settings_command = options.get("settings_command", [])
        if settings_command:
            self._connect_action(self.settings_tile, "clicked", self._run_action, settings_command)
        self._radio_button(self.wifi_tile, "wifi", options.get("wifi_command", ["nm-connection-editor"]))
        self._radio_button(self.bluetooth_tile, "bluetooth", options.get("bluetooth_command", ["blueman-manager"]))
        self._connect_action(self.airplane_tile, "clicked", lambda _button: self._toggle_radio("airplane"))
        for tile in (self.wifi_tile, self.bluetooth_tile, self.airplane_tile):
            tile.set_sensitive(False)

        standard = {
            "owner": (self.owner_tile, "avatar-default-symbolic"),
            "brightness": (self.brightness_tile, "display-brightness-symbolic"),
            "settings": (self.settings_tile, "preferences-system-symbolic"),
            "wifi": (self.wifi_tile, "network-wireless-symbolic"),
            "battery": (self.battery_tile, "battery-good-symbolic"),
            "volume": (self.volume_tile, "audio-volume-high-symbolic"),

            "airplane": (self.airplane_tile, "airplane-mode-symbolic"),
            "bluetooth": (self.bluetooth_tile, "bluetooth-symbolic"),
            "navigation": (self.nav_toggle, "view-grid-symbolic"),
            "cpu": (self.cpu_tile, "utilities-system-monitor-symbolic"),
            "memory": (self.ram_tile, "drive-harddisk-symbolic"),
            "vram": (self.vram_tile, "video-display-symbolic"),
        }
        self.settings_tile.set_sensitive(bool(settings_command))
        custom = {item["name"]: item for item in options["custom"]}
        widgets = []
        for name in options["tiles"]:
            if name.startswith("custom/"):
                item = custom[name[7:]]
                button = Gtk.Button(label=item.get("label", item["name"]))
                state = dict(options=item, button=button, polled=0.0, pending=False, action_pending=False, generation=0)
                self._custom_tiles.append(state)
                self._connect_action(button, "clicked", self._custom_action, state)
                button.set_sensitive(bool(item.get("command")))
                widgets.append((button, item.get("icon", "applications-system-symbolic")))
            else:
                widgets.append(standard[name])
        for index, (tile, icon_name) in enumerate(widgets):
            content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=7)
            content.set_valign(Gtk.Align.CENTER)
            icon = Gtk.Image.new_from_icon_name(icon_name)
            icon.set_pixel_size(29)
            icon.add_css_class("tile-icon")
            content.append(icon)
            tile.tile_icon = icon
            if tile is self.battery_tile:
                self.tile_battery_icon = icon
            if isinstance(tile, Gtk.Button):
                label = self._label(tile.get_label())
                tile.set_child(content)
                tile.caption = label
                cell = tile
            else:
                label = tile
                cell = Gtk.Box()
                content.set_hexpand(True)
                cell.append(content)
            label.set_xalign(0.5)
            label.set_justify(Gtk.Justification.CENTER)
            label.set_ellipsize(Pango.EllipsizeMode.END)
            label.set_lines(2)
            content.append(label)
            cell.add_css_class("tile")
            cell.set_hexpand(True)
            tiles.attach(cell, index % 3, index // 3, 1, 1)

        self.audio_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.audio_row.append(self._label("VOL"))
        self.mute_button = Gtk.Button(label="MUTE")
        self._connect_action(self.mute_button, "clicked", self._toggle_mute)
        self.audio_row.append(self.mute_button)
        self.volume_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 1.5, 0.01)
        self._guard_control(self.volume_scale)
        step = max(1, int(self.config.get("audio", {}).get("volume_step", 5))) / 100
        self.volume_scale.set_increments(step, step * 5)
        self.volume_scale.set_draw_value(False)
        self.volume_write = self.volume_scale.connect("value-changed", self._set_volume)
        self.volume_scale.set_size_request(200, -1)
        self.volume_scale.set_hexpand(True)
        self.audio_row.append(self.volume_scale)
        self.volume_popover = self._slider_popup(self.volume_tile, self.audio_row)
        self.brightness_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 1, 100, 1)
        self._guard_control(self.brightness_scale)
        self.brightness_scale.set_draw_value(False)
        self.brightness_scale.set_size_request(260, -1)
        self.brightness_write = self.brightness_scale.connect("value-changed", self._set_brightness)
        self.brightness_popover = self._slider_popup(self.brightness_tile, self.brightness_scale)
        self._connect_action(self.nav_toggle, "clicked", self._toggle_navigation)
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.notification_cards = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.START,
                                          margin_top=6, margin_bottom=6, margin_start=6, margin_end=6)
        scroll.set_child(self.notification_cards)
        self.pages.add_named(scroll, "notifications")
        handle = Gtk.CenterBox(height_request=28)
        grip = Gtk.Box(width_request=84, height_request=4, valign=Gtk.Align.CENTER)
        grip.add_css_class("grip")
        handle.set_center_widget(grip)
        panel.append(handle)
        self.shade_drag = Gtk.GestureDrag()
        handle.add_controller(self.shade_drag)
        self.shade_drag.connect("drag-begin", self._shade_drag_begin)
        self.shade_drag.connect("drag-update", self._shade_drag_update)
        self.shade_drag.connect("drag-end", self._shade_drag_end)
        self.shade_drag.connect("cancel", self._shade_drag_cancel)
        self.blank_drag = Gtk.GestureDrag()
        self.shade.add_controller(self.blank_drag)
        self.blank_drag.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        self.blank_drag.connect("drag-begin", self._blank_begin)
        self.blank_drag.connect("drag-update", self._blank_update)
        self.blank_drag.connect("drag-end", self._blank_end)
        self.blank_drag.connect("cancel", self._blank_cancel)

    def _begin_input(self, owner, expire) -> None:
        self._end_input(owner)
        duration = self.config["shade"]["interaction_timeout_ms"]
        owner.input_deadline = time.monotonic() + duration / 1000

        def timeout():
            self._input_sources.pop(owner, None)
            owner.input_deadline = 0.0
            expire()
            return GLib.SOURCE_REMOVE

        self._input_sources[owner] = (GLib.timeout_add(duration, timeout), timeout)

    def _input_valid(self, owner) -> bool:
        if time.monotonic() < getattr(owner, "input_deadline", 0.0):
            return True
        source = self._input_sources.get(owner)
        if source is not None:
            GLib.source_remove(source[0])
            source[1]()
        return False

    def _end_input(self, owner) -> None:
        source = self._input_sources.pop(owner, None)
        if source is not None:
            GLib.source_remove(source[0])
        owner.input_deadline = 0.0

    def _expire_drag(self, gesture) -> None:
        # Invalidate first: reset() can synchronously emit cancel/end signals.
        gesture.allowed = False
        self._pull_gesture = None
        self._pulling = self._blank_pulling = self._blank_allowed = False
        gesture.reset()
        self._dismiss_slider()
        self.volume_adjusting = False
        self._stop_animations(self.shade)
        self._set_shade_progress(0)
        self.shown = False
        self.shade.set_visible(False)

    def _guard_control(self, widget) -> None:
        if widget in self._guarded_controls:
            return
        self._guarded_controls.add(widget)
        press = Gtk.GestureClick()
        press.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        press.set_button(0)
        widget.add_controller(press)
        widget.input_press = press

        def expire():
            # Insensitivity makes GTK cancel its own button/range grabs too;
            # clearing our flags alone would leave the native press alive.
            sensitive = widget.get_sensitive()
            widget.set_sensitive(False)
            widget.input_press.reset()
            hold = getattr(widget, "input_hold", None)
            if hold is not None:
                hold.did_hold = False
                hold.reset()
            widget.unset_state_flags(Gtk.StateFlags.ACTIVE | Gtk.StateFlags.PRELIGHT)
            if widget is getattr(self, "volume_scale", None):
                self.volume_adjusting = False
            if widget is getattr(self, "nav_toggle", None):
                widget.set_active(self.nav_shown)
            widget.set_sensitive(sensitive)

        def pressed(*_args):
            self._begin_input(widget, expire)
            if widget is getattr(self, "volume_scale", None):
                self.volume_adjusting = True

        def released(_press, _count, x, y):
            if isinstance(widget, NavigationButton) and not widget.contains(x, y):
                self._end_input(widget)
            if widget is getattr(self, "volume_scale", None):
                GLib.idle_add(self._clear_volume_adjusting, getattr(widget, "input_deadline", 0.0))

        press.connect("pressed", pressed)
        press.connect("released", released)

        def key(*_args):
            self._begin_input(widget, expire)
            return False

        keys = Gtk.EventControllerKey()
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", key)
        widget.add_controller(keys)
        widget.input_keys = keys
        if isinstance(widget, Gtk.Scale):
            scroll = Gtk.EventControllerScroll(flags=Gtk.EventControllerScrollFlags.BOTH_AXES)
            scroll.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
            scroll.connect("scroll", key)
            widget.add_controller(scroll)

    def _connect_action(self, widget, signal_name, callback, *args) -> None:
        self._guard_control(widget)

        def action(control, *signal_args):
            # No deadline means an accessibility/programmatic activation.
            # An expired pointer/key sequence keeps its zero deadline until
            # a genuinely new press, so a late release cannot run an action.
            if hasattr(control, "input_deadline") and not self._input_valid(control):
                if control is getattr(self, "nav_toggle", None):
                    control.set_active(self.nav_shown)
                return
            callback(control, *signal_args, *args)

        widget.connect(signal_name, action)

    def _shade_gestures(self):
        yield self.shade_drag
        yield self.blank_drag
        for bar in self.bars.values():
            yield bar.drag

    def _reset_inputs(self) -> None:
        for owner in list(self._input_sources):
            self._end_input(owner)
        self._pull_gesture = None
        self._pulling = self._blank_pulling = self._blank_allowed = False
        self.volume_adjusting = False
        for gesture in self._shade_gestures():
            gesture.allowed = False
            gesture.reset()
        for reset in list(self._swipe_resets.values()):
            reset()
        for widget in self._guarded_controls:
            widget.input_deadline = 0.0
            sensitive = widget.get_sensitive()
            widget.set_sensitive(False)
            widget.input_press.reset()
            widget.unset_state_flags(Gtk.StateFlags.ACTIVE | Gtk.StateFlags.PRELIGHT)
            widget.set_sensitive(sensitive)
        for hold in self._radio_holds:
            hold.did_hold = False
            hold.reset()

    def _refresh_custom_tiles(self, force: bool = False) -> None:
        for state in self._custom_tiles:
            item = state["options"]
            if not item.get("exec") or state["pending"]:
                continue
            if not force and time.monotonic() - state["polled"] < item.get("interval", 2):
                continue
            state["polled"] = time.monotonic()
            state["pending"] = True
            state["generation"] += 1
            generation = state["generation"]
            deadline = time.monotonic() + self.config["shade"]["interaction_timeout_ms"] / 1000

            def done(output, state=state, generation=generation, deadline=deadline):
                if state["generation"] != generation:
                    return
                state["pending"] = False
                if time.monotonic() >= deadline:
                    return
                item, button = state["options"], state["button"]
                label = item.get("label", item["name"])
                try:
                    data = json.loads(output) if output is not None and item.get("return_type") == "json" else {"text": output}
                    if not isinstance(data, dict):
                        raise ValueError("expected a JSON object")
                    text = data.get("text")
                    value = str(text).strip().splitlines()[0] if text is not None and str(text).strip() else "Unavailable"
                    value = item.get("text_map", {}).get(value, value)
                    self._caption(button, label.splitlines()[0] + "\n" + value)
                    button.set_tooltip_text(str(data.get("tooltip", item.get("tooltip", ""))))
                    (button.add_css_class if data.get("active", False) else button.remove_css_class)("tile-on")
                    button.tile_icon.set_from_icon_name(data.get("icon", item.get("icon", "applications-system-symbolic")))
                except (ValueError, TypeError, GLib.Error):
                    self._caption(button, label + "\nUnavailable")

            run_radio([str(Path(part).expanduser()) if index == 0 else part
                       for index, part in enumerate(item["exec"])], done)

    def _custom_action(self, button, state) -> None:
        command = state["options"].get("command", [])
        if not command or state["action_pending"]:
            return
        state["pending"] = True
        state["action_pending"] = True
        state["generation"] += 1
        generation = state["generation"]
        deadline = time.monotonic() + self.config["shade"]["interaction_timeout_ms"] / 1000

        def done(output):
            if state["generation"] != generation:
                return
            state["pending"] = False
            state["action_pending"] = False
            if time.monotonic() >= deadline:
                return
            button.set_tooltip_text(None if output is not None else "Command failed")
            self._refresh_custom_tiles(force=True)

        run_radio([str(Path(part).expanduser()) if index == 0 else part
                   for index, part in enumerate(command)], done)

    def _slider_popup(self, tile: Gtk.Button, control: Gtk.Widget) -> Gtk.Popover:
        popup = Gtk.Popover()
        popup.set_parent(tile)
        popup.set_position(Gtk.PositionType.BOTTOM)
        popup.add_css_class("slider-popup")
        popup.set_child(control)
        self._connect_action(tile, "clicked", self._show_slider, popup)
        return popup

    @staticmethod
    def _caption(tile: Gtk.Button, text: str) -> None:
        if hasattr(tile, "caption"):
            tile.caption.set_text(text)
            tile.update_property([Gtk.AccessibleProperty.LABEL], [text.replace("\n", ": ")])

    def _radio_button(self, button: Gtk.Button, name: str, open_command: list[str]) -> None:
        self._guard_control(button)
        button.set_tooltip_text("Tap to open settings; hold to toggle")
        hold = Gtk.GestureLongPress()
        hold.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        button.add_controller(hold)

        def tap(widget):
            if not getattr(hold, "did_hold", False) and open_command:
                self._run_action(widget, open_command)

        def pressed(gesture, _x, _y):
            if not self._input_valid(button):
                return
            gesture.did_hold = True
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)
            self._toggle_radio(name)

        hold.connect("begin", lambda gesture, _seq: setattr(gesture, "did_hold", False))
        hold.connect("pressed", pressed)
        def ended(gesture, _seq):
            deadline = getattr(button, "input_deadline", 0.0)

            def clear():
                if getattr(button, "input_deadline", 0.0) == deadline:
                    gesture.did_hold = False
                return GLib.SOURCE_REMOVE

            GLib.idle_add(clear)

        hold.connect("end", ended)
        button.input_hold = hold
        self._connect_action(button, "clicked", tap)
        self._radio_holds.append(hold)

    def _refresh_radios(self, force: bool = False) -> None:
        if not force and time.monotonic() - self._radio_polled_at < 2.5:
            return
        self._radio_polled_at = time.monotonic()
        options = self.config.get("quick_settings", {})

        def network(output):
            self._radio_pending.discard("network")
            wifi, airplane = network_radio_states(output or "")
            self._set_radio_state("wifi", self.wifi_tile, "Wi-Fi", wifi)
            self._set_radio_state("airplane", self.airplane_tile, "Airplane mode", airplane)

        def bluetooth(output):
            self._radio_pending.discard("bluetooth-query")
            self._set_radio_state("bluetooth", self.bluetooth_tile, "Bluetooth", bluetooth_state(output or ""))

        if {"wifi", "airplane"}.intersection(options["tiles"]) and "network" not in self._radio_pending:
            self._radio_pending.add("network")
            run_radio(NETWORK_QUERY, network)
        if "bluetooth" in options["tiles"] and "bluetooth-query" not in self._radio_pending:
            self._radio_pending.add("bluetooth-query")
            run_radio(BLUETOOTH_QUERY, bluetooth)

    def _set_radio_state(self, name: str, tile: Gtk.Button, label: str, enabled: bool | None) -> None:
        self._radio_state[name] = enabled
        tile.set_sensitive(enabled is not None)
        self._caption(tile, f"{label}\n" + ("On" if enabled else "Off" if enabled is False else "Unavailable"))
        (tile.add_css_class if enabled else tile.remove_css_class)("tile-on")

    def _toggle_radio(self, name: str) -> None:
        current = self._radio_state[name]
        token = f"toggle-{name}"
        if current is None or token in self._radio_pending:
            return
        command = {
            "wifi": ("nmcli", "radio", "wifi"),
            "bluetooth": ("bluetoothctl", "power"),
            "airplane": ("nmcli", "radio", "all"),
        }[name]
        desired = current if name == "airplane" else not current
        self._radio_pending.add(token)

        def done(output):
            self._radio_pending.discard(token)
            if output is None:
                getattr(self, f"{name}_tile").set_tooltip_text("Could not change radio state")
            self._refresh_radios(force=True)

        run_radio((*command, "on" if desired else "off"), done)

    def _notification_image(self, item: Notification, size: int, *, prefer_image: bool = False) -> Gtk.Image:
        theme = Gtk.IconTheme.get_for_display(self.display)
        for icon in notification_gicons(item, prefer_image=prefer_image):
            if isinstance(icon, Gio.FileIcon):
                path = icon.get_file().get_path()
                try:
                    if path is not None and Path(path).is_file():
                        pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(path, size, size, True)
                        image = Gtk.Image.new_from_paintable(Gdk.Texture.new_for_pixbuf(pixbuf))
                        image.set_pixel_size(size)
                        return image
                except (GLib.Error, OSError):
                    continue
            elif theme.has_gicon(icon):
                image = Gtk.Image.new_from_gicon(icon)
                image.set_pixel_size(size)
                return image
        image = Gtk.Image.new_from_icon_name("dialog-information-symbolic")
        image.set_pixel_size(size)
        return image

    def _clear_notifications(self, _button: Gtk.Button) -> None:
        daemon = self.notification_daemon
        if daemon is not None:
            self._hide_shade()
            daemon.dismiss_all()

    def _remove_notification(self, row) -> None:
        if row.get_parent() is not self.notification_cards:
            return
        target = row.get_child()
        gesture = target.swipe_gesture
        self._swipe_resets.pop(gesture)()
        for handler in gesture.swipe_handlers:
            gesture.disconnect(handler)
        target.remove_controller(gesture)
        for control in row.controls:
            self._end_input(control)
            self._guarded_controls.discard(control)
            control.remove_controller(control.input_press)
            control.remove_controller(control.input_keys)
            del control.input_press, control.input_keys
        self.notification_cards.remove(row)

    def _notification_revealed(self, row: Gtk.Revealer, _property) -> None:
        if row.closing and not row.get_child_revealed():
            self._remove_notification(row)

    def _notification_swipe(self, target: MotionBox, card: Gtk.Widget, identifier: int) -> None:
        gesture = Gtk.GestureDrag()
        target.add_controller(gesture)
        gesture.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        gesture.allowed = False
        gesture.claimed = False
        gesture.animation = 0
        gesture.dismissing = False

        def set_offset(dx: float) -> None:
            target.offset = dx
            target.queue_draw()

        def animate(end_x: float, dismiss: bool) -> None:
            if gesture.animation:
                target.remove_tick_callback(gesture.animation)
                gesture.animation = 0
            gesture.dismissing = dismiss
            start_x = target.offset
            start = time.monotonic()
            duration = max(0, self.config.get("notifications", {}).get("dismiss_animation_ms", 200)) / 1000

            def step(*_args):
                if dismiss and not self._input_valid(gesture):
                    return GLib.SOURCE_REMOVE
                progress = min(1.0, (time.monotonic() - start) / duration) if duration else 1.0
                set_offset(start_x + (end_x - start_x) * (1 - (1 - progress) ** 3))
                if progress < 1:
                    return GLib.SOURCE_CONTINUE
                gesture.animation = 0
                if dismiss and self.notification_daemon is not None:
                    card.set_opacity(0)
                    set_offset(0)
                    def commit():
                        daemon = self.notification_daemon
                        if daemon is not None and gesture.dismissing and self._input_valid(gesture) and self.shown:
                            daemon.dismiss(identifier)
                        self._end_input(gesture)
                        return GLib.SOURCE_REMOVE

                    GLib.idle_add(commit)
                else:
                    self._end_input(gesture)
                return GLib.SOURCE_REMOVE

            if duration:
                gesture.animation = target.add_tick_callback(step)
            else:
                step()

        def begin(drag, _x, _y):
            logging.getLogger(__name__).debug("notification %s swipe begin", identifier)
            if drag.dismissing:
                drag.allowed = False
                drag.set_state(Gtk.EventSequenceState.DENIED)
                return
            if drag.animation:
                target.remove_tick_callback(drag.animation)
                drag.animation = 0
            drag.start_offset = target.offset
            drag.allowed = True
            drag.claimed = False
            self._begin_input(drag, reset)

        def update(drag, x, y):
            if not drag.allowed or not self._input_valid(drag):
                return
            if drag.claimed:
                set_offset(drag.start_offset + x)
                return
            threshold = self.config.get("shade", {}).get("swipe_threshold", 12)
            if abs(x) > threshold and abs(x) > abs(y):
                drag.claimed = True
                drag.set_state(Gtk.EventSequenceState.CLAIMED)
                set_offset(drag.start_offset + x)
            elif abs(y) > threshold and abs(y) > abs(x):
                drag.allowed = False
                drag.set_state(Gtk.EventSequenceState.DENIED)

        def end(drag, x, _y):
            daemon = self.notification_daemon
            logging.getLogger(__name__).debug("notification %s swipe end x=%.1f allowed=%s claimed=%s", identifier, x, drag.allowed, drag.claimed)
            if drag.allowed and self._input_valid(drag) and drag.claimed:
                distance = drag.start_offset + x
                commit = daemon is not None and abs(distance) >= self.config.get("shade", {}).get("commit_distance", 36)
                end_x = math.copysign(target.get_allocated_width(), distance) if commit else 0
                animate(end_x, commit)
            drag.allowed = False
            drag.claimed = False

        def cancel(drag, _sequence):
            self._end_input(drag)
            if drag.allowed and drag.claimed:
                animate(0, False)
            drag.allowed = False
            drag.claimed = False

        def reset():
            gesture.allowed = gesture.claimed = False
            self._end_input(gesture)
            if gesture.animation:
                target.remove_tick_callback(gesture.animation)
                gesture.animation = 0
            gesture.dismissing = False
            set_offset(0)
            card.set_opacity(1)
            gesture.reset()

        self._swipe_resets[gesture] = reset
        gesture.swipe_handlers = (
            gesture.connect("drag-begin", begin),
            gesture.connect("drag-update", update),
            gesture.connect("drag-end", end),
            gesture.connect("cancel", cancel),
        )
        target.swipe_gesture = gesture

    def _log_notification_layout(self, label: str) -> bool:
        rows = [(row.notification.id, row.get_allocation().y, row.get_allocated_height(),
                 row.closing, row.get_mapped()) for row in self.notification_cards]
        logging.getLogger(__name__).debug("notification layout %s: %s", label, rows)
        return GLib.SOURCE_REMOVE

    def _update_clear_button(self) -> None:
        daemon = self.notification_daemon
        has_items = daemon is not None and bool(daemon.items)
        self.clear_button.set_sensitive(has_items)
        self.clear_button.set_visible(has_items and self.pages.get_visible_child_name() == "notifications")

    def _notifications_changed(self, identifier: int | None) -> None:
        daemon = self.notification_daemon
        if daemon is None:
            return
        self._update_clear_button()
        for bar in self.bars.values():
            bar.update_notifications(identifier)
        items = list(reversed(daemon.items.values()))
        cards = {card.notification.id: card for card in self.notification_cards
                 if not card.closing}
        for identifier_, card in list(cards.items()):
            if daemon.items.get(identifier_) != card.notification:
                if identifier_ not in daemon.items and self.shown and card.get_mapped():
                    card.closing = True
                    if logging.getLogger(__name__).isEnabledFor(logging.DEBUG):
                        self._log_notification_layout("before dismiss")
                        GLib.timeout_add(100, self._log_notification_layout, "100ms after dismiss")
                        GLib.timeout_add(400, self._log_notification_layout, "400ms after dismiss")
                    card.set_sensitive(False)
                    card.set_reveal_child(False)
                    if card.get_parent() is not None and not card.get_child_revealed():
                        self._remove_notification(card)
                else:
                    self._remove_notification(card)
                del cards[identifier_]
        previous = None
        for item in items:
            if item.id in cards:
                previous = cards[item.id]
                continue
            row = Gtk.Revealer()
            row.controls = []
            row.notification = item
            row.closing = False
            row.set_transition_type(Gtk.RevealerTransitionType.SLIDE_UP)
            row.set_transition_duration(max(0, self.config.get("notifications", {}).get("dismiss_animation_ms", 200)))
            row.connect("notify::child-revealed", self._notification_revealed)
            card = Gtk.Box(spacing=8)
            card.set_margin_bottom(3)
            touch_area = MotionBox(card)
            row.set_child(touch_area)
            card.add_css_class("shade-row")
            card.append(self._notification_image(item, 36, prefer_image=True))
            text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
            title = self._label(item.summary or item.app, "notification-title")
            title.set_ellipsize(Pango.EllipsizeMode.END)
            text.append(title)
            if item.body:
                body = self._label(item.body, "notification-body")
                body.set_wrap(True)
                body.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
                body.set_max_width_chars(72)
                text.append(body)
            if item.actions:
                actions = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE)
                for key, label in item.actions:
                    button = Gtk.Button(label=label[:64] or item.app)
                    self._connect_action(button, "clicked", lambda _button, i=item.id, k=key: daemon.invoke(i, k))
                    row.controls.append(button)
                    actions.append(button)
                text.append(actions)
            card.append(text)
            dismiss = Gtk.Button(label="×")
            dismiss.set_tooltip_text("Dismiss notification")
            dismiss.set_valign(Gtk.Align.START)
            self._connect_action(dismiss, "clicked", lambda _button, i=item.id: daemon.dismiss(i))
            row.controls.append(dismiss)
            stamp = self._label(item.received.strftime("%H:%M"), "notification-body")
            stamp.set_valign(Gtk.Align.START)
            card.append(stamp)
            card.append(dismiss)
            self._notification_swipe(touch_area, card, item.id)
            self.notification_cards.insert_child_after(row, previous)
            previous = row
            row.set_reveal_child(True)

    def _show_slider(self, _tile: Gtk.Button, popup: Gtk.Popover) -> None:
        self._dismiss_slider()
        self._refresh()
        if not _tile.get_sensitive():
            return
        self.active_popup = popup
        popup.popup()
        self._reset_slider_timer()

    def _reset_slider_timer(self) -> None:
        if self.popup_timer:
            GLib.source_remove(self.popup_timer)
        interval = self.config.get("shade", {}).get("slider_timeout_ms", 3500)
        self.popup_timer = GLib.timeout_add(interval, self._slider_timeout)

    def _slider_timeout(self) -> bool:
        self.popup_timer = 0
        self._dismiss_slider()
        return GLib.SOURCE_REMOVE

    def _dismiss_slider(self) -> None:
        self.volume_adjusting = False
        if self.popup_timer:
            GLib.source_remove(self.popup_timer)
            self.popup_timer = 0
        if self.active_popup is not None:
            popup, self.active_popup = self.active_popup, None
            popup.popdown()

    def _set_brightness(self, scale: Gtk.Scale) -> None:
        if self.active_popup is not self.brightness_popover:
            return
        if hasattr(scale, "input_deadline") and not self._input_valid(scale):
            return
        value = round(scale.get_value())
        output = _run(["brightnessctl", "--class=backlight", "--machine-readable", "set", f"{value}%"])
        self._caption(self.brightness_tile, f"Brightness\n{value}%" if output else "Brightness\nUnavailable")
        self.brightness_tile.set_tooltip_text(None if output else "Could not set the backlight")
        self._reset_slider_timer()

    def _build_navbar(self) -> None:
        options = self.config.get("navigation", {})
        self.navbar = Gtk.Window()
        prepare_window(self.navbar, release_hidden=True)
        self.navbar.set_decorated(False)
        self.navbar.set_name("kitkat-nav-bar")
        self.navbar.connect("realize", self._navbar_realized)
        self.navbar.connect("map", self.keyboard.enable)
        self.navbar.connect("unmap", self.keyboard.disable)
        GtkLayerShell.init_for_window(self.navbar)
        GtkLayerShell.set_layer(self.navbar, GtkLayerShell.Layer.OVERLAY)
        GtkLayerShell.set_keyboard_mode(self.navbar, GtkLayerShell.KeyboardMode.NONE)
        for edge in (GtkLayerShell.Edge.BOTTOM, GtkLayerShell.Edge.LEFT, GtkLayerShell.Edge.RIGHT):
            GtkLayerShell.set_anchor(self.navbar, edge, True)
        # Fractional output scaling can leave the logical bottom edge a
        # physical pixel short. Bleed one logical pixel past that edge.
        # The compositor subtracts the bottom margin from the auto zone,
        # keeping the reserved height and the buttons in their original place.
        edge_bleed = 1
        GtkLayerShell.set_margin(self.navbar, GtkLayerShell.Edge.BOTTOM, -edge_bleed)
        GtkLayerShell.auto_exclusive_zone_enable(self.navbar)
        self.navbar_row = Gtk.Box()
        self.navbar_row.set_margin_bottom(edge_bleed)
        self.navbar.set_child(self.navbar_row)
        self.navbar.set_size_request(-1, options.get("height", 44) + edge_bleed)
        self._populate_navigation()

    def _populate_navigation(self) -> None:
        options = self.config["navigation"]
        items = []
        if menu_command := options["menu_command"]:
            items.append({"label": "○", "command": menu_command, "tooltip": "Open menu"})
        keyboard = {"label": "⌨", "tooltip": "Toggle keyboard"}
        items.append(keyboard)
        items.extend(options.get("buttons", []))
        for item in items:
            command = item.get("command", [])
            if item is keyboard:
                command = None
            elif not isinstance(command, list) or not command or not all(isinstance(part, str) for part in command):
                continue
            else:
                command = [os.path.expanduser(command[0]), *command[1:]]
            button = NavigationButton(str(item.get("label", "?")), options["tap_animation_ms"])
            button.set_tooltip_text(str(item.get("tooltip", " ".join(command or []))))

            def clicked(button, command=command):
                button.animate()
                if command is None:
                    self.keyboard.toggle()
                else:
                    self._run_action(button, command)
                button.unset_state_flags(Gtk.StateFlags.ACTIVE | Gtk.StateFlags.PRELIGHT)

            self._connect_action(button, "clicked", clicked)
            self.navbar_row.append(button)

    def _apply_style(self) -> None:
        bar = self.config.get("bar", {})
        shade = self.config.get("shade", {})
        css = f"""
        window#kitkat-status-bar, window#kitkat-nav-bar, window#kitkat-notification-shade {{
            border: 0; border-radius: 0; box-shadow: none;
        }}
        window#kitkat-status-bar {{ background: {bar.get('background', '#000000')}; color: {bar.get('foreground', '#f5f5f5')}; }}
        window#kitkat-status-bar.empty-workspace {{ background: alpha({bar.get('background', '#000000')}, {bar.get('empty_opacity', 0.5)}); }}
        window#kitkat-notification-shade {{ background: transparent; color: #f5f5f5; }}
        #kitkat-notification-shade .grip {{ background: #9e9e9e; border-radius: 2px; }}
        #kitkat-notification-shade .shade-scrim {{ background: rgba(0, 0, 0, 0.62); }}
        #kitkat-notification-shade .shade-panel {{ background: {shade.get('background', '#121212')}; }}
        #kitkat-status-bar label, #kitkat-status-bar .ticker-text {{ color: {bar.get('foreground', '#f5f5f5')}; font-family: {bar.get('font', 'Roboto')}, sans-serif; font-size: {bar.get('font_size', 11)}px; }}
        #kitkat-status-bar button, #kitkat-notification-shade .shade-header button {{
            background: none; box-shadow: none; border: 0; border-radius: 0;
            padding: 0; margin: 0; min-height: 0; min-width: 16px; color: #fff;
        }}
        #kitkat-status-bar button:hover, #kitkat-notification-shade .shade-header button:hover {{ background: #303030; }}
        popover.tray-menu > contents {{ background: #262626; color: #f5f5f5; padding: 4px; border-radius: 2px; }}
        popover.tray-menu separator {{ background: #444; min-height: 1px; margin: 3px 4px; }}
        #kitkat-status-bar .kitkat-separator {{ background: transparent; color: transparent; margin: 0 3px; min-height: 8px; }}
        #kitkat-notification-shade label {{ color: #f5f5f5; font-family: {bar.get('font', 'Roboto')}, sans-serif; font-size: 12px; }}
        #kitkat-notification-shade .shade-header {{ background: #080808; padding: 5px 8px 5px 12px; border-bottom: 1px solid #353535; }}
        #kitkat-notification-shade .shade-time {{ font-size: 31px; font-weight: 300; }}
        #kitkat-notification-shade .shade-date {{ font-size: 11px; color: #cecece; }}
        #kitkat-notification-shade .tile {{ background: #181818; border: 0; border-radius: 0; box-shadow: none; min-height: 110px; padding: 6px; }}
        #kitkat-notification-shade .tile label {{ font-size: 11px; }}
        #kitkat-notification-shade .tile .tile-icon {{ color: #bfbfbf; }}
        #kitkat-notification-shade .tile-on .tile-icon, #kitkat-notification-shade .tile:checked .tile-icon {{ color: {bar.get('accent', '#33b5e5')}; }}
        #kitkat-notification-shade button.tile:hover, #kitkat-notification-shade button.tile:checked {{ background: #2a2a2a; }}
        popover.slider-popup > contents {{ background: #3b3b3b; color: #fff; padding: 8px; border: 1px solid #222; border-radius: 2px; }}
        popover.slider-popup scale trough {{ background: #6a6a6a; min-height: 3px; }}
        popover.slider-popup scale highlight {{ background: {bar.get('accent', '#33b5e5')}; }}
        #kitkat-notification-shade .shade-row {{ background: #202020; padding: 6px 8px; }}
        #kitkat-notification-shade .notification-title {{ font-weight: bold; }}
        #kitkat-notification-shade .notification-body {{ color: #bcbcbc; }}
        #kitkat-notification-shade button {{ background: #282828; color: #f5f5f5; border: 1px solid #424242; border-radius: 0; padding: 2px 6px; min-height: 20px; }}
        #kitkat-notification-shade button:checked {{ background: #404040; }}
        #kitkat-notification-shade scale trough {{ background: #50565e; min-height: 3px; }}
        #kitkat-notification-shade scale highlight {{ background: {bar.get('accent', '#33b5e5')}; }}
        """
        # KitKat-style bottom navigation bar
        css += f"""
        #kitkat-nav-bar {{ background: #000; }}
        #kitkat-nav-bar.empty-workspace {{ background: alpha(#000, {bar.get('empty_opacity', 0.5)}); }}
        #kitkat-nav-bar label {{ color: #f5f5f5; font-family: {bar.get('font', 'Roboto')}, sans-serif; font-size: 15px; }}
        #kitkat-nav-bar button {{ background: none; border: 0; box-shadow: none; border-radius: 0; min-width: 56px; padding: 0; }}
        #kitkat-nav-bar .nav-tap {{ background: #fff; border-radius: 50%; }}
        #kitkat-nav-bar button:focus, #kitkat-nav-bar button:active, #kitkat-nav-bar button:checked, #kitkat-nav-bar button:hover {{ background: none; box-shadow: none; }}
        """
        provider = Gtk.CssProvider()
        provider.load_from_string(css)
        Gtk.StyleContext.add_provider_for_display(self.display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    def _refresh(self) -> bool:
        logger = logging.getLogger(__name__)
        logger.debug("status refresh started (shade_shown=%s)", self.shown)
        now = datetime.now()
        clock = now.strftime("%H:%M")
        if self.shown:
            self.time_label.set_text(clock)
            self.date_label.set_text(now.strftime("%A\n%d %B %Y").upper())
        features = self.config.get("features", {})
        selected = self.config["quick_settings"]["tiles"]
        network = ""
        if features.get("network_speed", True):
            interface, down, up = _network_bytes()
            rates = self.sampler.update(down, up, time.monotonic(), interface)
            if max(rates) >= features.get("network_idle_bps", 1024):
                network = format_rate(*rates)
        settings = self.shown and self.pages.get_visible_child_name() == "settings"
        if ((features.get("volume", True) and self._audio_monitor is None)
                or (settings and "volume" in selected)):
            self._refresh_audio()
        battery = _battery_state() if features.get("battery", True) or (settings and "battery" in selected) else None
        for bar in self.bars.values():
            bar.clock_label.set_text(clock)
            bar.network_label.set_visible(bool(network))
            if network:
                bar.network_label.set_text(network)
            bar.battery_icon.set_visible(battery is not None and features.get("battery", True))
        if battery is not None and battery != self.battery_readout:
            level, charging = battery
            texture = Gdk.Texture.new_for_pixbuf(_battery_pixbuf(level, charging))
            tooltip = f"{level}%" + (" · Charging" if charging else "")
            for bar in self.bars.values():
                bar.battery_icon.set_from_paintable(texture)
                bar.battery_icon.set_tooltip_text(tooltip)
        self.battery_readout = battery
        if not settings:
            self.previous_cpu = None
            return True
        self.battery_tile.set_text(f"Battery\n{battery[0]}%" if battery else "Battery\nUnavailable")
        if hasattr(self, "tile_battery_icon"):
            level = battery[0] if battery else 0
            name = "full" if level >= 95 else "good" if level >= 50 else "low" if level >= 15 else "empty"
            suffix = "-charging" if battery and battery[1] else ""
            self.tile_battery_icon.set_from_icon_name(f"battery-{name}{suffix}-symbolic")

        if "cpu" in selected:
            cpu = self._cpu_percent()
            self.cpu_tile.set_text(f"CPU\n{cpu}%" if cpu is not None else "CPU\n…")
        if "memory" in selected:
            self.ram_tile.set_text(_memory_text().replace("RAM  ", "RAM\n", 1))
        if "vram" in selected:
            self.vram_tile.set_text(self._vram_text().replace("VRAM ", "VRAM\n", 1))
        self._refresh_radios()
        self._refresh_custom_tiles()
        if "brightness" in selected and not self._brightness_pending:
            self._brightness_pending = True
            run_radio(("brightnessctl", "--class=backlight", "--machine-readable"), self._brightness_readback)
        return True

    def _brightness_readback(self, output: str | None) -> None:
        self._brightness_pending = False
        if not self.shown or self.pages.get_visible_child_name() != "settings":
            return
        match = re.search(r"^.+,backlight,\d+,(\d+)%,\d+$", output or "", re.MULTILINE)
        brightness = int(match.group(1)) if match else None
        self.brightness_tile.set_sensitive(brightness is not None)
        if brightness is not None and not self.brightness_popover.get_visible():
            with self.brightness_scale.handler_block(self.brightness_write):
                self.brightness_scale.set_value(brightness)
            self._caption(self.brightness_tile, f"Brightness\n{brightness}%")

    def _cpu_percent(self) -> int | None:
        try:
            with Path("/proc/stat").open(encoding="ascii") as stats:
                values = [int(value) for value in stats.readline().split()[1:]]
            idle = values[3] + values[4]
            total = sum(values)
            previous = self.previous_cpu
            self.previous_cpu = (total, idle)
            if previous is None:
                return None
            dt, di = total - previous[0], idle - previous[1]
            return round(100 * (dt - di) / dt) if dt > 0 else 0
        except (OSError, ValueError, IndexError):
            return 0

    @staticmethod
    def _vram_text() -> str:
        for card in Path("/sys/class/drm").glob("card[0-9]/device"):
            try:
                used = int((card / "mem_info_vram_used").read_text(encoding="ascii"))
                total = int((card / "mem_info_vram_total").read_text(encoding="ascii"))
                if total:
                    return f"VRAM {used * 100 // total}%"
            except (OSError, ValueError):
                continue
        return "VRAM n/a"

    def _watch_audio(self) -> None:
        # Use Pulse events only as wakeups; wpctl remains the source of truth.
        launcher = Gio.SubprocessLauncher.new(Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_SILENCE)
        launcher.setenv("LC_ALL", "C", True)
        try:
            self._audio_monitor = launcher.spawnv(("pactl", "subscribe"))
        except GLib.Error:
            return  # Fall back to the status timer on PipeWire-only systems.
        stream = Gio.DataInputStream.new(self._audio_monitor.get_stdout_pipe())
        stream.read_line_async(GLib.PRIORITY_DEFAULT, None, self._audio_event)
        self._refresh_audio()

    def _audio_event(self, stream, result) -> None:
        try:
            line, _ = stream.read_line_finish_utf8(result)
        except GLib.Error:
            line = None
        if self._audio_closed:
            return
        if not line:
            self._audio_monitor.force_exit()
            self._audio_monitor = None
            return
        stream.read_line_async(GLib.PRIORITY_DEFAULT, None, self._audio_event)
        if " on sink " in line or " on server " in line:
            self._refresh_audio(changed=True)

    def _stop_audio_monitor(self) -> None:
        self._audio_closed = True
        if self._audio_monitor is not None:
            self._audio_monitor.force_exit()
            self._audio_monitor = None

    def _refresh_audio(self, changed: bool = False) -> None:
        if self._audio_pending:
            self._audio_dirty |= changed
            return
        self._audio_pending = True
        run_radio(("wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@"), self._audio_readback)

    def _audio_readback(self, output: str | None) -> None:
        self._audio_pending = False
        if self._audio_closed:
            return
        if self._audio_dirty:
            self._audio_dirty = False
            self._refresh_audio()
            return
        match = re.search(r"Volume:\s*(\d+(?:\.\d+)?)", output or "")
        self.audio_muted = match is not None and "[MUTED]" in output
        for bar in self.bars.values():
            bar.mute_icon.set_visible(self.audio_muted and self.config["features"].get("volume", True))
        if (not self.shown or self.pages.get_visible_child_name() != "settings"
                or "volume" not in self.config["quick_settings"]["tiles"]):
            return
        for tile in (self.volume_tile, self.mute_button):
            tile.set_sensitive(match is not None)
        if match is None:
            self._caption(self.volume_tile, "Volume\nUnavailable")
            return
        volume = min(1.5, float(match.group(1)))
        if should_sync_volume_readback(volume, self.volume_adjusting):
            with self.volume_scale.handler_block(self.volume_write):
                self.volume_scale.set_value(volume)
        self._caption(self.volume_tile, "Volume\nMuted" if self.audio_muted else f"Volume\n{volume:.0%}")

        self.mute_button.set_label("UNMUTE" if self.audio_muted else "MUTE")

        if hasattr(self.volume_tile, "tile_icon"):
            self.volume_tile.tile_icon.set_from_icon_name(
                "audio-volume-muted-symbolic" if self.audio_muted else "audio-volume-high-symbolic")

    def _clear_volume_adjusting(self, deadline: float) -> bool:
        if getattr(self.volume_scale, "input_deadline", 0.0) == deadline:
            self.volume_adjusting = False
        return GLib.SOURCE_REMOVE

    def _set_volume(self, scale: Gtk.Scale) -> None:
        if self.active_popup is not self.volume_popover:
            return
        if hasattr(scale, "input_deadline") and not self._input_valid(scale):
            return
        value = f"{scale.get_value():.2f}"
        _run(["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", value])
        self._caption(self.volume_tile, "Volume\nMuted" if self.audio_muted else f"Volume\n{scale.get_value():.0%}")
        self._reset_slider_timer()

    def _toggle_mute(self, _button: Gtk.Button) -> None:
        _run(["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "toggle"])
        self._refresh_audio(changed=True)
        if self.active_popup is not None:
            self._reset_slider_timer()

    @staticmethod
    def _run_action(_button: Gtk.Button, command: list[str]) -> None:
        try:
            subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError:
            pass

    def _toggle_navigation(self, button: Gtk.ToggleButton) -> None:
        self.nav_shown = button.get_active()
        self.navbar.set_visible(self.nav_shown)
        self._caption(button, "Navigation\nOn" if self.nav_shown else "Navigation\nOff")

    def _edge_drag(self, window: Gtk.Window) -> Gtk.GestureDrag:
        gesture = Gtk.GestureDrag()
        window.add_controller(gesture)
        gesture.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        gesture.connect("drag-begin", self._drag_begin)
        gesture.connect("drag-update", self._drag_update)
        gesture.connect("drag-end", self._drag_end)
        gesture.connect("cancel", self._drag_cancel)
        return gesture

    def _drag_begin(self, gesture: Gtk.GestureDrag, x: float, _y: float) -> None:
        gesture.allowed = False
        self._end_input(gesture)
        if self.shown:
            return
        previous = getattr(self, "_pull_gesture", None)
        if previous is not None and previous is not gesture:
            previous.allowed = False
            self._end_input(previous)
            previous.reset()
        gesture.allowed = True
        self._begin_input(gesture, lambda: self._expire_drag(gesture))
        self._pull_gesture = gesture
        width = gesture.get_widget().get_allocated_width()
        self._pull_page = "settings" if x >= width / 2 else "notifications"
        self._pending_side = "left" if x < width / 3 else "center" if x < 2 * width / 3 else "right"

    def _drag_update(self, gesture: Gtk.GestureDrag, offset_x: float, offset_y: float) -> None:
        if (getattr(self, "_pull_gesture", None) is not gesture
                or not gesture.allowed or not self._input_valid(gesture)):
            return
        threshold = self.config.get("shade", {}).get("swipe_threshold", 12)
        if not self._pulling:
            if self.shown or offset_y <= abs(offset_x) or not is_pull_down(offset_y, threshold):
                return
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)
            self._pulling = True
            self._show_shade(self._pull_page, animate=False, side=self._pending_side,
                             monitor=GtkLayerShell.get_monitor(gesture.get_widget()))
        self._set_shade_progress(offset_y / self.panel_height)

    def _drag_end(self, gesture: Gtk.GestureDrag, x: float, y: float) -> None:
        if getattr(self, "_pull_gesture", None) is not gesture:
            return
        valid = gesture.allowed and self._input_valid(gesture)
        pulling = self._pulling
        gesture.allowed = False
        self._pull_gesture = None
        self._pulling = False
        options = self.config.get("shade", {})
        commit = y >= options.get("commit_distance", 36)
        if valid and pulling:
            self._slide_to(1 if commit else 0)
        elif (valid and not self.shown and commit and y > abs(x)
              and is_pull_down(y, options.get("swipe_threshold", 12))):
            # The release may be the first sample past the threshold.
            self._show_shade(self._pull_page, side=self._pending_side,
                             monitor=GtkLayerShell.get_monitor(gesture.get_widget()))
        else:
            self._end_input(gesture)

    def _drag_cancel(self, gesture: Gtk.GestureDrag, _sequence) -> None:
        if getattr(self, "_pull_gesture", None) is gesture:
            pulling = self._pulling
            gesture.allowed = False
            self._end_input(gesture)
            self._pull_gesture = None
            self._pulling = False
            if pulling:
                self._hide_shade()

    def _cancel_geometry_check(self) -> None:
        if self.shade_geometry_timer:
            GLib.source_remove(self.shade_geometry_timer)
            self.shade_geometry_timer = 0

    def _check_shade_geometry(self) -> bool:
        self.shade_geometry_timer = 0
        if self.shown and self.shade.get_mapped():
            allocation = self.shade.get_allocation()
            if allocation.width < 100 or allocation.height < 100:
                logging.getLogger(__name__).warning(
                    "Closing stuck shade: mapped allocation still %dx%d",
                    allocation.width, allocation.height)
                # Recovery must not depend on getting another frame callback.
                self.shade.set_visible(False)
        return GLib.SOURCE_REMOVE

    def _place_panel(self) -> None:
        if self.shade.get_mapped():
            self._panel_rect(self.shade_scene.get_width(), self.shade_scene.get_height())
        else:
            self._panel_rect(0, 0)
        self.shade_scene.queue_allocate()

    def _panel_rect(self, geom_w: int, geom_h: int) -> tuple[int, int, int, int]:
        if geom_w >= 100 and geom_h >= 100:
            self._cancel_geometry_check()
        else:
            # GTK can map a 200x1 placeholder. Don't size the panel from it
            # or let repeated drag updates postpone recovery indefinitely.
            if self.shade.get_mapped() and self.shown and not self.shade_geometry_timer:
                delay = self.config.get("refresh", {}).get("status_ms", 1000)
                self.shade_geometry_timer = GLib.timeout_add(delay, self._check_shade_geometry)
            monitor = self.shade_monitor
            if monitor is None and self.shade.get_mapped():
                monitor = self.display.get_monitor_at_surface(self.shade.get_surface())
            for candidate in (monitor, *self.monitors):
                if candidate is not None:
                    geom = candidate.get_geometry()
                    if min(geom.width, geom.height) >= 100:
                        geom_w, geom_h = geom.width, geom.height
                        break
            else:
                return self._panel_position or (0, 0, 1, 1)
        options = self.config.get("shade", {})
        landscape = geom_w > geom_h
        width = min(geom_w, options.get("panel_width", 438)) if landscape else geom_w
        self.panel_height = min(geom_h, options.get("panel_height", 620)) if landscape else geom_h
        side = self._panel_side
        if landscape and geom_w > width + 24:
            x = {"left": 12, "center": (geom_w - width) // 2, "right": geom_w - width - 12}[side]
        else:
            x = 0
        y = round((self.shade_progress - 1) * self.panel_height)
        self._panel_position = (x, y, width, self.panel_height)
        return self._panel_position

    def _sync_bars(self) -> None:
        monitors = list(self.monitors)
        # Layer shell can clear its requested monitor on invalidation before
        # the list changes. Don't let a pull migrate to an unrelated output.
        if not monitors or (self.shade_monitor is not None and self.shade_monitor not in monitors):
            self.shade.set_visible(False)
            self.shade_monitor = None
            GtkLayerShell.set_monitor(self.shade, None)
        for monitor in self.bars.keys() - set(monitors):
            self.bars.pop(monitor).close()
        for monitor in monitors:
            if monitor not in self.bars:
                self.bars[monitor] = TopBar(self, monitor)
                # Populate new icons even if the battery level hasn't changed.
                self.battery_readout = None
        self._refresh()
        self._apply_outputs()

    def _monitors_changed(self, *_args) -> None:
        self._sync_bars()
        self._monitor_resized()

    def _monitor_resized(self, *_args) -> None:
        self.fs_monitor.refresh_outputs()
        if self.shade.get_mapped():
            self._place_panel()

    def _output_name(self, monitor: Gdk.Monitor) -> str | None:
        geometries = self.fs_monitor.output_geometries
        connector = monitor.get_connector()
        if connector in geometries:
            return connector
        # Fractional scaling can round the logical size differently in GDK.
        geometry = monitor.get_geometry()
        rect = (geometry.x, geometry.y, geometry.width, geometry.height)
        matches = [name for name, value in geometries.items()
                   if all(abs(a - b) <= 1 for a, b in zip(value, rect))]
        exact = next((name for name in matches if geometries[name] == rect), None)
        return exact if exact is not None else matches[0] if len(matches) == 1 else None

    def _set_empty_workspace(self, window: Gtk.Window, output: str | None) -> None:
        if output in self.fs_monitor.empty_outputs:
            window.add_css_class("empty-workspace")
        else:
            window.remove_css_class("empty-workspace")

    def _navbar_realized(self, window: Gtk.Window) -> None:
        # The single navigation bar is placed by the compositor, not pinned.
        window.get_surface().connect("enter-monitor", self._navbar_entered)

    def _navbar_entered(self, _surface, monitor: Gdk.Monitor) -> None:
        self._set_empty_workspace(self.navbar, self._output_name(monitor))

    def _apply_outputs(self) -> None:
        hide = self.config["features"].get("hide_in_fullscreen", True)
        for monitor, bar in self.bars.items():
            output = self._output_name(monitor)
            self._set_empty_workspace(bar.window, output)
            if hide and output in self.fs_monitor.fullscreen_outputs:
                bar.stop_ticker()
                bar.window.set_visible(False)
            elif not bar.window.get_visible():
                bar.window.present()
        if self.navbar.get_mapped():
            surface = self.navbar.get_surface()
            monitor = self.display.get_monitor_at_surface(surface)
            if monitor is not None:
                self._navbar_entered(surface, monitor)

    def _set_shade_progress(self, progress: float) -> None:
        self.shade_progress = min(1.0, max(0.0, progress))
        self.shade_scene.scrim.set_opacity(self.shade_progress)
        self._place_panel()

    def _slide_to(self, target: int) -> None:
        if self.slide_timer:
            self.shade.remove_tick_callback(self.slide_timer)
            self.slide_timer = 0
        start = self.shade_progress
        duration = self.config.get("shade", {}).get("animation_ms", 230) / 1000
        started = time.monotonic()
        leases = [gesture for gesture in self._shade_gestures() if gesture in self._input_sources]

        def finish() -> None:
            if any(not self._input_valid(gesture) for gesture in leases):
                return
            self._set_shade_progress(target)
            self.slide_timer = 0
            # Keep the original five-second lease until the shade actually
            # reaches an endpoint, not merely until the finger is released.
            for gesture in self._shade_gestures():
                self._end_input(gesture)
                gesture.allowed = False
            self._pull_gesture = None
            self._pulling = self._blank_pulling = self._blank_allowed = False
            if not target:
                self.shown = False
                self.shade.set_visible(False)

        def step(*_args) -> bool:
            if any(not self._input_valid(gesture) for gesture in leases):
                return GLib.SOURCE_REMOVE
            t = (time.monotonic() - started) / duration
            if t >= 1:
                finish()
                return GLib.SOURCE_REMOVE
            self._set_shade_progress(start + (target - start) * (1 - (1 - t) ** 3))
            return GLib.SOURCE_CONTINUE

        if duration <= 0 or start == target:
            finish()
        else:
            self.slide_timer = self.shade.add_tick_callback(step)

    def _set_page(self, name: str) -> None:
        self.pages.set_visible_child_name(name)
        is_settings = name == "settings"
        self._update_clear_button()
        self.mode_icon.settings = is_settings
        self.mode_icon.queue_draw()
        self.mode_button.set_tooltip_text("Notifications" if is_settings else "Quick Settings")
        GLib.idle_add(self._refresh_shade_once)

    def _flip_page(self, _button=None) -> None:
        if self.flip_timer:
            return
        self._dismiss_slider()
        target = "notifications" if self.pages.get_visible_child_name() == "settings" else "settings"
        duration_us = self.config.get("shade", {}).get("flip_ms", 290) * 1000
        if duration_us <= 0:
            self._set_page(target)
            return
        self.flip_active = True
        self.flip_target = target
        start = None

        def step(_widget, clock, *_args) -> bool:
            nonlocal start
            now = clock.get_frame_time()
            if start is None:
                start = now
            progress = (now - start) / duration_us
            if progress >= 1:
                self.flip_timer = 0
                self._stop_flip()
                return GLib.SOURCE_REMOVE
            if progress >= 0.5 and self.pages.get_visible_child_name() != target:
                self._set_page(target)
            # Squeeze the render node, not the layout of every child.
            minimum = 1 / max(1, self.page_frame.get_width())
            self.page_frame.scale_x = max(minimum, abs(math.cos(math.pi * progress)))
            self.page_frame.queue_draw()
            return GLib.SOURCE_CONTINUE

        self.flip_timer = self.shade.add_tick_callback(step)

    def _stop_flip(self) -> None:
        if self.flip_timer:
            self.shade.remove_tick_callback(self.flip_timer)
            self.flip_timer = 0
        if self.flip_active:
            self.flip_active = False
            self.page_frame.scale_x = 1.0
            if self.pages.get_visible_child_name() != self.flip_target:
                self._set_page(self.flip_target)
            self.page_frame.queue_draw()

    def _stop_animations(self, _widget: Gtk.Widget) -> None:
        self.shown = False
        self._cancel_geometry_check()
        self._reset_inputs()
        self._dismiss_slider()
        if self.slide_timer:
            self.shade.remove_tick_callback(self.slide_timer)
            self.slide_timer = 0
        self._stop_flip()
        for row in list(self.notification_cards):
            if row.closing:
                self._remove_notification(row)

    def _toggle_shade(self, page: str) -> bool:
        if not self.shown:
            self._show_shade(page, side="center")
        else:
            self._stop_flip()
            if self.pages.get_visible_child_name() == page:
                self._hide_shade()
            else:
                if self.slide_timer or self.shade_progress < 1:
                    self._slide_to(1)
                self._flip_page()
        return GLib.SOURCE_REMOVE

    def _show_shade(self, page: str = "notifications", animate: bool = True,
                    side: str | None = None, monitor: Gdk.Monitor | None = None) -> None:
        if not self.bars:
            return
        # A pull belongs to its bar. Shortcuts leave output selection to Niri.
        self.shade_monitor = monitor
        GtkLayerShell.set_monitor(self.shade, monitor)
        self.shown = True
        for bar in self.bars.values():
            bar.stop_ticker()
        if side is not None and side != self._panel_side:
            self._panel_side = side
            self._panel_position = None
        self._set_shade_progress(0)
        self._set_page(page)
        self.shade.present()
        if animate:
            self._slide_to(1)

    def _refresh_shade_once(self) -> bool:
        if self.shown:
            self._refresh()
        return GLib.SOURCE_REMOVE

    def _hide_shade(self) -> None:
        self._dismiss_slider()
        self.volume_adjusting = False
        self._slide_to(0)

    def _shade_drag_begin(self, gesture, _x, _y) -> None:
        gesture.allowed = self.shown and not self._pulling
        if gesture.allowed:
            self._begin_input(gesture, lambda: self._expire_drag(gesture))

    def _shade_drag_update(self, gesture: Gtk.GestureDrag, offset_x: float, offset_y: float) -> None:
        if not getattr(gesture, "allowed", False) or not self._input_valid(gesture):
            return
        threshold = self.config.get("shade", {}).get("swipe_threshold", 12)
        if -offset_y > abs(offset_x) and is_pull_up(offset_y, threshold):
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)
            self._set_shade_progress(1 + offset_y / self.panel_height)

    def _shade_drag_end(self, gesture: Gtk.GestureDrag, _x: float, y: float) -> None:
        valid = getattr(gesture, "allowed", False) and self._input_valid(gesture)
        gesture.allowed = False
        if valid and self.shade_progress < 1:
            self._finish_shade_drag(y)
        else:
            self._end_input(gesture)

    def _shade_drag_cancel(self, gesture, *_args) -> None:
        valid = getattr(gesture, "allowed", False)
        gesture.allowed = False
        self._end_input(gesture)
        if valid and self.shown and self.shade_progress < 1:
            self._slide_to(1)

    def _finish_shade_drag(self, y: float) -> None:
        if self.shade_progress < 1:
            if -y >= self.config.get("shade", {}).get("commit_distance", 36):
                self._hide_shade()
            else:
                self._slide_to(1)

    def _page_can_scroll(self, page) -> bool:
        if not isinstance(page, Gtk.ScrolledWindow):
            return False
        adjustment = page.get_vadjustment()
        return adjustment.get_upper() - adjustment.get_page_size() > 4

    def _blank_begin(self, gesture: Gtk.GestureDrag, x: float, y: float) -> None:
        self._end_input(gesture)
        self._blank_pulling = False
        position = self._panel_position
        width, height = position[2:] if position else (0, 0)
        inside = (
            self.shown
            and position is not None
            and width > 1
            and position[0] <= x < position[0] + width
            and position[1] <= y < position[1] + height
        )
        if inside:
            # A swipe that starts on the panel closes it too, unless it lands
            # on a page that still has scrollable content beneath the finger.
            self._blank_allowed = not self._page_can_scroll(self.pages.get_visible_child())
        else:
            self._blank_allowed = self.shown and position is not None and width > 1
        if not self._blank_allowed:
            gesture.set_state(Gtk.EventSequenceState.DENIED)
        else:
            self._begin_input(gesture, lambda: self._expire_drag(gesture))

    def _blank_update(self, gesture: Gtk.GestureDrag, offset_x: float, offset_y: float) -> None:
        if (not self.shown or not getattr(self, "_blank_allowed", False)
                or not self._input_valid(gesture)):
            return
        threshold = self.config.get("shade", {}).get("swipe_threshold", 12)
        if not self._blank_pulling:
            if -offset_y <= abs(offset_x) or not is_pull_up(offset_y, threshold):
                return
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)
            self._blank_pulling = True
        self._set_shade_progress(1 + offset_y / self.panel_height)

    def _blank_end(self, gesture: Gtk.GestureDrag, _x: float, y: float) -> None:
        valid = self._blank_allowed and self._input_valid(gesture)
        pulling = self._blank_pulling
        self._blank_allowed = self._blank_pulling = False
        # Already fully open: no settling animation will clear the drag timeout.
        if valid and pulling and self.shade_progress < 1:
            self._finish_shade_drag(y)
        else:
            self._end_input(gesture)

    def _blank_cancel(self, gesture, *_args) -> None:
        pulling = self._blank_pulling
        self._end_input(gesture)
        self._blank_allowed = self._blank_pulling = False
        if pulling:
            if self.shade_progress < 1:
                self._slide_to(1)

    def _shade_key(self, _controller, keyval, _keycode, _state) -> bool:
        if keyval == Gdk.KEY_Escape:
            self._hide_shade()
            return True
        return False

def main(argv: list[str] | None = None) -> int:
    # Rename both the kernel comm and argv shown by process monitors.
    setproctitle("nirikat-bar")
    # Let the kernel terminate immediately, bypassing PyGObject's SIGINT fallback.
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    parser = argparse.ArgumentParser(description="NiriKat status bar")
    default_config = Path("/etc/kitkat-statusbar/config.toml")
    if not default_config.is_file():
        default_config = Path(__file__).resolve().parent.parent / "config.toml"
    parser.add_argument("-d", "--debug", action="store_true", help="print detailed internal diagnostics")
    parser.add_argument("--config", type=Path, default=default_config)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.debug else logging.CRITICAL,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger(__name__).debug("starting; config=%s", args.config)
    try:
        config = load_config(args.config)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    Gtk.init()
    if not GtkLayerShell.is_supported():
        parser.error("a Wayland compositor with layer-shell support is required")
    logging.getLogger(__name__).debug("GTK initialized; creating bar")
    loop = GLib.MainLoop()
    bar = KitKatBar(config, args.config)

    logging.getLogger(__name__).debug("bar constructed; entering main loop")
    try:
        loop.run()
    finally:
        bar.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
