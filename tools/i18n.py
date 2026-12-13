#!/usr/bin/env python3
"""Translation helper for the languages in boreas/locales/ (standard library only).

  python3 tools/i18n.py export <code> <out.json>   every source text with its current translation (or ""),
                                                   plus "_context" (per text) and "_glossary" (terms)
  python3 tools/i18n.py import <code> <in.json>    writes boreas/locales/<code>.py from the filled file
  python3 tools/i18n.py check <code>               checks boreas/locales/<code>.py ("check all": every file)

The core languages (translations.ORDER) live in boreas/translations.py; this tool is for the others.
check exits with 1 when it finds an error; warnings (long translations) do not fail it.
"""

from __future__ import annotations

import ast
import json
import os
import re
import string
import sys
import unicodedata

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOCALES = os.path.join(ROOT, "boreas", "locales")
HEADER = "# Machine-translated draft. Corrections from native speakers are welcome.\n"
CODE = re.compile(r"^[a-z]{2,3}(_[A-Z]{2})?$")
META = ("_context", "_glossary")

# Languages written in Latin script: their translations get the length warning
LATIN_LANGS = {"tr", "es", "fr", "pt", "de", "it", "pl", "nl", "cs", "sv", "hu", "fi", "da", "nb", "sk", "lv",
               "vi", "id", "ro", "ms", "fil", "sl", "lt"}
LENGTH_FACTOR = 2.5
# A word mixing Latin with one of these is a look-alike letter typed in the wrong alphabet (Cyrillic "а" in a
# Latin word, Latin "i" in a Ukrainian one). Write a space between a Latin term and Thai text.
CHECKED_SCRIPTS = {"CYRILLIC", "GREEK", "THAI", "BENGALI", "DEVANAGARI"}
EN_DASH, EM_DASH = chr(0x2013), chr(0x2014)
ARROW_RANGES = ((0x2190, 0x21FF), (0x27F0, 0x27FF), (0x2900, 0x297F))

GLOSSARY = {
    "Boreas, ROG, TUF, Aura, Zephyrus, ASUS, NVIDIA, AMD, Ryzen, KDE, Plasma, Steam":
        "names: never translate or transliterate.",
    "cardwire, cardwired, asusctl, supergfxctl, nvidia-smi, NVML, pkexec, systemctl, DKMS":
        "program and library names: keep exactly, also the lower case.",
    "dGPU, iGPU, GPU, CPU, TGP, PPT, STAPM, EPP, SMT, SMU, EC, PCI, D3cold, BIOS, USB, HDMI, Wi-Fi, Hz, W, °C":
        "technical abbreviations and units: keep as written.",
    "Ultimate, Smart":
        "GPU mode names: kept in English in every existing language (de, fr, ru, ja all write Ultimate and "
        "Smart); a test requires Smart unchanged.",
    "Eco, Turbo":
        "kept as is in Latin-script languages (de: Eco, Turbo; fr writes Éco); transliterated in other scripts "
        "(ru: Эко, Турбо; ja: ターボ).",
    "Standard, Optimized":
        "GPU mode names, translated like ordinary words (de: Standard, Optimiert; fr: Standard, Optimisé; "
        "es: Estándar, Optimizado).",
    "Silent, Balanced, Performance":
        "power mode names, translated (de: Leise, Ausgewogen, Leistung; fr: Silencieux, Équilibré, Performance).",
    "Custom {n}": "translated, the number kept (de: Benutzerdefiniert {n}; fr: Personnalisé {n}).",
    "{name}, {n}, ...":
        "placeholders: copy them exactly, they are filled in at run time; their order may change.",
    "punctuation":
        "keep '...' and the single character '…' as the source has them; no long dashes, no Unicode arrows "
        "(write -> or --> when the source does). Leading and trailing spaces stay as in the source.",
}


def fields(text: str) -> list:
    """The placeholder names in a text, in order (a repeated one counts twice)."""
    return sorted(f for _, f, _, _ in string.Formatter().parse(text) if f is not None and f != "")


