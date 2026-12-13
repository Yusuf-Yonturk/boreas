"""ASUS hardware access through kernel interfaces (sysfs).

On Linux the asus-wmi / asus-armoury kernel drivers expose the ASUS ACPI (ATKACPI)
DEVS/DSTS calls through sysfs.
The BOREAS_SYSFS_ROOT environment variable gives the tests a fake root directory.
"""

from __future__ import annotations

import glob
import os
import re
import time
from dataclasses import dataclass

ROOT = os.environ.get("BOREAS_SYSFS_ROOT", "")

# mode bases = ACPI throttle_thermal_policy values
BALANCED, TURBO, SILENT = 0, 1, 2
PROFILE_BY_BASE = {BALANCED: "balanced", TURBO: "performance", SILENT: "quiet"}
BASE_BY_PROFILE = {v: k for k, v in PROFILE_BY_BASE.items()}
# treat "low-power" written by power-profiles-daemon as silent
BASE_BY_PROFILE["low-power"] = SILENT
# the order asus-wmi steps through the profiles on Fn+F5
FN_F5_CYCLE = (BALANCED, TURBO, SILENT)

ARMOURY = "/sys/class/firmware-attributes/asus-armoury/attributes"
NB_WMI = "/sys/devices/platform/asus-nb-wmi"
PLATFORM_PROFILE = "/sys/firmware/acpi/platform_profile"
KBD_LED = "/sys/class/leds/asus::kbd_backlight"
DMI_PRODUCT = "/sys/class/dmi/id/product_name"

# legacy names under asus-nb-wmi (fallback when armoury is missing)
NB_WMI_NAMES = {"panel_overdrive": "panel_od", "ppt_pl3_fppt": "ppt_fppt"}

PPT_ATTRS = ("ppt_pl1_spl", "ppt_pl2_sppt", "ppt_pl3_fppt", "ppt_apu_sppt", "ppt_platform_sppt")
NV_ATTRS = ("nv_dynamic_boost", "nv_temp_target", "nv_tgp")
# shown, never written: the dGPU's base TGP on models whose firmware table has it
NV_READONLY = ("nv_base_tgp",)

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


def profile_choices_normalized() -> list[str]:
    """The firmware profiles Boreas can pick on this machine, low-power named quiet."""
    out = []
    for c in get_profile_choices():
        name = "quiet" if c == "low-power" else c
        if name in PROFILE_BY_BASE.values() and name not in out:
            out.append(name)
    return out


def effective_profile(m: dict) -> str:
    """The firmware profile a mode writes: its own choice when the kernel offers it, else its base's."""
    fw = m.get("fw_profile")
    if fw and fw in profile_choices_normalized():
        return fw
    return PROFILE_BY_BASE[m["base"]]


def effective_base(m: dict) -> int:
    """The base whose firmware profile (and firmware fan curve) a mode runs on."""
    return BASE_BY_PROFILE[effective_profile(m)]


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


def _battery_energy(d: str) -> tuple[int | None, int | None, int | None, int | None, int | None]:
    """(full, design, now, drain, volt): the energy files, else the charge files. volt turns a
    micro-unit amount into Wh as amount * volt / 1e12 (1e6 for energy files, the design voltage
    in microvolts for charge files, None when that is unknown)."""
    full, design = read_int(d + "/energy_full"), read_int(d + "/energy_full_design")
    now = read_int(d + "/energy_now")
    if full is not None or design is not None or now is not None:
        return full, design, now, read_int(d + "/power_now"), 1_000_000
    full, design = read_int(d + "/charge_full"), read_int(d + "/charge_full_design")
    now = read_int(d + "/charge_now")
    return full, design, now, read_int(d + "/current_now"), read_int(d + "/voltage_min_design")


