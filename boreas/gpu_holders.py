"""Processes that hold the dGPU open, and closing one of them on the user's request.

Runs inside boreasd (root). Every rule that keeps the service from becoming a general "kill any
process" tool lives here:
  - only a process that holds a dGPU device file right now can be closed, checked again just
    before the signal, together with its start time (a reused PID is never hit);
  - the desktop session, system services and boreasd's own ancestors are never closed;
  - a caller closes only processes whose user ids all equal its own (the socket peer uid);
  - the signal goes through a pidfd opened after the checks, so the process cannot be swapped.
Child processes are closed too, but each child passes the same checks on its own.
"""

from __future__ import annotations

import os
import pwd
import signal
import time

from . import gpu, gpu_engine

# The compositor, the X server and the session's own processes: closing them ends the session.
SESSION_COMMS = frozenset((
    "systemd", "systemd-logind", "Xorg", "Xwayland", "kwin_wayland", "kwin_x11", "gnome-shell",
    "mutter", "sway", "Hyprland", "labwc", "weston", "sddm-helper", "plasmashell", "gdm-wayland-ses",
    "gdm-x-session", "sddm", "gdm", "niri", "cosmic-comp", "river", "wayfire",
))
# Processes in this cgroup tree are system services (display manager, boreasd, cardwired, nvidia-powerd).
SERVICE_CGROUP = "/system.slice/"
# Services that the Eco detach step stops on its own; they do not block "Switch now".
DETACH_STOPS = gpu.NV_SERVICE_COMMANDS
SESSION, SERVICE, SELF = "session", "service", "self"
TERM_WAIT = 3.0
KILL_WAIT = 2.0
SCAN_BUDGET = 2.0

NOT_A_HOLDER = "That process is not using the dGPU any more"
CANNOT_CLOSE = "This process cannot be closed from here"
STILL_HELD = "The dGPU is still held by {users}; close them or restart"
FIRMWARE_ONLY = "Switch now is only for the firmware backend"


def _read(pid: int, name: str) -> str | None:
    try:
        with open(f"{gpu.PROC}/{pid}/{name}", errors="replace", newline="") as f:
            return f.read()
    except OSError:
        return None


def _stat(pid: int) -> tuple[str, int, int] | None:
    """(state, ppid, start time in clock ticks) from /proc/PID/stat; None when it is gone."""
    raw = _read(pid, "stat")
    if not raw or ")" not in raw:
        return None
    fields = raw[raw.rindex(")") + 2:].split()
    try:
        return fields[0], int(fields[1]), int(fields[19])
    except (IndexError, ValueError):
        return None


def _uids(pid: int) -> tuple[int, ...] | None:
    """Real, effective, saved and filesystem uid."""
    for line in (_read(pid, "status") or "").splitlines():
        if line.startswith("Uid:"):
            try:
                return tuple(int(x) for x in line.split()[1:5])
            except ValueError:
                return None
    return None


def _cgroup(pid: int) -> str:
    for line in (_read(pid, "cgroup") or "").splitlines():
        if line.startswith("0::"):
            return line[3:].strip()
    return ""


def _unit(cgroup: str) -> str | None:
    for part in reversed(cgroup.split("/")):
        if part.endswith((".service", ".scope")):
            return "".join(c if c.isprintable() else "?" for c in part[:80])
    return None


def _user(uid: int) -> str:
    try:
        return pwd.getpwuid(uid).pw_name
    except (KeyError, OverflowError):
        return str(uid)


def _own_lineage() -> set[int]:
    """boreasd itself and every process above it up to pid 1."""
    out = {1}
    pid = os.getpid()
    while pid > 1 and pid not in out:
        out.add(pid)
        st = _stat(pid)
        pid = st[1] if st else 0
    return out


def protection(pid: int, comm: str, cgroup: str) -> str | None:
    if pid in _own_lineage():
        return SELF
    if comm in SESSION_COMMS:
        return SESSION
    if cgroup.startswith(SERVICE_CGROUP):
        return SERVICE
    return None


def _nodes() -> list[str]:
    nodes: list[str] = []
    if gpu_engine.selected():
        engine = gpu_engine._instance
        # cardwire can hide the device files; its client keeps the list it saw while they were visible
        nodes = list(getattr(engine, "nodes", None) or [])
    return nodes or gpu._dgpu_nodes()


def _pids(nodes: list[str]) -> tuple[set[int], bool]:
    if not nodes:
        return set(), True
    found = None if gpu_engine.selected() else gpu._fuser_pids(nodes)
    complete = True
    if found is None:
        started = time.monotonic()
        found = gpu._proc_pids(nodes, budget=SCAN_BUDGET)
        complete = time.monotonic() - started < SCAN_BUDGET
    return {int(p) for p in found if p.isascii() and p.isdigit()}, complete


def _describe(pid: int) -> dict | None:
    st = _stat(pid)
    uids = _uids(pid)
    if st is None or uids is None or st[0] == "Z":
        return None
    comm = gpu._comm(str(pid))
    cgroup = _cgroup(pid)
    return {"pid": pid, "start": st[2], "ppid": st[1], "comm": comm, "uid": uids[0], "uids": list(uids),
            "user": _user(uids[0]), "unit": _unit(cgroup), "protected": protection(pid, comm, cgroup)}


