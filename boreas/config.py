"""Persistent settings (/etc/boreas/config.json)."""

from __future__ import annotations

import contextlib
import copy
import json
import os
import re
import tempfile

from . import aura, hw, ryzen
from .keyactions import FAN_KEY_ACTIONS, KEY_ACTION_IDS

PATH = os.environ.get("BOREAS_CONFIG", "/etc/boreas/config.json")
MAX_MODES = 20
KEY_ACTIONS = {"rog_key": KEY_ACTION_IDS, "fan_key": FAN_KEY_ACTIONS, "aura_key": KEY_ACTION_IDS}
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
        "hyst_up": None,  # fan ramp up 1..5 (fan response); None = the firmware's own value
        "hyst_down": None,  # fan ramp down 1..5; None = the firmware's own value
        "fw_profile": None,  # firmware platform_profile: None = the base's own, else quiet | balanced | performance
        "cpu_epp": "auto",  # energy_performance_preference: auto = follows cpu_boost, else one of hw.EPP_NAMES
        "cpu_cores": None,  # logical CPUs kept online; None = all
        "smu_limits": {},  # CPU tuning: ryzen.LIMIT_KINDS name -> value; unset = the firmware's own
        "co_all": None,  # CPU tuning: Curve Optimizer all-core offset -30..-1; None = not set
        "gpu_apply": False,  # write gpu_tune to the NVIDIA driver (off until the user turns it on)
        "gpu_tune": {},  # GPU_TUNE_RANGES keys; a missing or None value leaves the driver's own value
    }


def _int(v) -> bool:
    return type(v) is int  # bool is not a number here


def _curve(v) -> list | None:
    """A stored fan curve: 16 numbers, anything else counts as not saved."""
    return v if isinstance(v, list) and len(v) == 16 and all(_int(x) for x in v) else None


# the only names a mode may carry: each one becomes a sysfs file the service writes as root
POWER_NAMES = {"ppt": hw.PPT_ATTRS, "nv": hw.NV_ATTRS}
# GPU tuning: the only keys, and the widest values ever stored. The offsets are kept far inside the
# driver's own range (-1000..1000 / -2000..6000 on an RTX 4060 Laptop): large ones crash the GPU.
GPU_CORE_CAP, GPU_MEM_CAP = 250, 500
GPU_TUNE_RANGES = {
    "power_limit_w": (1, 1000),
    "core_offset": (-GPU_CORE_CAP, GPU_CORE_CAP),
    "mem_offset": (-GPU_MEM_CAP, GPU_MEM_CAP),
    "core_lock": (200, 4000),  # MHz, the highest core clock allowed
    "mem_lock": (200, 20000),
}


def gpu_tune_ok(value, ranges: bool = True) -> bool:
    """A gpu_tune object: known keys only, each None or an int (inside the fixed range)."""
    return isinstance(value, dict) and all(
        k in GPU_TUNE_RANGES and (v is None or (_int(v) and (
            not ranges or GPU_TUNE_RANGES[k][0] <= v <= GPU_TUNE_RANGES[k][1])))
        for k, v in value.items())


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


HYST_KEYS = ("hyst_up", "hyst_down")  # not fan_*: every fan_* key is a curve


def _hyst(v) -> bool:
    return v is None or (_int(v) and 1 <= v <= 5)


