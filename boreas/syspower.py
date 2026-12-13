"""System power helpers for the service: sleep type (mem_sleep), the lid, nvidia-powerd and the charger.

Read and written by the root service only. Every path goes through hw.p(), so the tests use a fake tree.
"""

from __future__ import annotations

import glob
import os
import re
import signal
import subprocess
import threading

from . import hw

# ---- sleep type (s2idle / deep) ------------------------------------------------

MEM_SLEEP = "/sys/power/mem_sleep"
MEM_SLEEP_NAME = re.compile(r"[a-z0-9]{1,16}")


def mem_sleep_options() -> list[str]:
    """The sleep types the kernel offers, e.g. ['s2idle', 'deep'] for 's2idle [deep]'."""
    return re.findall(r"[a-z0-9]+", read_mem_sleep())


def read_mem_sleep() -> str:
    return hw.read(MEM_SLEEP) or ""


def mem_sleep_current() -> str | None:
    """The bracketed word; a file holding a single word (fake tree after a write) gives that word."""
    text = read_mem_sleep()
    m = re.search(r"\[([a-z0-9]+)\]", text)
    if m:
        return m.group(1)
    words = re.findall(r"[a-z0-9]+", text)
    return words[0] if len(words) == 1 else None


MEM_SLEEP_BOOT = "/run/boreas-mem-sleep-boot"  # /run is emptied at every boot


def mem_sleep_boot() -> str | None:
    """The sleep type the kernel chose at this boot, before Boreas wrote one. Kept in /run, so a service
    restart (package update) does not take a type Boreas wrote for the kernel's own choice."""
    saved = hw.read(MEM_SLEEP_BOOT)
    if saved and MEM_SLEEP_NAME.fullmatch(saved):
        return saved
    current = mem_sleep_current()
    if current:
        try:
            os.makedirs(os.path.dirname(hw.p(MEM_SLEEP_BOOT)), exist_ok=True)
            hw.write(MEM_SLEEP_BOOT, current)
        except OSError:
            pass
    return current


def mem_sleep_toggle_supported() -> bool:
    return len(mem_sleep_options()) >= 2


def set_mem_sleep(value) -> None:
    """Write only a word the firmware itself lists."""
    if not isinstance(value, str) or not MEM_SLEEP_NAME.fullmatch(value) or value not in mem_sleep_options():
        raise ValueError("Sleep type is not offered on this device")
    hw.write(MEM_SLEEP, value)


# ---- lid -----------------------------------------------------------------------

LID_ARGV = ("systemd-inhibit", "--what=handle-lid-switch", "--who=Boreas",
            "--why=Keep running with the lid closed", "--mode=block", "sleep", "infinity")
LOGIND_MAIN = ("/etc/systemd/logind.conf", "/usr/lib/systemd/logind.conf")
LOGIND_DROPINS = ("/usr/lib/systemd/logind.conf.d", "/usr/local/lib/systemd/logind.conf.d",
                  "/run/systemd/logind.conf.d", "/etc/systemd/logind.conf.d")


def has_lid() -> bool:
    """A lid switch: the ACPI lid button, or an input device named 'Lid Switch'."""
    if glob.glob(hw.p("/proc/acpi/button/lid/*/state")):
        return True
    return "Lid Switch" in (hw.read("/proc/bus/input/devices") or "")


def logind_lid_action() -> str | None:
    """HandleLidSwitch as logind's configuration files set it (the main file, then the drop-ins in name
    order, a later directory replacing a file of the same name). Read from the files, not over D-Bus, so
    status never waits on another process. None when no file is readable."""
    files = [next((f for f in LOGIND_MAIN if hw.exists(f)), None)]
    dropins: dict[str, str] = {}
    for d in LOGIND_DROPINS:
        for path in glob.glob(hw.p(d + "/*.conf")):
            dropins[os.path.basename(path)] = path[len(hw.ROOT):]
    files += [dropins[name] for name in sorted(dropins)]
    value, seen = None, False
    for path in files:
        if path is None:
            continue
        text = hw.read(path)
        if text is None:
            continue
        seen = True
        section = ""
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("[") and line.endswith("]"):
                section = line[1:-1].strip()
            elif section == "Login" and "=" in line and not line.startswith(("#", ";")):
                key, _, v = line.partition("=")
                if key.strip() == "HandleLidSwitch":
                    v = v.strip()
                    value = v if re.fullmatch(r"[a-z-]{1,32}", v) else value
    if not seen:
        return None
    return value or "suspend"  # logind's own default


