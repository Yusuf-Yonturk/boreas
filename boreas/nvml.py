"""NVML helper for GPU tuning: runs as its own short-lived child process of boreasd.

boreasd starts it as ``python3 -I /usr/lib/boreas/boreas/nvml.py`` (absolute path, no package
import: -I drops the source directory from sys.path), writes one JSON request line to stdin and
reads one JSON reply line from stdout. A driver call that hangs then hangs this process, not the
service, which kills it after a timeout (boreas/gpu_tune.py).

Requests (every value is an int or null; boreasd validates and clamps them first):
  {"op": "query", "pci": "0000:01:00.0"}    ranges and current values
  {"op": "live", "pci": ...}                clocks, power, temperature, load, VRAM, throttle
  {"op": "apply", "pci": ..., "core_offset": int, "mem_offset": int,
   "core_lock": int|null, "mem_lock": int|null, "core_lock_min": int, "mem_lock_min": int,
   "power_limit_mw": int|null}
        offsets first, then the clock locks (null resets a lock), then the power limit
        (null leaves the driver's value alone)
Stdlib only (ctypes). Never imported by the GUI.
"""

from __future__ import annotations

import ctypes
import json
import re
import sys

SUCCESS = 0
ERROR_NOT_SUPPORTED = 3
ERROR_NO_PERMISSION = 4
ERROR_RESET_REQUIRED = 16
CLOCK_GRAPHICS, CLOCK_SM, CLOCK_MEM = 0, 1, 2
PSTATE_0 = 0
TEMP_GPU = 0
# clocks event (throttle) reason bits, nvml.h
REASONS = {
    0x1: "idle", 0x2: "app_clocks", 0x4: "sw_power", 0x8: "hw_slowdown", 0x20: "sw_thermal",
    0x40: "hw_thermal", 0x80: "power_brake", 0x100: "display_clocks",
}
PCI = re.compile(r"[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]")
NAME_LEN = 96


class NvmlError(Exception):
    def __init__(self, fn: str, rc: int):
        super().__init__(f"{fn} failed (NVML error {rc})")
        self.rc = rc


class ClockOffset(ctypes.Structure):
    _fields_ = [("version", ctypes.c_uint), ("type", ctypes.c_uint), ("pstate", ctypes.c_uint),
                ("clockOffsetMHz", ctypes.c_int), ("minClockOffsetMHz", ctypes.c_int),
                ("maxClockOffsetMHz", ctypes.c_int)]


CLOCK_OFFSET_V1 = ctypes.sizeof(ClockOffset) | (1 << 24)


class Memory(ctypes.Structure):
    _fields_ = [("total", ctypes.c_ulonglong), ("free", ctypes.c_ulonglong), ("used", ctypes.c_ulonglong)]


class Utilization(ctypes.Structure):
    _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]


