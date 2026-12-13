"""Key layouts of the on-screen keyboard: plain data, no Qt.

The keyboard sends Linux key codes (linux/input-event-codes.h); the compositor turns them into letters with
the user's own layout. So the labels must match that layout: 'tr' is Turkish Q, 'us' is US QWERTY.

A key is (label, shift_label, code, kind). kind:
  key     a plain key, sent with the sticky modifiers
  shift   a symbol that needs Shift on this layout
  altgr   a symbol that needs AltGr (right Alt) on this layout
  mod     a sticky modifier (Shift, Ctrl, Alt, Super)
  page    switches to the page named in shift_label (code 0)
  close   closes the keyboard (code 0)
"""

from __future__ import annotations

import os
import re

KEY_LEFTSHIFT, KEY_LEFTCTRL, KEY_LEFTALT, KEY_RIGHTALT, KEY_LEFTMETA = 42, 29, 56, 100, 125
KEY_BACKSPACE, KEY_ENTER, KEY_SPACE, KEY_TAB, KEY_ESC = 14, 28, 57, 15, 1

PAGES = ("letters", "symbols", "pc")
SUPPORTED = ("us", "tr")

_QWERTY_CODES = (
    (16, 17, 18, 19, 20, 21, 22, 23, 24, 25),
    (30, 31, 32, 33, 34, 35, 36, 37, 38),
    (44, 45, 46, 47, 48, 49, 50),
)

# Turkish Q: the same physical keys, with the Turkish letters where they sit on a Turkish keyboard
_TR_LETTERS = (
    (("q", "Q"), ("w", "W"), ("e", "E"), ("r", "R"), ("t", "T"), ("y", "Y"), ("u", "U"), ("ı", "I"),
     ("o", "O"), ("p", "P"), ("ğ", "Ğ"), ("ü", "Ü")),
    (("a", "A"), ("s", "S"), ("d", "D"), ("f", "F"), ("g", "G"), ("h", "H"), ("j", "J"), ("k", "K"),
     ("l", "L"), ("ş", "Ş"), ("i", "İ")),
    (("z", "Z"), ("x", "X"), ("c", "C"), ("v", "V"), ("b", "B"), ("n", "N"), ("m", "M"), ("ö", "Ö"),
     ("ç", "Ç")),
)
_TR_CODES = (_QWERTY_CODES[0] + (26, 27), _QWERTY_CODES[1] + (39, 40), _QWERTY_CODES[2] + (51, 52))
_US_LETTERS = (tuple((c, c.upper()) for c in "qwertyuiop"), tuple((c, c.upper()) for c in "asdfghjkl"),
               tuple((c, c.upper()) for c in "zxcvbnm"))

# symbol --> (code, kind) on each layout
_SYMBOLS = {
    "us": {"@": (3, "shift"), "#": (4, "shift"), "$": (5, "shift"), "%": (6, "shift"), "&": (8, "shift"),
           "*": (9, "shift"), "-": (12, "key"), "+": (13, "shift"), "(": (10, "shift"), ")": (11, "shift"),
           "!": (2, "shift"), '"': (40, "shift"), "'": (40, "key"), ":": (39, "shift"), ";": (39, "key"),
           "/": (53, "key"), "?": (53, "shift"), ",": (51, "key"), ".": (52, "key"), "_": (12, "shift"),
           "=": (13, "key"), "[": (26, "key"), "]": (27, "key"), "{": (26, "shift"), "}": (27, "shift"),
           "<": (51, "shift"), ">": (52, "shift"), "\\": (43, "key"), "|": (43, "shift")},
    "tr": {"@": (16, "altgr"), "#": (4, "altgr"), "$": (5, "altgr"), "%": (6, "shift"), "&": (7, "shift"),
           "*": (12, "key"), "-": (13, "key"), "+": (5, "shift"), "(": (9, "shift"), ")": (10, "shift"),
           "!": (2, "shift"), '"': (41, "key"), "'": (3, "shift"), ":": (53, "shift"), ";": (43, "shift"),
           "/": (8, "shift"), "?": (12, "shift"), ",": (43, "key"), ".": (53, "key"), "_": (13, "shift"),
           "=": (11, "shift"), "[": (9, "altgr"), "]": (10, "altgr"), "{": (8, "altgr"), "}": (11, "altgr"),
           "<": (86, "key"), ">": (86, "shift"), "\\": (12, "altgr"), "|": (13, "altgr")},
}
_SYMBOL_ROWS = ("@#$%&*-+()", "!\"':;/?,.", "_=[]{}<>\\|")


