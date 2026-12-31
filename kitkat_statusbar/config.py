"""TOML configuration loading and basic validation."""

from pathlib import Path
import tomllib

DEFAULT_CONFIG = {
    "bar": {"height": 32, "font": "Roboto", "font_size": 15, "empty_opacity": 0.5},
    "features": {
        "tray": True,
        "battery": True,
        "network_speed": True,
        "keyboard_layout": True,
        "network_idle_bps": 1024,
        "cpu": True,
        "memory": True,
        "volume": True,
        "brightness": True,
        "notifications": True,
        "hide_in_fullscreen": True,
    },
    "shade": {"interaction_timeout_ms": 5000},
    "quick_settings": {
        "tiles": ["owner", "brightness", "custom/governor", "wifi", "battery", "volume",
                  "airplane", "bluetooth", "navigation", "cpu", "memory"],
        "custom": [{"name": "governor", "label": "Governor", "icon": "power-profile-balanced-symbolic",
                    "exec": ["~/git/dotfiles/waybar/govfetch.sh"], "interval": 2,
                    "text_map": {"B": "Powersave", "C": "Conservative", "P": "Performance"}}],
    },
    "navigation": {"buttons": [
        {"label": "▲", "command": ["niri", "msg", "action", "focus-window-up"]},
        {"label": "▼", "command": ["niri", "msg", "action", "focus-window-down"]},
        {"label": "◀", "command": ["niri", "msg", "action", "focus-column-left"]},
        {"label": "▶", "command": ["niri", "msg", "action", "focus-column-right"]},
        {"label": "×", "command": ["niri", "msg", "action", "close-window"]},
        {"label": "⥂", "command": ["niri", "msg", "action", "switch-preset-column-width"]},
        {"label": "▣", "command": ["niri", "msg", "action", "toggle-overview"]},
    ], "height": 44, "tap_animation_ms": 300,
                   "menu_command": ["~/git/dotfiles/special_fuzzel"]},
    "keyboard": {
        "height": 336, "landscape_height": 264, "max_height_percent": 45,
        "layouts": ["en", "el"], "font": "Roboto", "font_size": 24, "key_gap": 4,
        "background": "#000000", "key_background": "#222222",
        "modifier_background": "#161616", "foreground": "#ffffff",
        "secondary": "#aaaaaa", "accent": "#33b5e5", "key_preview": False,
        "long_press_ms": 400, "repeat_delay_ms": 450, "repeat_interval_ms": 50,
        "double_tap_ms": 300, "terminal_row": False,
    },
    "notifications": {
        "dismiss_animation_ms": 200, "ticker_ms": 2600, "ticker_animation_ms": 180,
        "transient_timeout_ms": 10000,
    },
}


