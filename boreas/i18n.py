"""UI language. Source texts are in English; the translations live in translations.py.

Language choice: BOREAS_LANG environment variable > user setting (~/.config/boreas/boreas.conf)
> language chosen at install (/etc/xdg/boreas/boreas.conf) > English.
"""

from __future__ import annotations

import os
import re
import unicodedata

from .translations import EXTRA, MESSAGES

# code → native name (the menu shows them in this order)
LANGUAGES = {
    "en": "English",
    "tr": "Türkçe",
    "zh": "简体中文",
    "hi": "हिन्दी",
    "es": "Español",
    "ar": "العربية",
    "fr": "Français",
    "pt": "Português (Brasil)",
    "ru": "Русский",
    "de": "Deutsch",
    "ja": "日本語",
}
# native names of the languages in boreas/locales/; each one joins LANGUAGES once its code is in EXTRA
NAMES = {
    "it": "Italiano",
    "ko": "한국어",
    "pl": "Polski",
    "nl": "Nederlands",
    "uk": "Українська",
    "zh_TW": "繁體中文",
    "cs": "Čeština",
    "sv": "Svenska",
    "hu": "Magyar",
    "fi": "Suomi",
    "da": "Dansk",
    "nb": "Norsk bokmål",
    "sk": "Slovenčina",
    "lv": "Latviešu",
    "vi": "Tiếng Việt",
    "id": "Bahasa Indonesia",
    "th": "ไทย",
    "el": "Ελληνικά",
    "ro": "Română",
    "ms": "Bahasa Melayu",
    "bn": "বাংলা",
    "ne": "नेपाली",
    "fil": "Filipino",
    "sr": "Српски",
    "sl": "Slovenščina",
    "lt": "Lietuvių",
    "mk": "Македонски",
}
LANGUAGES.update({code: NAMES[code] for code in NAMES if code in EXTRA})
# locale names that mean one of our languages under another code (matched in lower case)
ALIASES = {
    "zh_tw": "zh_TW", "zh_hk": "zh_TW", "zh_mo": "zh_TW", "zh_hant": "zh_TW",
    "nb": "nb", "no": "nb", "nn": "nb",
    "tl": "fil",
}
RTL = {"ar"}
DEFAULT = "en"

current = DEFAULT
_patterns: list | None = None


def normalize(code: str | None) -> str | None:
    """'tr_TR.UTF-8', 'pt-BR', 'zh_CN' -> 'tr', 'pt', 'zh'; 'zh_TW.UTF-8', 'zh_HK' -> 'zh_TW', 'nn_NO' -> 'nb'.

    The encoding (.UTF-8) and modifier (@euro) go first; then the whole name, then language_region,
    then the bare language are tried, each through ALIASES. Unknown language -> None.
    """
    if not code:
        return None
    name = re.split(r"[.@]", str(code).strip())[0].replace("-", "_").lower()
    parts = [p for p in name.split("_") if p]
    if not parts:
        return None
    known = {c.lower(): c for c in LANGUAGES}
    for candidate in dict.fromkeys(("_".join(parts), "_".join(parts[:2]), parts[0])):
        target = ALIASES.get(candidate, candidate).lower()
        if target in known:
            return known[target]
    return None


def set_language(code: str | None) -> str:
    global current, _patterns
    current = normalize(code) or DEFAULT
    _patterns = None
    return current


def choose(settings=None) -> str:
    """The language code to use (does not apply it)."""
    env = normalize(os.environ.get("BOREAS_LANG"))
    if env:
        return env
    if settings is not None:
        try:
            v = normalize(settings.value("language", ""))
            if v:
                return v
        except Exception:
            pass
    return DEFAULT


def is_rtl() -> bool:
    return current in RTL


def _(text: str) -> str:
    if current == DEFAULT:
        return text
    return MESSAGES.get(text, {}).get(current) or text


def _compiled() -> list:
    """Source texts with placeholders ({name}) → full-match regular expressions."""
    global _patterns
    if _patterns is None:
        _patterns = []
        for src in MESSAGES:
            if "{" not in src:
                continue
            parts = re.split(r"\{(\w+)\}", src)
            rx = "".join(re.escape(p) if i % 2 == 0 else f"(?P<{p}>.+?)" for i, p in enumerate(parts))
            _patterns.append((re.compile(rx + r"\Z", re.S), src))
    return _patterns


def tr_msg(text: str) -> str:
    """Translates an English message from the service; the variable parts ({...}) are translated too."""
    if not text or current == DEFAULT:
        return text
    if text in MESSAGES:
        return _(text)
    for rx, src in _compiled():
        m = rx.match(text)
        if m:
            args = {k: tr_msg(v) for k, v in m.groupdict().items()}
            try:
                return _(src).format(**args)
            except (KeyError, IndexError):
                return text
    return text


def install_order() -> list:
    """The codes in the order install.sh numbers them: names in Latin, Cyrillic or Greek letters first, then
    the other scripts, right-to-left last (each group in LANGUAGES order)."""
    def group(code: str) -> int:
        if code in RTL:
            return 2
        scripts = {unicodedata.name(c, "?").split()[0] for c in LANGUAGES[code] if c.isalpha()}
        return 0 if scripts <= {"LATIN", "CYRILLIC", "GREEK"} else 1
    return sorted(LANGUAGES, key=group)


def _cells(text: str) -> int:
    """Terminal columns a text takes: wide CJK characters two, combining marks none."""
    return sum(0 if unicodedata.category(c) in ("Mn", "Me", "Cf") else
               2 if unicodedata.east_asian_width(c) in ("W", "F") else 1 for c in text)


def install_menu(width: int = 80) -> str:
    """install.sh's numbered language menu, in as many columns (up to 3) as the terminal width allows.
    Each line starts with a left-to-right mark (U+200E) so a terminal does not reverse a line with Arabic."""
    entries = [f"{n:>3}) {LANGUAGES[c]} ({c})" for n, c in enumerate(install_order(), 1)]
    col = max(_cells(e) for e in entries) + 3
    cols = next((k for k in (3, 2) if k * col <= width), 1)
    rows = -(-len(entries) // cols)
    lines = []
    for r in range(rows):
        cells = [entries[i] for i in range(r, len(entries), rows)]
        line = "".join(e + " " * (col - _cells(e)) for e in cells[:-1]) + cells[-1]
        lines.append(chr(0x200E) + line)
    return "\n".join(lines)


def install_cli(what: str) -> None:
    """For install.sh: 'codes' prints the codes in menu order, 'menu' prints the menu for this terminal."""
    if what == "codes":
        print(" ".join(install_order()))
    elif what == "menu":
        import shutil
        print(install_menu(shutil.get_terminal_size().columns))


BUILTIN_NAMES = {2: "Silent", 0: "Balanced", 1: "Turbo"}


def mode_name(m: dict) -> str:
    """Display name from the service's mode entry: built-in modes and "Custom N" are translated, user names are kept."""
    if m.get("builtin") and m.get("id") in BUILTIN_NAMES:
        return _(BUILTIN_NAMES[m["id"]])
    n = re.fullmatch(r"(?:Custom|Özel) (\d+)", str(m.get("name", "")))
    return _("Custom {n}").format(n=n.group(1)) if n else str(m.get("name", "?"))
