# NiriKat

A KitKat-inspired desktop shell for Niri, built with Python, GTK 4 and layer-shell. The status bar provides the pull-down shade, Quick Settings, navigation buttons and a notification daemon. The app drawer and script picker run separately, on demand.

## Requirements

- Python 3.11+
- GTK 4.16+, PyGObject 3.48.2+, python-setproctitle, Graphene, gtk4-layer-shell, libdbusmenu-glib, Wayland and libxkbcommon. The keyboard uses the system Wayland and libxkbcommon libraries through Python's `ctypes`. The bar hosts the `org.kde.StatusNotifierWatcher` D-Bus service itself for application tray icons (no external tray watcher needed; if another program already owns the watcher, the bar uses that one).
- `wpctl` for PipeWire volume control
- `brightnessctl` and a supported backlight for brightness control
- Niri is required for the default navigation buttons, the keyboard layout indicator and fullscreen hiding.

The bar reads battery state and network counters from Linux sysfs/procfs. CPU and RAM display work without external commands. Missing optional services leave the related controls present but inactive or show an unavailable value.

## Rendering

The bar, shade, navigation buttons, keyboard and launcher use GTK 4's scene renderer. NiriKat requests Vulkan by default and lets GTK fall back to another available renderer, including OpenGL and ultimately software Cairo, if initialization fails. A driver that hangs after initialization may still need a manual override.

Set `GSK_RENDERER=gl` or `GSK_RENDERER=cairo` before a command to override the preference. For example, `GSK_RENDERER=cairo python -m kitkat_statusbar.launcher` runs the checkout with software rendering. Use `-d` or `--debug` on the bar or launcher to log the actual renderer to stderr as each window is realized. The bar forwards that flag to its keyboard child. Look for `GskVulkanRenderer`, `GskGLRenderer` or `GskCairoRenderer`. A Vulkan or GL renderer can itself be backed by a software driver. This migration needs **gtk4-layer-shell**, not the GTK 3 `gtk-layer-shell` library. Existing TOML files need no changes.

The shade, navbar and keyboard keep their graphics surfaces warm for about five seconds after hiding. If they stay hidden, NiriKat releases their renderers and buffers. Reopening recreates the surface without discarding notifications or settings.

## Commands

| Installed command | From the checkout | Purpose |
| --- | --- | --- |
| `nirikat-bar` | `python -m kitkat_statusbar.app` | Status bar, shade, navigation bar and notification daemon |
| `nirikat-launcher` | `python -m kitkat_statusbar.launcher` | Fullscreen application drawer |
| `nirikat-launcher --dmenu` | `python -m kitkat_statusbar.launcher --dmenu` | Pick a line of text from stdin |
| `nirikat-launcher --power-menu` | `python -m kitkat_statusbar.launcher --power-menu` | Open the power menu |
| `nirikat-launcher --notifications` | `python -m kitkat_statusbar.launcher --notifications` | Toggle Notifications in the center |
| `nirikat-launcher --tray` | `python -m kitkat_statusbar.launcher --tray` | Toggle Quick Settings in the center |
| `nirikat-launcher --dismiss-notifications` | `python -m kitkat_statusbar.launcher --dismiss-notifications` | Dismiss notifications currently held by the bar |
| `nirikat-keyboard` | `python -m kitkat_statusbar.keyboard` | Tablet keyboard process, normally started and controlled by the bar |

All three commands accept `--config /path/to/config.toml`. Installed wrappers use `/etc/kitkat-statusbar/config.toml` by default; the bar passes its selected config to its keyboard child. The `nirikat` package replaces `kitkat-statusbar` and retains that system config path and `kitkat-statusbar` as a compatibility command. Back up any changes to the system TOML before switching packages; if pacman leaves a `.pacsave`, recover those changes from it.

To try the whole shell without reinstalling, stop the installed bar first, then run `python -m kitkat_statusbar.app -d --config ./config.toml` from the checkout root. In that directory the bar starts the checkout's keyboard too. Run the launcher separately from the same directory; close any already-open drawer first so the existing instance doesn't handle the request.

## App drawer and picker

The app drawer uses an Android 4 Holo header and a translucent black background. The grid fits as many 112 × 88 logical-pixel slots as the available space allows, with 48-pixel icons. It reflows when the display rotates or the available space changes.

