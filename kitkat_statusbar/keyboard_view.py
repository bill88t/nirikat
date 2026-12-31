"""Touch-driven, non-focusable KitKat-style keyboard canvas."""

from dataclasses import dataclass
import time

from .gtk_runtime import Gdk, GLib, Graphene, Gsk, Gtk, Pango

from . import keyboard_layouts


@dataclass
class _Touch:
    key: object
    x: float
    y: float
    start_x: float
    start_y: float
    deadline: float
    action_timer: object = None
    lease_timer: object = None
    used: bool = False
    repeated: bool = False
    alternatives: str = ""
    selected: int = 0
    swiped: bool = False


class KeyboardView(Gtk.Widget):
    """Draw keys and translate independent touch sequences into send calls."""

    def __init__(self, options, send, hide):
        super().__init__()
        defaults = {"layouts": ["en", "el"], "font": "Roboto", "font_size": 24,
                    "key_gap": 4, "background": "#000000", "key_background": "#222222",
                    "modifier_background": "#161616", "foreground": "#ffffff",
                    "secondary": "#aaaaaa", "accent": "#33b5e5", "key_preview": False,
                    "long_press_ms": 400, "repeat_delay_ms": 450,
                    "repeat_interval_ms": 50, "double_tap_ms": 300,
                    "terminal_row": False}
        self.options = {**defaults, **options}
        self._interaction_timeout_ms = max(1, min(5000, int(options.get("interaction_timeout_ms", 5000))))
        self._send = send
        self._hide = hide
        self._languages = [lang for lang in self.options["layouts"] if lang in keyboard_layouts.LETTERS] or ["en"]
        self._language_index = 0
        self._purpose = "normal"
        self._mode = "letters"
        self._shift = False
        self._caps = False
        self._last_shift = 0.0
        self._latched = set()
        self._touches = {}
        self._rects = []
        self._geometry_signature = None
        self.set_can_focus(False)
        controller = Gtk.EventControllerLegacy.new()
        controller.connect("event", self._event)
        self.add_controller(controller)
        self.connect("unmap", lambda *_: self.reset())

    @property
    def _language(self):
        return self._languages[self._language_index]

    def set_purpose(self, purpose):
        purpose = purpose if purpose in ("normal", "number", "phone", "email", "url", "password") else "normal"
        if purpose == self._purpose:
            return
        self.reset()
        self._purpose = purpose
        self._mode = "numeric" if purpose in ("number", "phone") else "letters"
        self._shift = self._caps = False
        self._last_shift = 0.0
        self._latched.clear()
        self.queue_draw()

    def reset(self):
        """Cancel every active sequence and source without committing input."""
        for touch in self._touches.values():
            self._cancel_timers(touch)
        self._touches.clear()
        self._latched.clear()
        self._shift = False
        self._last_shift = 0.0
        self.queue_draw()

    def _cancel_action_timer(self, touch):
        source, touch.action_timer = touch.action_timer, None
        if source is not None:
            GLib.source_remove(source)

    def _cancel_timers(self, touch):
        self._cancel_action_timer(touch)
        source, touch.lease_timer = touch.lease_timer, None
        if source is not None:
            GLib.source_remove(source)

    def _expire_touches(self):
        now = time.monotonic()
        for sequence, touch in list(self._touches.items()):
            if now >= touch.deadline:
                self._cancel(sequence)

    def _lease_expired(self, sequence, touch):
        touch.lease_timer = None
        self._expire_touches()
        if self._touches.get(sequence) is touch:
            remaining_ms = max(1, int((touch.deadline - time.monotonic()) * 1000) + 1)
            touch.lease_timer = GLib.timeout_add(remaining_ms, self._lease_expired, sequence, touch)
        return GLib.SOURCE_REMOVE

    def _geometry(self):
        width, height = self.get_allocated_width(), self.get_allocated_height()
        signature = (width, height, self._language, self._mode, self._purpose,
                     bool(self.options["terminal_row"]), self.options["key_gap"])
        if signature == self._geometry_signature:
            return self._rects
        rows = keyboard_layouts.rows(self._language, self._mode, self._purpose,
                                     bool(self.options["terminal_row"]))
        gap = max(0.0, float(self.options["key_gap"]))
        result = []
        row_height = height / len(rows)
        for ri, row in enumerate(rows):
            unit = width / sum(key.weight for key in row)
            x = 0.0
            for key in row:
                cell_width = key.weight * unit
                result.append((key, x, ri * row_height, cell_width, row_height,
                               x + gap / 2, ri * row_height + gap / 2,
                               max(0, cell_width - gap), max(0, row_height - gap)))
                x += cell_width
        self._rects = result
        self._geometry_signature = signature
        return result

    def _hit(self, x, y):
        if x < 0 or y < 0 or x >= self.get_allocated_width() or y >= self.get_allocated_height():
            return None
        for rect in self._geometry():
            if rect[1] <= x < rect[1] + rect[3] and rect[2] <= y < rect[2] + rect[4]:
                return rect[0]
        return None

    def _rect_for(self, key):
        return next((r for r in self._geometry() if r[0] is key), None)

    def _color(self, name):
        rgba = Gdk.RGBA()
        if not rgba.parse(self.options[name]):
            rgba.parse("#ffffff" if name in ("foreground", "secondary") else "#333333")
        return rgba

    def _box(self, snapshot, name, x, y, width, height, radius=0):
        if width <= 0 or height <= 0:
            return
        bounds = Graphene.Rect().init(x, y, width, height)
        if radius:
            clip = Gsk.RoundedRect().init_from_rect(bounds, radius)
            snapshot.push_rounded_clip(clip)
        snapshot.append_color(self._color(name), bounds)
        if radius:
            snapshot.pop()

    def _label(self, snapshot, label, x, y, width, height, size, color="foreground"):
        layout = self.create_pango_layout(label)
        font = Pango.FontDescription()
        font.set_family(str(self.options["font"]))
        font.set_absolute_size(max(1, size) * Pango.SCALE)
        layout.set_font_description(font)
        layout.set_single_paragraph_mode(True)
        layout.set_width(max(0, int(width * Pango.SCALE)))
        layout.set_ellipsize(Pango.EllipsizeMode.END)
        layout.set_alignment(Pango.Alignment.CENTER)
        _, logical = layout.get_pixel_extents()
        snapshot.save()
        snapshot.translate(Graphene.Point().init(x, y + (height - logical.height) / 2 - logical.y))
        snapshot.append_layout(layout, self._color(color))
        snapshot.restore()

    def _upper(self):
        return self._caps or self._shift or any(t.key and t.key.value == "shift" for t in self._touches.values())

    def _display(self, key):
        if key.kind == "text" and self._mode == "letters" and self._upper():
            return key.label.upper()
        return key.label

    def do_snapshot(self, snapshot):
        width, height = self.get_allocated_width(), self.get_allocated_height()
        self._box(snapshot, "background", 0, 0, width, height)
        pressed = [t.key for t in self._touches.values() if t.key]
        for key, _x, _y, _w, _h, x, y, w, h in self._geometry():
            active = any(key is item for item in pressed) or (key.value == "shift" and (self._shift or self._caps)) or key.value in self._latched
            self._box(snapshot, "accent" if active else "key_background" if key.kind == "text" else "modifier_background", x, y, w, h)
            size = min(float(self.options["font_size"]), h * 0.55)
            if len(key.label) > 2:
                size *= 0.7
            self._label(snapshot, self._display(key), x, y, w, h, size)
            if key.alternatives:
                self._label(snapshot, "·", x + w * .68, y, w * .28, h * .3, max(8, size * .5), "secondary")
            if key.value == "shift" and self._caps:
                self._box(snapshot, "foreground", x + w * .3, y + h * .78, w * .4, max(1, h * .035))
        # Previews are painted last, so they can cover neighboring keys without
        # creating a separate focusable surface.
        for touch in self._touches.values():
            if not touch.key or touch.swiped:
                continue
            if touch.alternatives:
                self._draw_alternatives(snapshot, touch)
            elif self.options["key_preview"] and touch.key.kind == "text":
                rect = self._rect_for(touch.key)
                if rect:
                    _, x, y, w, h, *_ = rect
                    pw, ph = min(width, max(w, h * .8)), min(height, h * 1.15)
                    px = max(0, min(width - pw, x + (w - pw) / 2))
                    py = max(0, y - ph if y >= ph else min(height - ph, y + h))
                    self._box(snapshot, "accent", px, py, pw, ph)
                    self._label(snapshot, self._display(touch.key), px, py, pw, ph,
                                min(float(self.options["font_size"]) * 1.4, ph * .6))

    def _alternatives_rect(self, touch):
        rect = self._rect_for(touch.key)
        if not rect:
            return None
        _, x, y, w, h, *_ = rect
        width, height = self.get_allocated_width(), self.get_allocated_height()
        cell = min(max(w, h * .75), width / len(touch.alternatives))
        total = cell * len(touch.alternatives)
        px = max(0, min(width - total, x + w / 2 - cell / 2))
        py = y - h if y >= h else min(height - h, y + h)
        return px, py, cell, h

    def _draw_alternatives(self, snapshot, touch):
        rect = self._alternatives_rect(touch)
        if not rect:
            return
        x, y, cell, height = rect
        for index, value in enumerate(touch.alternatives):
            self._box(snapshot, "accent" if index == touch.selected else "modifier_background", x + index * cell, y, cell, height)
            if self._upper():
                value = value.upper()
            self._label(snapshot, value, x + index * cell, y, cell, height,
                        min(float(self.options["font_size"]), height * .55))

    def _event(self, _controller, event):
        kind = event.get_event_type()
        touch = kind in (Gdk.EventType.TOUCH_BEGIN, Gdk.EventType.TOUCH_UPDATE,
                         Gdk.EventType.TOUCH_END, Gdk.EventType.TOUCH_CANCEL)
        if not touch and event.get_pointer_emulated():
            return True
        sequence = event.get_event_sequence() if touch else "pointer"
        if kind == Gdk.EventType.TOUCH_CANCEL:
            self._cancel(sequence)
            return True
        if kind not in (Gdk.EventType.TOUCH_BEGIN, Gdk.EventType.TOUCH_UPDATE,
                        Gdk.EventType.TOUCH_END, Gdk.EventType.BUTTON_PRESS,
                        Gdk.EventType.BUTTON_RELEASE, Gdk.EventType.MOTION_NOTIFY):
            return False
        if kind in (Gdk.EventType.BUTTON_PRESS, Gdk.EventType.BUTTON_RELEASE) and event.get_button() != 1:
            return False
        valid, x, y = event.get_position()
        native = self.get_native()
        if not valid or native is None or event.get_surface() != native.get_surface():
            self._cancel(sequence)
            return True
        dx, dy = native.get_surface_transform()
        valid, point = native.compute_point(self, Graphene.Point().init(x + dx, y + dy))
        if not valid:
            self._cancel(sequence)
            return True
        if kind in (Gdk.EventType.TOUCH_BEGIN, Gdk.EventType.BUTTON_PRESS):
            self._begin(sequence, point.x, point.y)
        elif kind in (Gdk.EventType.TOUCH_END, Gdk.EventType.BUTTON_RELEASE):
            self._end(sequence, point.x, point.y)
        else:
            self._move(sequence, point.x, point.y)
        return True

    def _begin(self, sequence, x, y):
        self._expire_touches()
        self._cancel(sequence)
        key = self._hit(x, y)
        if key is None:
            return
        touch = _Touch(key, x, y, x, y, time.monotonic() + self._interaction_timeout_ms / 1000)
        self._touches[sequence] = touch
        touch.lease_timer = GLib.timeout_add(self._interaction_timeout_ms, self._lease_expired, sequence, touch)
        self._arm(sequence, touch)
        self.queue_draw()

    def _arm(self, sequence, touch):
        key = touch.key
        if key.alternatives and self._mode == "letters":
            touch.action_timer = GLib.timeout_add(max(1, int(self.options["long_press_ms"])), self._long_press, sequence, touch)
        elif key.value in ("BackSpace", "Left", "Right", "Up", "Down"):
            touch.action_timer = GLib.timeout_add(max(1, int(self.options["repeat_delay_ms"])), self._repeat_start, sequence, touch)

    def _long_press(self, sequence, touch):
        touch.action_timer = None
        self._expire_touches()
        if self._touches.get(sequence) is touch and touch.key and touch.key.alternatives:
            touch.alternatives = touch.key.value + touch.key.alternatives
            touch.selected = 0
            self.queue_draw()
        return GLib.SOURCE_REMOVE

    def _repeat_start(self, sequence, touch):
        touch.action_timer = None
        self._expire_touches()
        if self._touches.get(sequence) is touch and touch.key:
            self._emit(touch.key.value, touch)
            touch.repeated = True
            if self._touches.get(sequence) is touch:
                touch.action_timer = GLib.timeout_add(max(1, int(self.options["repeat_interval_ms"])), self._repeat, sequence, touch)
        return GLib.SOURCE_REMOVE

    def _repeat(self, sequence, touch):
        source, touch.action_timer = touch.action_timer, None
        self._expire_touches()
        if self._touches.get(sequence) is not touch or not touch.key:
            return GLib.SOURCE_REMOVE
        self._emit(touch.key.value, touch)
        if self._touches.get(sequence) is not touch:
            return GLib.SOURCE_REMOVE
        touch.action_timer = source
        return GLib.SOURCE_CONTINUE

    def _move(self, sequence, x, y):
        self._expire_touches()
        touch = self._touches.get(sequence)
        if touch is None:
            return
        moved = (x, y) != (touch.x, touch.y)
        touch.x, touch.y = x, y
        if touch.alternatives:
            rect = self._alternatives_rect(touch)
            if rect and moved:
                px, _py, cell, _h = rect
                touch.selected = max(0, min(len(touch.alternatives) - 1, int((x - px) / cell)))
        elif touch.key and touch.key.kind == "space" and abs(x - touch.start_x) > max(35, self.get_allocated_width() * .08):
            touch.swiped = True
            self._cancel_action_timer(touch)
        elif not touch.swiped and (not touch.key or touch.key.value not in ("shift", "Control", "Alt")):
            key = self._hit(x, y)
            if key is not touch.key:
                self._cancel_action_timer(touch)
                touch.key = key
                touch.repeated = False
                if key:
                    self._arm(sequence, touch)
        self.queue_draw()

    def _cancel(self, sequence):
        touch = self._touches.pop(sequence, None)
        if touch:
            self._cancel_timers(touch)
            self.queue_draw()

    def _end(self, sequence, x, y):
        self._expire_touches()
        touch = self._touches.get(sequence)
        if not touch:
            return
        self._move(sequence, x, y)
        if self._touches.get(sequence) is not touch:
            return
        if time.monotonic() >= touch.deadline:
            self._cancel(sequence)
            return
        self._touches.pop(sequence, None)
        self._cancel_timers(touch)
        key = touch.key
        if touch.swiped:
            self._change_language(1 if x > touch.start_x else -1)
        elif key and not touch.repeated:
            if touch.alternatives:
                value = touch.alternatives[touch.selected]
                self._emit(value.upper() if self._upper() else value, touch)
            else:
                self._activate(key, touch)
        self.queue_draw()

    def _change_language(self, direction=1):
        self._language_index = (self._language_index + direction) % len(self._languages)
        self._mode = "letters"
        self.reset()

    def _activate(self, key, touch):
        value = key.value
        if value == "shift":
            if not touch.used:
                now = time.monotonic()
                if self._caps:
                    self._caps = self._shift = False
                    self._last_shift = 0.0
                elif self._shift and (now - self._last_shift) * 1000 <= int(self.options["double_tap_ms"]):
                    self._caps, self._shift = True, False
                    self._last_shift = 0.0
                else:
                    self._shift = not self._shift
                    self._last_shift = now if self._shift else 0.0
        elif value in ("Control", "Alt"):
            if not touch.used:
                if value in self._latched:
                    self._latched.remove(value)
                else:
                    self._latched.add(value)
        elif value == "language":
            self._change_language()
        elif value in ("symbols", "more", "letters"):
            self.reset()
            self._mode = value
        elif value == "hide":
            self.reset()
            self._hide()
        elif key.kind in ("text", "space"):
            if key.kind == "text" and self._mode == "letters" and self._upper():
                value = value.upper()
            self._emit(value, touch)
        else:
            self._emit(value, touch)

    def _emit(self, value, touch=None):
        self._expire_touches()
        if touch is not None and time.monotonic() >= touch.deadline:
            return
        modifiers = set(self._latched)
        for touch in self._touches.values():
            if touch.key and touch.key.value in ("shift", "Control", "Alt"):
                touch.used = True
                if touch.key.value != "shift":
                    modifiers.add(touch.key.value)
        held_shift = any(t.key and t.key.value == "shift" for t in self._touches.values())
        if value in ("BackSpace", "Return", "Tab", "Escape", "Left", "Right", "Up", "Down") and (self._shift or held_shift):
            modifiers.add("Shift")
        ordered = tuple(name for name in ("Control", "Alt", "Shift") if name in modifiers)
        self._send(value, ordered)
        self._latched.clear()
        if self._shift:
            self._shift = False
            self._last_shift = 0.0
