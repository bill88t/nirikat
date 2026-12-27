"""Minimal client bindings for input-method-v2 and virtual-keyboard-v1."""

import ctypes as C


class Argument(C.Union):
    _fields_ = [('u', C.c_uint32), ('s', C.c_char_p), ('o', C.c_void_p),
                ('n', C.c_uint32), ('h', C.c_int32)]


class Interface(C.Structure):
    pass


class Message(C.Structure):
    _fields_ = [('name', C.c_char_p), ('signature', C.c_char_p),
                ('types', C.POINTER(C.POINTER(Interface)))]


Interface._fields_ = [('name', C.c_char_p), ('version', C.c_int),
                      ('method_count', C.c_int), ('methods', C.POINTER(Message)),
                      ('event_count', C.c_int), ('events', C.POINTER(Message))]

P = C.c_void_p
U = C.c_uint32
Dispatcher = C.CFUNCTYPE(C.c_int, P, P, U, C.POINTER(Message), C.POINTER(Argument))


def _interface(name, methods=(), events=()):
    def messages(entries):
        rows = []
        for label, signature, *interfaces in entries:
            types = (C.POINTER(Interface) * len(signature))(
                *(C.pointer(i) if i is not None else None for i in interfaces))
            rows.append(Message(label.encode(), signature.encode(), types))
        return (Message * len(rows))(*rows)

    return Interface(name.encode(), 1, len(methods), messages(methods),
                     len(events), messages(events))


class Wayland:
    def __init__(self):
        lib = self.lib = C.CDLL('libwayland-client.so.0', use_errno=True)

        def bind(name, result, *args):
            function = getattr(lib, 'wl_' + name)
            function.restype = result
            function.argtypes = args
            return function

        self.connect = bind('display_connect', P, C.c_char_p)
        self.disconnect = bind('display_disconnect', None, P)
        self.get_fd = bind('display_get_fd', C.c_int, P)
        self.dispatch = bind('display_dispatch', C.c_int, P)
        self.flush = bind('display_flush', C.c_int, P)
        self.destroy = bind('proxy_destroy', None, P)
        self.listen = bind('proxy_add_dispatcher', C.c_int, P, Dispatcher, P, P)
        self.marshal = bind('proxy_marshal_array_flags', P, P, U, C.POINTER(Interface),
                            U, U, C.POINTER(Argument))

        self.registry = Interface.in_dll(lib, 'wl_registry_interface')
        self.seat = Interface.in_dll(lib, 'wl_seat_interface')
        surface = Interface.in_dll(lib, 'wl_surface_interface')
        popup = _interface('zwp_input_popup_surface_v2', [('destroy', '')],
                           [('text_input_rectangle', 'iiii')])
        grab = _interface('zwp_input_method_keyboard_grab_v2', [('release', '')], [
            ('keymap', 'uhu'), ('key', 'uuuu'), ('modifiers', 'uuuuu'), ('repeat_info', 'ii')])
        self.im = _interface('zwp_input_method_v2', [
            ('commit_string', 's'), ('set_preedit_string', 'sii'),
            ('delete_surrounding_text', 'uu'), ('commit', 'u'),
            ('get_input_popup_surface', 'no', popup, surface),
            ('grab_keyboard', 'n', grab), ('destroy', ''),
        ], [
            ('activate', ''), ('deactivate', ''), ('surrounding_text', 'suu'),
            ('text_change_cause', 'u'), ('content_type', 'uu'), ('done', ''),
            ('unavailable', ''),
        ])
        self.im_manager = _interface('zwp_input_method_manager_v2', [
            ('get_input_method', 'on', self.seat, self.im), ('destroy', '')])
        self.vk = _interface('zwp_virtual_keyboard_v1', [
            ('keymap', 'uhu'), ('key', 'uuu'), ('modifiers', 'uuuu'), ('destroy', '')])
        self.vk_manager = _interface('zwp_virtual_keyboard_manager_v1', [
            ('create_virtual_keyboard', 'on', self.seat, self.vk)])

    def request(self, proxy, opcode, *args, new=None, destroy=False):
        # All bound versions are 1. libwayland fills the new_id slot itself.
        values = (Argument * len(args))(*args)
        result = self.marshal(proxy, opcode, C.byref(new) if new is not None else None,
                              1, int(destroy), values)
        if new is not None and not result:
            raise RuntimeError(f'Could not create {new.name!r}')
        return result