def holders() -> tuple[list[dict], bool]:
    """Processes holding a dGPU device file, sorted by name, and whether the scan finished."""
    pids, complete = _pids(_nodes())
    out = []
    for pid in pids:
        info = _describe(pid)
        if info is not None:
            out.append(info)
    out.sort(key=lambda h: (h["comm"].casefold(), h["pid"]))
    return out, complete


def may_close(holder: dict, caller_uid) -> bool:
    """Not protected, and the caller is root or owns every uid of the process."""
    if holder["protected"] or type(caller_uid) is not int or caller_uid < 0:
        return False
    return caller_uid == 0 or all(u == caller_uid for u in holder["uids"])


def _children(pid: int) -> list[int]:
    """Descendants of pid, deepest first."""
    try:
        pids = [int(p) for p in os.listdir(gpu.PROC) if p.isascii() and p.isdigit()]
    except OSError:
        return []
    kids: dict[int, list[int]] = {}
    for p in pids:
        st = _stat(p)
        if st:
            kids.setdefault(st[1], []).append(p)
    out: list[int] = []
    stack, seen = [pid], {pid}
    while stack:
        for child in kids.get(stack.pop(), []):
            if child not in seen:
                seen.add(child)
                out.append(child)
                stack.append(child)
    return list(reversed(out))


def _targets(holder: dict, caller_uid) -> list[tuple[int, int]]:
    """(pid, start) of the holder and of each descendant that passes the same checks on its own."""
    out = []
    for pid in _children(holder["pid"]):
        info = _describe(pid)
        # a sudo/pkexec child of a user's app runs as root: it is left alone
        if info and may_close(info, caller_uid) and info["uids"] == holder["uids"]:
            out.append((pid, info["start"]))
    out.append((holder["pid"], holder["start"]))
    return out


def _alive(pid: int, start: int) -> bool:
    st = _stat(pid)
    return st is not None and st[2] == start and st[0] != "Z"


def _signal(targets: list[tuple[int, int]], sig: int) -> None:
    for pid, start in targets:
        try:
            fd = os.pidfd_open(pid)
        except OSError:
            continue  # already gone
        try:
            if _alive(pid, start):  # the pidfd now pins this exact process
                signal.pidfd_send_signal(fd, sig)
        except OSError:
            pass
        finally:
            os.close(fd)


def _wait(targets: list[tuple[int, int]], seconds: float) -> list[tuple[int, int]]:
    deadline = time.monotonic() + seconds
    while True:
        left = [t for t in targets if _alive(*t)]
        if not left or time.monotonic() >= deadline:
            return left
        time.sleep(0.1)


def _find(pid, start) -> dict:
    if type(pid) is not int or type(start) is not int or pid <= 0:
        raise ValueError(NOT_A_HOLDER)
    current, _complete = holders()
    holder = next((h for h in current if h["pid"] == pid), None)
    if holder is None or holder["start"] != start:
        raise ValueError(NOT_A_HOLDER)
    return holder


def kill(pid, start, force, caller_uid) -> dict:
    """Ask one dGPU holder (and its own children) to close: SIGTERM, or SIGKILL when force."""
    if type(force) is not bool:
        raise ValueError("Invalid value for force")
    holder = _find(pid, start)
    if not may_close(holder, caller_uid):
        raise ValueError(CANNOT_CLOSE)
    targets = _targets(holder, caller_uid)
    _signal(targets, signal.SIGKILL if force else signal.SIGTERM)
    left = _wait(targets, KILL_WAIT if force else TERM_WAIT)
    return {"gone": not _alive(pid, start), "remaining": [p for p, _s in left]}


def blockers(current: list[dict], caller_uid) -> list[str]:
    """Holders that Switch now cannot close, as "command(PID)"."""
    return [f"{h['comm']}({h['pid']})" for h in current
            if h["comm"] not in DETACH_STOPS and not may_close(h, caller_uid)]


def close_all(caller_uid) -> None:
    """Switch now: close every holder the caller may close (SIGTERM, then SIGKILL).
    Refuses before sending anything when a holder would stay anyway."""
    current, _complete = holders()
    stuck = blockers(current, caller_uid)
    if stuck:
        raise ValueError(STILL_HELD.format(users=", ".join(stuck)))
    targets = []
    for h in current:
        if h["comm"] not in DETACH_STOPS:
            targets += _targets(h, caller_uid)
    if targets:
        _signal(targets, signal.SIGTERM)
        left = _wait(targets, TERM_WAIT)
        if left:
            _signal(left, signal.SIGKILL)
            _wait(left, KILL_WAIT)
    current, _complete = holders()
    stuck = [f"{h['comm']}({h['pid']})" for h in current if h["comm"] not in DETACH_STOPS]
    if stuck:
        raise ValueError(STILL_HELD.format(users=", ".join(stuck)))