def check_mode_fields(data) -> None:
    """Type checks for mode fields arriving over the socket; ValueError names the field.

    What is stored is applied again at every boot, so a wrong type must be refused here."""
    if not isinstance(data, dict):
        raise ValueError("Mode data must be an object")
    for key, value in data.items():
        if key == "name":
            ok = isinstance(value, str)
        elif key in ("fans_apply", "power_apply", "gpu_apply"):
            ok = isinstance(value, bool)
        elif key == "gpu_tune":
            # the offsets and the power limit get their own messages in the service
            ok = gpu_tune_ok(value, ranges=False) and all(
                v is None or GPU_TUNE_RANGES[k][0] <= v <= GPU_TUNE_RANGES[k][1]
                for k, v in value.items() if k in ("core_lock", "mem_lock"))
        elif key in ("ppt", "nv"):
            ok = isinstance(value, dict) and all(k in POWER_NAMES[key] and (v is None or _int(v))
                                                 for k, v in value.items())
        elif key == "battery":
            ok = _battery(value)
        elif key in HYST_KEYS:
            ok = _hyst(value)
        elif key.startswith("fan_"):
            ok = value is None or isinstance(value, list)
        elif key == "smu_limits":
            ok = isinstance(value, dict) and all(k in ryzen.LIMIT_KINDS and _int(v) for k, v in value.items())
        elif key == "co_all":
            ok = value is None or _int(value)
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
    sanitize_cpu_fields(entry)
    limits = entry.get("smu_limits") if isinstance(entry.get("smu_limits"), dict) else {}
    entry["smu_limits"] = {k: v for k, v in limits.items()
                           if k in ryzen.LIMIT_KINDS and _int(v)
                           and ryzen.LIMIT_KINDS[k][2] <= v <= ryzen.LIMIT_KINDS[k][3]}
    co = entry.get("co_all")
    entry["co_all"] = co if _int(co) and ryzen.CO_MIN <= co < 0 else None
    for key in ("ppt", "nv"):
        values = entry.get(key) if isinstance(entry.get(key), dict) else {}
        entry[key] = {k: v for k, v in values.items() if k in POWER_NAMES[key] and (v is None or _int(v))}
    for key in ("fan_cpu", "fan_gpu", "fan_mid"):
        entry[key] = _curve(entry.get(key))
    for key in HYST_KEYS:
        entry[key] = entry.get(key) if _hyst(entry.get(key)) else None
    if not _battery(entry.get("battery")):
        entry["battery"] = None
    entry.setdefault("battery", None)
    for key in ("fans_apply", "power_apply"):
        entry[key] = bool(entry.get(key))
    entry["gpu_apply"] = entry.get("gpu_apply") is True
    tune = entry.get("gpu_tune") if isinstance(entry.get("gpu_tune"), dict) else {}
    entry["gpu_tune"] = {k: v for k, v in tune.items() if gpu_tune_ok({k: v})}
    return entry


def sanitize_cpu_fields(entry: dict) -> None:
    """The firmware profile, EPP and CPU thread fields of a mode; a bad value means "not set"."""
    fw = entry.get("fw_profile")
    if fw == "low-power":
        fw = "quiet"
    entry["fw_profile"] = fw if isinstance(fw, str) and fw in hw.PROFILE_BY_BASE.values() else None
    e = entry.get("cpu_epp")
    entry["cpu_epp"] = e if isinstance(e, str) and e in ("auto", *hw.EPP_NAMES) else "auto"
    n = entry.get("cpu_cores")
    # the real clamp happens when the mode is applied, against the machine's own count
    entry["cpu_cores"] = n if type(n) is int and 1 <= n <= 4096 else None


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


# Reserved forms of a game binding's match; a plain executable name never starts with "@".
GAME_ANY = "@any"            # any process a game launcher started (Steam, Heroic, Lutris, Proton)
GAME_STEAM = "@steam:"       # + a Steam app id (or a non-Steam shortcut id)
GAME_PATH = "@path:"         # + the absolute path of the program file (/proc/PID/exe)


def _valid_steam_id(value: str) -> bool:
    return (value.isascii() and value.isdigit() and 1 <= len(value) <= 20 and not value.startswith("0"))


def _valid_program_path(value: str) -> bool:
    return (value.startswith("/") and value != "/" and len(value) <= 300 and value.isprintable()
            and "\0" not in value and value == os.path.normpath(value))


def _valid_reserved_match(value: str) -> bool:
    if value == GAME_ANY:
        return True
    if value.startswith(GAME_STEAM):
        return _valid_steam_id(value[len(GAME_STEAM):])
    if value.startswith(GAME_PATH):
        return _valid_program_path(value[len(GAME_PATH):])
    return False


def valid_game_match(value) -> bool:
    if isinstance(value, str) and value.startswith("@"):
        return _valid_reserved_match(value)
    return (isinstance(value, str) and 1 <= len(value) <= 64 and value == value.strip()
            and value.isprintable() and value == value.lower() and not any(c in value for c in ("/", "\\", "\0")))


def normalize_game_match(value) -> str:
    if not isinstance(value, str) or not value.isprintable():
        raise ValueError("Invalid game executable name")
    if value.strip().startswith("@"):
        value = value.strip()
        if _valid_reserved_match(value):
            return value
        if value.startswith(GAME_STEAM):
            raise ValueError("Invalid Steam app ID")
        if value.startswith(GAME_PATH):
            raise ValueError("Invalid program path")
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
        if not valid_game_match(match) or match in seen:
            continue
        if not (isinstance(profile, str) and profile in profiles):
            profile = None  # a binding may carry a mode only, or follow the game default
        mode = entry.get("mode")
        modes = data.get("modes")
        if not (_int(mode) and isinstance(modes, dict) and str(mode) in modes):
            mode = None
        bindings.append({"match": match, "profile": profile, "mode": mode})
        seen.add(match)
        if len(bindings) == MAX_GAME_PROFILES:
            break
    data["game_profiles"] = bindings
    for key in ("game_profile", "battery_kbd_profile"):
        value = data.get(key)
        data[key] = value if isinstance(value, str) and value in profiles else None
    mode = data.get("game_mode")
    modes = data.get("modes")
    data["game_mode"] = mode if _int(mode) and isinstance(modes, dict) and str(mode) in modes else None


