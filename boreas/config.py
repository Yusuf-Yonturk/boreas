"""Persistent settings (/etc/boreas/config.json)."""

from __future__ import annotations

import contextlib
import copy
import json
import os
import tempfile

from . import aura, hw

PATH = os.environ.get("BOREAS_CONFIG", "/etc/boreas/config.json")
MAX_MODES = 20
KEY_ACTIONS = {"rog_key": ("open", "next_mode", "none"), "fan_key": ("next_mode", "none")}
FAN_LED_VALUES = ("mode", "off")
MAX_KBD_PROFILES = 20
MAX_GAME_PROFILES = 50

BUILTIN = {
    hw.SILENT: "Silent",
    hw.BALANCED: "Balanced",
    hw.TURBO: "Turbo",
}
MODE_ORDER = [hw.SILENT, hw.BALANCED, hw.TURBO]


def _mode_entry(base: int, name: str) -> dict:
    return {
        "base": base,
        "name": name,
        "fans_apply": False,
        "fan_cpu": None,
        "fan_gpu": None,
        "fan_mid": None,
        "power_apply": False,
        "ppt": {},
        "nv": {},
        "battery": None,  # None = use the AC limits on battery too
        "cpu_temp": None,  # °C software target; None = no feedback power control
        "cpu_boost": "default",  # default | disabled | efficient | balanced | aggressive | max
        "cpu_governor": "default",  # default | powersave | performance (cpufreq governor)
        "cpu_temp_floor_w": None,  # W; the target never requests ppt_pl1_spl below this (None = firmware minimum)
    }


def _int(v) -> bool:
    return type(v) is int  # bool is not a number here


def _curve(v) -> list | None:
    """A stored fan curve: 16 numbers, anything else counts as not saved."""
    return v if isinstance(v, list) and len(v) == 16 and all(_int(x) for x in v) else None


# the only names a mode may carry: each one becomes a sysfs file the service writes as root
POWER_NAMES = {"ppt": hw.PPT_ATTRS, "nv": hw.NV_ATTRS}


def _battery(value) -> bool:
    return value is None or (isinstance(value, dict) and all(
        key in POWER_NAMES and isinstance(values, dict) and all(
            name in POWER_NAMES[key] and (v is None or _int(v)) for name, v in values.items())
        for key, values in value.items()))


def effective_power(mode: dict, ac: bool) -> tuple[dict, dict]:
    """Battery overrides fall back to the AC value for each missing or unset attribute."""
    battery = None if ac else mode.get("battery")
    result = []
    for key in ("ppt", "nv"):
        values = dict(mode.get(key) or {})
        if battery is not None:
            values.update({n: v for n, v in battery.get(key, {}).items() if v is not None})
        result.append(values)
    return tuple(result)


def check_mode_fields(data) -> None:
    """Type checks for mode fields arriving over the socket; ValueError names the field.

    What is stored is applied again at every boot, so a wrong type must be refused here."""
    if not isinstance(data, dict):
        raise ValueError("Mode data must be an object")
    for key, value in data.items():
        if key == "name":
            ok = isinstance(value, str)
        elif key in ("fans_apply", "power_apply"):
            ok = isinstance(value, bool)
        elif key in ("ppt", "nv"):
            ok = isinstance(value, dict) and all(k in POWER_NAMES[key] and (v is None or _int(v))
                                                 for k, v in value.items())
        elif key == "battery":
            ok = _battery(value)
        elif key.startswith("fan_"):
            ok = value is None or isinstance(value, list)
        else:
            ok = True  # the CPU fields have their own range checks in the service
        if not ok:
            raise ValueError(f"Invalid value for {key}")


def sanitize_mode(entry: dict) -> dict:
    """Coerce a stored mode entry so a hand-edited or stale value cannot stop the service."""
    if not _int(entry.get("base")) or entry["base"] not in hw.PROFILE_BY_BASE:
        entry["base"] = hw.BALANCED
    if not isinstance(entry.get("name"), str):
        entry["name"] = BUILTIN[entry["base"]]
    t = entry.get("cpu_temp")
    entry["cpu_temp"] = t if type(t) is int and hw.TEMP_MIN <= t < hw.TEMP_OFF else None
    if entry.get("cpu_boost") not in hw.CPU_BOOST_MODES:
        entry["cpu_boost"] = "default"
    if entry.get("cpu_governor") not in hw.CPU_GOVERNORS:
        entry["cpu_governor"] = "default"
    f = entry.get("cpu_temp_floor_w")
    entry["cpu_temp_floor_w"] = f if type(f) is int and f > 0 else None
    for key in ("ppt", "nv"):
        values = entry.get(key) if isinstance(entry.get(key), dict) else {}
        entry[key] = {k: v for k, v in values.items() if k in POWER_NAMES[key] and (v is None or _int(v))}
    for key in ("fan_cpu", "fan_gpu", "fan_mid"):
        entry[key] = _curve(entry.get(key))
    if not _battery(entry.get("battery")):
        entry["battery"] = None
    entry.setdefault("battery", None)
    for key in ("fans_apply", "power_apply"):
        entry[key] = bool(entry.get(key))
    return entry


