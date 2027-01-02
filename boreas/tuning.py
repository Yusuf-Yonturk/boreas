"""CPU tuning: SMU power limits and the Curve Optimizer offset, through the boreas_smu module.

Off until the user switches it on (config "cpu_tuning"); then the active mode's "smu_limits" and
"co_all" are written after the mode's temperature ceiling (daemon.apply_mode), re-sent a few times
after the firmware's own profile reset and then every RESEND_PERIOD seconds.

Nothing here can read a limit back (that needs the PM table in DRAM): "applied" is what the SMU
acknowledged. The Curve Optimizer offset is read back from the CPU.

Boot guard: before the first write of a new set of values the Tuner leaves a file with the boot id
(PENDING). It goes after STABLE_SECONDS, or at a clean stop. Found at start with another boot id,
the computer stopped (froze, lost power) while the values were on: tuning is suspended, nothing is
written until the user turns it on again. The pause is kept on the disk (PAUSED), so a restarted
service or a later reboot does not write the values again either. What the SMU holds this boot is kept in HELD, so a
restarted service still knows it has to put a removed offset back to 0.
"""

from __future__ import annotations

import contextlib
import json
import os
import time

from . import hw, ryzen

STATE_DIR = "/var/lib/boreas"
PENDING = "cpu-tuning-pending"
PAUSED = "cpu-tuning-suspended"
HELD = "cpu-tuning-held.json"
BOOT_ID = "/proc/sys/kernel/random/boot_id"
STABLE_SECONDS = 120.0
# The firmware puts its own SMU ceiling back 3.5-4.2 s after a profile write (thermal.py); the
# limits are assumed to follow it until that is measured. The Tctl guard writes every 0.1 s for the
# first 8 s, so the re-sends stay few: one after the reset, one after the guard window.
RESEND_AFTER = (5.0, 12.0)
RESEND_PERIOD = 60.0

SUSPENDED = ("CPU tuning was paused because the last start did not finish. "
             "Check your values, then turn it on again.")
CO_NOT_TAKEN = "The CPU did not take the Curve Optimizer offset"
NOT_SUPPORTED = "CPU tuning is not supported on this device"
MODULE_OLD = "The running boreas_smu module is older than this Boreas. Restart the computer; if this stays, update boreas-smu-dkms or run install.sh again"

SHORT = {"stapm_w": "STAPM", "ppt_slow_w": "slow PPT", "ppt_fast_w": "fast PPT",
         "stapm_time_s": "STAPM time", "slow_time_s": "slow PPT time", "tdc_a": "TDC"}


def describe(limits: dict) -> str:
    return " ".join(f"{SHORT[k]} {limits[k]} {ryzen.LIMIT_KINDS[k][4]}"
                    for k in ryzen.LIMIT_ORDER if k in limits)


def check_limits(limits) -> dict:
    """The service's check of a mode's smu_limits; ValueError carries a catalog message."""
    if not isinstance(limits, dict):
        raise ValueError("Invalid value for smu_limits")
    for k, v in limits.items():
        if k not in ryzen.LIMIT_KINDS:
            raise ValueError("Invalid value for smu_limits")
        _code, _mult, lo, hi, _unit = ryzen.LIMIT_KINDS[k]
        if type(v) is not int or not lo <= v <= hi:
            raise ValueError(f"{ryzen.LIMIT_LABELS[k]} must be {lo}..{hi} {_unit}")
    chain = [limits[k] for k in ("stapm_w", "ppt_slow_w", "ppt_fast_w") if k in limits]
    if chain != sorted(chain):
        raise ValueError("Power limits must be in order: STAPM ≤ slow PPT ≤ fast PPT")
    return dict(limits)


def check_co(value) -> int | None:
    """None = not set; 0 counts as not set (the firmware's own offset is 0)."""
    if value is None:
        return None
    if type(value) is not int or not ryzen.CO_MIN <= value <= ryzen.CO_MAX:
        raise ValueError(f"Curve Optimizer offset must be {ryzen.CO_MIN}..{ryzen.CO_MAX}")
    return value or None


