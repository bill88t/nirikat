"""GTK 4 layout and render nodes for the bar and shade."""

from .gtk_runtime import GLib, Graphene, Gsk, Gtk


class ShadeScene(Gtk.Widget):
    """The output determines our size, never the sliding panel's requisition."""

    def __init__(self, panel, placement):
        super().__init__()
        self.set_overflow(Gtk.Overflow.HIDDEN)
        self.scrim = Gtk.Box()
        self.scrim.add_css_class("shade-scrim")
        self.scrim.set_parent(self)
        self.panel = panel
        panel.set_parent(self)
        self.placement = placement

    def do_size_allocate(self, width, height, baseline):
        self.scrim.allocate(width, height, -1, None)
        x, y, w, h = self.placement(width, height)
        transform = Gsk.Transform.new().translate(Graphene.Point().init(x, y))
        self.panel.allocate(w, h, -1, transform)

    def detach(self):
        self.panel.unparent()
        self.scrim.unparent()


class MotionBox(Gtk.Box):
    """Transform just the child, retaining stable layout and gesture coordinates."""

    def __init__(self, child):
        super().__init__()
        self.offset = 0.0
        self.scale_x = 1.0
        self.set_overflow(Gtk.Overflow.HIDDEN)
        child.set_hexpand(True)
        self.append(child)

    def do_snapshot(self, snapshot):
        snapshot.save()
        x = self.offset + self.get_width() * (1 - self.scale_x) / 2
        snapshot.translate(Graphene.Point().init(x, 0))
        if self.scale_x != 1.0:
            snapshot.scale(self.scale_x, 1.0)
        self.snapshot_child(self.get_first_child(), snapshot)
        snapshot.restore()


class ModeIcon(Gtk.Widget):
    def __init__(self):
        super().__init__()
        self.set_size_request(34, 30)
        self.settings = False

    def do_snapshot(self, snapshot):
        x = (self.get_width() - 22) // 2
        y = (self.get_height() - 16) // 2
        color = self.get_color()
        blocks = ((0, 4), (6, 16)) if self.settings else ((0, 4), (6, 4), (12, 4), (18, 4))
        for row in range(3):
            for left, width in blocks:
                snapshot.append_color(color, Graphene.Rect().init(x + left, y + row * 6, width, 4))


class NavigationButton(Gtk.Button):
    def __init__(self, label, duration_ms):
        super().__init__(hexpand=True, focus_on_click=False)
        overlay = Gtk.Overlay()
        overlay.set_child(Gtk.Label(label=label))
        self.ripple = Gtk.Box(halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER,
                              can_target=False, visible=False)
        self.ripple.add_css_class("nav-tap")
        overlay.add_overlay(self.ripple)
        overlay.set_clip_overlay(self.ripple, True)
        self.set_child(overlay)
        self.duration_us = duration_ms * 1000
        self.tick = 0
        self.connect("unmap", self._stop)

    def animate(self):
        self.started = None
        self._set_ripple(0)
        self.ripple.set_visible(True)
        if not self.tick:
            self.tick = self.add_tick_callback(self._animate)

    def _set_ripple(self, progress):
        diameter = max(1, round(self.get_width() * (0.5 + 0.5 * progress)))
        self.ripple.set_size_request(diameter, diameter)
        self.ripple.set_opacity(0.3 * (1 - progress))

    def _animate(self, _widget, clock, *_args):
        now = clock.get_frame_time()
        if self.started is None:
            self.started = now
        progress = (now - self.started) / self.duration_us
        if progress >= 1:
            self.tick = 0
            self.ripple.set_visible(False)
            return GLib.SOURCE_REMOVE
        self._set_ripple(progress)
        return GLib.SOURCE_CONTINUE

    def _stop(self, *_args):
        if self.tick:
            self.remove_tick_callback(self.tick)
            self.tick = 0
        self.ripple.set_visible(False)
