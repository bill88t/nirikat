# Contracts

## Scope

An Android 4.4.2 KitKat-inspired Wayland bar and launcher for Niri. No Waybar, Mako or Fuzzel runtime dependency. Python 3.11+ (stdlib `tomllib`), GTK 4, PyGObject, gtk4-layer-shell; optional runtime integrations must be explicit and degrade gracefully.

## Rendering and integration

- Import UI bindings from `.gtk_runtime` before importing other UI modules. It provides `Gtk`, `Gdk`, `Gsk`, `Graphene`, `Pango`, `GdkPixbuf`, `Gio`, `GLib`, `GObject` and `GtkLayerShell` (the alias for Gtk4LayerShell 1.0). Call `prepare_window(window)` from that module once after constructing each top-level, before presenting it. Preserve `GSK_RENDERER` overrides; otherwise prefer Vulkan, leaving GTK's GL and software fallback available. Do not pass an internal renderer preference down to launched applications.
- Build custom visuals as GTK 4 snapshots with color, layout, texture and transform nodes. Keep software-compatible 2D transforms. Use GTK 4 event controllers; no GTK 3 or mixed toolkit processes. Keep TOML, CLI, D-Bus and keyboard pipe contracts stable.
- `tray.StatusNotifierTray()` is a GTK 4 box and emits `items-changed` (no arguments) after visible membership changes. `get_first_child()` indicates whether to show the surrounding separators. `stop()` releases watchers and popup resources. Use the toolkit-independent Dbusmenu 0.4 client and GTK 4 popovers, not DbusmenuGtk3.
- `ticker.NotificationTicker(hold_ms, slide_ms, finished)` is a GTK 4 widget. Preserve `play(message) -> bool`, `stop()` and the zero-argument completion callback. `power_menu.PowerMenu(application, config)` exposes its GTK 4 application window and the accepted command; the launcher dispatches it after closing.

## Module interfaces

- `config.load_config(path) -> dict`: read TOML, merge defaults, reject invalid bar geometry, raise actionable errors.
- `metrics.NetworkRateSampler.update(download_bytes, upload_bytes, now, interface=None) -> (download_bytes_per_second, upload_bytes_per_second)`: first sample, counter reset, interface change, or non-positive elapsed time yields zero rates.
- `metrics.format_rate(download_bps, upload_bps) -> str`: compact directional IEC byte rates.
- `app.main(argv=None) -> int`: parse optional config path, initialize GTK/layer-shell surfaces, run main loop.
- `launcher.main(argv=None) -> int`: open or close the fullscreen app drawer, or pick one line from stdin with `--dmenu`. The launcher runs independently of the bar.

## User-visible contract

- Top strip: clock, tray (StatusNotifier host), battery, download/upload speed.
- Pull-down shade: full date/time, volume slider and mute, CPU/RAM, optional VRAM/governor/keyboard layout, configurable Niri controls.
- Shade supports pointer pull-down and keyboard fallback; swipe-up anywhere on the shade or the bottom handle dismisses it. The Navigation tile toggles an exclusive bottom navigation bar without changing Niri config.
- Styling, placement, refresh periods, features, controls and commands are configured by TOML.
- Missing optional hardware/services show unavailable state, not crash the bar.
- The drawer shows installed visible apps in searchable horizontal pages. It takes keyboard focus only while open, does not reserve screen space, and closes on selection or cancellation. The picker returns original input rather than executing it.

## Tablet keyboard contract

- The bar owns one `nirikat-keyboard` child while the navbar is active. Start it with the same `--config PATH` when supplied. Its stdin is a private control pipe: `toggle`, `show`, `hide` (one line each); EOF closes the process. No session-wide activation when the navbar is off. A second navbar button after specials sends `toggle`; default directions follow in up/down/left/right order.
- `keyboard.py` owns the bottom non-focusable exclusive layer, pipe and auto/manual visibility. A manual override lasts until the next actual input activation transition, not a content update. No suggestions. `keyboard_input.KeyboardInput(on_active)` calls `on_active(active: bool, purpose: str)` on GTK's loop; purpose is `normal`, `number`, `phone`, `email`, `url` or `password`. Methods: `send(key: str, modifiers: tuple = ())`, `close()`. Keys are literal Unicode strings (including space) or names from `keyboard_keymap.SPECIAL`, including `F1`–`F12`, `Print` (PrtScr), `Delete`, `Home`, `End`, `Page_Up`, `Page_Down` and the arrows. Modifiers are `Control`, `Alt`, `Super` (Mod4) and `Shift`. Examples: `send('α')`, `send('c', ('Control',))`, `send('F4', ('Alt',))`.
- `keyboard_view.KeyboardView(options, send)` is a GTK 4 widget with `set_purpose(purpose)` and `reset()` (cancel outstanding touches, timers and pending Greek accents). `options` is config['keyboard']: height=336, landscape_height=264, max_height_percent=45, layouts=['en','el'], font='Roboto', font_size=24, key_gap=4, background='#000000', key_background='#222222', modifier_background='#161616', foreground='#ffffff', secondary='#aaaaaa', accent='#33b5e5', key_preview=false, long_press_ms=400, repeat_delay_ms=450, repeat_interval_ms=50, double_tap_ms=300, terminal_row=false. Magnified tap previews are opt-in; pressed-key Holo feedback and long-press alternatives remain available regardless of that setting. Layouts and assets ship inside Python modules unless explicitly coordinated.
- The English and Greek desktop layouts include separate function and number rows. Tap modifiers to latch or hold them during another tap. Shortcuts use the same QWERTY positions in both languages. `terminal_row` adds Tab and navigation on the symbol and numeric pages without duplicating them on the desktop layout. Manual dismissal belongs to the navbar, not a key on the canvas.

## Packaging contract

- `PKGBUILD` builds the `nirikat` package with `arch=('any')`; it ships `nirikat-bar`, `nirikat-launcher` and `nirikat-keyboard`, Python sources, and the existing `/etc/kitkat-statusbar/config.toml`. `kitkat-statusbar` remains an alias for the bar. The sample desktop entry is not installed into autostart.
- GTK/layer-shell/GObject bindings are declared as runtime dependencies; do not makepkg build/install without explicit user authorization.
- Do not commit or install packages; user owns repository staging and installation.
