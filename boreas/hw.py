"""ASUS hardware access through kernel interfaces (sysfs).

On Linux the asus-wmi / asus-armoury kernel drivers expose the ASUS ACPI (ATKACPI)
DEVS/DSTS calls through sysfs.
The BOREAS_SYSFS_ROOT environment variable gives the tests a fake root directory.
"""

from __future__ import annotations

import glob
import os
import re
from dataclasses import dataclass

ROOT = os.environ.get("BOREAS_SYSFS_ROOT", "")

# mode bases = ACPI throttle_thermal_policy values
BALANCED, TURBO, SILENT = 0, 1, 2
PROFILE_BY_BASE = {BALANCED: "balanced", TURBO: "performance", SILENT: "quiet"}
BASE_BY_PROFILE = {v: k for k, v in PROFILE_BY_BASE.items()}
# treat "low-power" written by power-profiles-daemon as silent
BASE_BY_PROFILE["low-power"] = SILENT

ARMOURY = "/sys/class/firmware-attributes/asus-armoury/attributes"
NB_WMI = "/sys/devices/platform/asus-nb-wmi"
PLATFORM_PROFILE = "/sys/firmware/acpi/platform_profile"
KBD_LED = "/sys/class/leds/asus::kbd_backlight"
DMI_PRODUCT = "/sys/class/dmi/id/product_name"

# legacy names under asus-nb-wmi (fallback when armoury is missing)
NB_WMI_NAMES = {"panel_overdrive": "panel_od", "ppt_pl3_fppt": "ppt_fppt"}

PPT_ATTRS = ("ppt_pl1_spl", "ppt_pl2_sppt", "ppt_pl3_fppt", "ppt_apu_sppt", "ppt_platform_sppt")
NV_ATTRS = ("nv_dynamic_boost", "nv_temp_target")

# models that only keep the power limits together with a custom fan curve
FAN_REQUIRED_MODELS = ("GA402X", "GU604", "G513", "G713R", "G713P", "GU605", "GA605", "G634J",
                       "G834J", "G614J", "G814J", "FX507V", "FX507Z", "FX608", "FA608P", "G614F",
                       "G614R", "G733", "H7606")


def p(path: str) -> str:
    return ROOT + path


def read(path: str) -> str | None:
    try:
        with open(p(path)) as f:
            return f.read().strip()
    except OSError:
        return None


def read_int(path: str) -> int | None:
    v = read(path)
    try:
        return int(v) if v is not None else None
    except ValueError:
        return None


