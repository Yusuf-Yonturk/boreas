"""Executable names from procfs, including Windows games launched by Wine/Proton."""

from __future__ import annotations

import os
import threading
import time
from enum import Enum

PROC = "/proc"
SCAN_SECONDS = 0.5
SCAN_TIMEOUT = 2.0  # how long a caller waits for one scan; SCAN_SECONDS cannot interrupt a single read


class ScanResult(Enum):
    INCOMPLETE = "incomplete"


INCOMPLETE = ScanResult.INCOMPLETE


def _basename(path: str) -> str:
    return path.replace("\\", "/").rsplit("/", 1)[-1].lower()


def _read(pid_dir, name: str) -> str:
    try:
        with open(os.path.join(pid_dir, name), encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def _process(pid_dir) -> tuple[str, str, list[str]]:
    comm = _read(pid_dir, "comm").strip().lower()
    cmdline = _read(pid_dir, "cmdline").rstrip("\0")
    argv = cmdline.split("\0") if cmdline else []
    try:
        exe = _basename(os.readlink(os.path.join(pid_dir, "exe")).removesuffix(" (deleted)"))
    except OSError:
        exe = ""
    return comm, exe, argv


def _names(comm: str, exe: str, argv: list[str]) -> set[str]:
    names = {comm, exe}
    if argv:
        names.add(_basename(argv[0]))
    names.update(_basename(arg) for arg in argv if arg.lower().endswith(".exe"))
    names.discard("")
    return names


def process_names(pid_dir) -> set[str]:
    return _names(*_process(pid_dir))


def _pid_dirs():
    """Newest PIDs first; end with INCOMPLETE if the budget leaves processes unvisited."""
    deadline = time.monotonic() + SCAN_SECONDS
    try:
        with os.scandir(PROC) as entries:
            pids = []
            for entry in entries:
                if time.monotonic() >= deadline:
                    yield INCOMPLETE
                    return
                if entry.name.isascii() and entry.name.isdigit():
                    pids.append(entry)
        for entry in sorted(pids, key=lambda e: int(e.name), reverse=True):
            if time.monotonic() >= deadline:
                yield INCOMPLETE
                return
            yield entry.path
    except OSError:
        return


def _normal_user(pid_dir) -> bool:
    # The real UID is the first number; ownership may reflect the effective UID.
    uid = next((line.split()[1:] for line in _read(pid_dir, "status").splitlines()
                if line.startswith("Uid:")), [])
    try:
        real_uid = int(uid[0]) if uid and uid[0].isascii() and uid[0].isdigit() else -1
    except ValueError:
        return False
    return 1000 <= real_uid <= 59999


def scan(matches: list[str]) -> str | None | ScanResult:
    if not matches:
        return None
    found = set()
    for pid_dir in _pid_dirs():
        if pid_dir is INCOMPLETE:
            return INCOMPLETE
        if not _normal_user(pid_dir):
            continue
        comm, exe, argv = _process(pid_dir)
        names = _names(comm, exe, argv)
        found.update(match for match in matches if match in names or (comm and match[:15] == comm))
        if matches[0] in found:
            return matches[0]
    return next((match for match in matches if match in found), None)


class Bounded:
    """Runs a procfs scan on a worker thread and waits for it only so long.

    /proc/PID/cmdline is read from the memory of that process. A process can keep its
    arguments in a mapping whose pages never arrive (a FUSE file that does not answer), and
    the read then never returns. The caller gets INCOMPLETE instead of hanging with it, and
    no second worker is started while one is still stuck."""

    def __init__(self, scan, timeout: float = SCAN_TIMEOUT):
        self._scan = scan
        self._timeout = timeout
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    @property
    def stuck(self) -> bool:
        """A scan that outlived its caller is still waiting on a read."""
        return self._thread is not None and self._thread.is_alive()

    def __call__(self, *args):
        result = []

        def run():
            try:
                result.append((self._scan(*args), None))
            except Exception as e:  # raised again in the caller, where it is logged
                result.append((None, e))

        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return INCOMPLETE
            self._thread = threading.Thread(target=run, daemon=True, name="boreas-game-scan")
            self._thread.start()
            self._thread.join(self._timeout)
        if not result:
            return INCOMPLETE
        value, error = result[0]
        if error is not None:
            raise error
        return value


def running_candidates() -> list[str]:
    candidates = set()
    for pid_dir in _pid_dirs():
        if pid_dir is INCOMPLETE:
            break
        if not _normal_user(pid_dir):
            continue
        comm, exe, argv = _process(pid_dir)
        if not argv:  # kernel threads have no command line
            continue
        name = next((_basename(arg) for arg in argv if arg.lower().endswith(".exe")), None) or exe or comm
        if name:
            candidates.add(name)
    return sorted(candidates)[:300]


# The lambdas look the functions up at call time, like any other caller of this module.
scan_bounded = Bounded(lambda matches: scan(matches))
candidates_bounded = Bounded(lambda: running_candidates())