def _mod(label, code):
    return (label, label, code, "mod")


def _page(label, target):
    return (label, target, 0, "page")


def _key(label, code):
    return (label, label, code, "key")


def _build(name: str) -> dict:
    letters_src, codes = (_TR_LETTERS, _TR_CODES) if name == "tr" else (_US_LETTERS, _QWERTY_CODES)
    comma, period = (_SYMBOLS[name][","][0], _SYMBOLS[name]["."][0])
    rows = [[(low, up, code, "key") for (low, up), code in zip(row, row_codes)]
            for row, row_codes in zip(letters_src, codes)]
    rows[1] = rows[1] + [_key("Enter", KEY_ENTER)]
    rows[2] = [_mod("Shift", KEY_LEFTSHIFT)] + rows[2] + [_key("Bksp", KEY_BACKSPACE)]
    rows.append([_page("?123", "symbols"), _page("PC", "pc"), _key(",", comma), _key(" ", KEY_SPACE),
                 _key(".", period), ("✕", "", 0, "close")])
    letters = rows

    digits = [(str(d), str(d), 2 + (d - 1) % 10, "key") for d in (1, 2, 3, 4, 5, 6, 7, 8, 9, 0)]
    symbols = [digits + [_key("Bksp", KEY_BACKSPACE)]]
    for chars in _SYMBOL_ROWS:
        symbols.append([(ch, ch, *_SYMBOLS[name][ch]) for ch in chars])
    symbols[-1] = symbols[-1] + [_key("Enter", KEY_ENTER)]
    symbols.append([_page("ABC", "letters"), _page("PC", "pc"), _key(" ", KEY_SPACE), ("✕", "", 0, "close")])

    fkeys = [_key(f"F{n}", code) for n, code in zip(range(1, 13), (59, 60, 61, 62, 63, 64, 65, 66, 67, 68, 87, 88))]
    pc = [
        [_key("Esc", KEY_ESC)] + fkeys[:6],
        fkeys[6:] + [_key("PrtSc", 99)],
        [_key("Tab", KEY_TAB), _key("Ins", 110), _key("Home", 102), _key("PgUp", 104), _key("▲", 103),
         _key("Bksp", KEY_BACKSPACE)],
        [_key("Del", 111), _key("End", 107), _key("PgDn", 109), _key("◀", 105), _key("▼", 108), _key("▶", 106),
         _key("Enter", KEY_ENTER)],
        [_mod("Ctrl", KEY_LEFTCTRL), _mod("Alt", KEY_LEFTALT), _mod("Super", KEY_LEFTMETA),
         _mod("Shift", KEY_LEFTSHIFT), _page("ABC", "letters"), _key(" ", KEY_SPACE), ("✕", "", 0, "close")],
    ]
    return {"letters": letters, "symbols": symbols, "pc": pc}


LAYOUTS = {name: _build(name) for name in SUPPORTED}


def norm_layout(value) -> str:
    """The stored layout choice: 'auto', 'us' or 'tr'; anything else is 'auto'."""
    value = str(value or "").strip().lower()
    return value if value in ("auto",) + SUPPORTED else "auto"


def _entry(value: str | None, index: int = 0, variant: str | None = None) -> str | None:
    """Entry `index` of a comma separated layout list, as 'tr' or 'tr(f)' when it has a variant. The variant
    comes from the entry itself ('us(dvorak)') or from the matching entry of a variant list."""
    items = (value or "").split(",")
    if not 0 <= index < len(items):
        return None
    entry = items[index].strip().lower()
    head, _sep, rest = entry.partition("(")
    head = head.strip()
    if not head:
        return None
    var = rest.rstrip(")").strip() or _item(variant, index)
    return f"{head}({var})" if var else head


def _item(value: str | None, index: int) -> str:
    items = (value or "").split(",")
    return items[index].strip().lower() if 0 <= index < len(items) else ""


def _first(value: str | None, variant: str | None = None) -> str | None:
    return _entry(value, 0, variant)