def write(path: str, value) -> None:
    # A single write() call: with open(), an error makes close() try the write a second time;
    # for slow firmware calls (dgpu_disable) that doubled the wait.
    fd = os.open(p(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        os.write(fd, f"{value}\n".encode())
    finally:
        os.close(fd)


def exists(path: str) -> bool:
    return os.path.exists(p(path))


@dataclass
class Attr:
    name: str
    current: int | None
    min: int | None = None
    max: int | None = None
    choices: list[int] | None = None
    default: int | None = None

    def to_dict(self) -> dict:
        return {"current": self.current, "min": self.min, "max": self.max,
                "default": self.default, "choices": self.choices}


def _armoury_dir(name: str) -> str:
    return f"{ARMOURY}/{name}"


def attr_path(name: str) -> str | None:
    # the name becomes a path component of a file root writes to
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_]+", name):
        return None
    if exists(_armoury_dir(name) + "/current_value"):
        return _armoury_dir(name) + "/current_value"
    legacy = f"{NB_WMI}/{NB_WMI_NAMES.get(name, name)}"
    if exists(legacy):
        return legacy
    return None


def get_attr(name: str) -> Attr | None:
    path = attr_path(name)
    if path is None:
        return None
    a = Attr(name, read_int(path))
    d = _armoury_dir(name)
    if exists(d):
        a.min = read_int(d + "/min_value")
        a.max = read_int(d + "/max_value")
        a.default = read_int(d + "/default_value")
        poss = read(d + "/possible_values")
        if poss:
            try:
                a.choices = [int(x) for x in poss.split(";") if x != ""]
            except ValueError:
                pass
    return a


def set_attr(name: str, value: int) -> bool:
    """Returns False when the firmware offers no adjustable range right now.

    nv_dynamic_boost reports min = max = 0 on battery: the feature is off and
    every write, even of 0, fails with EINVAL. Skip instead of failing; the
    value is written again when the mode is re-applied on AC.
    """
    a = get_attr(name)
    if a is None:
        raise ValueError(f"{name} is not available on this device")
    if a.min is not None and a.max is not None and a.min == a.max and not a.choices:
        return False
    if a.min is not None and value < a.min:
        value = a.min
    if a.max is not None and value > a.max:
        value = a.max
    if a.choices and value not in a.choices:
        raise ValueError(f"{name}: invalid value {value}, choices {a.choices}")
    write(attr_path(name), int(value))
    return True


def model() -> str:
    """Model name (e.g. "ROG Strix G713PV_G713PV")."""
    return read(DMI_PRODUCT) or ""


def fan_required() -> bool:
    m = model().upper()
    return any(x in m for x in FAN_REQUIRED_MODELS)


# ---- performance profile ------------------------------------------------------

def get_profile() -> str | None:
    return read(PLATFORM_PROFILE)


def get_profile_choices() -> list[str]:
    v = read(PLATFORM_PROFILE + "_choices")
    return v.split() if v else []


def set_profile(name: str) -> None:
    # ASUS kernels use either quiet or low-power for the same Silent policy.
    # Choose the alias only when the kernel explicitly advertises it.
    if name == "quiet":
        choices = get_profile_choices()
        if "quiet" not in choices and "low-power" in choices:
            name = "low-power"
    write(PLATFORM_PROFILE, name)


# ---- hwmon --------------------------------------------------------------------

def hwmon_by_name(name: str) -> str | None:
    for d in sorted(glob.glob(p("/sys/class/hwmon/hwmon*"))):
        try:
            with open(d + "/name") as f:
                if f.read().strip() == name:
                    return d[len(ROOT):]
        except OSError:
            continue
    return None


def fan_rpms() -> dict[str, int]:
    d = hwmon_by_name("asus")
    out: dict[str, int] = {}
    if not d:
        return out
    for i in (1, 2, 3):
        rpm = read_int(f"{d}/fan{i}_input")
        if rpm is None:
            continue
        label = read(f"{d}/fan{i}_label") or f"fan{i}"
        out[label.replace("_fan", "")] = rpm
    return out


def temps() -> dict[str, int]:
    out: dict[str, int] = {}
    for name, key in (("k10temp", "cpu"), ("coretemp", "cpu"), ("amdgpu", "igpu")):
        d = hwmon_by_name(name)
        if d and key not in out:
            v = read_int(f"{d}/temp1_input")
            if v is not None:
                out[key] = v // 1000
    return out


# ---- battery ------------------------------------------------------------------

def battery_dir() -> str | None:
    for d in sorted(glob.glob(p("/sys/class/power_supply/BAT*"))):
        return d[len(ROOT):]
    return None


def ac_online() -> bool:
    for d in glob.glob(p("/sys/class/power_supply/*")):
        try:
            with open(d + "/type") as f:
                if f.read().strip() not in ("Mains", "USB"):  # USB: a USB-C PD charger
                    continue
            with open(d + "/online") as f:
                if f.read().strip() == "1":
                    return True
        except OSError:
            continue
    return False


def battery_info() -> dict:
    d = battery_dir()
    if not d:
        return {}
    power = read_int(d + "/power_now")
    return {
        "capacity": read_int(d + "/capacity"),
        "status": read(d + "/status"),
        "limit": read_int(d + "/charge_control_end_threshold"),
        "power_w": round(power / 1e6, 1) if power else None,
    }


def set_charge_limit(value: int) -> int:
    """Returns the limit that was written (40..100)."""
    d = battery_dir()
    if not d:
        raise ValueError("Battery not found")
    value = max(40, min(100, int(value)))
    write(d + "/charge_control_end_threshold", value)
    return value


# ---- keyboard light -----------------------------------------------------------

def kbd_brightness() -> tuple[int | None, int | None]:
    return read_int(KBD_LED + "/brightness"), read_int(KBD_LED + "/max_brightness")


def set_kbd_brightness(value: int) -> int:
    """Returns the level that was written (0..max_brightness)."""
    _, mx = kbd_brightness()
    value = max(0, min(mx or 3, int(value)))
    write(KBD_LED + "/brightness", value)
    return value


# ---- CPU boost & energy performance preference (EPP) --------------------------

CPU_BOOST_PATH = "/sys/devices/system/cpu/cpufreq/boost"
CPU_BOOST_MODES = ("default", "disabled", "efficient", "balanced", "aggressive", "max")
EPP_BY_BOOST_MODE = {
    "efficient": "power",
    "balanced": "balance_power",
    "aggressive": "balance_performance",
    "max": "performance",
}
DEFAULT_EPP_BY_BASE = {
    SILENT: "power",
    BALANCED: "balance_performance",
    TURBO: "performance",
}


def cpu_boost_paths() -> list[str]:
    """Global cpufreq/boost, or the per-policy boost files amd-pstate exposes instead."""
    if exists(CPU_BOOST_PATH):
        return [CPU_BOOST_PATH]
    return sorted(f[len(ROOT):] for f in glob.glob(p("/sys/devices/system/cpu/cpu[0-9]*/cpufreq/boost")))


def cpu_boost_supported() -> bool:
    return bool(cpu_boost_paths()) or bool(glob.glob(p("/sys/devices/system/cpu/cpu[0-9]*/cpufreq/energy_performance_preference")))


EPP_FALLBACKS = ("balance_power", "balance_performance", "default", "performance", "power")
EPP_GLOB = "/sys/devices/system/cpu/cpu[0-9]*/cpufreq/energy_performance_preference"
# software CPU temperature target range; TEMP_OFF is the UI's Off/Default sentinel
TEMP_MIN, TEMP_OFF = 75, 96


def epp_for_boost_mode(mode: str | None, base: int = BALANCED) -> str:
    """The EPP a CPU boost mode stands for ('default' follows the mode base)."""
    mode = (mode or "default").lower()
    if mode == "disabled":
        return "power"
    return EPP_BY_BOOST_MODE.get(mode, DEFAULT_EPP_BY_BASE.get(base, "balance_performance"))


def cpu_epp_files() -> list[str]:
    return sorted(f[len(ROOT):] for f in glob.glob(p(EPP_GLOB)))


def cpu_epp() -> str | None:
    files = cpu_epp_files()
    return read(files[0]) if files else None


def cpu_boost_enabled() -> bool | None:
    paths = cpu_boost_paths()
    if not paths:
        return None
    v = read_int(paths[0])
    return None if v is None else bool(v)


def set_boost_enabled(on: bool) -> None:
    """Write cpufreq/boost (global or per policy) with readback; OSError without a boost file."""
    paths = cpu_boost_paths()
    if not paths:
        raise OSError("cpufreq/boost is not available on this system")
    value = 1 if on else 0
    errors = []
    for rel in paths:
        try:
            write(rel, value)
            if read_int(rel) != value:
                raise OSError("boost readback mismatch")
        except OSError as exc:
            errors.append(f"{rel}: {exc}")
    if on:
        errors += _lift_max_freq()
    if errors:
        raise OSError("; ".join(errors))


def _lift_max_freq() -> list[str]:
    """Raise scaling_max_freq back to cpuinfo_max_freq on every policy.

    With boost off amd-pstate lowers scaling_max_freq to the base clock; turning boost on again
    raises cpuinfo_max_freq but leaves scaling_max_freq where it was. Without this, every mode after
    a boost-off mode (or after a thermal ladder step) stayed at the base clock until a reboot."""
    errors = []
    for cpuinfo in sorted(glob.glob(p("/sys/devices/system/cpu/cpu[0-9]*/cpufreq/cpuinfo_max_freq"))):
        rel = os.path.dirname(cpuinfo[len(ROOT):]) + "/scaling_max_freq"
        top, cur = read_int(cpuinfo[len(ROOT):]), read_int(rel)
        if top is None or cur is None or cur >= top:
            continue
        try:
            write(rel, top)
            if read_int(rel) != top:
                raise OSError("scaling_max_freq readback mismatch")
        except OSError as exc:
            errors.append(f"{rel}: {exc}")
    return errors


def set_epp(epp: str) -> None:
    """Write the energy performance preference to every policy, with readback.

    Policies under the performance governor are skipped: the kernel fixes their EPP and
    rejects writes. A preference the policy does not offer falls back to the nearest one."""
    errors = []
    for rel in cpu_epp_files():
        if read(os.path.dirname(rel) + "/scaling_governor") == "performance":
            continue
        avail = (read(os.path.dirname(rel) + "/energy_performance_available_preferences") or "").split()
        target_epp = epp
        if avail and target_epp not in avail:
            target_epp = next((f for f in EPP_FALLBACKS if f in avail), epp)
        try:
            write(rel, target_epp)
            if read(rel) != target_epp:
                raise OSError("EPP readback mismatch")
        except OSError as exc:
            errors.append(f"{rel}: {exc}")
    if errors:
        raise OSError("; ".join(errors))


def set_cpu_boost(mode: str | None, base: int = BALANCED) -> None:
    """Apply CPU boost and EPP policy ('default', 'disabled', 'efficient', 'balanced', 'aggressive', 'max')."""
    mode = (mode or "default").lower()
    if mode not in CPU_BOOST_MODES:
        raise ValueError(f"Invalid CPU boost mode: {mode}")
    errors = []
    if cpu_boost_paths():
        try:
            set_boost_enabled(mode != "disabled")
        except OSError as exc:
            errors.append(str(exc))
    elif mode == "disabled":
        # EPP alone cannot switch boost off; say so instead of pretending.
        errors.append("cpufreq/boost is not available on this system, only EPP was applied")
    try:
        set_epp(epp_for_boost_mode(mode, base))
    except OSError as exc:
        errors.append(str(exc))
    if errors:
        raise OSError("; ".join(errors))


# ---- CPU frequency governor ("power profile") ----------------------------------
# What the desktop's power-profile menu (power-profiles-daemon) switched at the cpufreq level.

CPU_GOVERNORS = ("default", "powersave", "performance")
# the kernel's own default for the driver: schedutil (acpi-cpufreq), else powersave (amd/intel pstate)
DEFAULT_GOVERNOR_ORDER = ("schedutil", "powersave")
GOVERNOR_GLOB = "/sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_governor"


def _governor_files() -> list[str]:
    return sorted(f[len(ROOT):] for f in glob.glob(p(GOVERNOR_GLOB)))


def cpu_governor_available() -> set[str]:
    """Governors that every cpufreq policy advertises (empty when there is no cpufreq)."""
    avail = None
    for rel in _governor_files():
        names = set((read(os.path.dirname(rel) + "/scaling_available_governors") or "").split())
        avail = names if avail is None else avail & names
    return avail or set()


def cpu_governor_choices() -> list[str]:
    """CPU_GOVERNORS selectable on this system; 'default' only when a governor can be restored."""
    avail = cpu_governor_available()
    choices = [g for g in CPU_GOVERNORS if g != "default" and g in avail]
    if not choices or default_cpu_governor(avail) is None:
        return []
    return ["default"] + choices


def default_cpu_governor(avail: set[str] | None = None) -> str | None:
    avail = cpu_governor_available() if avail is None else avail
    return next((g for g in DEFAULT_GOVERNOR_ORDER if g in avail), None)


def cpu_governor() -> str | None:
    files = _governor_files()
    return read(files[0]) if files else None


def set_cpu_governor(mode: str | None) -> None:
    """Write the cpufreq governor to every policy ('default' = the driver's own governor)."""
    mode = mode or "default"
    if mode not in CPU_GOVERNORS:
        raise ValueError(f"Invalid CPU governor: {mode}")
    files = _governor_files()
    if not files:
        if mode != "default":
            raise OSError("cpufreq/scaling_governor is not available on this system")
        return
    target = default_cpu_governor() if mode == "default" else mode
    if target is None:
        return  # nothing known to restore
    errors = []
    for rel in files:
        try:
            if read(rel) != target:
                write(rel, target)
            if read(rel) != target:
                raise OSError("governor readback mismatch")
        except OSError as exc:
            errors.append(f"{rel}: {exc}")
    if errors:
        raise OSError("; ".join(errors))
