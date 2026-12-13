"""GPU tuning on the service side: NVIDIA clock offsets, clock limits, the power limit and the
live GPU status.

Every NVML call runs in a child process (boreas/nvml.py), so a driver that hangs cannot hang
boreasd: the child is killed after HELPER_TIMEOUT seconds and left behind if even that does not
end it (a process stuck in a driver call). After two timeouts in a row nothing is asked for
BLOCK_SECONDS.

The dGPU is never woken for this: the driver is only asked while runtime_status is already
"active". The saved tuning is written when the dGPU wakes up (suspended --> active), when the
mode changes and when the user applies it. The live status is not read on battery in hybrid
mode, where every query would keep the dGPU from going back to sleep.

Crash guard: before tuning values are written, CRASH_FILE is created; it is removed CRASH_WINDOW
seconds after the last write and when the service stops normally (not after a write the driver did
not confirm: the values may be in it). It is on the disk (fsync) before anything is written, or
nothing is written. Found at start, it means the system went down soon after a write: BLOCKED_FILE
takes its place and nothing is applied automatically, across restarts and reboots, until the user
applies the tuning again. In Ultimate (display on the dGPU) the tuning is never applied
automatically either.

What Boreas wrote to the driver this boot (and the power limit it found there first) is kept in
STATE_FILE, so a restarted service still puts it back when the tuning is turned off.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time

from . import gpu, hw
from .config import GPU_CORE_CAP, GPU_MEM_CAP, GPU_TUNE_RANGES

HELPER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "nvml.py")
HELPER_TIMEOUT = 8
TIMEOUTS_BEFORE_BLOCK = 2
BLOCK_SECONDS = 60
CRASH_FILE = "/etc/boreas/gpu-tune-pending"
BLOCKED_FILE = "/etc/boreas/gpu-tune-blocked"
STATE_FILE = "/run/boreas-gpu-tune.json"  # /run is emptied at every boot; the boot id is kept too
BOOT_ID = "/proc/sys/kernel/random/boot_id"
CRASH_WINDOW = 600
CARDWIRE_EVERY = 5  # ticks between cardwire status reads (a D-Bus call, unlike the sysfs file)
RESET_REQUIRED = 16  # NVML_ERROR_RESET_REQUIRED
OFFSET_MESSAGES = {
    "core_offset": "GPU core clock offset must be {lo}..{hi} MHz",
    "mem_offset": "GPU memory clock offset must be {lo}..{hi} MHz",
}
POWER_MESSAGE = "GPU power limit must be {lo}..{hi} W"
POWER_UNSUPPORTED = "GPU power limit is not supported on this device"
RESET_NOTICE = "The GPU needs a reset after this clock setting. GPU tuning was turned off for this mode."
CRASH_NOTICE = "GPU tuning was not applied after the last crash. Check the values and apply it again."


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


class HelperTimeout(OSError):
    """The NVML helper did not answer in time."""


def run_helper(request: dict, timeout: float = HELPER_TIMEOUT) -> dict:
    """One request to boreas/nvml.py; returns its JSON reply. Never waits longer than timeout + 1 s."""
    proc = subprocess.Popen([sys.executable, "-I", HELPER], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True, start_new_session=True)
    try:
        out, _err = proc.communicate(json.dumps(request) + "\n", timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            log("NVML helper stuck in the driver, left behind")
        raise HelperTimeout(f"the NVIDIA driver did not answer within {timeout} s") from None
    try:
        reply = json.loads(out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise OSError("no answer from the NVML helper") from None
    if not isinstance(reply, dict):
        raise OSError("no answer from the NVML helper")
    return reply


def ultimate() -> bool:
    mux = hw.get_attr("gpu_mux_mode")
    return mux is not None and mux.current == 0


def dgpu_pci() -> str | None:
    for d in gpu.nvidia_pci_devices():
        if (hw.read(d + "/class") or "").startswith("0x03"):
            return os.path.basename(d)
    return None


def dgpu_awake() -> bool:
    """The NVIDIA dGPU is awake already (asking it now does not wake it)."""
    if gpu.gpu_engine.selected() and not ultimate():
        try:
            engine = gpu.gpu_engine.get().request("status") or {}
        except Exception:  # noqa: BLE001 - no answer from cardwire: treat the dGPU as asleep
            return False
        device = engine.get("device")
        if isinstance(device, dict) and device.get("vendor") == "amd":
            return False
        return engine.get("policy") == "standard" and engine.get("runtime_status") == "active"
    return gpu.dgpu_runtime_status() == "active"


def _int(v) -> int | None:
    return v if type(v) is int else None


def _range(r, cap: int | None = None) -> dict | None:
    if not isinstance(r, dict) or _int(r.get("min")) is None or _int(r.get("max")) is None:
        return None
    lo, hi = r["min"], r["max"]
    if cap is not None:
        lo, hi = max(lo, -cap), min(hi, cap)
    if lo > hi:
        return None
    out = {"min": lo, "max": hi}
    if "current" in r:
        out["current"] = _int(r.get("current"))
    return out


def _power(p) -> dict | None:
    if not isinstance(p, dict):
        return None
    w = {k: (_int(p.get(k + "_mw")) // 1000 if _int(p.get(k + "_mw")) is not None else None)
         for k in ("min", "max", "default", "enforced", "current")}
    if w["min"] is not None and _int(p.get("min_mw")) % 1000:
        w["min"] += 1  # 5500 mW: 6 W is the lowest whole watt inside the range
    supported = p.get("supported") is True and w["min"] is not None and w["max"] is not None and w["min"] <= w["max"]
    return {"supported": supported, **w}


def parse_query(r: dict) -> dict:
    return {
        "name": r.get("name") if isinstance(r.get("name"), str) else None,
        "driver": r.get("driver") if isinstance(r.get("driver"), str) else None,
        "core_offset": _range(r.get("core_offset"), GPU_CORE_CAP),
        "mem_offset": _range(r.get("mem_offset"), GPU_MEM_CAP),
        "core_lock": _range(r.get("core_lock")),
        "mem_lock": _range(r.get("mem_lock")),
        "power_limit": _power(r.get("power")),
        "power_current_mw": _int((r.get("power") or {}).get("current_mw")) if isinstance(r.get("power"), dict) else None,
    }


def validate(tune: dict, info: dict | None, stored: dict | None = None) -> None:
    """The fixed caps always; the range the driver reported once it has been asked. stored: the
    mode's saved tuning; a saved power limit sent back unchanged is not refused on a device that
    turned out not to take one (it is never written there), so it cannot block every other Apply."""
    info = info or {}
    for key, message in OFFSET_MESSAGES.items():
        v = tune.get(key)
        if v is None:
            continue
        lo, hi = GPU_TUNE_RANGES[key]
        r = info.get(key)
        if r:
            lo, hi = max(lo, r["min"]), min(hi, r["max"])
        if not lo <= v <= hi:
            raise ValueError(message.format(lo=lo, hi=hi))
    v = tune.get("power_limit_w")
    if v is not None:
        p = info.get("power_limit")
        if p is not None and not p["supported"]:
            if isinstance(stored, dict) and stored.get("power_limit_w") == v:
                return
            raise ValueError(POWER_UNSUPPORTED)
        lo, hi = (p["min"], p["max"]) if p else GPU_TUNE_RANGES["power_limit_w"]
        if not lo <= v <= hi:
            raise ValueError(POWER_MESSAGE.format(lo=lo, hi=hi))


def _clamp(v: int, r: dict) -> int:
    return max(r["min"], min(r["max"], v))


def _write_synced(path: str, text: str) -> None:
    """The file and its directory entry on the disk before returning; OSError otherwise."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        os.write(fd, text.encode())
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        dfd = os.open(os.path.dirname(path), os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass


class Tuner:
    def __init__(self, daemon):
        self.d = daemon
        self.lock = threading.RLock()
        self.info: dict | None = None  # the last successful query; None = never asked
        self.written: set[str] = set()  # gpu_tune keys holding a value Boreas wrote
        self.power_original_mw: int | None = None  # the limit before Boreas's first write
        self.blocked = False  # crash guard: no automatic apply until the user applies again
        self.timeouts = 0
        self.blocked_until = 0.0
        self.awake: bool | None = None  # what the watcher saw last
        self.applied_at: float | None = None
        self.error = ""
        self.resets = 0  # driver resets asked for; the page reloads the mode when this changes
        self.saved_state: tuple | None = None
        self._load_state()
        if os.path.exists(hw.p(CRASH_FILE)):
            self.blocked = True
            try:
                # the block lasts until the user applies again, not one service life
                _write_synced(hw.p(BLOCKED_FILE), "GPU tuning stopped after a crash; removed when it is applied again\n")
                self._remove_crash_file()
            except OSError as e:
                log(f"GPU tuning: could not save the crash block: {e}")  # the crash file stays
        if os.path.exists(hw.p(BLOCKED_FILE)):
            self.blocked = True
        if self.blocked:
            # Its own field (like the migration notice): the notices of the first ticks cannot replace it.
            daemon.gpu_crash_notice = CRASH_NOTICE

    # ---- what this boot's driver holds from Boreas ----

    def _load_state(self) -> None:
        try:
            with open(hw.p(STATE_FILE)) as f:
                data = json.load(f)
        except (OSError, ValueError):
            return
        if not isinstance(data, dict) or data.get("boot_id") != (hw.read(BOOT_ID) or ""):
            return  # another boot: the driver started from its own values
        names = ("core_offset", "mem_offset", "core_lock", "mem_lock", "power_limit_w")
        written = data.get("written")
        if isinstance(written, list):
            self.written = {k for k in written if k in names}
        self.power_original_mw = _int(data.get("power_original_mw"))
        self.saved_state = self._state_key()

    def _state_key(self) -> tuple:
        return (tuple(sorted(self.written)), self.power_original_mw)

    def _save_state(self) -> None:
        key = self._state_key()
        if key == self.saved_state:
            return
        path = hw.p(STATE_FILE)
        try:
            if not self.written:
                if os.path.exists(path):
                    os.remove(path)
            else:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w") as f:
                    json.dump({"boot_id": hw.read(BOOT_ID) or "", "written": sorted(self.written),
                               "power_original_mw": self.power_original_mw}, f)
            self.saved_state = key
        except OSError as e:
            log(f"GPU tuning: could not save what was written: {e}")

    # ---- the helper ----

    def call(self, request: dict) -> dict:
        if time.monotonic() < self.blocked_until:
            raise OSError("the NVIDIA driver stopped answering, paused for a minute")
        try:
            reply = run_helper(request)
        except HelperTimeout:
            self.timeouts += 1
            if self.timeouts >= TIMEOUTS_BEFORE_BLOCK:
                self.timeouts = 0
                self.blocked_until = time.monotonic() + BLOCK_SECONDS
                log(f"GPU tuning: the NVIDIA driver did not answer twice, not asked for {BLOCK_SECONDS} s")
            raise
        self.timeouts = 0
        return reply

    def probe(self) -> None:
        """Ask the driver for the ranges (only while the dGPU is awake)."""
        with self.lock:
            try:
                r = self.call({"op": "query", "pci": dgpu_pci()})
            except OSError as e:
                self.error = str(e)
                return
            if not r.get("ok"):
                self.error = str(r.get("error") or "NVML error")
                return
            info = parse_query(r)
            if self.power_original_mw is None and "power_limit_w" not in self.written:
                self.power_original_mw = info["power_current_mw"]
            self.info = info
            self.error = ""

    # ---- status ----

    def status(self) -> dict | None:
        info = self.info
        if not info:
            return None
        power = info["power_limit"]
        supported = any(info[k] is not None for k in ("core_offset", "mem_offset", "core_lock", "mem_lock")) \
            or bool(power and power["supported"])
        return {
            "supported": supported, "awake": bool(self.awake), "name": info["name"], "driver": info["driver"],
            "error": self.error, "blocked": self.blocked, "power_limit": power,
            "core_offset": info["core_offset"], "mem_offset": info["mem_offset"],
            "core_lock": info["core_lock"], "mem_lock": info["mem_lock"],
            "caps": {"core": GPU_CORE_CAP, "mem": GPU_MEM_CAP}, "resets": self.resets,
        }

    def validate(self, tune: dict, stored: dict | None = None) -> None:
        validate(tune, self.info, stored)

    # ---- writing ----

    def request(self, tune: dict | None) -> dict:
        """The apply request for this tuning (None: back to the driver's values). Only the keys the
        user set, and the ones Boreas set before (to put them back), are sent: always as ints."""
        info = self.info or {}
        t = tune or {}
        req: dict = {"op": "apply", "pci": dgpu_pci()}
        for key in ("core_offset", "mem_offset"):
            r = info.get(key)
            v = _int(t.get(key))
            if r is not None and (v is not None or key in self.written):
                req[key] = _clamp(v or 0, r)
        for key in ("core_lock", "mem_lock"):
            r = info.get(key)
            v = _int(t.get(key))
            if r is not None and (v is not None or key in self.written):
                req[key] = None if v is None else _clamp(v, r)
                req[key + "_min"] = r["min"]
        p = info.get("power_limit")
        v = _int(t.get("power_limit_w"))
        if p and p["supported"]:
            if v is not None:
                req["power_limit_mw"] = _clamp(v, p) * 1000
            elif "power_limit_w" in self.written and self.power_original_mw is not None:
                req["power_limit_mw"] = self.power_original_mw  # what was there before, not the default
        return req

    def apply(self, m: dict, explicit: bool = False) -> None:
        """Bring the driver in line with mode m. Runs in a worker thread, never under the service lock."""
        with self.lock:
            if getattr(self.d, "stopping", False):
                return  # the service stopped (clean_stop): no write and no crash file after that
            tune = m.get("gpu_tune") if m.get("gpu_apply") is True else None
            want = bool(tune) and any(v is not None for v in tune.values())
            if explicit:
                self.blocked = False
                try:
                    if os.path.exists(hw.p(BLOCKED_FILE)):
                        os.remove(hw.p(BLOCKED_FILE))
                except OSError as e:
                    log(f"GPU tuning: could not remove the crash block: {e}")
                if getattr(self.d, "gpu_crash_notice", ""):
                    self.d.gpu_crash_notice = ""  # the user checked the values and applied them
            elif want and (self.blocked or ultimate()):
                return
            if not want and not self.written:
                return
            awake = dgpu_awake()
            self.awake = awake
            if not awake:
                return  # written when the dGPU wakes up
            if self.info is None:
                self.probe()
                if self.info is None:
                    if want:
                        self._failed(self.error or "NVML error")
                    return
            req = self.request(tune if want else None)
            keys = [k for k in req if k not in ("op", "pci") and not k.endswith("_min")]
            if not keys:
                return
            if want:
                try:
                    self._mark_crash_file()
                except OSError as e:
                    self._failed(str(e))  # no guard on the disk: nothing is written
                    return
            try:
                r = self.call(req)
            except OSError as e:
                # No answer: any of the values may be in the driver now, so all of them are put back later.
                self._record(keys, [], want, tune)
                self._failed(str(e))
                return
            if not r.get("ok"):
                done = r.get("done") if isinstance(r.get("done"), list) else []
                self._record(keys, done, want, tune)
                if r.get("rc") == RESET_REQUIRED:
                    self._reset_required(m)
                else:
                    self._failed(str(r.get("error") or "NVML error"))
                return
            self._record(keys, keys, want, tune)
            if not want:
                self._remove_crash_file()
            self.error = ""
            for key in ("core_offset", "mem_offset"):
                if key in req and self.info.get(key) is not None:
                    self.info[key]["current"] = _int(r.get(key))
                    if _int(r.get(key)) is not None and r[key] != req[key]:
                        self.error = "the driver did not take the clock offset"
                        log(f"GPU tuning: {key} reads back {r[key]}, {req[key]} was written")
            log("GPU tuning: " + (", ".join(f"{k} {req[k]}" for k in keys) if want else "back to the driver's values"))

    def _record(self, keys: list, done: list, want: bool, tune: dict | None) -> None:
        """Keep track of what is in the driver after an apply request. A key the helper reports
        done holds the requested value: tracked when it is a user value, dropped when it was put
        back. A key it did not finish may hold the new value anyway, so a user value is tracked
        (turning the tuning off puts it back) and an unfinished put-back stays tracked."""
        for k in keys:
            name = "power_limit_w" if k == "power_limit_mw" else k
            user = want and _int((tune or {}).get(name)) is not None
            if user:
                self.written.add(name)
            elif k in done:
                self.written.discard(name)
        self._save_state()

    def wake(self, m: dict) -> None:
        """The dGPU woke up: learn its ranges once, then write the saved tuning again. Just for the
        ranges the driver is not asked on battery (outside Ultimate); a tuning the user turned on is."""
        with self.lock:
            if self.info is None and (hw.ac_online() or ultimate()):
                self.probe()
            self.apply(m)

    def _failed(self, error: str) -> None:
        # The crash file stays: after a timeout or a half-done apply the values may be in the
        # driver. watch() removes it CRASH_WINDOW seconds after the write.
        self.error = error
        self.d.set_notice(f"Could not apply the GPU tuning: {error}")

    def _reset_required(self, m: dict) -> None:
        with self.d.lock:
            m["gpu_apply"] = False
            self.d.cfg.save()
        self.resets += 1
        self._remove_crash_file()
        self.d.set_notice(RESET_NOTICE)

    # ---- crash guard ----

    def _mark_crash_file(self) -> None:
        """OSError when the file is not on the disk: the guard is worth nothing then."""
        _write_synced(hw.p(CRASH_FILE), "GPU tuning was written; removed after a few minutes without a crash\n")
        self.applied_at = time.monotonic()

    def _remove_crash_file(self) -> None:
        try:
            os.remove(hw.p(CRASH_FILE))
        except OSError:
            pass
        self.applied_at = None

    def clean_stop(self) -> None:
        """The service stops normally: not a crash."""
        self._remove_crash_file()

    # ---- watching ----

    def watch(self, ticks: int) -> bool:
        """Called every tick under the service lock: True when the dGPU has just woken up."""
        if self.applied_at is not None and time.monotonic() - self.applied_at >= CRASH_WINDOW:
            self._remove_crash_file()
        if gpu.gpu_engine.selected() and ticks % CARDWIRE_EVERY:
            return False
        awake = dgpu_awake()
        was, self.awake = self.awake, awake
        return awake and was is not True

    def live(self, ac: bool) -> dict:
        """The live panel. Asleep, or on battery outside Ultimate, the driver is not asked."""
        if not dgpu_awake():
            return {"awake": False}
        if not ac and not ultimate():
            return {"awake": False, "battery": True}
        try:
            r = self.call({"op": "live", "pci": dgpu_pci()})
        except OSError as e:
            return {"awake": True, "error": str(e)}
        if not r.get("ok"):
            return {"awake": True, "error": str(r.get("error") or "NVML error")}
        r.pop("ok", None)
        return {"awake": True, **r}