def core_sources() -> list:
    """Every source text of the catalog (the key set each language file must have)."""
    if ROOT not in sys.path:
        sys.path.insert(0, ROOT)
    from boreas.translations import _T
    return list(_T)


def locale_path(code: str) -> str:
    if not CODE.match(code or ""):
        raise SystemExit(f"invalid language code: {code!r}")
    return os.path.join(LOCALES, f"{code}.py")


def read_table(path: str) -> dict:
    """T from a language file, read without running it."""
    with open(path, encoding="utf-8") as fh:
        tree = ast.parse(fh.read(), path)
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "T" for t in node.targets):
            table = ast.literal_eval(node.value)
            if not isinstance(table, dict):
                raise ValueError(f"{path}: T is not a dict")
            return table
    raise ValueError(f"{path}: no T = {{...}}")


def _script(ch: str) -> str:
    name = unicodedata.name(ch, "")
    return "" if not name or name.startswith("COMBINING") else name.split()[0]


def mixed_words(text: str) -> list:
    """Words (runs of letters and marks) that mix Latin with Cyrillic, Greek, Thai, Bengali or Devanagari."""
    bad, word = [], ""
    for ch in text + " ":
        if unicodedata.category(ch)[0] in "LM":
            word += ch
            continue
        if word:
            scripts = {_script(c) for c in word}
            if "LATIN" in scripts and scripts & CHECKED_SCRIPTS:
                bad.append(word)
        word = ""
    return bad


def forbidden_chars(text: str, source: str = "") -> list:
    """Long dashes and Unicode arrows in a text (an arrow the source itself has is allowed)."""
    found = [c for c in (EN_DASH, EM_DASH) if c in text]
    found += sorted({c for c in text if c not in source and any(a <= ord(c) <= b for a, b in ARROW_RANGES)})
    return found


def _edges(text: str) -> tuple:
    return text[:len(text) - len(text.lstrip())], text[len(text.rstrip()):]


def check_table(code: str, table: dict, sources) -> tuple:
    """(errors, warnings) for one language's table against the source texts."""
    errors, warnings = [], []
    sources = list(sources)
    missing = [s for s in sources if s not in table]
    extra = [s for s in table if s not in set(sources)]
    errors += [f"missing: {s!r}" for s in missing]
    errors += [f"not in the catalog: {s!r}" for s in extra]
    for src in sources:
        if src not in table:
            continue
        text = table[src]
        if not isinstance(text, str) or not text.strip():
            errors.append(f"empty: {src!r}")
            continue
        try:
            same = fields(text) == fields(src)
        except ValueError as e:
            errors.append(f"broken braces ({e}): {src!r} -> {text!r}")
            continue
        if not same:
            errors.append(f"placeholders {fields(text)} instead of {fields(src)}: {src!r} -> {text!r}")
        if _edges(text) != _edges(src):
            errors.append(f"leading/trailing spaces differ from the source: {src!r} -> {text!r}")
        for word in mixed_words(text):
            errors.append(f"mixed alphabets in {word!r}: {src!r} -> {text!r}")
        bad = forbidden_chars(text, src)
        if bad:
            errors.append(f"long dash or arrow {' '.join(f'U+{ord(c):04X}' for c in bad)}: {src!r} -> {text!r}")
        if code in LATIN_LANGS and len(text) > LENGTH_FACTOR * len(src):
            warnings.append(f"{len(text)} characters for {len(src)}: {src!r} -> {text!r}")
    return errors, warnings