def battery_info() -> dict:
    d = battery_dir()
    if not d:
        return {}
    power = read_int(d + "/power_now")
    status = read(d + "/status")
    full, design, now, drain, volt = _battery_energy(d)
    def wh(v):
        return round(v * volt / 1e12, 1) if v is not None and volt else None
    health = None
    if full is not None and design:
        health = max(0, min(100, round(full * 100 / design)))
    cycles = read_int(d + "/cycle_count")
    minutes = None
    if status == "Discharging" and now is not None and drain and drain > 0:
        minutes = int(now * 60 / drain)
    return {
        "capacity": read_int(d + "/capacity"),
        "status": status,
        "limit": read_int(d + "/charge_control_end_threshold"),
        "health": health,
        "energy_full_wh": wh(full),
        "energy_design_wh": wh(design),
        "cycles": cycles if cycles is not None and cycles > 0 else None,
        "minutes_left": minutes,
        **battery_details(d, power),
    }


def _text(path: str, hide: tuple[str, ...] = ()) -> str | None:
    v = read(path)
    return v if v and v not in hide else None


def battery_details(d: str, power: int | None) -> dict:
    """Voltage, maker, chemistry and the live draw. Each is None when the battery does not report it."""
    volt = read_int(d + "/voltage_now")
    design = read_int(d + "/voltage_min_design")
    watts = abs(power) / 1e6 if power else None
    if not watts:
        # charge-based batteries report current_now instead of power_now
        current = read_int(d + "/current_now")
        if current and volt and volt > 0:
            watts = abs(current) * volt / 1e12
    watts = round(watts, 1) if watts else None
    return {
        "power_w": watts or None,  # 0 W ('Not charging') shows no watts, as before
        "voltage_v": round(volt / 1e6, 2) if volt and volt > 0 else None,
        "design_voltage_v": round(design / 1e6, 2) if design and design > 0 else None,
        "manufacturer": _text(d + "/manufacturer"),
        "model": _text(d + "/model_name"),
        "technology": _text(d + "/technology", ("Unknown", "unknown")),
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


def kbd_hw_changed() -> int | None:
    """The level the keyboard's own keys (Fn) last set, where the LED node reports it
    (brightness_hw_changed); None without the file or before the first key press."""
    return read_int(KBD_LED + "/brightness_hw_changed")


def screen_awake() -> bool | None:
    """Whether a connected screen is lit, from the DRM connectors' dpms files: True if one says On,
    False if connected screens report their state and none is On, None if no connected screen says."""
    seen = False
    for d in sorted(glob.glob(p("/sys/class/drm/card*-*"))):
        path = d[len(ROOT):]
        if read(path + "/status") != "connected":
            continue
        dpms = read(path + "/dpms")
        if dpms is None:
            continue
        seen = True
        if dpms == "On":
            return True
    return False if seen else None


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


# the preferences a mode may choose directly (energy_performance_available_preferences)
EPP_NAMES = ("default", "performance", "balance_performance", "balance_power", "power")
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


def cpu_epp_choices() -> list[str]:
    """The EPP_NAMES the first cpufreq policy offers ([] without EPP)."""
    files = cpu_epp_files()
    if not files:
        return []
    avail = (read(os.path.dirname(files[0]) + "/energy_performance_available_preferences") or "").split()
    return [name for name in EPP_NAMES if name in avail]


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
    errors, written = [], {}
    for cpuinfo in sorted(glob.glob(p("/sys/devices/system/cpu/cpu[0-9]*/cpufreq/cpuinfo_max_freq"))):
        rel = os.path.dirname(cpuinfo[len(ROOT):]) + "/scaling_max_freq"
        top, cur = read_int(cpuinfo[len(ROOT):]), read_int(rel)
        if top is None or cur is None or cur >= top:
            continue
        try:
            write(rel, top)
            written[rel] = top
        except OSError as exc:
            errors.append(f"{rel}: {exc}")
    # Right after boost comes back on, some amd-pstate policies still read the old limit for a moment
    # (the boost limit reaches them a little later), so the readback waits up to about 0.2 s in all.
    for attempt in range(11):
        written = {rel: top for rel, top in written.items() if read_int(rel) != top}
        if not written or attempt == 10:
            break
        time.sleep(0.02)
    errors += [f"{rel}: scaling_max_freq readback mismatch" for rel in written]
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


def set_cpu_boost(mode: str | None, base: int = BALANCED, epp: str | None = None) -> None:
    """Apply CPU boost and EPP policy ('default', 'disabled', 'efficient', 'balanced', 'aggressive', 'max').
    epp: one of EPP_NAMES chosen by the mode; None or 'auto' takes the one the boost mode stands for."""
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
        set_epp(epp if epp not in (None, "auto") else epp_for_boost_mode(mode, base))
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


# ---- hardware switches: camera, touchpad, touchscreen ---------------------------

USB_DEVICES = "/sys/bus/usb/devices"
INPUT_CLASS = "/sys/class/input"
SYS_DEVICES = "/sys/devices"
MAX_CAMERA_PORTS = 8
USB_CLASS_VIDEO = "0e"
INPUT_PROP_DIRECT = 0x02
_CAMERA_PORT = re.compile(r"/sys/devices/[A-Za-z0-9_:.\-/]+/[A-Za-z0-9.\-]+-port[0-9]+")
NO_INPUT_DEVICE = {"touchpad": "No touchpad found", "touchscreen": "No touchscreen found"}


def valid_camera_port(path) -> bool:
    """A USB port path as sysfs names it; the only stored string the service writes through."""
    return (isinstance(path, str) and _CAMERA_PORT.fullmatch(path) is not None
            and ".." not in path.split("/") and "//" not in path)


def _real_rel(path: str) -> str | None:
    """The real sysfs path of a (possibly symlinked) path under ROOT, without the ROOT prefix."""
    real = os.path.realpath(p(path))
    root = os.path.realpath(ROOT) if ROOT else ""
    if root and not real.startswith(root + "/"):
        return None
    return real[len(root):]


def _usable_port(path) -> bool:
    """Checked again right before every write: a real port directory under /sys/devices with a disable file."""
    if not valid_camera_port(path):
        return False
    devices = os.path.realpath(p(SYS_DEVICES))
    return (os.path.realpath(p(path)) == devices + path[len(SYS_DEVICES):]
            and os.path.isfile(p(path + "/disable")))


def camera_ports() -> list[str]:
    """The USB ports of the built-in cameras now present: video interfaces on ports that are not a
    user-visible connector (connect_type hotplug, an external webcam)."""
    found: list[str] = []
    for d in sorted(glob.glob(p(USB_DEVICES + "/*:*"))):
        name = os.path.basename(d)
        if read(f"{USB_DEVICES}/{name}/bInterfaceClass") != USB_CLASS_VIDEO:
            continue
        port = _real_rel(f"{USB_DEVICES}/{name.split(':')[0]}/port")
        if port is None or port in found or not _usable_port(port):
            continue
        if read(port + "/connect_type") == "hotplug":
            continue
        found.append(port)
        if len(found) == MAX_CAMERA_PORTS:
            break
    return found


def _camera_port_union(remembered) -> list[str]:
    ports = camera_ports()
    for port in remembered or ():
        if port not in ports and len(ports) < MAX_CAMERA_PORTS and _usable_port(port):
            ports.append(port)
    return ports


def camera_enabled(remembered=()) -> bool | None:
    """None without a camera; False when a camera port is switched off. A switched-off port has no device
    left to find, so the ports Boreas switched off are passed in."""
    ports = _camera_port_union(remembered)
    if not ports:
        return None
    return not any(read_int(port + "/disable") == 1 for port in ports)


def set_camera(enabled: bool, remembered=()) -> list[str]:
    """Switch the camera ports on or off; returns the ports written (to remember while they are off)."""
    ports = _camera_port_union(remembered)
    if not ports:
        raise ValueError("No camera found")
    for port in ports:
        write(port + "/disable", 0 if enabled else 1)
    return ports


def _input_props(rel: str) -> int:
    try:
        return int((read(rel + "/properties") or "0").split()[-1], 16)
    except (IndexError, ValueError):
        return 0


def _is_input(kind: str, rel: str) -> bool:
    name = (read(rel + "/name") or "").casefold()
    if kind == "touchpad":
        return name.endswith("touchpad")
    if name.endswith("touchpad") or "pen" in name.split() or "stylus" in name:
        return False
    return "touchscreen" in name or "touch screen" in name or bool(_input_props(rel) & INPUT_PROP_DIRECT)


def input_devices(kind: str) -> list[str]:
    """The input nodes of a kind ('touchpad' or 'touchscreen') the kernel lets inhibit."""
    if kind not in NO_INPUT_DEVICE:
        raise ValueError("Invalid device name")
    out = []
    for d in sorted(glob.glob(p(INPUT_CLASS + "/input*"))):
        rel = d[len(ROOT):]
        if os.path.isfile(d + "/inhibited") and _is_input(kind, rel):
            out.append(rel)
    return out


def _companions(rel: str) -> list[str]:
    """A touchpad's own 'Mouse' node (same HID device): without the multitouch mode the pointer moves
    through it, so it is switched together with the touchpad. Another mouse is never touched."""
    real = os.path.realpath(p(rel))
    if not real.startswith(os.path.realpath(p(SYS_DEVICES)) + "/") or "/virtual/" in real:
        return []
    parent = os.path.dirname(os.path.dirname(real))
    out = []
    for d in sorted(glob.glob(p(INPUT_CLASS + "/input*"))):
        other = d[len(ROOT):]
        if (other != rel and os.path.isfile(d + "/inhibited")
                and os.path.dirname(os.path.dirname(os.path.realpath(d))) == parent
                and (read(other + "/name") or "").casefold().endswith("mouse")):
            out.append(other)
    return out


def input_enabled(kind: str) -> bool | None:
    """None without such a device; False when every one of them is inhibited."""
    devices = input_devices(kind)
    if not devices:
        return None
    return not all(read_int(d + "/inhibited") == 1 for d in devices)


def set_input_enabled(kind: str, enabled: bool) -> None:
    devices = input_devices(kind)
    if not devices:
        raise ValueError(NO_INPUT_DEVICE[kind])
    targets = list(devices)
    if kind == "touchpad":
        for d in devices:
            targets += [c for c in _companions(d) if c not in targets]
    for d in targets:
        write(d + "/inhibited", 0 if enabled else 1)


# ---- status LEDs (raw ASUS WMI through debugfs; opt-in) -----------------------------

DEBUGFS_WMI = "/sys/kernel/debug/asus-nb-wmi"
STATUS_LED_DEVID = 0x000600C2
WMI_PRESENT = 0x00010000
# asus-wmi prints "DSTS(0x600c2) = 0x10007" and "DEVS(0x600c2, 0x7) = 0x1"; %#x prints a zero as "0"
_WMI_RESULT = re.compile(r"=\s*(0x[0-9a-fA-F]+|[0-9]+)\s*$")


def _wmi_call(devid: int, result: str, param: int | None = None) -> int | None:
    # Only the one whitelisted device: this must never become a generic raw-WMI path.
    if devid != STATUS_LED_DEVID or result not in ("dsts", "devs"):
        raise ValueError("WMI device not permitted")
    if not exists(DEBUGFS_WMI + "/" + result):
        return None
    try:
        write(DEBUGFS_WMI + "/dev_id", f"0x{STATUS_LED_DEVID:08x}")
        if param is not None:
            write(DEBUGFS_WMI + "/ctrl_param", int(param))
        with open(p(DEBUGFS_WMI + "/" + result)) as f:
            m = _WMI_RESULT.search(f.read().strip())
    except OSError:
        return None
    return int(m.group(1), 0) if m else None


def wmi_dsts(devid: int) -> int | None:
    return _wmi_call(devid, "dsts")


def wmi_devs(devid: int, param: int) -> int | None:
    if param not in (0, 7):
        raise ValueError("Invalid status LED setting")
    return _wmi_call(devid, "devs", param)


def status_led() -> bool | None:
    """None when the firmware does not report the status LED device (or debugfs is not there)."""
    raw = wmi_dsts(STATUS_LED_DEVID)
    # 0xFFFFFFFE is ASUS_WMI_UNSUPPORTED_METHOD (0xFFFFFFFF an error): the device is not there, whatever the bits say
    if raw is None or raw in (0xFFFFFFFE, 0xFFFFFFFF) or not raw & WMI_PRESENT:
        return None
    return bool(raw & 0xFFFF)


def set_status_led(on: bool) -> None:
    if type(on) is not bool:
        raise ValueError("Invalid status LED setting")
    if status_led() is None:
        raise ValueError("Status LEDs are not available on this laptop")
    wmi_devs(STATUS_LED_DEVID, 7 if on else 0)
    if status_led() != on:
        raise OSError("The firmware did not change the status LEDs")


# ---- display backlight (fallback when the desktop does not offer it) --------------------

BACKLIGHT = "/sys/class/backlight"
BACKLIGHT_TYPES = ("firmware", "platform", "raw")  # the kernel's documented order of preference
BACKLIGHT_MIN_PERCENT = 5


def backlight_dir() -> str | None:
    found = sorted(d[len(ROOT):] for d in glob.glob(p(BACKLIGHT + "/*")))
    ranked = [(BACKLIGHT_TYPES.index(t) if t in BACKLIGHT_TYPES else len(BACKLIGHT_TYPES), d)
              for d in found for t in [read(d + "/type")]]
    return min(ranked)[1] if ranked else None


def backlight() -> dict | None:
    d = backlight_dir()
    if d is None:
        return None
    value, mx = read_int(d + "/brightness"), read_int(d + "/max_brightness")
    if value is None or not mx or mx <= 0:
        return None
    return {"name": os.path.basename(d), "brightness": value, "max": mx,
            "percent": max(0, min(100, round(value * 100 / mx)))}


def set_backlight_percent(percent: int) -> int:
    """Never 0 and never under 5 %: a black panel leaves no way back. Returns the value written."""
    if type(percent) is not int or not BACKLIGHT_MIN_PERCENT <= percent <= 100:
        raise ValueError("Invalid brightness")
    info = backlight()
    if info is None:
        raise ValueError("No display backlight found")
    value = max(1, round(info["max"] * percent / 100))
    write(f"{BACKLIGHT}/{info['name']}/brightness", value)
    return value


# ---- CPU hotplug (number of logical CPUs online) ---------------------------------

CPU_DIR = "/sys/devices/system/cpu"
CORES_MIN = 2  # cpu0 always stays on; one more keeps a mode from running the desktop on a single thread
_cpu_secondary: dict[int, bool] = {}  # thread role seen while the CPU was online (its topology goes when off)


def cpu_ids() -> list[int]:
    """The present logical CPUs, online or not."""
    out = []
    for d in glob.glob(p(CPU_DIR + "/cpu[0-9]*")):
        m = re.fullmatch(r"cpu(\d+)", os.path.basename(d))
        if m and os.path.isdir(d):
            out.append(int(m.group(1)))
    return sorted(out)


def cpu_hotplug_ids() -> list[int]:
    """The CPUs the kernel lets go offline (those with an online file; never cpu0 on x86)."""
    return [i for i in cpu_ids() if exists(f"{CPU_DIR}/cpu{i}/online")]


def cpu_is_online(i: int) -> bool:
    return not exists(f"{CPU_DIR}/cpu{i}/online") or read_int(f"{CPU_DIR}/cpu{i}/online") == 1


def cpu_online_count() -> int:
    return sum(1 for i in cpu_ids() if cpu_is_online(i))


def cpu_threads_info() -> dict | None:
    """None when the machine cannot take CPUs offline (fewer than three hotplug CPUs)."""
    if len(cpu_hotplug_ids()) < 3:
        return None
    return {"total": len(cpu_ids()), "online": cpu_online_count(), "min": CORES_MIN}


def _cpu_list(text: str) -> list[int]:
    out = []
    for part in (text or "").split(","):
        part = part.strip()
        if not part:
            continue
        lo, _sep, hi = part.partition("-")
        try:
            out.extend(range(int(lo), int(hi or lo) + 1))
        except ValueError:
            return []
    return out


def cpu_secondary_threads(ids: list[int]) -> set[int]:
    """The SMT sibling threads: every thread of a core except its lowest-numbered one.

    Read from topology/thread_siblings_list of the online CPUs (AMD pairs cpuN with N + half the
    count, Intel pairs neighbours). An offline CPU has no topology: the role seen while it was
    online is used, and a CPU never seen online counts as a sibling (Boreas turns those off first)."""
    for i in ids:
        siblings = _cpu_list(read(f"{CPU_DIR}/cpu{i}/topology/thread_siblings_list") or "")
        if siblings:
            first = min(siblings)
            for s in siblings:
                _cpu_secondary[s] = s != first
    return {i for i in ids if _cpu_secondary.get(i, cpu_is_online(i) is False)}


def set_online_cpus(count: int | None) -> None:
    """Keep `count` logical CPUs online (None = all). The SMT sibling threads go first, the
    highest-numbered first, then whole cores the same way; cpu0 is never touched. Every write is
    read back; the errors are collected into one OSError once everything has been tried."""
    ids = cpu_ids()
    hot = set(cpu_hotplug_ids())
    if not ids or not hot:
        return
    secondary = cpu_secondary_threads(ids)
    order = sorted(ids, key=lambda i: (i in secondary, i))  # the ones kept first
    n = len(ids) if count is None else max(CORES_MIN, min(int(count), len(ids)))
    keep = set(order[:n]) | (set(ids) - hot)
    smt = read(CPU_DIR + "/smt/control")
    errors = []

    def put_online(i: int, value: int) -> None:
        path = f"{CPU_DIR}/cpu{i}/online"
        try:
            write(path, value)
            if read_int(path) != value:
                raise OSError("readback mismatch")
        except OSError as exc:
            errors.append(f"cpu{i}: {exc}")

    for i in sorted(hot - keep, key=order.index, reverse=True):
        if cpu_is_online(i):
            put_online(i, 0)
    for i in sorted(hot & keep, key=order.index):
        if cpu_is_online(i):
            continue
        if i in secondary and smt in ("off", "forceoff"):
            continue  # SMT is switched off for the whole system: a sibling cannot come back
        put_online(i, 1)
    if errors:
        raise OSError("; ".join(errors))


def set_cpus_online(ids) -> None:
    """Bring back only these CPUs (the ones Boreas itself took offline): a CPU switched off by
    something else (maxcpus=, a script of the user's) is left alone. Read back like above."""
    hot = set(cpu_hotplug_ids())
    smt = read(CPU_DIR + "/smt/control")
    secondary = cpu_secondary_threads(cpu_ids()) if smt in ("off", "forceoff") else set()
    errors = []
    for i in sorted(set(ids) & hot):
        if cpu_is_online(i) or i in secondary:
            continue  # with SMT off for the whole system a sibling cannot come back
        path = f"{CPU_DIR}/cpu{i}/online"
        try:
            write(path, 1)
            if read_int(path) != 1:
                raise OSError("readback mismatch")
        except OSError as exc:
            errors.append(f"cpu{i}: {exc}")
    if errors:
        raise OSError("; ".join(errors))


def online_hotplug_cpus() -> set[int]:
    return {i for i in cpu_hotplug_ids() if cpu_is_online(i)}