class Nvml:
    def __init__(self, lib=None):
        self.lib = lib or ctypes.CDLL("libnvidia-ml.so.1")
        self._call("nvmlInit_v2")

    def close(self) -> None:
        try:
            self.lib.nvmlShutdown()
        except Exception:  # noqa: BLE001 - nothing more to do at exit
            pass

    def _fn(self, name: str):
        try:
            return getattr(self.lib, name)
        except AttributeError:
            return None  # an older driver without this entry point

    def _call(self, name: str, *args) -> int:
        fn = self._fn(name)
        if fn is None:
            raise NvmlError(name, ERROR_NOT_SUPPORTED)
        rc = fn(*args)
        if rc != SUCCESS:
            raise NvmlError(name, rc)
        return rc

    def _try(self, name: str, *args) -> bool:
        try:
            self._call(name, *args)
            return True
        except NvmlError:
            return False

    def device(self, pci: str | None):
        dev = ctypes.c_void_p()
        if pci and PCI.fullmatch(pci) and self._try("nvmlDeviceGetHandleByPciBusId_v2", pci.encode(),
                                                    ctypes.byref(dev)):
            return dev
        self._call("nvmlDeviceGetHandleByIndex_v2", ctypes.c_uint(0), ctypes.byref(dev))
        return dev

    def uint(self, name: str, *args) -> int | None:
        v = ctypes.c_uint()
        return v.value if self._try(name, *args, ctypes.byref(v)) else None

    # ---- clock offsets ----

    def offset(self, dev, clock: int) -> dict | None:
        info = ClockOffset(version=CLOCK_OFFSET_V1, type=clock, pstate=PSTATE_0)
        if self._try("nvmlDeviceGetClockOffsets", dev, ctypes.byref(info)):
            return {"min": info.minClockOffsetMHz, "max": info.maxClockOffsetMHz, "current": info.clockOffsetMHz}
        # drivers before 555: the VF offset calls
        prefix = "Gpc" if clock == CLOCK_GRAPHICS else "Mem"
        lo, hi, cur = ctypes.c_int(), ctypes.c_int(), ctypes.c_int()
        if (self._try(f"nvmlDeviceGet{prefix}ClkMinMaxVfOffset", dev, ctypes.byref(lo), ctypes.byref(hi))
                and self._try(f"nvmlDeviceGet{prefix}ClkVfOffset", dev, ctypes.byref(cur))):
            return {"min": lo.value, "max": hi.value, "current": cur.value}
        return None

    def set_offset(self, dev, clock: int, mhz: int) -> None:
        info = ClockOffset(version=CLOCK_OFFSET_V1, type=clock, pstate=PSTATE_0, clockOffsetMHz=mhz)
        try:
            self._call("nvmlDeviceSetClockOffsets", dev, ctypes.byref(info))
        except NvmlError as e:
            if e.rc != ERROR_NOT_SUPPORTED:
                raise
            prefix = "Gpc" if clock == CLOCK_GRAPHICS else "Mem"
            self._call(f"nvmlDeviceSet{prefix}ClkVfOffset", dev, ctypes.c_int(mhz))

    # ---- supported clocks (the lock ranges) ----

    def clocks(self, name: str, dev, *args) -> list[int]:
        count = ctypes.c_uint(256)
        arr = (ctypes.c_uint * 256)()
        if not self._try(name, dev, *args, ctypes.byref(count), arr):
            return []
        return [arr[i] for i in range(min(count.value, 256))]

    def lock_ranges(self, dev) -> tuple[dict | None, dict | None]:
        mem = self.clocks("nvmlDeviceGetSupportedMemoryClocks", dev)
        core = self.clocks("nvmlDeviceGetSupportedGraphicsClocks", dev, ctypes.c_uint(max(mem))) if mem else []
        return ({"min": min(core), "max": max(core)} if core else None,
                {"min": min(mem), "max": max(mem)} if mem else None)

    # ---- power limit ----

    def power(self, dev) -> dict:
        current = self.uint("nvmlDeviceGetPowerManagementLimit", dev)
        lo, hi = ctypes.c_uint(), ctypes.c_uint()
        ranged = self._try("nvmlDeviceGetPowerManagementLimitConstraints", dev, ctypes.byref(lo), ctypes.byref(hi))
        default = self.uint("nvmlDeviceGetPowerManagementDefaultLimit", dev)
        enforced = self.uint("nvmlDeviceGetEnforcedPowerLimit", dev)
        return {"supported": current is not None and ranged, "current_mw": current,
                "min_mw": lo.value if ranged else None, "max_mw": hi.value if ranged else None,
                "default_mw": default, "enforced_mw": enforced}

    def text(self, name: str, *args) -> str | None:
        buf = ctypes.create_string_buffer(NAME_LEN)
        if self._try(name, *args, buf, ctypes.c_uint(NAME_LEN)):
            return buf.value.decode(errors="replace")
        return None


def query(n: Nvml, req: dict) -> dict:
    dev = n.device(req.get("pci"))
    core_lock, mem_lock = n.lock_ranges(dev)
    return {"ok": True, "name": n.text("nvmlDeviceGetName", dev), "driver": n.text("nvmlSystemGetDriverVersion"),
            "core_offset": n.offset(dev, CLOCK_GRAPHICS), "mem_offset": n.offset(dev, CLOCK_MEM),
            "core_lock": core_lock, "mem_lock": mem_lock, "power": n.power(dev)}