def _color(v) -> bool:
    return isinstance(v, list) and len(v) == 3 and all(_int(x) and 0 <= x <= 255 for x in v)


def _zones(v, needed: bool) -> bool:
    if v is None:
        return not needed
    return isinstance(v, list) and len(v) == aura.ZONE_COUNT and all(_color(c) for c in v)


def valid_profile_id(value) -> bool:
    return (isinstance(value, str) and value.isascii() and value.isdigit()
            and not value.startswith("0"))


def valid_profile_name(value) -> bool:
    return isinstance(value, str) and value.isprintable() and 1 <= len(value.strip()) <= 40


def valid_game_match(value) -> bool:
    return (isinstance(value, str) and 1 <= len(value) <= 64 and value == value.strip()
            and value.isprintable() and value == value.lower() and not any(c in value for c in ("/", "\\", "\0")))


def normalize_game_match(value) -> str:
    if not isinstance(value, str) or not value.isprintable():
        raise ValueError("Invalid game executable name")
    value = value.strip().replace("\\", "/").rsplit("/", 1)[-1].lower()
    if not valid_game_match(value):
        raise ValueError("Invalid game executable name")
    return value


def sanitize_keyboard_profiles(data: dict) -> None:
    profiles = {}
    stored = data.get("kbd_profiles")
    for key, entry in (stored.items() if isinstance(stored, dict) else ()):
        if not valid_profile_id(key) or not isinstance(entry, dict):
            continue
        name = entry.get("name")
        if not valid_profile_name(name):
            continue
        check = {"aura": entry.get("aura")}
        sanitize_aura(check)
        if check["aura"] is None:
            continue
        brightness = entry.get("brightness")
        if brightness is not None and not (_int(brightness) and 0 <= brightness <= 3):
            continue
        profiles[key] = {"name": name.strip(), "aura": copy.deepcopy(check["aura"]),
                         "brightness": brightness}
        if len(profiles) == MAX_KBD_PROFILES:
            break
    data["kbd_profiles"] = profiles
    active = data.get("kbd_profile_active")
    data["kbd_profile_active"] = active if isinstance(active, str) and active in profiles else None
    base = data.get("kbd_base")
    if isinstance(base, dict) and isinstance(base.get("aura"), dict):
        check = {"aura": dict(base["aura"])}
        sanitize_aura(check)
        level = base.get("brightness")
        if not (type(level) is int and 0 <= level <= 3):
            level = None
        base = {"aura": check["aura"], "brightness": level} if check["aura"] is not None else None
    else:
        base = None
    data["kbd_base"] = base
    bindings, seen = [], set()
    stored = data.get("game_profiles")
    for entry in (stored if isinstance(stored, list) else ()):
        if not isinstance(entry, dict):
            continue
        match, profile = entry.get("match"), entry.get("profile")
        if not valid_game_match(match) or not isinstance(profile, str) or profile not in profiles or match in seen:
            continue
        bindings.append({"match": match, "profile": profile})
        seen.add(match)
        if len(bindings) == MAX_GAME_PROFILES:
            break
    data["game_profiles"] = bindings


def sanitize_settings(data: dict) -> None:
    """The settings outside the modes: a value of the wrong shape falls back to its default."""
    for key, value in DEFAULT.items():
        data.setdefault(key, copy.deepcopy(value))
    for key in ("mode", "mode_ac", "mode_battery"):
        if not _int(data[key]) or str(data[key]) not in data["modes"]:
            data[key] = DEFAULT[key]
    # Preserve the retired stored backend until the daemon migrates and saves it.
    if data["gpu_backend"] not in ("firmware", "ebpf", "cardwire"):
        data["gpu_backend"] = "firmware"
    # Match gpu_engine.backend() without importing the engine into config.
    backend = os.environ.get("BOREAS_GPU_BACKEND", data["gpu_backend"])
    if os.environ.get("BOREAS_GPU_BACKEND") == "ebpf":
        backend = "cardwire"
    if (data["gpu_target"] not in ("eco", "standard", "optimized", "ultimate", "smart")
            or (data["gpu_target"] == "smart" and backend != "cardwire")):
        data["gpu_target"] = None
    for key in ("charge_limit", "kbd_brightness", "overdrive"):
        if not _int(data[key]):
            data[key] = None
    for key, choices in KEY_ACTIONS.items():
        if data[key] not in choices:
            data[key] = DEFAULT[key]
    if data["fan_led"] not in FAN_LED_VALUES:
        data["fan_led"] = DEFAULT["fan_led"]
    sanitize_aura(data)
    sanitize_keyboard_profiles(data)


AURA_FIELDS = ("mode", "color", "color2", "speed", "zones", "keys")