def start_lid_inhibitor() -> subprocess.Popen:
    """systemd-inhibit holding a handle-lid-switch block for as long as it runs. A session of its own, so
    stop_process can end it together with the sleep it starts."""
    return subprocess.Popen(list(LID_ARGV), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, close_fds=True, start_new_session=True)


def stop_process(proc, wait: bool = False) -> None:
    """SIGTERM to the inhibitor's process group (systemd-inhibit and its sleep), then reap it. The reaping
    waits up to 2 s, so it runs in a thread unless wait is set (shutdown)."""
    pid = getattr(proc, "pid", None)
    if type(pid) is int and pid > 1:
        try:
            os.killpg(pid, signal.SIGTERM)
        except OSError:
            pass
    try:
        proc.terminate()
    except OSError:
        pass

    def reap():
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=1)
            except (OSError, subprocess.SubprocessError):
                pass
        except (OSError, subprocess.SubprocessError):
            pass
    if wait:
        reap()
    else:
        threading.Thread(target=reap, name="boreas-lid-reap", daemon=True).start()


# ---- nvidia-powerd -------------------------------------------------------------

POWERD_UNIT = "nvidia-powerd.service"
UNIT_DIRS = ("/usr/lib/systemd/system", "/lib/systemd/system", "/etc/systemd/system")
SYSTEMCTL_TIMEOUT = 15


def powerd_installed() -> bool:
    return any(hw.exists(f"{d}/{POWERD_UNIT}") for d in UNIT_DIRS)


def _systemctl(*args: str) -> bool:
    return subprocess.run(["systemctl", *args], capture_output=True, timeout=SYSTEMCTL_TIMEOUT).returncode == 0


def powerd_active() -> bool:
    try:
        return _systemctl("is-active", "--quiet", POWERD_UNIT)
    except (OSError, subprocess.SubprocessError):
        return False


def powerd_enabled() -> bool:
    try:
        return _systemctl("is-enabled", "--quiet", POWERD_UNIT)
    except (OSError, subprocess.SubprocessError):
        return False


def powerd_set(run: bool) -> bool:
    """Stop or start the unit; True when systemctl succeeded. Never raises. A start does not clear a
    failed state first: call powerd_reset_failed() before it (outside any lock)."""
    try:
        return _systemctl("start" if run else "stop", POWERD_UNIT)
    except (OSError, subprocess.SubprocessError):
        return False


def powerd_reset_failed() -> None:
    try:
        _systemctl("reset-failed", POWERD_UNIT)
    except (OSError, subprocess.SubprocessError):
        pass


# ---- charger -------------------------------------------------------------------

# asus-wmi charge_mode: 1 barrel, 2 USB-C, 3 both (the barrel charges). Other values fall back to the
# power supplies.
CHARGE_MODES = {1: "barrel", 2: "usbc", 3: "both"}


def _supplies() -> list[tuple[str, bool]]:
    out = []
    for d in sorted(glob.glob(hw.p("/sys/class/power_supply/*"))):
        rel = d[len(hw.ROOT):]
        kind = hw.read(rel + "/type")
        if kind:
            out.append((kind, hw.read(rel + "/online") == "1"))
    return out


_UNREAD = object()


def charger_kind(charge_mode=_UNREAD) -> str | None:
    """'barrel', 'usbc', 'both' or None (on battery). charge_mode: a value the caller already read."""
    if not hw.ac_online():
        return None
    if charge_mode is _UNREAD:
        a = hw.get_attr("charge_mode")
        charge_mode = a.current if a else None
    kind = CHARGE_MODES.get(charge_mode)
    if kind:
        return kind
    supplies = _supplies()
    if any(t == "Mains" and online for t, online in supplies):
        return "barrel"
    if any(t == "USB" and online for t, online in supplies):
        return "usbc"
    return None


def usbc_possible() -> bool:
    """The firmware reports the charger type and a USB power supply exists."""
    return hw.attr_path("charge_mode") is not None and any(t == "USB" for t, _online in _supplies())