REAPPLY_MIN, REAPPLY_MAX = 5, 3600  # seconds between two checks of the power limits and fan curves


def valid_reapply_seconds(value) -> bool:
    return type(value) is int and (value == 0 or REAPPLY_MIN <= value <= REAPPLY_MAX)


def sanitize_settings(data: dict) -> None:
    """The settings outside the modes: a value of the wrong shape falls back to its default."""
    for key, value in DEFAULT.items():
        data.setdefault(key, copy.deepcopy(value))
    for key in ("mode", "mode_ac", "mode_battery"):
        if not _int(data[key]) or str(data[key]) not in data["modes"]:
            data[key] = DEFAULT[key]
    # Preserve the retired stored backend until the daemon migrates and saves it.
    if data["gpu_backend"] not in ("firmware", "ebpf", "cardwire", "pci"):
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
    if type(data["fn_lock"]) is not bool:
        data["fn_lock"] = None
    data["fan_response"] = data["fan_response"] is True
    d = data["fan_response_default"]
    if not (isinstance(d, list) and len(d) == 2 and all(_int(v) and 1 <= v <= 5 for v in d)):
        data["fan_response_default"] = None
    if not valid_reapply_seconds(data["reapply_seconds"]):
        data["reapply_seconds"] = 0
    if not isinstance(data["cpu_tuning"], bool):
        data["cpu_tuning"] = False
    sanitize_keyboard_light(data)
    sanitize_aura(data)
    sanitize_keyboard_profiles(data)
    sanitize_devices(data)
    sanitize_system(data)


def sanitize_devices(data: dict) -> None:
    """The hardware switches. camera_ports are written to as root: only real USB port paths stay."""
    for key in ("camera_off", "status_led_control"):
        if type(data.get(key)) is not bool:
            data[key] = False
    if type(data.get("status_led")) is not bool:
        data["status_led"] = None
    ports = data.get("camera_ports")
    kept = []
    for port in (ports if isinstance(ports, list) else ()):
        if hw.valid_camera_port(port) and port not in kept:
            kept.append(port)
        if len(kept) == hw.MAX_CAMERA_PORTS:
            break
    data["camera_ports"] = kept


def sanitize_system(data: dict) -> None:
    """The System card: sleep type, lid, nvidia-powerd on battery and the USB-C charger mode."""
    v = data.get("mem_sleep")
    # whether the firmware still offers it is checked when it is written, not here
    data["mem_sleep"] = v if isinstance(v, str) and re.fullmatch(r"[a-z0-9]{1,16}", v) else None
    for key in ("lid_keep_awake", "powerd_battery_stop", "powerd_stopped"):
        if not isinstance(data.get(key), bool):
            data[key] = False
    v = data.get("mode_usbc")
    modes = data.get("modes")
    data["mode_usbc"] = v if _int(v) and isinstance(modes, dict) and str(v) in modes else None


AURA_FIELDS = ("mode", "color", "color2", "speed", "zones", "keys")


def sanitize_aura(data: dict) -> None:
    a = data["aura"]
    # isinstance first: a list or object is not hashable and cannot be looked up in the tables
    if not (isinstance(a, dict) and isinstance(a.get("mode"), str) and a["mode"] in aura.ALL_MODES
            and _color(a.get("color")) and (a.get("color2") is None or _color(a["color2"]))
            and isinstance(a.get("speed", "normal"), str) and a.get("speed", "normal") in aura.SPEEDS
            and _zones(a.get("zones"), needed=a["mode"] == aura.ZONES)
            and (a["mode"] != aura.GRADIENT or _color(a.get("color2")))):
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


def kbd_power_table(value, *, strict: bool = False, base=None) -> dict | None:
    """The keyboard light states {zone: {state: bool}} with every zone and state filled in.

    Not strict (a stored file): unknown zones and states are dropped, a missing or non-bool value is
    on, anything but an object is None. Strict (a request): anything unknown raises ValueError.
    base: the table the given values change (missing values come from it)."""
    if not isinstance(value, dict):
        if strict:
            raise ValueError("invalid keyboard light states")
        return None
    table = {zone: {state: True for state in aura.POWER_STATES} for zone in aura.POWER_ZONES}
    for zone, states in (base or {}).items():
        table[zone].update(states)
    for zone, states in value.items():
        if zone not in aura.POWER_ZONES or not isinstance(states, dict):
            if strict:
                raise ValueError("invalid keyboard light states")
            continue
        for state, on in states.items():
            if state not in aura.POWER_STATES or type(on) is not bool:
                if strict:
                    raise ValueError("invalid keyboard light states")
                continue
            table[zone][state] = on
    return table


