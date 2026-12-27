"""One XKB group for US shortcuts and literal Unicode virtual keys."""

import ctypes as C


SPECIAL = {'BackSpace': 14, 'Return': 28, 'Tab': 15, 'Escape': 1,
           'Left': 105, 'Right': 106, 'Up': 103, 'Down': 108}
MODIFIERS = {'Shift': 1, 'Control': 4, 'Alt': 8}  # XKB core Shift, Control, Mod1

# Keep the normal evdev positions for shortcuts and physical-key consumers.
_ROWS = (
    (2, '1234567890-=', '!@#$%^&*()_+'),
    (16, 'qwertyuiop[]', 'QWERTYUIOP{}'),
    (30, "asdfghjkl;'`", 'ASDFGHJKL:"~'),
    (43, '\\zxcvbnm,./', '|ZXCVBNM<>?'),
    (57, ' ', ' '),
)
_EXTRA = ('αβγδεζηθικλμνξοπρσςτυφχψωάέήίόύώϊϋΐΰ' '·;·΄¨€£¥©®°±×÷≠≤≥…–—«»“”‘’•')


def _compile(source):
    lib = C.CDLL('libxkbcommon.so.0')
    lib.xkb_context_new.argtypes = [C.c_int]
    lib.xkb_context_new.restype = C.c_void_p
    lib.xkb_context_unref.argtypes = [C.c_void_p]
    lib.xkb_context_unref.restype = None
    lib.xkb_keymap_new_from_string.argtypes = [C.c_void_p, C.c_char_p, C.c_int, C.c_int]
    lib.xkb_keymap_new_from_string.restype = C.c_void_p
    lib.xkb_keymap_unref.argtypes = [C.c_void_p]
    lib.xkb_keymap_unref.restype = None
    lib.xkb_keymap_get_as_string.argtypes = [C.c_void_p, C.c_int]
    lib.xkb_keymap_get_as_string.restype = C.c_void_p
    free = C.CDLL(None).free
    free.argtypes = [C.c_void_p]
    free.restype = None
    context = lib.xkb_context_new(0)
    if not context:
        raise RuntimeError('No XKB context')
    try:
        keymap = lib.xkb_keymap_new_from_string(context, source.encode(), 1, 0)
        if not keymap:
            raise RuntimeError('Invalid virtual keyboard map')
        try:
            data = lib.xkb_keymap_get_as_string(keymap, 1)
            if not data:
                raise RuntimeError('Cannot serialize virtual keyboard map')
            try:
                return C.string_at(data) + b'\0'
            finally:
                free(data)
        finally:
            lib.xkb_keymap_unref(keymap)
    finally:
        lib.xkb_context_unref(context)


def build_keymap(extra=''):
    codes = []
    symbols = []
    lookup = {}

    def define(code, *names):
        # XKB uses evdev + 8, while the virtual_keyboard.key request does not.
        codes.append(f'<K{code}> = {code + 8};')
        symbols.append(f'key <K{code}> {{ [ {", ".join(names)} ] }};')

    def pair(code, lower, upper):
        lookup[lower] = (code, 0)
        lookup.setdefault(upper, (code, MODIFIERS['Shift']))
        define(code, f'U{ord(lower):04X}', f'U{ord(upper):04X}')

    for name, code in SPECIAL.items():
        lookup[name] = (code, 0)
        define(code, name)
    for start, plain, shifted in _ROWS:
        for code, (lower, upper) in enumerate(zip(plain, shifted, strict=True), start):
            pair(code, lower, upper)
    code = 128
    for char in _EXTRA + extra:
        if char in lookup:
            continue
        upper = char.upper()
        pair(code, char, upper if len(upper) == 1 else char)
        code += 1
    define(42, 'Shift_L')
    define(29, 'Control_L')
    define(56, 'Alt_L')
    source = f'''xkb_keymap {{
        xkb_keycodes "nirikat" {{ minimum = 8; maximum = 255; {" ".join(codes)} }};
        xkb_types "nirikat" {{ include "complete" }};
        xkb_compatibility "nirikat" {{ include "complete" }};
        xkb_symbols "nirikat" {{
            {" ".join(symbols)}
            modifier_map Shift {{ <K42> }};
            modifier_map Control {{ <K29> }};
            modifier_map Mod1 {{ <K56> }};
        }};
    }};'''
    return lookup, _compile(source)
