"""Display preferences of the window and tray (per user, kept in QSettings). No Qt here: testable alone.

The service, its config, boreasctl and the JSON status stay in Celsius; only what the window shows
follows the unit chosen here."""

from __future__ import annotations

import re

TEMP_UNITS = ("c", "f")
TEMP_UNIT = "c"  # the unit the window shows; set at start from the setting, like i18n.current

TRAY_STYLES = ("color", "light", "dark")
# the line color of the plain tray icons: light for a dark panel, dark for a light one
TRAY_MONO = {"light": "#ffffff", "dark": "#1c1c1c"}

# Temperature colors of the tray temperature icons: amber from 80 °C, red from 90 °C
HEAT_WARM, HEAT_HOT = 80, 90

_CELSIUS = re.compile(r"(-?\d+(?:\.\d+)?)(\s?)°C")


def set_temp_unit(code) -> str:
    """Sets the unit the window shows. Anything but 'f' is Celsius."""
    global TEMP_UNIT
    code = str(code or "").strip().lower()
    TEMP_UNIT = code if code in TEMP_UNITS else "c"
    return TEMP_UNIT


def c_to_f(c) -> int:
    return int(round(float(c) * 9 / 5 + 32))


def temp_number(c, unit: str | None = None) -> int:
    """A Celsius value as a whole number in the shown unit."""
    if (unit or TEMP_UNIT) == "f":
        return c_to_f(c)
    return int(round(float(c)))


def temp_celsius(n: int) -> int:
    """The other way round: a number in the shown unit as Celsius."""
    return round((n - 32) * 5 / 9) if TEMP_UNIT == "f" else n


def temp_unit_symbol(unit: str | None = None) -> str:
    return "°F" if (unit or TEMP_UNIT) == "f" else "°C"


def fmt_temp(c, suffix: bool = True) -> str:
    """'67°C' / '153°F'; without suffix the short form '67°' (the letter is left out)."""
    n = temp_number(c)
    return f"{n}{temp_unit_symbol()}" if suffix else f"{n}°"


def localize_text(text: str) -> str:
    """Every 'N °C' in a text (a service message) in the shown unit. In Celsius the text is unchanged."""
    if TEMP_UNIT != "f" or not text:
        return text
    return _CELSIUS.sub(lambda m: f"{c_to_f(m.group(1))}{m.group(2)}°F", text)


def heat_band(c) -> int:
    """0 below 80 °C, 1 from 80 °C, 2 from 90 °C."""
    if c is None:
        return 0
    return 2 if c >= HEAT_HOT else 1 if c >= HEAT_WARM else 0


def get_bool(settings, key: str, default: bool) -> bool:
    """QSettings gives back 'true'/'false' strings from the file and real bools within a run."""
    value = settings.value(key, default)
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        v = value.strip().lower()
        if v in ("true", "1", "yes", "on"):
            return True
        if v in ("false", "0", "no", "off"):
            return False
    return default


def get_choice(settings, key: str, allowed, default: str) -> str:
    value = settings.value(key, default)
    return value if isinstance(value, str) and value in allowed else default


def tray_style(settings) -> str:
    return get_choice(settings, "tray_style", TRAY_STYLES, "color")


def tray_mono(style: str):
    """The single line color of a plain tray icon, or None for the colored one."""
    return TRAY_MONO.get(style)
