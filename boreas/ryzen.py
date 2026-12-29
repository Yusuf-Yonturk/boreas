"""CPU temperature ceiling through the Ryzen SMU, reached only through the boreas_smu kernel module.

The command is the one RyzenAdj calls set_tctl_temp. The module (smu/boreas_smu.c) picks the
command and the MP1 mailbox for the CPU itself and holds the BIOS's own ACPI lock (\\_SB.AM00)
around every mailbox use (on Renoir/Lucienne/Cezanne, whose BIOS takes no lock, only its own); userspace only asks for "version" or "ceiling N °C". Boreas never
touches the SMU mailbox from userspace: the raw PCI 0xB8/0xBC transport that earlier versions
carried was removed (docs/cpu-smu.md says why).
"""

from __future__ import annotations

import errno
import os
import struct
import subprocess
import threading
from dataclasses import dataclass

from . import hw

CPUINFO = "/proc/cpuinfo"
DEVICE = "/dev/boreas-smu"
# The enabled choice, explicit or the default on a CPU family the module knows. Files keep the
# choice across pkexec (in-app update) and systemd, which do not carry the installer's environment.
# smu-off is an explicit "no" that the default does not override.
OPT_IN_FILE = "/etc/boreas/smu"
OPT_OUT_FILE = "/etc/boreas/smu-off"
# what OPT_IN_FILE holds: a later version can tell its own default from a user's choice and take
# the default back for a family that turns out to misbehave
CHOICE_DEFAULT, CHOICE_USER = "default\n", "user\n"
ABI = 2
IOCTL = 0xC0204274  # _IOWR('B', 0x74, struct boreas_smu_req), 32 bytes
OP_VERSION, OP_SET_TCTL = 1, 2
# CPU tuning (boreas/tuning.py): power limits on the MP1 mailbox, Curve Optimizer on the PSMU.
# A module older than these ops answers EINVAL; a CPU without them EOPNOTSUPP.
OP_CAPS, OP_SET_LIMIT, OP_SET_CO_ALL, OP_GET_CO = 3, 4, 5, 6
CAP_LIMITS, CAP_CO, CAP_CO_READ, CAP_PROBED = 0x1, 0x2, 0x4, 0x8
# name -> (module kind, multiplier to the module's unit, service min, service max, unit).
# The service ranges stay inside the module's (smu/boreas_smu.c boreas_smu_limit_range) and
# inside what the firmware itself offers on the ASUS side (asus-armoury on a G713PV: ppt_pl1_spl
# 30..130 W, ppt_pl2_sppt and ppt_pl3_fppt 65..130 W); TDC and the time constants follow
# g-helper-linux's RyzenPower.cs bounds.
LIMIT_KINDS = {
    "stapm_w": (1, 1000, 30, 130, "W"),
    "ppt_fast_w": (2, 1000, 65, 130, "W"),
    "ppt_slow_w": (3, 1000, 65, 130, "W"),
    "stapm_time_s": (4, 1, 1, 3600, "s"),
    "slow_time_s": (5, 1, 1, 1000, "s"),
    "tdc_a": (6, 1000, 20, 150, "A"),
}
# the names the user sees (catalog strings); the service's messages carry them so the GUI can
# translate them
LIMIT_LABELS = {
    "stapm_w": "Sustained power (STAPM)",
    "ppt_slow_w": "Slow boost power (slow PPT)",
    "ppt_fast_w": "Fast boost power (fast PPT)",
    "stapm_time_s": "Sustained power time",
    "slow_time_s": "Slow boost time",
    "tdc_a": "Current limit (TDC)",
}
# the write order: time constants first, then the power limits from the lowest up, then the current
LIMIT_ORDER = ("stapm_time_s", "slow_time_s", "stapm_w", "ppt_slow_w", "ppt_fast_w", "tdc_a")
# Curve Optimizer all-core offset in steps; only lowering, as on the AM5 BIOS (-30..+30)
CO_MIN, CO_MAX = -30, 0


def _what(op: int, kind: int) -> str:
    """The setting a refused tuning op was for, as the user knows it."""
    if op == OP_SET_LIMIT:
        for name, (code, *_rest) in LIMIT_KINDS.items():
            if code == kind:
                return LIMIT_LABELS[name]
        return "smu_limits"
    return "co_all"


OK, FAILED, UNKNOWN_CMD, REJECTED_PREREQ, BUSY = 0x01, 0xFF, 0xFE, 0xFD, 0xFC
STATUS_NAMES = {FAILED: "failed", UNKNOWN_CMD: "unknown command",
                REJECTED_PREREQ: "prerequisite rejected", BUSY: "busy"}
RESPONSE_CODES = {OK, *STATUS_NAMES}