def load_config(path: str | Path) -> dict:
    """Load TOML settings, filling omitted tables with safe defaults."""
    with Path(path).open("rb") as config_file:
        supplied = tomllib.load(config_file)

    if not isinstance(supplied.get("keyboard", {}), dict):
        raise ValueError("keyboard must be a table")

    config = {
        **DEFAULT_CONFIG,
        **supplied,
        "bar": {**DEFAULT_CONFIG["bar"], **supplied.get("bar", {})},
        "features": {**DEFAULT_CONFIG["features"], **supplied.get("features", {})},
        "notifications": {**DEFAULT_CONFIG["notifications"], **supplied.get("notifications", {})},
        "shade": {**DEFAULT_CONFIG["shade"], **supplied.get("shade", {})},
        "quick_settings": {**DEFAULT_CONFIG["quick_settings"], **supplied.get("quick_settings", {})},
        "navigation": {
            **DEFAULT_CONFIG["navigation"],
            **supplied.get("navigation", {}),
        },
        "keyboard": {**DEFAULT_CONFIG["keyboard"], **supplied.get("keyboard", {})},
    }

    height = config["bar"]["height"]
    if not isinstance(height, int) or isinstance(height, bool) or height <= 0:
        raise ValueError("bar.height must be a positive integer")
    opacity = config["bar"]["empty_opacity"]
    if type(opacity) not in (int, float) or not 0 <= opacity <= 1:
        raise ValueError("bar.empty_opacity must be between 0 and 1")
    duration = config["navigation"]["tap_animation_ms"]
    if type(duration) is not int or not 1 <= duration <= 5000:
        raise ValueError("navigation.tap_animation_ms must be between 1 and 5000")
    menu_command = config["navigation"]["menu_command"]
    if not isinstance(menu_command, list) or not all(isinstance(arg, str) and arg for arg in menu_command):
        raise ValueError("navigation.menu_command must be an argument array")
    timeout = config["shade"]["interaction_timeout_ms"]
    if type(timeout) is not int or not 1 <= timeout <= 5000:
        raise ValueError("shade.interaction_timeout_ms must be between 1 and 5000")
    keyboard = config["keyboard"]
    for key in ("height", "landscape_height", "font_size", "long_press_ms",
                "repeat_delay_ms", "repeat_interval_ms", "double_tap_ms"):
        if type(keyboard[key]) is not int or not 1 <= keyboard[key] <= 2**31 - 1:
            raise ValueError(f"keyboard.{key} must be a positive integer")
    if type(keyboard["key_gap"]) is not int or not 0 <= keyboard["key_gap"] <= 2**31 - 1:
        raise ValueError("keyboard.key_gap must be a nonnegative integer")
    if type(keyboard["max_height_percent"]) is not int or not 1 <= keyboard["max_height_percent"] <= 100:
        raise ValueError("keyboard.max_height_percent must be an integer between 1 and 100")
    layouts = keyboard["layouts"]
    if (not isinstance(layouts, list) or not layouts or
            any(not isinstance(layout, str) or layout not in ("en", "el") for layout in layouts) or
            len(layouts) != len(set(layouts))):
        raise ValueError("keyboard.layouts must contain unique supported layouts: en and/or el")
    for key in ("font", "background", "key_background", "modifier_background",
                "foreground", "secondary", "accent"):
        if not isinstance(keyboard[key], str) or not keyboard[key].strip():
            raise ValueError(f"keyboard.{key} must be a nonempty string")
    for key in ("key_preview", "terminal_row"):
        if type(keyboard[key]) is not bool:
            raise ValueError(f"keyboard.{key} must be a boolean")
    timeout = config["notifications"]["transient_timeout_ms"]
    if type(timeout) is not int or not 1 <= timeout <= 2**31 - 1:
        raise ValueError("notifications.transient_timeout_ms must be a positive millisecond integer")
    for key in ("ticker_ms", "ticker_animation_ms"):
        duration = config["notifications"][key]
        if type(duration) is not int or not 0 <= duration <= 2**31 - 1:
            raise ValueError(f"notifications.{key} must be a nonnegative millisecond integer")
    options = config["quick_settings"]
    custom = options["custom"]
    if not isinstance(custom, list):
        raise ValueError("quick_settings.custom must be an array of tables")
    names = set()
    for item in custom:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not item["name"]:
            raise ValueError("each custom tile needs a nonempty name")
        if item["name"] in names:
            raise ValueError(f"duplicate custom tile: {item['name']}")
        names.add(item["name"])
        for field in ("exec", "command"):
            command = item.get(field, [])
            if not isinstance(command, list) or not all(isinstance(part, str) and part for part in command):
                raise ValueError(f"custom tile {field} must be an argument array")
        interval = item.get("interval", 2)
        if type(interval) not in (int, float) or not 0.1 <= interval <= 86400:
            raise ValueError("custom tile interval must be between 0.1 and 86400 seconds")
        if item.get("return_type", "text") not in ("text", "json"):
            raise ValueError("custom tile return_type must be text or json")
        text_map = item.get("text_map", {})
        if not isinstance(text_map, dict) or not all(isinstance(value, str) for value in text_map.values()):
            raise ValueError("custom tile text_map must map strings to strings")
    standard = {"owner", "brightness", "settings", "wifi", "battery", "volume",
                "airplane", "bluetooth", "navigation", "cpu", "memory", "vram"}
    tiles = options["tiles"]
    if not isinstance(tiles, list) or not 1 <= len(tiles) <= 12:
        raise ValueError("quick_settings.tiles must contain 1–12 entries")
    for tile in tiles:
        if not isinstance(tile, str) or tile not in standard | {f"custom/{name}" for name in names}:
            raise ValueError(f"unknown quick settings tile: {tile!r}")
    if len(tiles) != len(set(tiles)):
        raise ValueError("a tile can occupy only one position")
    return config