def live(n: Nvml, req: dict) -> dict:
    dev = n.device(req.get("pci"))
    mem = Memory()
    util = Utilization()
    has_mem = n._try("nvmlDeviceGetMemoryInfo", dev, ctypes.byref(mem))
    has_util = n._try("nvmlDeviceGetUtilizationRates", dev, ctypes.byref(util))
    pstate = ctypes.c_int()
    has_pstate = n._try("nvmlDeviceGetPerformanceState", dev, ctypes.byref(pstate))
    reasons = ctypes.c_ulonglong()
    has_reasons = (n._try("nvmlDeviceGetCurrentClocksEventReasons", dev, ctypes.byref(reasons))
                   or n._try("nvmlDeviceGetCurrentClocksThrottleReasons", dev, ctypes.byref(reasons)))
    power = n.uint("nvmlDeviceGetPowerUsage", dev)
    enforced = n.uint("nvmlDeviceGetEnforcedPowerLimit", dev)
    core, memo = n.offset(dev, CLOCK_GRAPHICS), n.offset(dev, CLOCK_MEM)
    return {
        "ok": True,
        "core_mhz": n.uint("nvmlDeviceGetClockInfo", dev, ctypes.c_uint(CLOCK_GRAPHICS)),
        "sm_mhz": n.uint("nvmlDeviceGetClockInfo", dev, ctypes.c_uint(CLOCK_SM)),
        "mem_mhz": n.uint("nvmlDeviceGetClockInfo", dev, ctypes.c_uint(CLOCK_MEM)),
        "core_max": n.uint("nvmlDeviceGetMaxClockInfo", dev, ctypes.c_uint(CLOCK_GRAPHICS)),
        "mem_max": n.uint("nvmlDeviceGetMaxClockInfo", dev, ctypes.c_uint(CLOCK_MEM)),
        "power_w": round(power / 1000, 1) if power is not None else None,
        "enforced_w": round(enforced / 1000) if enforced is not None else None,
        "temp": n.uint("nvmlDeviceGetTemperature", dev, ctypes.c_uint(TEMP_GPU)),
        "util": util.gpu if has_util else None,
        "vram_used_mib": mem.used // 1048576 if has_mem else None,
        "vram_total_mib": mem.total // 1048576 if has_mem else None,
        "pstate": pstate.value if has_pstate and 0 <= pstate.value < 32 else None,
        "throttle": [name for bit, name in REASONS.items() if reasons.value & bit] if has_reasons else None,
        "pcie_gen": n.uint("nvmlDeviceGetCurrPcieLinkGeneration", dev),
        "pcie_width": n.uint("nvmlDeviceGetCurrPcieLinkWidth", dev),
        "core_offset": core["current"] if core else None,
        "mem_offset": memo["current"] if memo else None,
    }


def _int(req: dict, key: str) -> int | None:
    v = req.get(key)
    return v if type(v) is int else None


def apply(n: Nvml, req: dict) -> dict:
    """Write the request in order. A failing call ends it with ok False, and the keys already
    written are still reported in done, so the service knows what it has to put back."""
    done: list[str] = []
    try:
        return _apply(n, req, done)
    except NvmlError as e:
        return {"ok": False, "error": str(e), "rc": e.rc, "done": done}


def _apply(n: Nvml, req: dict, done: list) -> dict:
    dev = n.device(req.get("pci"))
    for key, clock in (("core_offset", CLOCK_GRAPHICS), ("mem_offset", CLOCK_MEM)):
        mhz = _int(req, key)
        if mhz is not None:
            n.set_offset(dev, clock, mhz)
            done.append(key)
    for key, setter, reset in (("core_lock", "nvmlDeviceSetGpuLockedClocks", "nvmlDeviceResetGpuLockedClocks"),
                               ("mem_lock", "nvmlDeviceSetMemoryLockedClocks", "nvmlDeviceResetMemoryLockedClocks")):
        if key not in req:
            continue
        mhz = _int(req, key)
        if mhz is None:
            n._call(reset, dev)
        else:
            low = _int(req, key + "_min") or 0
            n._call(setter, dev, ctypes.c_uint(min(low, mhz)), ctypes.c_uint(mhz))
        done.append(key)
    mw = _int(req, "power_limit_mw")
    if mw is not None:
        n._call("nvmlDeviceSetPowerManagementLimit", dev, ctypes.c_uint(mw))
        done.append("power_limit_mw")
    core, mem = n.offset(dev, CLOCK_GRAPHICS), n.offset(dev, CLOCK_MEM)
    return {"ok": True, "done": done, "core_offset": core["current"] if core else None,
            "mem_offset": mem["current"] if mem else None}


OPS = {"query": query, "live": live, "apply": apply}


def serve(line: str, lib=None) -> dict:
    try:
        req = json.loads(line)
    except ValueError:
        return {"ok": False, "error": "bad request"}
    if not isinstance(req, dict) or req.get("op") not in OPS:
        return {"ok": False, "error": "bad request"}
    try:
        n = Nvml(lib)
    except OSError as e:  # no libnvidia-ml.so.1
        return {"ok": False, "error": f"NVML not available: {e}", "rc": None}
    except NvmlError as e:
        return {"ok": False, "error": str(e), "rc": e.rc}
    try:
        return OPS[req["op"]](n, req)
    except NvmlError as e:
        return {"ok": False, "error": str(e), "rc": e.rc}
    finally:
        n.close()


def main() -> int:
    reply = serve(sys.stdin.readline())
    sys.stdout.write(json.dumps(reply) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