# lowest / firmware default; 96 counts as "default"
MIN_TEMP, DEFAULT_TEMP = 75, 96


@dataclass(frozen=True)
class Family:
    name: str
    # Families that silently drop the ceiling under load (G-Helper re-applies every 30 s);
    # a G-Helper code comment is the only source, to be replaced by a measurement.
    reapply: bool = False
    # run on hardware with this module (docs/cpu-smu.md); every family in FAMILIES is on by
    # default, this only records what has been measured
    verified: bool = False
    # CPU tuning (power limits, Curve Optimizer) offered by the module for this family
    tuning: bool = False


_RAVEN = Family("Raven Ridge / Picasso / Dali")
_RENOIR = Family("Renoir / Lucienne / Cezanne", reapply=True)
_MOBILE = Family("Van Gogh / Mendocino / Rembrandt / Phoenix / Hawk Point", reapply=True)
_DRAGON = Family("Dragon Range / Raphael", verified=True, tuning=True)
_FIRE = Family("Fire Range / Granite Ridge")
_STRIX = Family("Strix Point / Krackan Point / Strix Halo")

# (cpu family, model) -> family, exactly as /proc/cpuinfo reports them. Must match the table in
# smu/boreas_smu.c; sources: G-Helper RyzenSmu.cs, PawnIO RyzenSMU.p, RyzenAdj cpuid.c / api.c,
# ryzen_smu smu.c (THIRD_PARTY_NOTICES.md). Matisse / Vermeer are left out: their command has a
# single source.
FAMILIES = {
    **{(0x17, m): _RAVEN for m in (0x11, 0x18, 0x20)},
    **{(0x17, m): _RENOIR for m in (0x60, 0x68)},
    (0x19, 0x50): _RENOIR,
    **{(0x17, m): _MOBILE for m in (0x90, 0x91, 0xA0)},
    **{(0x19, m): _MOBILE for m in (0x40, 0x44, 0x74, 0x75, 0x78, 0x7C)},
    (0x19, 0x61): _DRAGON,
    (0x1A, 0x44): _FIRE,
    **{(0x1A, m): _STRIX for m in (0x20, 0x24, 0x60, 0x68, 0x70)},
}


class SmuError(Exception):
    pass


class SmuBusy(SmuError):
    """The BIOS kept the mailbox to itself: nothing was written and the bridge is not at fault."""


class SmuAccessError(SmuError):
    """A bridge fault disables further SMU access in this process."""


class SmuUnsupported(SmuError):
    """The module does not offer a tuning op: too old (old=True) or not for this CPU. The bridge
    stays usable for the temperature ceiling."""

    def __init__(self, message: str, old: bool = False):
        super().__init__(message)
        self.old = old


class SmuRejected(SmuError):
    """The SMU answered a tuning command with a status other than OK. Nothing is latched."""


def detect() -> Family | None:
    info = {}
    for line in (hw.read(CPUINFO) or "").splitlines():
        if not line.strip():
            break  # the first core is enough
        k, _, v = line.partition(":")
        info[k.strip()] = v.strip()
    if info.get("vendor_id") != "AuthenticAMD":
        return None
    try:
        return FAMILIES.get((int(info["cpu family"]), int(info["model"])))
    except (KeyError, ValueError):
        return None


def install_choice(env_value: str | None) -> str:
    """Save an explicit choice, or switch a CPU family the module knows on when nothing is saved."""
    on, off = hw.p(OPT_IN_FILE), hw.p(OPT_OUT_FILE)
    if env_value in (None, ""):
        if os.path.exists(on) or os.path.exists(off):
            return ""
        family = detect()
        if family is None:
            return ""
        enabled = True
        message = (f"CPU temperature ceiling: on by default for {family.name} "
                   "(BOREAS_SMU=0 switches it off)")
    elif env_value == "1":
        enabled = True
        message = "CPU temperature ceiling: on (requested by user)"
    elif env_value == "0":
        enabled = False
        message = "CPU temperature ceiling: off (requested by user)"
    else:
        return "Warning: BOREAS_SMU must be 0, 1 or empty; keeping the saved CPU temperature ceiling choice"

    os.makedirs(os.path.dirname(on), exist_ok=True)
    with open(on if enabled else off, "w") as f:
        f.write(CHOICE_DEFAULT if env_value in (None, "") else CHOICE_USER)
    try:
        os.unlink(off if enabled else on)
    except FileNotFoundError:
        pass
    return message


