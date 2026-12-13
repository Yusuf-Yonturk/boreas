"""Fan curves.

A curve is stored as a 16-byte array: 8 temperatures (°C) + 8 fan percentages.
The kernel (asus_custom_fan_curve hwmon) exposes the same 8 points as
pwmN_auto_pointM_{temp,pwm}, with pwm on a 0-255 scale. pwmN_enable: 1 = custom curve,
2 = firmware, 3 = reset to the firmware default. The kernel turns the custom curve off
when the profile changes, so it has to be written again after every mode change.
"""

from __future__ import annotations

import math
import os
import re

from . import hw

POINTS = 8
FANS = {"cpu": 1, "gpu": 2, "mid": 3}

# default curves (temperatures + percentages)
DEFAULTS = {
    hw.TURBO: {
        "cpu": [30, 63, 68, 72, 76, 80, 84, 98, 17, 26, 34, 41, 52, 67, 81, 90],
        "gpu": [30, 63, 68, 72, 76, 80, 84, 98, 22, 31, 38, 45, 57, 71, 85, 95],
    },
    hw.SILENT: {
        "cpu": [30, 49, 59, 66, 71, 80, 90, 100, 0, 0, 3, 12, 20, 28, 34, 41],
        "gpu": [30, 49, 59, 66, 71, 80, 90, 100, 0, 0, 4, 17, 27, 35, 40, 45],
    },
    hw.BALANCED: {
        "cpu": [58, 61, 64, 68, 72, 77, 81, 98, 8, 17, 22, 26, 34, 41, 48, 69],
        "gpu": [58, 61, 64, 68, 72, 77, 81, 98, 12, 22, 29, 31, 38, 45, 52, 74],
    },
}


def pct_to_pwm(pct: int) -> int:
    # rounded up: the kernel turns pwm back into a percentage by cutting the fraction off, so a
    # value rounded to the nearest reaches the firmware one percent low (12 % became 11 %)
    return math.ceil(max(0, min(100, pct)) * 255 / 100)


def pwm_to_pct(pwm: int) -> int:
    return round(max(0, min(255, pwm)) * 100 / 255)


def safety_floor(temp: int) -> int:
    """Above 70°C the fan runs at least (t - 70) * 1.2 %."""
    return max(0, math.ceil((temp - 70) * 1.2))


# The firmware holds the last point's speed for every temperature above it, so the last point
# answers for the whole range up to here, wherever the user put it.
HOLD_TEMP = 100


def point_floor(index: int, temp: int) -> int:
    """The lowest speed allowed for curve point `index` placed at `temp`."""
    return safety_floor(max(temp, HOLD_TEMP) if index == POINTS - 1 else temp)


def fix_curve(curve: list[int]) -> list[int]:
    """Makes temperatures and speeds monotonically increasing (the kernel rejects a decreasing curve)."""
    if len(curve) != 2 * POINTS:
        raise ValueError("A curve must have 16 values")
    t = [max(0, min(110, int(x))) for x in curve[:POINTS]]
    s = [max(0, min(100, int(x))) for x in curve[POINTS:]]
    for i in range(1, POINTS):
        if t[i] < t[i - 1]:
            t[i] = t[i - 1]
    s = [max(v, point_floor(i, t[i])) for i, v in enumerate(s)]
    for i in range(1, POINTS):
        if s[i] < s[i - 1]:
            s[i] = s[i - 1]
    return t + s


def curve_dir() -> str | None:
    return hw.hwmon_by_name("asus_custom_fan_curve")


def available_fans() -> list[str]:
    d = curve_dir()
    if not d:
        return []
    return [name for name, n in FANS.items() if hw.exists(f"{d}/pwm{n}_enable")]


def read_curve(fan: str) -> list[int] | None:
    d = curve_dir()
    n = FANS[fan]
    if not d or not hw.exists(f"{d}/pwm{n}_enable"):
        return None
    temps, speeds = [], []
    for i in range(1, POINTS + 1):
        temp = hw.read_int(f"{d}/pwm{n}_auto_point{i}_temp")
        pwm = hw.read_int(f"{d}/pwm{n}_auto_point{i}_pwm")
        if temp is None or pwm is None:
            # a point read as 0 would become a curve that tops out at a low speed
            return None
        temps.append(temp)
        speeds.append(pwm_to_pct(pwm))
    return temps + speeds


def curve_points(curve: list[int]) -> list[int]:
    """What write_curve puts in the kernel for a curve: 8 temperatures + 8 pwm values (0-255)."""
    curve = fix_curve(curve)
    return curve[:POINTS] + [pct_to_pwm(x) for x in curve[POINTS:]]


def read_points(fan: str) -> list[int] | None:
    """The kernel's points as they are (pwm not turned into percent), to compare with curve_points."""
    d = curve_dir()
    n = FANS[fan]
    if not d:
        return None
    out = []
    for kind in ("temp", "pwm"):
        for i in range(1, POINTS + 1):
            v = hw.read_int(f"{d}/pwm{n}_auto_point{i}_{kind}")
            if v is None:
                return None
            out.append(v)
    return out


