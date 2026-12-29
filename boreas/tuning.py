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
restarted service still knows it has to put the firmware's own offset back.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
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
CO_PER_CORE = ("The cores have separate Curve Optimizer values in the BIOS. "
               "Boreas cannot restore them, so it leaves them unchanged.")
CORE_ERROR = "The processor reported a hardware error while the undervolt was on. Try a smaller offset."
NOT_SUPPORTED = "CPU tuning is not supported on this device"
MODULE_OLD = "The running boreas_smu module is older than this Boreas. Restart the computer; if this stays, update boreas-smu-dkms or run install.sh again"

SHORT = {"stapm_w": "STAPM", "ppt_slow_w": "slow PPT", "ppt_fast_w": "fast PPT",
         "stapm_time_s": "STAPM time", "slow_time_s": "slow PPT time", "tdc_a": "TDC"}


HW_ERROR = "[Hardware Error]:"
ERROR_CPU = re.compile(r"\bCPU[ :](\d+)")
ERROR_IPID = re.compile(r"\bIPID:? (?:0x)?([0-9a-f]+)")
# MCA_IPID of the units inside a core (drivers mce/amd.c): load/store, fetch, L2, decode, execution, FP.
# Memory, fabric, L3 and SMU errors say nothing about the undervolt of a core.
CORE_HWID = 0xB0
CORE_TYPES = (0x0, 0x10, 0x1, 0x2, 0x3, 0x5, 0x6)
LOG_TIME = re.compile(r"\[\s*(\d+\.\d+)\]")  # journalctl -o short-monotonic
REFUSED = (ryzen.SmuRejected, ryzen.SmuBusy)  # an answer that means nothing was changed


class CoreErrors:
    """Finds machine check records of CPU cores; one record is several kernel log lines."""

    def __init__(self):
        self.cpu: str | None = None

    def feed(self, lines) -> list[str]:
        """The CPU number of every core error that ends in these lines."""
        found = []
        for line in lines:
            if HW_ERROR not in line:
                continue
            if m := ERROR_CPU.search(line):
                self.cpu = m[1]
            if (m := ERROR_IPID.search(line)) and self.cpu is not None:
                ipid = int(m[1], 16)
                if (ipid >> 32) & 0xFFF == CORE_HWID and (ipid >> 48) & 0xFFFF in CORE_TYPES:
                    found.append(self.cpu)
                self.cpu = None
        return found


