"""Self-contained key maps for the tablet keyboard.

Keys use logical values rather than keycodes; the input backend translates them.
"""

from dataclasses import dataclass

from .keyboard_keymap import SHIFTED


@dataclass(frozen=True)
class Key:
    label: str
    value: str
    weight: float = 1.0
    kind: str = "text"
    alternatives: str = ""
    shortcut: str = ""


def text(value):
    return Key(value, value)


def action(label, value, weight=1.0):
    return Key(label, value, weight, "action")


# Alternatives are lowercase; the view applies the current Shift state.
ACCENTS = {
    "a": "áàâäãåæ", "c": "çćč", "e": "éèêëē", "i": "íìîïī",
    "n": "ñń", "o": "óòôöõøœ", "s": "ßśš", "u": "úùûüū",
    "y": "ýÿ", "z": "žźż",
    "α": "ά", "ε": "έ", "η": "ή", "ι": "ίϊΐ", "ο": "ό",
    "υ": "ύϋΰ", "ω": "ώ", "ς": "σ",
}

LETTERS = {
    "en": ("qwertyuiop[]", "asdfghjkl;'", "zxcvbnm,./"),
    "el": (";ςερτυθιοπ[]", "ασδφγηξκλ΄'", "ζχψωβνμ,./"),
}
SHIFT_SYMBOLS = {**SHIFTED, "΄": "¨"}

# Tonos, dialytika and their combination. Non-vowels pass through unchanged.
GREEK_MARKS = {
    "΄": str.maketrans("αεηιουωΑΕΗΙΟΥΩϊϋ", "άέήίόύώΆΈΉΊΌΎΏΐΰ"),
    "¨": str.maketrans("ιυΙΥίύ", "ϊϋΪΫΐΰ"),
    "΅": str.maketrans({"ι": "ΐ", "υ": "ΰ", "Ι": "Ϊ\u0301", "Υ": "Ϋ\u0301"}),
}


def _letters(language, row):
    # Keep shortcuts on the same physical QWERTY positions in either language.
    return [Key(char, char, alternatives=ACCENTS.get(char, ""), shortcut=us)
            for char, us in zip(LETTERS[language][row], LETTERS["en"][row], strict=True)]


def _bottom(language, purpose, desktop):
    modifiers = [action("Ctrl", "Control", 1.25), action("Super", "Super", 1.5),
                 action("Alt", "Alt", 1.25)]
    switch = action("Lang", "language", 1.25)
    punctuation = {"email": "@", "url": "/"}.get(purpose)
    if desktop:
        extra = [text(punctuation)] if punctuation else []
        return [*modifiers, action("?123", "symbols", 1.25), *extra,
                Key(language.upper(), " ", 6.5 - len(extra), "space"), switch,
                action("←", "Left"), action("↓", "Down"), action("→", "Right")]
    return [*modifiers, action("ABC", "letters", 1.25), text(punctuation or ","),
            Key(language.upper(), " ", 4.5, "space"), text("."), switch, action("↵", "Return", 2)]


def rows(language, mode, purpose, terminal_row=False):
    """Return independently weighted rows of Key instances."""
    language = language if language in LETTERS else "en"
    functions = [action("Esc", "Escape"), *[action(f"F{i}", f"F{i}") for i in range(1, 13)],
                 action("PrtScr", "Print", 1.5), action("Del", "Delete", 1.5)]
    bottom = _bottom(language, purpose, mode == "letters")
    if mode == "letters":
        # Sixteen units per row: stagger the letters, keep the navigation
        # column fixed and align Up with Down in the inverted T.
        return [
            functions,
            [*[text(c) for c in "`1234567890-="], action("⌫", "BackSpace", 2), action("Home", "Home")],
            [action("Tab", "Tab", 1.5), *_letters(language, 0),
             Key("\\", "\\", 1.5), action("PgUp", "Page_Up")],
            [action("Caps", "caps", 1.75), *_letters(language, 1),
             action("↵", "Return", 2.25), action("PgDn", "Page_Down")],
            [action("⇧", "shift", 2.25), *_letters(language, 2), action("⇧", "shift", 1.75),
             action("↑", "Up"), action("End", "End")],
            bottom,
        ]
    if mode == "symbols":
        result = [[text(c) for c in "1234567890"],
                  [text(c) for c in "@#$%&-+()"],
                  [action("=\\<", "more", 1.4), *[text(c) for c in "*/:;!?'\""],
                   action("⌫", "BackSpace", 1.4)]]
    elif mode == "more":
        result = [[text(c) for c in "~`|•√π÷×¶∆"],
                  [text(c) for c in "£€¥^°={}\\"],
                  [action("?123", "symbols", 1.4), *[text(c) for c in "<>[]_©®™"],
                   action("⌫", "BackSpace", 1.4)]]
    else:
        result = [[text(c) for c in "123"], [text(c) for c in "456"],
                  [text(c) for c in "789"],
                  [text("*" if purpose == "phone" else "-"), text("0"),
                   text("#" if purpose == "phone" else "."), action("⌫", "BackSpace")]]
    if terminal_row:
        result.insert(0, [action("Tab", "Tab"), action("Home", "Home"), action("End", "End"),
                          action("PgUp", "Page_Up"), action("PgDn", "Page_Down"),
                          action("←", "Left"), action("↓", "Down"),
                          action("↑", "Up"), action("→", "Right")])
    return [functions, *result, bottom]