def factory_curve(fan: str) -> list[int] | None:
    """Reads the current profile's firmware curve from the kernel (resets it with enable=3)."""
    d = curve_dir()
    n = FANS[fan]
    if not d:
        return None
    hw.write(f"{d}/pwm{n}_enable", 3)
    return read_curve(fan)


def write_curve(fan: str, curve: list[int]) -> None:
    d = curve_dir()
    n = FANS[fan]
    if not d:
        raise ValueError("This device doesn't support custom fan curves")
    if len(curve) == 2 * POINTS and not any(int(x) for x in curve[POINTS:]):
        # an all-zero curve is never written
        raise ValueError("The fan curve is all zeros")
    curve = fix_curve(curve)
    for i in range(POINTS):
        hw.write(f"{d}/pwm{n}_auto_point{i + 1}_temp", curve[i])
        hw.write(f"{d}/pwm{n}_auto_point{i + 1}_pwm", pct_to_pwm(curve[POINTS + i]))
    hw.write(f"{d}/pwm{n}_enable", 1)


def disable_curve(fan: str) -> None:
    d = curve_dir()
    if d and hw.exists(f"{d}/pwm{FANS[fan]}_enable"):
        hw.write(f"{d}/pwm{FANS[fan]}_enable", 2)


def is_enabled(fan: str) -> bool:
    d = curve_dir()
    return bool(d) and hw.read_int(f"{d}/pwm{FANS[fan]}_enable") == 1


# ---- fan response (hysteresis) --------------------------------------------------
# How fast the firmware ramps the fans up and down is an undocumented ASUS WMI device with no
# kernel attribute; it is only reachable through the asus-nb-wmi debugfs files (root only). The
# service touches it only after the user turned the feature on (config "fan_response").
WMI_DEBUGFS = "/sys/kernel/debug/asus-nb-wmi"
HYST_DEVID = 0x00110034  # the only device id Boreas ever selects there
HYST_MIN, HYST_MAX = 1, 5
HYST_PRESENT = 0x10000   # DSTS presence bit
_WMI_RESULT = re.compile(r"=\s*(0x[0-9a-fA-F]+|[0-9]+)\s*$")


def _debugfs_write(name: str, value: str) -> None:
    # No O_CREAT: a missing debugfs file is an error, never a new file.
    fd = os.open(hw.p(f"{WMI_DEBUGFS}/{name}"), os.O_WRONLY | os.O_TRUNC)
    try:
        os.write(fd, f"{value}\n".encode())
    finally:
        os.close(fd)


def _debugfs_read(name: str) -> str:
    with open(hw.p(f"{WMI_DEBUGFS}/{name}")) as f:
        return f.read().strip()


def _wmi_result(text: str) -> int | None:
    """The value after '=' in 'DSTS(0x110034) = 0x10302', or a bare number ('0x00110034' in dev_id);
    the kernel prints zero as '0'."""
    m = _WMI_RESULT.search(text or "")
    if m:
        return int(m.group(1), 0)
    try:
        return int((text or "").strip(), 0)
    except ValueError:
        return None


def _wmi_select(devid: int) -> None:
    if type(devid) is not int or devid != HYST_DEVID:
        raise ValueError(f"WMI device not allowed: {devid!r}")
    _debugfs_write("dev_id", f"0x{devid:08x}")


def fan_hysteresis_supported_path() -> bool:
    return hw.exists(WMI_DEBUGFS + "/dev_id")


def fan_hysteresis_read() -> tuple[int, int] | None:
    """(ramp up, ramp down) as the firmware holds them, 1..5 each; None when the device is absent,
    debugfs is unavailable or the answer is not a sane value (then nothing is ever written)."""
    if not fan_hysteresis_supported_path():
        return None
    try:
        _wmi_select(HYST_DEVID)
        raw = _wmi_result(_debugfs_read("dsts"))
    except OSError:
        return None
    if raw is None or not raw & HYST_PRESENT:
        return None
    up, down = raw & 0xFF, (raw >> 8) & 0xFF
    if not (HYST_MIN <= up <= HYST_MAX and HYST_MIN <= down <= HYST_MAX):
        return None
    return up, down


def fan_hysteresis_write(up: int, down: int) -> int | None:
    """Set ramp up and ramp down (1..5 each). Returns the DEVS result (1); raises ValueError for a bad
    value and OSError when the write fails, the firmware refuses it or another debugfs user changed the
    selected device."""
    for v in (up, down):
        if type(v) is not int or not HYST_MIN <= v <= HYST_MAX:
            raise ValueError(f"Fan response must be {HYST_MIN}..{HYST_MAX}")
    _wmi_select(HYST_DEVID)
    _debugfs_write("ctrl_param", f"0x{(down << 8) | up:08x}")
    # dev_id is global to the kernel: never send the parameter to a device someone else selected
    if _wmi_result(_debugfs_read("dev_id")) != HYST_DEVID:
        raise OSError("the WMI device selection changed during the write")
    # reading devs runs the call; asus-wmi treats any answer but 1 as a failed DEVS
    result = _wmi_result(_debugfs_read("devs"))
    if result != 1:
        raise OSError(f"the firmware answered {result!r}")
    return result