Click a dot to jump to a page, use the arrows beside the dots, swipe horizontally, or press Page Up / Page Down. Type to filter apps. Press Down to enter the grid, then use the arrow keys and Enter to launch an app. Escape or another invocation closes the drawer. It doesn't reserve screen space or run inside the bar process.

To switch your Niri app launcher, replace the existing binding inside `binds`:

```kdl
Mod+D { spawn "nirikat-launcher"; }
```

The picker takes one entry per line and prints the original selected line to stdout. Escape cancels without printing. `--prompt` sets the search prompt, `--select` preselects a matching entry, and `--with-nth 2` displays only the second tab-delimited field without changing the returned line. For example:

```sh
cliphist list | nirikat-launcher --dmenu --with-nth 2 | cliphist decode | wl-copy
```

The picker doesn't execute the chosen text. Opening any NiriKat menu closes the one already open without accepting its selection. Add `--compact` for a centered, scrollable panel instead of fullscreen, and `--toggle` to make repeating the picker shortcut close it without opening a new picker.

## Power menu

`nirikat-launcher --power-menu` opens a compact, centered panel with Monitor off, Suspend, Log out, Reboot, Power off, and Firmware setup. Log out, Reboot, Power off, and Firmware setup ask for confirmation. Cancel and Escape do not run a command. Session and monitor controls use Niri; the remaining power controls use `systemctl`.

## Interaction

- Each connected monitor gets its own top bar with the same status, tray and notifications. Connecting or disconnecting a monitor doesn't require a restart.
- Drag down from the left half of any top bar for Notifications or from the right half for Quick Settings. The shade opens on that monitor, with the panel on the left, middle or right according to where you started the drag. The panel follows touch or mouse motion, then animates open or closed on release.
- The `--notifications` and `--tray` shortcuts open the shade in the center. Repeat the same shortcut to close it, or use the other shortcut to flip pages in place, just like the header button.
- The shade dims the full output. Drag up from the bottom handle, swipe up anywhere on the dimmed background or on the panel itself, or press Escape to close it. Swipes that start on a page with scrollable content keep scrolling that page instead.
- The header’s grid/list button flips between Notifications and Quick Settings; the button to its left clears all notifications and closes the shade. Swipe a notification left or right to dismiss it. Tap Volume or Brightness to show a temporary slider. The volume popup also provides mute.
- Tap Wi-Fi or Bluetooth to open its manager; hold either tile to toggle the radio. Airplane mode uses NetworkManager's `radio all` and does not change Bluetooth. The Settings tile appears only when a command is configured.
- The Navigation tile toggles a KitKat-style bottom bar. The first button (`○`) opens Quick Actions via `~/git/dotfiles/special_fuzzel`, the same script as Win+S in the dotfiles. Set `navigation.menu_command` to a different argument array to open another menu, or to `[]` to hide the button. The keyboard button follows it; the remaining buttons run the configured Niri actions. The bar reserves space at the bottom and stays up after the shade closes until you toggle it off.
- The network speed readout hides itself while traffic stays under `features.network_idle_bps` (1024 B/s by default).
- The active Niri keyboard layout is shown between the network readout and the tray: `EN` for English and `GR` for Greek. Other layouts are hidden. Like the Waybar readout, this is display-only. Disable with `keyboard_layout = false` under `[features]`.
- Each top bar hides while the active window on its monitor is fullscreen, even when focus moves to another monitor. Windowed (fake) fullscreen keeps the bar visible. Disable hiding with `hide_in_fullscreen = false` under `[features]`. Requires Niri IPC via `$NIRI_SOCKET`.
- When a monitor's active workspace has no windows, the bars on that monitor become translucent while icons and text remain opaque. Set `[bar]` `empty_opacity` (0–1, default `0.5`) to adjust the background opacity of both the top bar and the optional navigation bar.
- Navigation buttons show a brief expanding circle when activated. Set `[navigation]` `tap_animation_ms` to adjust its duration (default 300 ms; existing configurations use the default).
- App tray icons are on the right. Incoming notifications briefly replace the unread icons on the left with a ticker. The title and body slide upwards one line at a time (up to five displayed lines), and a newer notification interrupts the current ticker. When a notification expires or is closed by you or the app, its card, unread icon and ticker text disappear.

## Notification daemon

