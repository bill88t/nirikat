"""GTK-thread Wayland input method with a private virtual keyboard fallback."""

import ctypes as C
import errno
import logging
import os
import time

from gi.repository import GLib

from .keyboard_keymap import MODIFIERS, SPECIAL, build_keymap
from .keyboard_wayland import Argument as Arg, Dispatcher, Wayland


_LOG = logging.getLogger(__name__)
_ERRORS = GLib.IO_ERR | GLib.IO_HUP | GLib.IO_NVAL
_PURPOSE = {2: 'number', 3: 'number', 4: 'phone', 5: 'url', 6: 'email',
            8: 'password', 9: 'password'}


class KeyboardInput:
    def __init__(self, on_active):
        self._on_active = on_active
        self._display = self._registry = self._im = self._vk = None
        self._read = self._write = 0
        self._globals = {}
        self._lookup = {}
        self._serial = 0
        self._current = (False, 'normal')
        self._pending = self._current
        self._changes = []
        self._failed = False
        self._unavailable = False
        # Keep the C trampoline alive until all its proxies are gone.
        self._dispatcher = Dispatcher(self._event)
        try:
            wl = self._wl = Wayland()
            self._display = wl.connect(None)
            if not self._display:
                raise RuntimeError('Cannot connect to Wayland')
            self._fd = wl.get_fd(self._display)
            self._registry = wl.request(self._display, 1, Arg(), new=wl.registry)
            self._listen(self._registry)
            self._read = self._watch(GLib.IO_IN, self._readable)
            self._flush()
        except Exception:
            _LOG.exception('Keyboard input initialization failed')
            self.close()

    def _watch(self, condition, callback):
        return GLib.io_add_watch(self._fd, GLib.PRIORITY_DEFAULT, condition | _ERRORS, callback)

    def _listen(self, proxy):
        if self._wl.listen(proxy, self._dispatcher, None, None) != 0:
            raise RuntimeError('Cannot attach Wayland dispatcher')

    def _flush(self):
        if self._wl.flush(self._display) < 0:
            error = C.get_errno()
            if error != errno.EAGAIN:
                raise OSError(error, os.strerror(error))
            if not self._write:
                self._write = self._watch(GLib.IO_OUT, self._writable)
        elif self._write:
            GLib.source_remove(self._write)
            self._write = 0

    def _writable(self, fd, condition):
        self._write = 0
        try:
            if condition & _ERRORS:
                raise ConnectionError('Wayland connection lost')
            self._flush()
        except Exception:
            _LOG.exception('Cannot flush keyboard requests')
            self.close()
        return False

    def _readable(self, fd, condition):
        # Only this watch reads this display. Never dispatch GTK's own display.
        try:
            if condition & _ERRORS or self._wl.dispatch(self._display) < 0:
                raise ConnectionError('Wayland connection lost')
            if self._failed:
                self.close()
                return False
            self._flush()
        except Exception:
            _LOG.exception('Keyboard dispatch failed')
            self.close()
            return False
        # No Python UI callbacks inside libwayland: they may call close().
        changes, self._changes = self._changes, []
        for state in changes:
            if not self._display:
                break
            self._notify(state)
        return bool(self._read)

    def _notify(self, state):
        try:
            self._on_active(*state)
        except Exception:
            _LOG.exception('Keyboard activation callback failed')

    def _event(self, implementation, proxy, opcode, message, args):
        try:
            if proxy == self._registry:
                if opcode == 0:
                    self._bind(args[0].u, args[1].s)
                elif any(name == args[0].u for name, _ in self._globals.values()):
                    _LOG.warning('Keyboard Wayland global was withdrawn')
                    self._failed = True
            elif proxy == self._im:
                self._input_event(opcode, args)
            # wl_seat v1 capabilities are irrelevant; we never grab a device.
        except Exception:
            # ctypes cannot propagate exceptions across the dispatcher ABI.
            _LOG.exception('Cannot process Wayland keyboard event')
            self._failed = True
        return 0

    def _bind(self, name, interface):
        wl = self._wl
        for spec in (wl.seat, wl.im_manager, wl.vk_manager):
            if spec.name == interface:
                break
        else:
            return
        if interface in self._globals:
            return
        proxy = wl.request(self._registry, 0, Arg(u=name), Arg(s=interface), Arg(u=1),
                           Arg(), new=spec)
        self._globals[interface] = (name, proxy)
        if spec is wl.seat:
            self._listen(proxy)
        if wl.seat.name not in self._globals:
            return
        seat = self._globals[wl.seat.name][1]
        if not self._im and not self._unavailable and wl.im_manager.name in self._globals:
            manager = self._globals[wl.im_manager.name][1]
            self._im = wl.request(manager, 0, Arg(o=seat), Arg(), new=wl.im)
            self._listen(self._im)
        if not self._vk and wl.vk_manager.name in self._globals:
            manager = self._globals[wl.vk_manager.name][1]
            self._vk = wl.request(manager, 0, Arg(o=seat), Arg(), new=wl.vk)

    def _input_event(self, opcode, args):
        previous = self._current
        # Activation resets pending fields. Ignore surrounding text entirely.
        if opcode == 0:
            self._pending = (True, 'normal')
        elif opcode == 1:
            self._pending = (False, 'normal')
        elif opcode == 4:
            self._pending = (self._pending[0], _PURPOSE.get(args[1].u, 'normal'))
        elif opcode == 5:
            # commit serial counts *all* done events, including content updates.
            self._serial = (self._serial + 1) & 0xffffffff
            self._current = self._pending
        elif opcode == 6:
            _LOG.warning('Input method unavailable; using virtual keyboard only')
            self._unavailable = True
            self._current = self._pending = (False, 'normal')
            self._wl.request(self._im, 6, destroy=True)
            self._im = None
        if self._current != previous:
            self._changes.append(self._current)

    def send(self, key: str, modifiers: tuple = ()):
        if not self._display or not key or '\0' in key:
            return
        try:
            if self._im and self._current[0] and not modifiers and key not in SPECIAL:
                self._wl.request(self._im, 0, Arg(s=key.encode('utf-8')))
                self._wl.request(self._im, 3, Arg(u=self._serial))
            elif self._vk:
                mask = 0
                for modifier in modifiers:
                    mask |= MODIFIERS[modifier]
                for char in (key,) if key in SPECIAL else key:
                    self._tap(char, mask)
            else:
                _LOG.warning('No virtual keyboard available')
                return
            self._flush()
        except Exception:
            _LOG.exception('Keyboard input failed')

    def _tap(self, key, mask):
        request = self._wl.request
        if key not in self._lookup:
            lookup, data = build_keymap(key if key not in SPECIAL else '')
            fd = os.memfd_create('nirikat-keymap', os.MFD_CLOEXEC)
            with os.fdopen(fd, 'wb') as stream:
                stream.write(data)
                stream.seek(0)
                request(self._vk, 0, Arg(u=1), Arg(h=fd), Arg(u=len(data)))
            self._lookup = lookup
        code, shift = self._lookup[key]
        mask |= shift
        timestamp = (time.monotonic_ns() // 1_000_000) & 0xffffffff
        if mask:
            request(self._vk, 2, Arg(u=mask), Arg(), Arg(), Arg())
        for state in (1, 0):
            request(self._vk, 1, Arg(u=timestamp), Arg(u=code), Arg(u=state))
        if mask:
            request(self._vk, 2, Arg(), Arg(), Arg(), Arg())

    def close(self):
        if not self._display:
            return
        for source in (self._read, self._write):
            if source:
                GLib.source_remove(source)
        self._read = self._write = 0
        wl = self._wl
        for proxy, opcode in ((self._im, 6), (self._vk, 3)):
            if proxy:
                wl.request(proxy, opcode, destroy=True)
        for _, proxy in self._globals.values():
            wl.destroy(proxy)
        self._globals.clear()
        if self._registry:
            wl.destroy(self._registry)
        wl.flush(self._display)
        wl.disconnect(self._display)
        self._display = self._registry = self._im = self._vk = None
        self._dispatcher = None
        if self._current[0]:
            self._current = (False, 'normal')
            self._notify(self._current)