class KernelLog:
    """New kernel messages from /dev/kmsg, one record per read()."""

    def __init__(self):
        self.fd: int | None = None

    def open(self, end: bool = True) -> bool:
        """Start at the end, or at the oldest message the kernel still has."""
        self.close()
        try:
            self.fd = os.open(hw.p("/dev/kmsg"), os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
            if end:
                os.lseek(self.fd, 0, os.SEEK_END)
        except OSError:
            self.close()
            return False
        return True

    def close(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def read(self) -> list[str] | None:
        """Messages of the kernel itself since the last call; None when the log cannot be read."""
        out = []
        while self.fd is not None:
            try:
                record = os.read(self.fd, 8192)
            except BlockingIOError:
                return out
            except BrokenPipeError:
                continue  # older messages were overwritten: the next read goes on with the oldest left
            except OSError:
                self.close()
                break
            if not record:
                return out
            head, _sep, text = record.decode(errors="replace").partition(";")
            prio = head.split(",")[0]
            if prio.isdigit() and int(prio) >> 3 == 0:  # another facility: written by a program
                out.append(text.split("\n")[0])
        return None


def last_boot_errors(boot_id: str, since: float | None) -> list[str]:
    """Core errors the computer stopped with: the kernel logs what the CPU kept over the reset early in the
    next boot, and the journal may have those from before it. since: when the offset was set; what that boot
    logged earlier can come from the crash before it (seconds of CLOCK_MONOTONIC: the wall clock may be set
    in between, and hours off before that)."""
    log = KernelLog()
    found = CoreErrors().feed((log.read() or []) if log.open(end=False) else [])
    log.close()
    if since is None:
        return found
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        r = subprocess.run(["journalctl", "-q", "-k", "-o", "short-monotonic", "-b", boot_id.replace("-", "")],
                           capture_output=True, text=True, errors="replace", timeout=20)
        # a second of room: the kernel stamps its messages from another clock
        found += CoreErrors().feed(line for line in r.stdout.splitlines()
                                   if (m := LOG_TIME.match(line)) and float(m[1]) >= since - 1)
    return found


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
    """None = not set; 0 counts as not set (the firmware's own offset stays)."""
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
        self.co_applied: int | None = None    # offset the CPU holds from us this boot (None = none)
        self.co_before: int | None = None     # the firmware's own offset, read before our first write
        self.co_readback: dict | None = None
        self.unrestored: dict[str, int] = {}  # removed limits that may stay until restart
        self.error = ""
        self.fail_logged = ""
        self.saved_key: tuple | None = None   # what HELD holds on the disk
        self.suspended = ""
        self.pending_since: float | None = None
        self.guarded: tuple | None = None     # the values the current guard file stands for
        self.pending: dict | None = None      # what PENDING holds on the disk
        self.co_refused = ""                  # why no offset is written until the next Apply
        self.log = KernelLog()
        self.core_errors = CoreErrors()
        self.log_unreadable = False
        self.errors = 0                       # core errors seen while an offset was on
        self.warned: set[int] = set()         # the offsets that were on when a core error came
        self.co_since: float | None = None    # when co_applied was set (monotonic)
        self.crashed: tuple | None = None     # (boot id, offset, since) of a boot that stopped with one on
        self.stable = False
        self.before_pass = self._guard()
        self.resend_at: list[float] = []
        self.events: list[str] = []
        self.active = False                   # values are wanted and should be re-sent
        self.sleep_gap = self._sleep_gap()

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
                self.pending = pending
        if os.path.exists(self._path(PAUSED)):
            self.suspended = SUSPENDED
        held = self._read(HELD)
        for old, since in ((pending or {}, "mono"), (held or {}, "co_since")):
            # a clean stop takes the offset back, so an earlier boot's file with one is from a crash
            if (type(old.get("co")) is int and old["co"] < 0 and old.get("boot_id") not in (None, "", boot)
                    and (self.crashed is None or self.crashed[1] == old["co"])):
                at = old.get(since)
                self.crashed = (str(old["boot_id"]), old["co"], at if type(at) in (int, float) else None)
        if held and held.get("boot_id") == boot:
            co = held.get("co")
            self.co_applied = co if type(co) is int and ryzen.CO_MIN <= co < 0 else None
            since = held.get("co_since")
            self.co_since = since if type(since) in (int, float) else None
            before = held.get("before")
            self.co_before = before if type(before) is int and ryzen.CO_MIN <= before <= ryzen.CO_MAX else None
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
        return (self.co_applied, self.co_before, tuple(sorted(self.held.items())),
                tuple(sorted(self.unrestored.items())))

    def _save_held(self) -> None:
        # the re-sends write the same values every minute: the file (fsync) only when they change
        key = self._held_key()
        if key == self.saved_key:
            return
        try:
            if self.co_applied is None and self.co_before is None and not self.held and not self.unrestored:
                self._remove(HELD)
            else:
                self._write(HELD, {"boot_id": self.boot_id(), "co": self.co_applied, "before": self.co_before,
                                   "co_since": self.co_since, "limits": self.held, "unrestored": self.unrestored})
            self.saved_key = key
        except OSError as e:
            self.event(f"tuning: could not save the applied values: {e}")

    def _arm(self, limits: dict, co: int | None) -> None:
        """The boot guard, before the first write of a set of values not yet seen stable. A value the SMU does
        not hold (removed since, or refused so far) has proven nothing, however long the set was wanted."""
        key = (tuple(sorted(limits.items())), co)
        new = (co is not None and co != self.co_applied) or any(self.held.get(k) != v for k, v in limits.items())
        if key == self.guarded and not new and (self.pending_since is not None or self.stable):
            return
        data = {"boot_id": self.boot_id(), "co": co, "limits": limits, "at": time.time(), "mono": time.monotonic()}
        self._write(PENDING, data)
        self.pending = data
        self.guarded = key
        self.pending_since = time.monotonic()
        self.stable = False

    def _disarm(self) -> None:
        self._remove(PENDING)
        self.pending_since, self.guarded = None, None

    def _guard(self) -> tuple:
        return self.guarded, self.pending_since, self.stable, self.pending

    def _guard_back(self, before: tuple) -> None:
        """The SMU refused the new value, so nothing changed on the CPU: the guard goes on as it was before.
        Else one value it never takes would keep the guard, and a pause at the next power cut, for ever."""
        if before == self._guard():
            return
        if before[1] is None and not before[2] and (self.held or self.co_applied is not None):
            return  # after a service restart: what the CPU still holds was not proven either
        if before[1] is None:
            self._remove(PENDING)
        else:
            try:
                self._write(PENDING, before[3])
            except OSError:
                return  # the newer guard stays
        self.guarded, self.pending_since, self.stable, self.pending = before

    def _arm_held(self) -> None:
        """The guard for what is certain to be written; _write_all arms a new offset right before its write,
        which may come much later or not at all."""
        self.before_pass = self._guard()
        if not self.supported():
            return  # the bridge is off: no write reaches the SMU
        co = self.wanted_co if self.wanted_co == self.co_applied else None
        if self.wanted or co is not None:
            self._arm(self.wanted, co)

    def _schedule(self, times) -> None:
        """Re-send while values are wanted or a removed offset is still on the CPU (its reset failed); one the
        CPU did not take back waits for the next Apply."""
        self.active = bool(self.wanted or self.wanted_co
                           or (self.co_applied is not None and not self.co_refused))
        self.resend_at = times if self.active else []

    @staticmethod
    def _sleep_gap() -> float:
        """Seconds slept since boot: only CLOCK_BOOTTIME goes on during sleep."""
        return time.clock_gettime(time.CLOCK_BOOTTIME) - time.monotonic()

    def _check_sleep(self) -> None:
        """After a sleep the values are written anew, so they have to prove themselves again."""
        gap = self._sleep_gap()
        if gap - self.sleep_gap > 1:
            self.sleep_gap = gap
            self.guarded = None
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
        if self.suspended:
            return False
        if not self.supported():
            if self.co_applied is not None and (co or None) != self.co_applied:
                # nothing new can be written, but this mode must not run with another one's undervolt
                self.wanted, self.wanted_co, self.co_refused = {}, None, ""
                self._write_all()
                self._schedule([time.monotonic() + s for s in RESEND_AFTER])
            return False
        limits = {k: limits[k] for k in ryzen.LIMIT_ORDER if k in (limits or {})}
        co = co or None
        removed = {k: v for k, v in self.held.items() if k not in limits}
        self.wanted, self.wanted_co = limits, co
        self.error = ""
        self.co_refused = ""
        # the read-only Curve Optimizer probe, once the user has switched tuning on: without it the
        # card could never show the offset slider (the module caches the answer, so this runs once)
        self.bridge.caps(probe=True)
        self._check_sleep()
        try:
            self._arm_held()
        except OSError as e:
            # without the guard on the disk, nothing that can freeze the machine is written
            self.error = f"Could not apply CPU tuning: {e}"
            self.active = False
            return False
        self._write_all(readback=True)
        self._schedule([time.monotonic() + s for s in RESEND_AFTER])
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
        held = dict(self.held)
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
                if isinstance(e, REFUSED) and self.held == held:
                    self._guard_back(self.before_pass)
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
                    if self._remember_co():
                        guard = self._guard()
                        self._arm(self.wanted, co)
                        if self.co_applied is None or self.log.fd is None:
                            said = self.log_unreadable
                            self.log_unreadable = not self.log.open()  # errors from before do not count
                            if self.log_unreadable and not said:
                                self.event("tuning: the kernel log cannot be read, core errors are not checked")
                        since, new = time.monotonic(), co != self.co_applied
                        try:
                            self.bridge.set_co_all(co)
                        except REFUSED:
                            self._guard_back(guard)
                            raise
                        if new:
                            self.co_applied, self.co_since = co, since
                        if readback or new:
                            self._read_back(co)
                    else:
                        self.co_refused = CO_PER_CORE
                except (ryzen.SmuError, ValueError, OSError) as e:
                    self.error = f"Could not apply CPU tuning: {e}"
        elif self.co_applied is not None and not self.co_refused:
            # removing an offset depends neither on the limits nor on the cached caps
            self._take_back()
        if self.co_refused and not self.error:
            self.error = self.co_refused
        self._save_held()

    def _remember_co(self) -> bool:
        """Before the first offset: what the firmware has set, saved to the disk before it is overwritten.
        The only write there is sets every core. False: the values differ, or are outside its range, and
        could not be put back."""
        if self.co_applied is not None or self.co_before is not None:
            return True
        if not self.bridge.caps() & ryzen.CAP_CO_READ:
            return True  # unknown: it goes back to 0
        found = {(ccd, core): v for ccd in (0, 1) for core in range(8)
                 if (v := self._firmware_co(ccd, core)) is not None}
        if not found:
            return True
        values = set(found.values())
        if values != {0}:
            self.event(f"tuning: Curve Optimizer before the first write: {sorted(found.items())}")
        if len(values) > 1 or not ryzen.CO_MIN <= min(values) <= ryzen.CO_MAX:
            return False
        self.co_before = values.pop()
        self._save_held()
        return True

    def _firmware_co(self, ccd: int, core: int) -> int | None:
        """Asks again after a busy or refused read. One that fails for good raises: without the firmware's
        value no offset is written, and the next re-send tries again."""
        for _attempt in range(2):
            with contextlib.suppress(ryzen.SmuBusy, ryzen.SmuRejected):
                return self.bridge.get_co(ccd, core)
        return self.bridge.get_co(ccd, core)

    def _take_back(self) -> None:
        """The offset off the CPU, and a look whether it went."""
        held, before = self.co_applied, self.co_before
        if self._reset_co() and self.co_supported():
            self._read_back(before or 0)
            if self.co_refused:
                self.co_applied, self.co_before = held, before  # still on the CPU: the next Apply resets it again

    def _reset_co(self) -> bool:
        """The held offset back to the firmware's own, past an MP1 latch. On failure: the error is set and the
        log names the offset that stays."""
        held = self.co_applied
        try:
            self.bridge.reset_co(self.co_before or 0)
        except (ryzen.SmuError, ValueError) as e:
            msg = f"Could not apply CPU tuning: {e}"
            if not self.error:
                self.error = msg
            if msg != self.fail_logged:
                self.event(f"tuning: Curve Optimizer offset {held} stays until the restart: {e}")
                self.fail_logged = msg
            return False
        self.co_applied = None
        self.co_before = None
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
            self.co_refused = CO_NOT_TAKEN
            self.event(f"tuning: Curve Optimizer read back {found}, {co} was written")

    def core_error(self, cpus: list[str], co: int, when: str = "") -> None:
        """Warn only: the log does not prove that the offset was the cause."""
        self.errors += len(cpus)
        self.warned.add(co)
        self.event(f"tuning: core machine check on CPU {', '.join(cpus)}{when} with offset {co}")

    def _check_errors(self) -> None:
        if self.co_applied is None or self.log.fd is None:
            return
        lines = self.log.read()
        if lines is None:
            self.log_unreadable = True
            self.event("tuning: the kernel log cannot be read, core errors are not checked")
        elif cpus := self.core_errors.feed(lines):
            self.core_error(cpus, self.co_applied)

    def tick(self) -> None:
        self._check_errors()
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
        self._check_sleep()
        try:
            self._arm_held()
        except OSError as e:
            self.error = f"Could not apply CPU tuning: {e}"
            if self.error != before:
                self.event(f"tuning: {self.error}")
            return
        self._write_all()
        self._schedule(self.resend_at)
        if not self.active and self.co_applied is None:
            self._disarm()  # the last offset is gone
        if self.error and self.error != before:
            self.event(f"tuning: {self.error}")

    def release(self) -> bool:
        """CPU tuning off: the offset goes back to the firmware's own, the guard goes. Returns True when limits
        were held (the caller writes the profile so the firmware puts its own back)."""
        self.wanted, self.wanted_co, self.applied = {}, None, {}
        self.error = ""
        self.co_refused = ""
        self.warned.clear()
        if self.co_applied is not None:
            self._take_back()
        self._schedule([time.monotonic() + s for s in RESEND_AFTER])
        held, self.held = self.held, {}
        self.unrestored.update(held)
        if self.co_applied is None:
            self._disarm()  # else the offset is still on: the guard stays until it is gone or proven
        self._save_held()
        return bool(held)

    def resume(self) -> None:
        self.suspended = ""
        self.guarded = None
        self._remove(PAUSED)

    def shutdown(self) -> None:
        """Clean stop: the firmware's own offset goes back (ours is written again at the next start), the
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
            "warning": CORE_ERROR if self.warned else "",
            "suspended": self.suspended,
            "co": {
                "supported": co_ok,
                # until the user switches tuning on, the module has not been asked to probe
                "probed": bool(self.bridge.caps() & ryzen.CAP_PROBED),
                "min": ryzen.CO_MIN, "max": ryzen.CO_MAX,
                "applied": self.co_applied,
                "before": self.co_before,
                "errors": self.errors,
                "log_unreadable": self.log_unreadable and self.co_applied is not None,
                "readback": self.co_readback,
                "stable": self.stable,
                "pending_seconds": (max(0, int(STABLE_SECONDS - (time.monotonic() - self.pending_since)))
                                    if self.pending_since is not None else None),
            },
        }