The bar can own `org.freedesktop.Notifications` directly. It does not stop or replace a running daemon. To switch from Mako, disable its launch in your session and restart the bar once the notification name is free. To retain Mako instead, set `notifications = false` under `[features]`; in that mode the bar does not show Mako notifications.

The bar tries the supplied app icon, the sender's desktop entry, and the installed app name before falling back to the generic notification icon. Notification cards still give a supplied content image priority.

Apps can recall a notification with `CloseNotification`. A positive timeout expires the notification after that many milliseconds; zero disables expiry. With the server default (`-1`), ordinary notifications stay until dismissed and transient ones expire after 10 seconds. Older configs inherit this default; set `transient_timeout_ms = 10000` under `[notifications]` to adjust it independently of the ticker. Critical and resident notifications do not expire automatically. Invoking an action closes the notification unless it is resident.

`nirikat-launcher --dismiss-notifications` asks the existing bar to dismiss the notifications it is currently holding. It opens no window and exits `2` if the NiriKat notification daemon is unavailable, so scripts can fall back to another daemon. New arrivals are not dismissed.

## Configuration

`config.toml` is the complete default configuration. Values include the bar/shade colors and dimensions, enabled features, refresh periods, volume controls, `[[navigation.buttons]]` entries and `navigation.height`. Each navigation command is an argument array, not a shell string. Older configs can add `dismiss_animation_ms = 200` under `[notifications]` to tune the swipe and card collapse animations (the default is 200 ms).

Sizes are in GTK logical pixels; the Wayland compositor handles output scaling. Update older configs to `[bar]` `height = 32` and `font_size = 15` for the current defaults; older `navigation.height = 56` stays valid but 44 is the new default. `[shade]` sets the landscape panel dimensions, swipe thresholds, animation durations and slider timeout. Under `[notifications]`, `max_icons` limits unread icons and `ticker_ms` is the hold time **per line** (zero disables the ticker). Older configs can add `ticker_animation_ms = 180` to tune the slide duration (zero disables the animation).

### Tablet keyboard

The keyboard runs only while the navigation bar is active. It shows or hides on input activation and can also be toggled with the keyboard button; a manual choice lasts until the next actual input activation transition. It does not provide suggestions. The keyboard requires compositor support for the Wayland input-method-v2 and virtual-keyboard-v1 protocols.

The English and Greek layouts have separate F1–F12 and number rows, staggered letters, a navigation column and arrow keys. Tap Ctrl, Super, Alt or Shift once to apply it to the next key, tap again to cancel, or hold it while tapping other keys. Modifiers combine. With Ctrl, Super or Alt active, the Greek layout shows the corresponding QWERTY shortcuts. Tap Caps or double-tap Shift to toggle capitals. Tap Lang or swipe Space to switch languages. Use the navbar keyboard button to dismiss the keyboard.

In Greek, tap `΄` before a vowel to add tonos (`΄` then `α` gives `ά`). Shift + `΄` selects dialytika. Use both marks before `ι` or `υ` for `ΐ` or `ΰ`. Backspace or Escape cancels a pending mark; Space types the mark itself. PrtScr sends the Print Screen key to the compositor.

The optional `[keyboard]` table controls portrait `height = 336`, `landscape_height = 264`, and `max_height_percent = 45` of the output. To adopt the taller rows in an existing config, update both heights or remove their overrides. `layouts = ["en", "el"]` selects the English and Greek layouts; at least one unique supported layout is required. Appearance defaults are `font = "Roboto"`, `font_size = 24`, `key_gap = 4`, `background = "#000000"`, `key_background = "#222222"`, `modifier_background = "#161616"`, `foreground = "#ffffff"`, `secondary = "#aaaaaa"`, and `accent = "#33b5e5"`. Magnified tap previews default to off; set `key_preview = true` to enable them. Holo pressed feedback and long-press alternatives remain available with previews off. `long_press_ms = 400`, `repeat_delay_ms = 450`, `repeat_interval_ms = 50`, and `double_tap_ms = 300` control timing. `terminal_row = true` adds Tab and navigation keys to the symbol and numeric pages; the main layout always includes them. Dimensions and timings are positive integers except `key_gap`, which may be zero; the height percentage must be 1–100.

