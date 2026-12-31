"""Compact KitKat power panel that returns an argv instead of running it."""

from .gtk_runtime import Gdk, Gtk, GtkLayerShell, prepare_window


_ACTIONS = (
    ("Monitor off", "video-display-symbolic", ("niri", "msg", "action", "power-off-monitors"), None),
    ("Suspend", "night-light-symbolic", ("systemctl", "suspend"), None),
    ("Log out", "system-log-out-symbolic", ("niri", "msg", "action", "quit", "-s"), "Log out?"),
    ("Reboot", "system-reboot-symbolic", ("systemctl", "reboot"), "Reboot?"),
    ("Power off", "system-shutdown-symbolic", ("systemctl", "poweroff"), "Power off?"),
    ("Firmware setup", "preferences-system-symbolic", ("systemctl", "reboot", "--firmware-setup"), "Enter setup?"),
)


class PowerMenu:
    """Show a power menu; ``command`` is set only when an action is accepted."""

    def __init__(self, application, config):
        self.command: tuple[str, ...] | None = None
        self._pending = None
        self.window = Gtk.ApplicationWindow(application=application)
        prepare_window(self.window)
        self.window.set_title("NiriKat Power Menu")
        self.window.set_decorated(False)
        self.window.set_resizable(False)
        keys = Gtk.EventControllerKey()
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._key)
        self.window.add_controller(keys)
        if GtkLayerShell.is_supported():
            GtkLayerShell.init_for_window(self.window)
            GtkLayerShell.set_layer(self.window, GtkLayerShell.Layer.OVERLAY)
            # With no anchors, layer-shell centers the natural-size panel.
            GtkLayerShell.set_exclusive_zone(self.window, -1)
            GtkLayerShell.set_keyboard_mode(self.window, GtkLayerShell.KeyboardMode.EXCLUSIVE)

        bar = config["bar"]
        font = str(bar.get("font", "Roboto")).replace("\\", "\\\\").replace('"', '\\"')
        foreground = str(bar.get("foreground", "#f5f5f5"))
        accent = str(bar.get("accent", "#33b5e5"))
        css = ('.power-menu { background: #262626; border: 1px solid #191919; font-family: "%s"; } '
               '.power-menu label { color: %s; font-size: 14px; } '
               '.power-menu .power-panel { padding: 4px 8px; } '
               '.power-menu button { color: %s; background: none; box-shadow: none; border: 0; '
               'border-radius: 0; min-height: 28px; padding: 6px 12px; } '
               '.power-menu button:hover { background: #353535; } '
               '.power-menu button:focus { outline: 1px solid %s; outline-offset: -1px; } '
               '.power-menu separator { background: #3e3e3e; min-height: 1px; }' %
               (font, foreground, foreground, accent))
        provider = Gtk.CssProvider()
        provider.load_from_string(css)
        Gtk.StyleContext.add_provider_for_display(self.window.get_display(), provider,
                                                   Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self.window.add_css_class("power-menu")

        self.stack = Gtk.Stack()
        self.stack.add_css_class("power-panel")
        self.window.set_child(self.stack)

        menu = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        menu.set_size_request(300, -1)
        for label, icon, command, prompt in _ACTIONS:
            button = self._row(label, icon)
            button.connect("clicked", self._choose, command, prompt)
            menu.append(button)
            menu.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
        self.close = self._row("Close", "window-close-symbolic")
        self.close.connect("clicked", lambda *_: self.window.destroy())
        menu.append(self.close)
        self.stack.add_named(menu, "menu")

        confirm = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.prompt = Gtk.Label()
        confirm.append(self.prompt)
        buttons = Gtk.Box(spacing=6, homogeneous=True)
        self.cancel = Gtk.Button(label="Cancel")
        self.cancel.connect("clicked", self._cancel_confirmation)
        buttons.append(self.cancel)
        accept = Gtk.Button(label="Confirm")
        accept.connect("clicked", self._confirm)
        buttons.append(accept)
        confirm.append(buttons)
        self.stack.add_named(confirm, "confirm")
        self.stack.set_visible_child_name("menu")
        self.window.present()
        self.close.grab_focus()

    @staticmethod
    def _row(text: str, icon: str) -> Gtk.Button:
        button = Gtk.Button()
        row = Gtk.Box(spacing=12)
        image = Gtk.Image.new_from_icon_name(icon)
        image.set_pixel_size(18)
        row.append(image)
        row.append(Gtk.Label(label=text, xalign=0, hexpand=True))
        button.set_child(row)
        return button

    def _choose(self, _button, command, prompt):
        if self.command is not None or self._pending is not None:
            return
        if prompt is None:
            self.command = command
            self.window.destroy()
            return
        self._pending = command
        self.prompt.set_text(prompt)
        self.stack.set_visible_child_name("confirm")
        self.cancel.grab_focus()

    def _confirm(self, _button):
        if self._pending is None or self.command is not None:
            return
        self.command = self._pending
        self._pending = None
        self.window.destroy()

    def _cancel_confirmation(self, *_):
        self._pending = None
        self.stack.set_visible_child_name("menu")
        self.close.grab_focus()

    def _key(self, _keys, keyval, _code, _state):
        if keyval != Gdk.KEY_Escape:
            return False
        if self._pending is not None:
            self._cancel_confirmation()
        else:
            self.window.destroy()
        return True