def _lists_kxkbrc(text: str | None) -> tuple:
    """(LayoutList, VariantList) of [Layout] in kxkbrc, None where missing."""
    group, found = None, {}
    for line in (text or "").splitlines():
        line = line.strip()
        if line.startswith("["):
            group = line
        elif group == "[Layout]" and "=" in line:
            key, value = line.split("=", 1)
            found.setdefault(key.strip(), value.strip())
    return found.get("LayoutList"), found.get("VariantList")


def _lists_xorg(text: str | None) -> tuple:
    def option(name):
        match = re.search(r'Option\s+"' + name + r'"\s+"([^"]*)"', text or "")
        return match.group(1) if match else None
    return option("XkbLayout"), option("XkbVariant")


def from_kde(layouts: list | None, index, variants: str | None = None) -> str | None:
    """org.kde.KeyboardLayouts: getLayoutsList() gives (short name, display name, long name) rows, getLayout()
    the index of the current one. The rows carry no variant: it comes from `variants`, the variant list of the
    same configuration (kxkbrc or the system default), in the same order."""
    try:
        index = int(index)
        if index < 0:
            return None
        return _entry(str(layouts[index][0]), 0, _item(variants, index))
    except (TypeError, ValueError, IndexError, KeyError):
        return None


def from_kxkbrc(text: str | None) -> str | None:
    layouts, variants = _lists_kxkbrc(text)
    return _first(layouts, variants)


def from_xorg(text: str | None) -> str | None:
    """The system layout systemd-localed writes to /etc/X11/xorg.conf.d/00-keyboard.conf (only read)."""
    layouts, variants = _lists_xorg(text)
    return _first(layouts, variants)


def _kde_variants(kde, kxkbrc: str | None, xorg: str | None) -> str | None:
    """The variant list that belongs to KDE's layout list: kxkbrc's when it has its own list, else the system's.
    Only when its layout names agree with KDE's rows, so a stale list never adds a wrong variant."""
    rows = kde[0] if isinstance(kde[0], (list, tuple)) else []
    try:
        names = [str(row[0]).strip().lower() for row in rows]
    except (TypeError, IndexError, KeyError):
        return None
    layouts, variants = _lists_kxkbrc(kxkbrc)
    if not layouts:
        layouts, variants = _lists_xorg(xorg)
    if not layouts:
        return None
    if [item.split("(")[0].strip().lower() for item in layouts.split(",")] != names:
        return None
    if "(" in layouts:  # variants written inside the layout list
        return ",".join(item.partition("(")[2].rstrip(")").strip() for item in layouts.split(","))
    return variants


def _read(file: str) -> str | None:
    try:
        with open(file, encoding="utf-8", errors="replace") as f:
            return f.read(65536)
    except OSError:
        return None


def detect(kde=None, env=None, kxkbrc: str | None = None, xorg: str | None = None) -> str | None:
    """The layout the desktop uses: KDE's current layout, XKB_DEFAULT_LAYOUT, KDE's list, the system default.
    kde is (layouts, index) when KDE answered. A layout with a variant comes back as 'tr(f)'."""
    env = os.environ if env is None else env
    if kxkbrc is None:
        config = env.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
        kxkbrc = _read(os.path.join(config, "kxkbrc"))
    if xorg is None:
        xorg = _read("/etc/X11/xorg.conf.d/00-keyboard.conf")
    if kde is not None:
        try:
            variants = _kde_variants(kde, kxkbrc, xorg)
        except (TypeError, IndexError):
            variants = None
        if name := from_kde(kde[0], kde[1], variants):
            return name
    if name := _first(env.get("XKB_DEFAULT_LAYOUT"), env.get("XKB_DEFAULT_VARIANT")):
        return name
    if name := from_kxkbrc(kxkbrc):
        return name
    return from_xorg(xorg)


def choose_layout(setting, detected: str | None = None) -> tuple[str, bool]:
    """(layout to draw, True when the labels fall back to US because the desktop layout is not supported).
    A variant ('tr(f)', 'us(dvorak)') moves the letters, so it is not supported either."""
    setting = norm_layout(setting)
    if setting != "auto":
        return setting, False
    if detected in SUPPORTED:
        return detected, False
    return "us", detected is not None