def check(code: str, out=None) -> int:
    """Checks boreas/locales/<code>.py; prints the findings and a summary. Returns the error count."""
    out = out or sys.stdout
    path = locale_path(code)
    sources = core_sources()
    try:
        table = read_table(path)
    except (OSError, SyntaxError, ValueError) as e:
        print(f"{code}: cannot read {os.path.relpath(path, ROOT)}: {e}", file=out)
        return 1
    errors, warnings = check_table(code, table, sources)
    with open(path, encoding="utf-8") as fh:
        whole = fh.read()
    if not whole.startswith(HEADER):
        errors.append("the file does not start with the machine translation header")
    if forbidden_chars(whole):
        errors.append("the file has a long dash or a Unicode arrow")
    for line in errors:
        print(f"{code}: error: {line}", file=out)
    for line in warnings:
        print(f"{code}: warning: {line}", file=out)
    done = sum(1 for s in sources if isinstance(table.get(s), str) and table[s].strip())
    print(f"{code}: {done}/{len(sources)} translated, {len(errors)} errors, {len(warnings)} warnings", file=out)
    return len(errors)


def context(sources) -> dict:
    """A short note per source text: its placeholders and the files that show it."""
    files = {}
    for base, dirs, names in os.walk(os.path.join(ROOT, "boreas")):
        dirs[:] = [d for d in dirs if d not in ("__pycache__", "locales")]
        for name in names:
            if name.endswith(".py") and name != "translations.py":
                path = os.path.join(base, name)
                with open(path, encoding="utf-8") as fh:
                    files[os.path.relpath(path, ROOT)] = fh.read()
    notes = {}
    for src in sources:
        parts = []
        names = fields(src)
        if names:
            parts.append("placeholders: " + ", ".join("{" + n + "}" for n in dict.fromkeys(names)))
        quoted = (json.dumps(src, ensure_ascii=False), repr(src))
        used = sorted(f for f, text in files.items() if any(q in text for q in quoted))
        if used:
            parts.append("used in: " + ", ".join(used[:3]))
            if any(not f.startswith("boreas/gui/") and f != "boreas/i18n.py" for f in used):
                parts.append("may come from the service; translated by matching the whole text")
        if parts:
            notes[src] = "; ".join(parts)
    return notes


def existing(code: str) -> dict:
    path = locale_path(code)
    if os.path.exists(path):
        return read_table(path)
    if ROOT not in sys.path:
        sys.path.insert(0, ROOT)
    from boreas.translations import MESSAGES
    return {src: tr[code] for src, tr in MESSAGES.items() if code in tr}


def export(code: str, out_path: str) -> None:
    sources = core_sources()
    have = existing(code)
    data = {src: have.get(src, "") for src in sources}
    data["_context"] = context(sources)
    data["_glossary"] = GLOSSARY
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
        fh.write("\n")
    print(f"{code}: {sum(1 for s in sources if data[s])}/{len(sources)} already translated -> {out_path}")


def write_table(code: str, table: dict) -> str:
    path = locale_path(code)
    lines = [HEADER, f'"""Interface texts for {code}: English source -> translation (tools/i18n.py import)."""\n',
             "\n", "T = {\n"]
    lines += [f"    {src!r}: {text!r},\n" for src, text in sorted(table.items())]
    lines.append("}\n")
    os.makedirs(LOCALES, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.writelines(lines)
    return path


def import_(code: str, in_path: str) -> int:
    locale_path(code)
    with open(in_path, encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise SystemExit(f"{in_path}: expected a JSON object")
    table = {k: v for k, v in data.items()
             if k not in META and isinstance(k, str) and isinstance(v, str) and v.strip()}
    path = write_table(code, table)
    print(f"{code}: {len(table)} texts -> {os.path.relpath(path, ROOT)}")
    return check(code)


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) == 3 and argv[0] == "export":
        export(argv[1], argv[2])
        return 0
    if len(argv) == 3 and argv[0] == "import":
        return 1 if import_(argv[1], argv[2]) else 0
    if len(argv) == 2 and argv[0] == "check":
        if argv[1] == "all":
            codes = sorted(n[:-3] for n in os.listdir(LOCALES) if n.endswith(".py") and n != "__init__.py")
            if not codes:
                print("no language files in boreas/locales/")
        else:
            codes = [argv[1]]
        return 1 if sum(check(c) for c in codes) else 0
    print(__doc__.strip(), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