def sanitize_keyboard_light(data: dict) -> None:
    """kbd_keep_lit, kbd_brightness_battery and kbd_power: a wrong shape falls back to the default."""
    if not isinstance(data["kbd_keep_lit"], bool):
        data["kbd_keep_lit"] = False
    level = data["kbd_brightness_battery"]
    if not (_int(level) and 0 <= level <= 3):
        data["kbd_brightness_battery"] = None
    table = kbd_power_table(data["kbd_power"])
    # every light on is what the keyboard does by itself: nothing to send
    data["kbd_power"] = None if table is None or all(
        all(states.values()) for states in table.values()) else table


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
    "game_mode": None,  # performance mode while a bound game runs; None = leave the mode alone
    "game_profile": None,  # keyboard profile while a game runs, for bindings without their own
    "battery_kbd_profile": None,  # keyboard profile shown while on battery
    "overdrive": None,
    "rog_key": "open",
    "fan_key": "next_mode",
    "aura_key": "none",  # Fn+F4
    "fan_led": "mode",
    "fn_lock": None,  # None = Boreas never touches the keyboard's Fn lock; True/False = Boreas keeps it
    "camera_off": False,
    "camera_ports": [],  # the USB ports Boreas switched off for the camera (gone from sysfs until switched on)
    "status_led": None,  # None = leave the firmware alone
    "status_led_control": False,  # opt-in for the raw WMI call behind the status LEDs
    # Fan response (ramp up/down) goes through raw ASUS WMI in debugfs: off until the user turns it on.
    "fan_response": False,
    "fan_response_default": None,  # [up, down] the firmware held before Boreas ever wrote it
    "mem_sleep": None,  # sleep type to write at boot and resume; None = Boreas leaves the kernel's choice
    "lid_keep_awake": False,  # hold a logind lid-switch inhibitor
    "powerd_battery_stop": False,  # stop nvidia-powerd on battery
    "powerd_stopped": False,  # bookkeeping: Boreas stopped nvidia-powerd and starts it again on AC
    "mode_usbc": None,  # mode while only a USB-C charger is connected; None = the AC mode
    "reapply_seconds": 0,  # 0 = off; else the power limits and fan curves are checked this often
    "cpu_tuning": False,  # SMU limits and Curve Optimizer; off until the user switches it on
    "kbd_keep_lit": False,  # light the keyboard again while the screen is off (DPMS)
    "kbd_brightness_battery": None,  # keyboard level on battery; None = the same as plugged in
    "kbd_power": None,  # keyboard light states (aura.POWER_STATES); None = never sent, firmware default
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

    def mode_for_profile(self, profile: str, current: int) -> tuple[int, bool]:
        """The mode a firmware profile set outside Boreas (Fn+F5, the desktop) stands for: the
        running mode if it uses that profile, else the first mode that does (Silent, Balanced, Turbo,
        then the custom modes). (mode id, True) then.

        When no mode uses that profile (every mode on it was given another firmware profile), the
        first mode of the next profile in the order Fn+F5 cycles is returned with False: the caller
        writes that mode's own profile, so Fn+F5 steps over the unused profile instead of leaving the
        firmware on a profile no mode asked for."""
        base = hw.BASE_BY_PROFILE.get(profile, hw.BALANCED)
        start = hw.FN_F5_CYCLE.index(base)
        for step in range(len(hw.FN_F5_CYCLE)):
            want = hw.FN_F5_CYCLE[(start + step) % len(hw.FN_F5_CYCLE)]
            if hw.effective_base(self.mode(current)) == want and self.has_mode(current):
                return current, step == 0
            for mode_id in self.mode_list():
                if self.has_mode(mode_id) and hw.effective_base(self.mode(mode_id)) == want:
                    return mode_id, step == 0
        return current, False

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
        if self.data.get("mode_usbc") == mode_id:
            self.data["mode_usbc"] = None
        if self.data.get("game_mode") == mode_id:
            self.data["game_mode"] = None
        for binding in self.data.get("game_profiles", ()):
            if binding.get("mode") == mode_id:
                binding["mode"] = None