def sanitize_aura(data: dict) -> None:
    a = data["aura"]
    # isinstance first: a list or object is not hashable and cannot be looked up in the tables
    if not (isinstance(a, dict) and isinstance(a.get("mode"), str) and a["mode"] in aura.ALL_MODES
            and _color(a.get("color")) and (a.get("color2") is None or _color(a["color2"]))
            and isinstance(a.get("speed", "normal"), str) and a.get("speed", "normal") in aura.SPEEDS
            and _zones(a.get("zones"), needed=a["mode"] == aura.ZONES)):
        data["aura"] = None
        return
    if "keys" in a or a["mode"] == aura.KEYS:
        from .keylayout import LAYOUTS
        known = LAYOUTS["strix17"]["leds"]
        colors = a.get("keys")
        a["keys"] = {k: list(c) for k, c in colors.items() if k in known and _color(c)} \
            if isinstance(colors, dict) else {}
    # Only the checked fields are kept: anything else would be stored and sent back with every status.
    data["aura"] = {key: a[key] for key in AURA_FIELDS if key in a}


DEFAULT = {
    "mode": hw.BALANCED,
    "mode_ac": hw.BALANCED,
    "mode_battery": hw.SILENT,
    "modes": {str(b): _mode_entry(b, n) for b, n in BUILTIN.items()},
    "gpu_target": None,
    "gpu_backend": "firmware",
    "charge_limit": None,
    "kbd_brightness": None,
    "aura": None,
    "kbd_profiles": {},
    "kbd_profile_active": None,
    "kbd_base": None,
    "game_profiles": [],
    "overdrive": None,
    "rog_key": "open",
    "fan_key": "next_mode",
    "fan_led": "mode",
}


class Config:
    def __init__(self, path: str = PATH):
        self.path = path
        self.data = copy.deepcopy(DEFAULT)
        self.load_error = ""  # why an existing file was not used; the service reports it
        loaded = None
        try:
            with open(path) as f:
                loaded = json.load(f)
            if not isinstance(loaded, dict):
                raise ValueError("the top level is not an object")
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            loaded = None
            self.load_error = str(e)
            self._keep_unreadable()
        # An unreadable file starts over like a first run: the service then adopts what the
        # hardware currently holds instead of resetting it.
        self.fresh = loaded is None
        if loaded is None:
            return
        self.data.update({k: v for k, v in loaded.items() if k != "modes"})
        modes = loaded.get("modes")
        for k, v in (modes.items() if isinstance(modes, dict) else ()):
            if not (len(k) <= 2 and k.isascii() and k.isdigit() and int(k) < MAX_MODES
                    and str(int(k)) == k and isinstance(v, dict)):
                continue
            entry = _mode_entry(v.get("base", hw.BALANCED), v.get("name", k))
            entry.update(v)
            if int(k) in BUILTIN:
                entry["base"] = int(k)
            self.data["modes"][k] = sanitize_mode(entry)
        sanitize_settings(self.data)

    def _keep_unreadable(self) -> None:
        """The next save replaces the file; keep what was there for the user to recover."""
        kept = self.path + ".corrupt"
        n = 1
        while os.path.lexists(kept):  # an earlier copy is never replaced
            n += 1
            kept = f"{self.path}.corrupt.{n}"
        try:
            os.replace(self.path, kept)
        except OSError:
            pass

    def save(self) -> None:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(self.path))
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(self.data, f, indent=2)
                f.flush()
                os.fsync(f.fileno())  # a power cut right after the rename must not leave an empty file
            os.chmod(tmp, 0o644)
            os.replace(tmp, self.path)
            # the rename itself has to reach the disk too, or a power cut brings the old file back
            with contextlib.suppress(OSError):
                dfd = os.open(os.path.dirname(self.path), os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(dfd)
                finally:
                    os.close(dfd)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise

    def __getitem__(self, key):
        return self.data[key]

    def __setitem__(self, key, value):
        self.data[key] = value

    def mode(self, mode_id: int) -> dict:
        return self.data["modes"].get(str(mode_id)) or self.data["modes"][str(hw.BALANCED)]

    def has_mode(self, mode_id: int) -> bool:
        return str(mode_id) in self.data["modes"]

    def mode_list(self) -> list[int]:
        custom = sorted(int(k) for k in self.data["modes"] if int(k) not in BUILTIN)
        return MODE_ORDER + custom

    def next_mode(self, current: int, back: bool = False) -> int:
        modes = self.mode_list()
        i = modes.index(current) if current in modes else 0
        return modes[(i + (-1 if back else 1)) % len(modes)]

    def add_mode(self, source: int) -> int:
        for i in range(3, MAX_MODES):
            if str(i) not in self.data["modes"]:
                entry = copy.deepcopy(self.mode(source))
                entry["name"] = f"Custom {i - 2}"
                self.data["modes"][str(i)] = entry
                return i
        raise ValueError("At most 17 custom modes")

    def remove_mode(self, mode_id: int) -> None:
        if mode_id in BUILTIN:
            raise ValueError("A built-in mode cannot be deleted")
        self.data["modes"].pop(str(mode_id), None)
        for key in ("mode", "mode_ac", "mode_battery"):
            if self.data[key] == mode_id:
                self.data[key] = hw.BALANCED