class BridgeSmu:
    """The boreas_smu kernel module (/dev/boreas-smu), used only when OPT_IN_FILE exists.

    A version or command reply does not prove that the ceiling holds physically; that is
    measured. Any fault latches for the life of the service and the caller falls back to
    power-feedback.
    """

    def __init__(self, family: Family | None = None, path: str | None = None,
                 opt_in_path: str | None = None):
        self.f = family if family is not None else detect()
        self.path = path
        self.opt_in_path = opt_in_path
        self.lock = threading.Lock()
        self.version: int | None = None
        self.error = ""
        self._caps: int | None = None
        self.module_old = False

    def _dev_path(self) -> str:
        return self.path or hw.p(DEVICE)

    def _opt_in(self) -> bool:
        return os.path.exists(self.opt_in_path or hw.p(OPT_IN_FILE))

    def requested(self) -> bool:
        return self._opt_in()

    def available(self) -> bool:
        if self.error or not self._opt_in():
            return False
        if self.f is None:
            self.f = detect()
        return self.f is not None and os.path.exists(self._dev_path())

    def check_access(self) -> None:
        if self.error:
            raise SmuAccessError(f"SMU bridge disabled: {self.error}")

    def _fault(self, reason: str) -> SmuAccessError:
        if not self.error:
            self.error = reason
        return SmuAccessError(f"SMU bridge disabled: {self.error}")

    def _ioctl(self, fd: int, buf: bytearray) -> None:
        import fcntl
        fcntl.ioctl(fd, IOCTL, buf, True)

    def send(self, op: int, arg: int = 0, kind: int = 0, latch: bool = True,
             past_latch: bool = False) -> tuple[int, int]:
        """latch=False (the tuning ops): an op the module refuses raises SmuUnsupported and a
        value it refuses SmuError, both without latching the bridge, so a failed tuning write
        never takes the temperature ceiling with it. A transport fault latches as always.
        past_latch=True only for reset_co: the module keeps the PSMU apart from MP1."""
        with self.lock:
            if not past_latch:
                self.check_access()
            if not self._opt_in():
                raise self._fault(f"SMU opt-in ({OPT_IN_FILE}) is gone")
            try:
                fd = os.open(self._dev_path(), os.O_RDWR)
            except OSError as exc:
                raise self._fault(f"Could not open the SMU module: {exc.strerror or exc}") from exc
            try:
                buf = bytearray(struct.pack("<8I", ABI, op, arg & 0xFFFFFFFF, 0, 0, kind, 0, 0))
                try:
                    try:
                        self._ioctl(fd, buf)
                    except OSError as exc:
                        if exc.errno != errno.EBUSY:
                            raise
                        # EBUSY: the BIOS held its mailbox lock for the module's whole wait and
                        # nothing was written. One more try; a second refusal fails this call
                        # only and does not latch the bridge off.
                        try:
                            self._ioctl(fd, buf)
                        except OSError as again:
                            if again.errno != errno.EBUSY:
                                raise
                            raise SmuBusy("The BIOS is using the SMU mailbox (busy)") from again
                except OSError as exc:
                    if not latch and exc.errno in (errno.EINVAL, errno.ENOTTY):
                        raise SmuUnsupported("The running boreas_smu module is older than this Boreas. Restart the "
                                             "computer; if this stays, update boreas-smu-dkms or run install.sh again",
                                             old=True) from exc
                    if not latch and exc.errno == errno.EOPNOTSUPP:
                        raise SmuUnsupported("CPU tuning is not supported on this device") from exc
                    if not latch and exc.errno == errno.ERANGE:
                        raise SmuError(f"Invalid value for {_what(op, kind)}") from exc
                    if (not latch and op in (OP_SET_CO_ALL, OP_GET_CO)
                            and exc.errno in (errno.ETIMEDOUT, errno.EIO)):
                        # The Curve Optimizer goes through the PSMU, a mailbox of its own: when it
                        # stops answering the module stops using it, and only the offset goes.
                        # The MP1 mailbox (the Tctl ceiling, the limits) is untouched. A mailbox
                        # that was only not ready (nothing written) is not wedged and the module
                        # still offers the offset: ask it rather than guess.
                        if self._caps:
                            self._caps = self._caps_after_psmu_fault(fd)
                        raise SmuUnsupported("The CPU did not take the Curve Optimizer offset") from exc
                    raise self._fault(f"SMU module call failed: {exc.strerror or exc}") from exc
                _, _, _, status, result, _, _, _ = struct.unpack("<8I", buf)
                if status not in RESPONSE_CODES:
                    if not latch:
                        # a tuning op: fails this write only, the ceiling stays
                        raise SmuRejected(f"The SMU rejected the command ({hex(status)})")
                    raise self._fault(f"Invalid SMU response ({hex(status)})")
                return status, result
            finally:
                os.close(fd)

    def _caps_after_psmu_fault(self, fd: int) -> int:
        """GET_CAPS without the probe, on the open device (the lock is held)."""
        fallback = self._caps & ~(CAP_CO | CAP_CO_READ)
        buf = bytearray(struct.pack("<8I", ABI, OP_CAPS, 0, 0, 0, 0, 0, 0))
        try:
            self._ioctl(fd, buf)
        except OSError:
            return fallback
        _, _, _, status, result, _, _, _ = struct.unpack("<8I", buf)
        return result if status == OK else fallback

    def set(self, temp: int) -> None:
        self.check_access()
        if self.f is None:
            self.f = detect()
        if self.f is None:
            raise SmuError("This CPU is not supported")
        if not MIN_TEMP <= temp <= DEFAULT_TEMP:
            raise ValueError(f"CPU temperature limit must be {MIN_TEMP}..{DEFAULT_TEMP}")
        if self.version is None:
            status, version = self.send(OP_VERSION, 0)
            if status != OK or not version:
                raise self._fault(
                    f"No reply to the SMU version query ({STATUS_NAMES.get(status, hex(status))})"
                )
            self.version = version
        status, _ = self.send(OP_SET_TCTL, temp)
        if status != OK:
            raise self._fault(
                f"The SMU rejected the command ({STATUS_NAMES.get(status, hex(status))})"
            )

    # ---- CPU tuning ----------------------------------------------------------------

    def caps(self, probe: bool = False) -> int:
        """CAP_* bits of the loaded module; 0 without the bridge or with a module too old.
        probe=True lets the module run its one read-only Curve Optimizer query (only after the
        user switched CPU tuning on)."""
        if not self.available() or self.f is None or not self.f.tuning:
            return 0
        if self._caps is not None and (not probe or self._caps & CAP_PROBED or not self._caps):
            return self._caps
        try:
            status, result = self.send(OP_CAPS, 1 if probe else 0, latch=False)
        except SmuUnsupported as exc:
            self.module_old = exc.old
            self._caps = 0
            return 0
        except SmuBusy:
            return self._caps or 0  # asked again next time
        except SmuError:
            return 0
        self._caps = result if status == OK else 0
        return self._caps

    def _tuning_status(self, status: int, what: str) -> None:
        if status != OK:
            # what (the limit) goes to the service log through the caller; the user sees the
            # catalog message
            raise SmuRejected(f"The SMU rejected the command ({STATUS_NAMES.get(status, hex(status))})")

    def set_limit(self, kind: str, value: int) -> None:
        if kind not in LIMIT_KINDS:
            raise ValueError(f"Unknown CPU limit: {kind}")
        code, mult, lo, hi, _unit = LIMIT_KINDS[kind]
        if type(value) is not int or not lo <= value <= hi:
            raise ValueError(f"{LIMIT_LABELS[kind]} must be {lo}..{hi} {_unit}")
        status, _ = self.send(OP_SET_LIMIT, value * mult, kind=code, latch=False)
        self._tuning_status(status, kind)

    def set_co_all(self, value: int) -> None:
        if type(value) is not int or not CO_MIN <= value <= CO_MAX:
            raise ValueError(f"Curve Optimizer offset must be {CO_MIN}..{CO_MAX}")
        status, _ = self.send(OP_SET_CO_ALL, value, latch=False)
        self._tuning_status(status, "the Curve Optimizer offset")

    def reset_co(self, value: int = 0) -> None:
        """The Curve Optimizer offset back to the firmware's own value. It goes through the PSMU, so an MP1 fault that
        latched the bridge does not stop it; the opt-in is still required."""
        if type(value) is not int or not CO_MIN <= value <= CO_MAX:
            raise ValueError(f"Curve Optimizer offset must be {CO_MIN}..{CO_MAX}")
        status, _ = self.send(OP_SET_CO_ALL, value, latch=False, past_latch=True)
        self._tuning_status(status, "the Curve Optimizer offset")

    def get_co(self, ccd: int, core: int) -> int | None:
        """The offset one core slot reports, or None when the slot does not answer (fused off). Any other
        reply is a failed read (SmuError): it says nothing about the slot."""
        if type(ccd) is not int or type(core) is not int or not 0 <= ccd <= 1 or not 0 <= core <= 7:
            raise ValueError("ccd must be 0..1 and core 0..7")
        status, result = self.send(OP_GET_CO, (ccd << 28) | (core << 20), latch=False)
        if status == FAILED:
            return None
        self._tuning_status(status, "the Curve Optimizer offset")
        return result - (1 << 32) if result & 0x80000000 else result


def ryzenadj_pid() -> int | None:
    """The process of a running ryzenadj.service, 0 when there is none, None when systemd does not say."""
    try:
        r = subprocess.run(["systemctl", "show", "-p", "MainPID", "--value", "ryzenadj.service"],
                           capture_output=True, text=True, timeout=2)
        return int(r.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["install-choice"])
    parser.parse_args()
    line = install_choice(os.environ.get("BOREAS_SMU"))
    if line:
        print(line)
