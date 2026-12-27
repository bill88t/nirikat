"""Self-contained key maps for the tablet keyboard.

Keys use logical values rather than keycodes; the input backend translates them.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Key:
    label: str
    value: str
    weight: float = 1.0
    kind: str = "text"
    alternatives: str = ""
    hint: str = ""


def text(value, alternatives="", hint=""):
    return Key(value, value, alternatives=alternatives, hint=hint)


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
    "en": ("qwertyuiop", "asdfghjkl", "zxcvbnm"),
    "el": ("ςερτυθιοπ", "ασδφγηξκλ", "ζχψωβνμ"),
}


def _letters(row):
    return [text(char, ACCENTS.get(char, "")) for char in row]


def _bottom(language, purpose, numeric=False):
    mode = action("ABC" if numeric else "?123", "letters" if numeric else "symbols", 1.35)
    punctuation = "@" if purpose == "email" else "/" if purpose == "url" else ","
    return [mode, action("◉", "language", 1.05), text(punctuation),
            Key(language.upper(), " ", 4.5, "space"), text("."),
            action("↵", "Return", 1.4), action("⌄", "hide", 1.05)]


def rows(language, mode, purpose, terminal_row=False):
    """Return independently weighted rows of Key instances."""
    language = language if language in LETTERS else "en"
    if mode == "letters":
        top, middle, bottom = LETTERS[language]
        result = [_letters(top), _letters(middle),
                  [action("⇧", "shift", 1.4), *_letters(bottom), action("⌫", "BackSpace", 1.4)],
                  _bottom(language, purpose)]
    elif mode == "symbols":
        result = [[text(c) for c in "1234567890"],
                  [text(c) for c in "@#$%&-+()"],
                  [action("=\\<", "more", 1.4), *[text(c) for c in "*/:;!?'\""],
                   action("⌫", "BackSpace", 1.4)],
                  _bottom(language, purpose, True)]
    elif mode == "more":
        result = [[text(c) for c in "~`|•√π÷×¶∆"],
                  [text(c) for c in "£€¥^°={}\\"],
                  [action("?123", "symbols", 1.4), *[text(c) for c in "<>[]_©®™"],
                   action("⌫", "BackSpace", 1.4)],
                  _bottom(language, purpose, True)]
    else:
        result = [[text(c) for c in "123"], [text(c) for c in "456"],
                  [text(c) for c in "789"],
                  [text("*" if purpose == "phone" else "-"), text("0"),
                   text("#" if purpose == "phone" else "."), action("⌫", "BackSpace")],
                  _bottom(language, purpose, True)]
    if terminal_row:
        result.insert(0, [action("Esc", "Escape"), action("Tab", "Tab"),
                          action("Ctrl", "Control"), action("Alt", "Alt"),
                          action("←", "Left"), action("↓", "Down"),
                          action("↑", "Up"), action("→", "Right")])
    return result