Migration: existing configs without `[keyboard]` inherit these defaults and may add only the settings they want to change. Explicit existing keyboard values override the new defaults: to adopt the new appearance and disable previews, remove those entries or set `background = "#000000"`, `key_background = "#222222"`, `modifier_background = "#161616"`, and `key_preview = false` under `[keyboard]`. Package upgrades may preserve the existing system config and install the new one as a `.pacnew`; merge it as needed. The new shipped navigation direction order is up, down, left, right. Existing `[[navigation.buttons]]` lists are preserved exactly; reorder their four direction entries manually to adopt the new order, leaving custom actions intact. Configs without a button list inherit the new defaults.

### Quick Settings layout

`quick_settings.tiles` is the layout, read left-to-right, top-to-bottom. It accepts **1–12 real tiles**, arranged in three columns and up to four rows. Only listed tiles are created; there is no empty tile or placeholder padding. Reorder entries or replace any entry with another standard tile or `custom/<name>`. A tile can appear only once.

Standard names: `owner`, `brightness`, `settings`, `wifi`, `battery`, `volume`, `airplane`, `bluetooth`, `navigation`, `cpu`, `memory`, `vram`. Selecting a tile enables its readout independently of the old feature/visibility flags; those flags no longer choose the tile layout. The Settings tile needs `quick_settings.settings_command` to be clickable. Missing services leave their controls unavailable without removing a position.

The shipped layout includes a read-only Governor tile using the user's Waybar script: `~/git/dotfiles/waybar/govfetch.sh`, every two seconds. Its B/C/P output is mapped to Powersave/Conservative/Performance. No governor changes are made. The script must exist on the machine.

```toml
[quick_settings]
tiles = [
    "owner", "brightness", "custom/governor",
    "wifi", "battery", "volume",
    "airplane", "bluetooth", "navigation",
    "cpu", "memory",
]

[[quick_settings.custom]]
name = "governor"
label = "Governor"
icon = "power-profile-balanced-symbolic"
exec = ["~/git/dotfiles/waybar/govfetch.sh"]
interval = 2
text_map = { B = "Powersave", C = "Conservative", P = "Performance" }
# command = ["program", "argument"] # optional tap action
# return_type = "json"              # default: "text"
```

Commands are argument arrays, never implicitly evaluated by a shell. `~` in the executable path is expanded. `exec` reads state; `command` runs on tap and triggers a new readback when it completes. Without a command the tile is read-only. Readbacks run while Quick Settings is visible, at the configured interval rounded to the status refresh cadence. Commands/readbacks use the existing asynchronous helper with a two-second process timeout; taps are not queued while an action is already running. A failed readback displays Unavailable.

Text readback uses the first nonempty output line beneath the label. Optional `text_map` replaces exact output values with display strings. With `return_type = "json"`, return an object containing `text` and optional `tooltip`, `icon`, and `active` (boolean, highlights the tile). Labels/readouts stay within two lines so custom output cannot grow the grid.

Migration: replace the old `owner`, `wifi`, `bluetooth`, and `airplane` booleans under `[quick_settings]` with a `tiles` list of 1–12 entries. Keep the manager commands. Add the custom governor table above, or replace its slot with another tile. Configs without a layout inherit the shipped layout.

### Interaction expiry and mute

`shade.interaction_timeout_ms = 5000` sets the maximum lifetime of a press/drag (may be reduced, not increased beyond five seconds). Movement does not extend it. Expired button releases, long presses, slider input, and notification swipes cannot execute their old action. An unfinished shade drag is closed and its state cleared when its deadline expires, including if its settling animation has not reached open/closed yet. A normally completed opening does **not** auto-close after five seconds. Hiding the shade clears outstanding input state and popups.

When the default output is muted, a muted speaker appears immediately left of the battery. Set `volume = false` under `[features]` to hide the indicator without removing the Volume tile. The bar listens for changes with `pactl subscribe` when available and otherwise checks `wpctl` on the status timer. The Volume popup still provides MUTE and UNMUTE.

## Miscellaneous

The clear-notifications icon is from the [Android Open Source Project](https://android.googlesource.com/platform/frameworks/base/+/android-4.4_r1/packages/SystemUI/res/drawable-xhdpi/ic_notify_clear_normal.png), licensed under the [Apache License 2.0](https://www.apache.org/licenses/LICENSE-2.0).
