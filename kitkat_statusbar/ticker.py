"""One-row, upward-scrolling notification ticker."""

from .gtk_runtime import GLib, Graphene, Gtk, Pango


class NotificationTicker(Gtk.Widget):
    def __init__(self, hold_ms: int, slide_ms: int, finished) -> None:
        super().__init__()
        self.add_css_class("ticker-text")
        self.set_hexpand(True)
        self.set_overflow(Gtk.Overflow.HIDDEN)
        self.hold_ms = hold_ms
        self.slide_ms = slide_ms
        self._finished = finished
        self._remaining: str | None = None
        self._line_source: str | None = None
        self._line_count = 0
        self._wrap_width = 0
        self._panes = []
        self._target = None
        self._offset = 0.0
        self._started_us = 0
        self._tick = 0
        self._hold = 0

    def play(self, message: str) -> bool:
        if self.hold_ms <= 0 or not message.strip():
            return False
        self._remaining = message
        self._line_count = 0
        self._advance()
        return True

    def do_size_allocate(self, width, height, baseline) -> None:
        if self._target is not None and width != self._wrap_width:
            self._wrap_line(width)
            self.queue_draw()

    def _wrap_line(self, width: int) -> None:
        if self._target is None or self._line_source is None:
            return
        self._wrap_width = width
        layout = self.create_pango_layout(self._line_source)
        if width > 1:
            layout.set_width(width * Pango.SCALE)
            layout.set_wrap(Pango.WrapMode.WORD_CHAR)
        line = layout.get_line_readonly(0)
        next_line = layout.get_line_readonly(1) if layout.get_line_count() > 1 else None
        # Pango indexes UTF-8 bytes. The next line's start skips the line
        # delimiter but preserves empty paragraphs and significant spaces.
        data = self._line_source.encode("utf-8")
        end = line.length if line is not None else 0
        content = data[:end].decode("utf-8")
        if next_line is not None and next_line.start_index == end and content.endswith((" ", "\t")):
            # Pango gives the final space at a soft wrap zero width. The
            # standalone display layout must not add its width back.
            content = content[:-1]
        self._target.set_text(content, -1)
        self._remaining = data[next_line.start_index:].decode("utf-8") if next_line is not None else None

    def _cancel_sources(self) -> None:
        if self._hold:
            GLib.source_remove(self._hold)
            self._hold = 0
        if self._tick:
            self.remove_tick_callback(self._tick)
            self._tick = 0

    def stop(self) -> None:
        self._cancel_sources()
        self._remaining = self._line_source = None
        self._panes.clear()
        self._target = None
        self._offset = 0.0
        self.queue_draw()

    def _advance(self) -> None:
        self._cancel_sources()
        self._line_source = self._remaining if self._line_count < 5 else None
        self._target = None
        if self._line_source is not None:
            self._line_count += 1
            self._target = self.create_pango_layout("")
            self._target.set_single_paragraph_mode(True)
            self._target.set_ellipsize(Pango.EllipsizeMode.END)
            self._wrap_line(self.get_width())

        # On preemption retain only lines already at or above center, so
        # an interrupted incoming line doesn't scroll through the center.
        self._panes = [(layout, y - self._offset) for layout, y in self._panes
                       if -1 < y - self._offset <= 0]
        self._offset = 0.0
        if self._target is not None:
            self._panes.append((self._target, 1.0))
        if (self.slide_ms > 0 and self.get_mapped()
                and self.get_settings().get_property("gtk-enable-animations")):
            self._started_us = GLib.get_monotonic_time()
            self._tick = self.add_tick_callback(self._animate)
            self.queue_draw()
        else:
            self._settle()

    def _animate(self, _widget, frame_clock, *_data) -> bool:
        elapsed = frame_clock.get_frame_time() - self._started_us
        progress = max(0.0, min(1.0, elapsed / (self.slide_ms * 1000)))
        if progress < 1:
            self._offset = 1 - (1 - progress) ** 3
            self.queue_draw()
            return GLib.SOURCE_CONTINUE
        self._tick = 0
        self._settle()
        return GLib.SOURCE_REMOVE

    def _settle(self) -> None:
        self._panes = [(self._target, 0.0)] if self._target is not None else []
        self._offset = 0.0
        self.queue_draw()
        if self._target is not None:
            self._hold = GLib.timeout_add(self.hold_ms, self._elapsed)
        else:
            self._finished()

    def _elapsed(self) -> bool:
        self._hold = 0
        self._advance()
        return GLib.SOURCE_REMOVE

    def do_snapshot(self, snapshot) -> None:
        width, height = self.get_width(), self.get_height()
        color = self.get_color()
        for layout, y in self._panes:
            if layout.get_width() != width * Pango.SCALE:
                layout.set_width(width * Pango.SCALE)
            _, text_height = layout.get_pixel_size()
            top = (height - text_height) / 2 + (y - self._offset) * height
            snapshot.save()
            snapshot.translate(Graphene.Point().init(0, round(top)))
            snapshot.append_layout(layout, color)
            snapshot.restore()