class Tuner:
    def __init__(self, bridge: ryzen.BridgeSmu, state_dir: str | None = None):
        self.bridge = bridge
        self.state_dir = state_dir
        self.wanted: dict[str, int] = {}
        self.wanted_co: int | None = None
        self.applied: dict[str, int] = {}     # limits the SMU acknowledged for the wanted set
        self.held: dict[str, int] = {}        # every limit written this boot, by kind (last value)
        self.co_applied: int | None = None    # offset the CPU holds from us this boot (None = 0)
        self.co_readback: dict | None = None
        self.unrestored: dict[str, int] = {}  # removed limits that may stay until restart
        self.error = ""
        self.fail_logged = ""
        self.saved_key: tuple | None = None   # what HELD holds on the disk
        self.suspended = ""
        self.pending_since: float | None = None
        self.guarded: tuple | None = None     # the values the current guard file stands for
        self.co_refused = False               # the read-back showed the CPU did not take the offset
        self.stable = False
        self.resend_at: list[float] = []
        self.events: list[str] = []
        self.active = False                   # values are wanted and should be re-sent

    # ---- files -----------------------------------------------------------------------

    def _path(self, name: str) -> str:
        return os.path.join(self.state_dir or hw.p(STATE_DIR), name)

    @staticmethod
    def boot_id() -> str:
        return hw.read(BOOT_ID) or ""

    def _write(self, name: str, data: dict) -> None:
        path = self._path(name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        try:
            os.write(fd, json.dumps(data).encode())
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
        # the guard is only worth anything if it is on the disk before the write it guards
        with contextlib.suppress(OSError):
            dfd = os.open(os.path.dirname(path), os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)

    def _read(self, name: str) -> dict | None:
        try:
            with open(self._path(name)) as f:
                data = json.load(f)
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _remove(self, name: str) -> None:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self._path(name))

    def start(self) -> None:
        """At service start: suspend after an unfinished boot, recall what this boot holds."""
        boot = self.boot_id()
        pending = self._read(PENDING)
        if pending is not None or os.path.exists(self._path(PENDING)):
            if (pending or {}).get("boot_id") != boot:
                self.suspended = SUSPENDED
                self.event("tuning: paused, the previous boot stopped with CPU tuning applied "
                           f"(values {pending})")
                try:
                    # the pause lasts until the user turns tuning on again, not one service life
                    self._write(PAUSED, {"since_boot": boot, "values": pending})
                    self._remove(PENDING)
                except OSError as e:
                    # PENDING stays: the next start pauses again
                    self.event(f"tuning: could not save the pause: {e}")
            else:
                self.pending_since = time.monotonic()  # a restart in the same boot: watch again
        if os.path.exists(self._path(PAUSED)):
            self.suspended = SUSPENDED
        held = self._read(HELD)
        if held and held.get("boot_id") == boot:
            co = held.get("co")
            self.co_applied = co if type(co) is int and ryzen.CO_MIN <= co < 0 else None
            limits = held.get("limits")
            if isinstance(limits, dict):
                self.held = {k: v for k, v in limits.items()
                             if k in ryzen.LIMIT_KINDS and type(v) is int}
            gone = held.get("unrestored")
            if isinstance(gone, dict):
                self.unrestored = {k: v for k, v in gone.items()
                                   if k in ryzen.LIMIT_KINDS and type(v) is int}
            self.saved_key = self._held_key()
        elif held is not None:
            self._remove(HELD)  # a restart cleared the SMU

    def _held_key(self) -> tuple:
        return (self.co_applied, tuple(sorted(self.held.items())),
                tuple(sorted(self.unrestored.items())))

    def _save_held(self) -> None:
        # the re-sends write the same values every minute: the file (fsync) only when they change
        key = self._held_key()
        if key == self.saved_key:
            return
        try:
            if self.co_applied is None and not self.held and not self.unrestored:
                self._remove(HELD)
            else:
                self._write(HELD, {"boot_id": self.boot_id(), "co": self.co_applied,
                                   "limits": self.held, "unrestored": self.unrestored})
            self.saved_key = key
        except OSError as e:
            self.event(f"tuning: could not save the applied values: {e}")

    def _arm(self, limits: dict, co: int | None) -> None:
        """The boot guard, before the first write of a set of values not yet seen stable."""
        key = (tuple(sorted(limits.items())), co)
        if key == self.guarded and (self.pending_since is not None or self.stable):
            return
        self._write(PENDING, {"boot_id": self.boot_id(), "co": co, "limits": limits,
                              "at": time.time()})
        self.guarded = key
        self.pending_since = time.monotonic()
        self.stable = False

    # ---- state -----------------------------------------------------------------------

    def event(self, text: str) -> None:
        self.events.append(text)

    def drain_events(self) -> list[str]:
        out, self.events = self.events, []
        return out

    def supported(self) -> bool:
        return bool(self.bridge.caps() & ryzen.CAP_LIMITS)

    def co_supported(self) -> bool:
        return bool(self.bridge.caps() & ryzen.CAP_CO)

    # ---- writing ---------------------------------------------------------------------

    def apply(self, limits: dict, co: int | None, enabled: bool) -> bool:
        """Write a mode's values. Returns True when a limit the SMU held was removed: only a
        profile write can give the firmware's value back (the caller re-applies the mode)."""
        if not enabled:
            return self.release()
        if self.suspended or not self.supported():
            return False
        limits = {k: limits[k] for k in ryzen.LIMIT_ORDER if k in (limits or {})}
        co = co or None
        removed = {k: v for k, v in self.held.items() if k not in limits}
        self.wanted, self.wanted_co = limits, co
        self.error = ""
        self.co_refused = False
        # the read-only Curve Optimizer probe, once the user has switched tuning on: without it the
        # card could never show the offset slider (the module caches the answer, so this runs once)
        self.bridge.caps(probe=True)
        self.active = bool(limits or co)
        if self.active:
            try:
                self._arm(limits, co)
            except OSError as e:
                # without the guard on the disk, nothing that can freeze the machine is written
                self.error = f"Could not apply CPU tuning: {e}"
                self.active = False
                return False
        self._write_all(readback=True)
        self.resend_at = [time.monotonic() + s for s in RESEND_AFTER] if self.active else []
        if removed:
            for k in removed:
                self.held.pop(k, None)
            self.unrestored.update(removed)
            self._save_held()
        return bool(removed)

    def _write_all(self, readback: bool = False) -> None:
        # every pass starts clean: a transient failure must not stop the later re-sends
        self.error = ""
        self.applied = {}
        for k in ryzen.LIMIT_ORDER:
            if k not in self.wanted:
                continue
            try:
                self.bridge.set_limit(k, self.wanted[k])
            except (ryzen.SmuError, ValueError) as e:
                self.error = f"Could not apply CPU tuning: {e}"
                if self.error != self.fail_logged:  # which limit, once per new failure
                    self.event(f"tuning: {SHORT[k]} {self.wanted[k]}: {e}")
                    self.fail_logged = self.error
                break
            self.applied[k] = self.held[k] = self.wanted[k]
            self.unrestored.pop(k, None)
        co = self.wanted_co
        if co is not None:
            # no undervolt after a failed limit, and none the CPU already refused this activation
            if not self.error and not self.co_refused:
                try:
                    if not self.co_supported():
                        raise ryzen.SmuUnsupported("The CPU did not take the Curve Optimizer offset")
                    self.bridge.set_co_all(co)
                    self.co_applied = co
                    if readback:
                        self._read_back(co)
                except (ryzen.SmuError, ValueError) as e:
                    self.error = f"Could not apply CPU tuning: {e}"
        elif self.co_applied is not None:
            # removing an offset depends neither on the limits nor on the cached caps
            held = self.co_applied
            if self._reset_co() and readback and self.co_supported():
                self._read_back(0)
                if self.co_refused:
                    self.co_applied = held  # still on the CPU: the next Apply resets it again
        if self.co_refused and not self.error:
            self.error = CO_NOT_TAKEN
        self._save_held()

    def _reset_co(self) -> bool:
        """The held offset back to 0, past an MP1 latch. On failure: the error is set and the
        log names the offset that stays."""
        held = self.co_applied
        try:
            self.bridge.reset_co()
        except (ryzen.SmuError, ValueError) as e:
            msg = f"Could not apply CPU tuning: {e}"
            if not self.error:
                self.error = msg
            if msg != self.fail_logged:
                self.event(f"tuning: Curve Optimizer offset {held} stays until the restart: {e}")
                self.fail_logged = msg
            return False
        self.co_applied = None
        self.co_readback = None
        return True

    def _read_back(self, co: int) -> None:
        """One answering slot per CCD; a slot that does not answer is fused off, not a failure."""
        found = {}
        for ccd in (0, 1):
            for core in range(8):
                try:
                    value = self.bridge.get_co(ccd, core)
                except (ryzen.SmuError, ValueError):
                    value = None
                    break
                if value is not None:
                    found[f"ccd{ccd}"] = value
                    break
        self.co_readback = found or None
        if found and any(v != co for v in found.values()):
            self.error = CO_NOT_TAKEN
            self.co_refused = True
            self.event(f"tuning: Curve Optimizer read back {found}, {co} was written")

    def tick(self) -> None:
        now = time.monotonic()
        if self.pending_since is not None and now - self.pending_since >= STABLE_SECONDS:
            self._remove(PENDING)
            self.pending_since = None
            self.stable = True
            self.event("tuning: stable for {:.0f} s, boot guard cleared".format(STABLE_SECONDS))
        if not self.active or self.suspended or not self.resend_at or now < self.resend_at[0]:
            return
        self.resend_at.pop(0)
        if not self.resend_at:
            self.resend_at = [now + RESEND_PERIOD]
        before = self.error
        self._write_all()
        if self.error and self.error != before:
            self.event(f"tuning: {self.error}")

    def release(self) -> bool:
        """CPU tuning off: the offset goes back to 0, the guard goes. Returns True when limits
        were held (the caller writes the profile so the firmware puts its own back)."""
        self.active = False
        self.resend_at = []
        self.wanted, self.wanted_co, self.applied = {}, None, {}
        self.error = ""
        self.co_refused = False
        if self.co_applied is not None:
            self._reset_co()
        held, self.held = self.held, {}
        self.unrestored.update(held)
        self._remove(PENDING)
        self.pending_since, self.guarded = None, None
        self._save_held()
        return bool(held)

    def resume(self) -> None:
        self.suspended = ""
        self.guarded = None
        self._remove(PAUSED)

    def shutdown(self) -> None:
        """Clean stop: the offset goes back to 0 (it is written again at the next start), the
        guard file goes. The limits cannot be read back or reset and stay until the restart."""
        self.active = False
        if self.co_applied is not None:
            self.fail_logged = ""  # the stop is always logged
            self._reset_co()
        if self.held:
            self.event(f"tuning: {describe(self.held)} stay in the SMU until the restart")
        self._remove(PENDING)
        self._save_held()

    def status(self, enabled: bool) -> dict:
        supported = self.supported()
        co_ok = supported and self.co_supported()
        limits = {k: {"min": lo, "max": hi, "unit": unit}
                  for k, (_c, _m, lo, hi, unit) in ryzen.LIMIT_KINDS.items()} if supported else {}
        caps = []
        if supported:
            caps.append("limits")
        if co_ok:
            caps.append("co")
        return {
            "supported": supported,
            "enabled": bool(enabled),
            "family": self.bridge.f.name if self.bridge.f is not None else "",
            "caps": caps,
            "module_old": self.bridge.module_old,
            "limits": limits,
            "applied": dict(self.applied),
            "unrestored": dict(self.unrestored),
            "error": self.error,
            "suspended": self.suspended,
            "co": {
                "supported": co_ok,
                # until the user switches tuning on, the module has not been asked to probe
                "probed": bool(self.bridge.caps() & ryzen.CAP_PROBED),
                "min": ryzen.CO_MIN, "max": ryzen.CO_MAX,
                "applied": self.co_applied,
                "readback": self.co_readback,
                "stable": self.stable,
                "pending_seconds": (max(0, int(STABLE_SECONDS - (time.monotonic() - self.pending_since)))
                                    if self.pending_since is not None else None),
            },
        }
