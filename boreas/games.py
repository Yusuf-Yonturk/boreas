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


# Reserved match forms (see config.GAME_ANY and friends): kept here too, the scan needs no config import.
ANY = "@any"
STEAM = "@steam:"
PATH = "@path:"
# Launchers, helpers and Wine services that carry a launcher's environment but are not the game.
# comm is cut to 15 characters by the kernel, so the long names appear cut here as well.
NOT_GAMES = frozenset((
    "steam", "heroic", "steamwebhelper", "fossilize_repla", "legendary", "gogdl", "nile", "comet", "lutris",
    "wineserver", "wineconsole", "winemenubuilder", "services.exe", "winedevice.exe", "plugplay.exe",
    "explorer.exe", "rpcss.exe", "svchost.exe", "tabtip.exe", "conhost.exe", "rundll32.exe", "mscorsvw.exe",
    "iexplore.exe", "winedbg.exe", "start.exe", "wineboot.exe", "steam.exe"))
ENV_KEYS = ("SteamAppId", "SteamGameId", "STEAM_COMPAT_DATA_PATH", "HEROIC_APP_NAME", "LUTRIS_GAME_UUID")
_MARKS = ("STEAM_COMPAT_DATA_PATH", "HEROIC_APP_NAME", "LUTRIS_GAME_UUID")
ENVIRON_LIMIT = 262144
ENV_CACHE_MAX = 4096
SHORTCUT_LOW = 0x02000000        # the low 32 bits of a non-Steam shortcut's game id
SHORTCUT_MIN = 0x80000000        # non-Steam shortcut app ids have the high bit set

# pid --> ((start time, cmdline), launcher environment); only the single scan worker touches it.
_env_cache: dict[int, tuple[tuple[str, str], dict[str, str]]] = {}


def _environ(pid_dir) -> dict[str, str]:
    """The launcher variables of a process; any other variable is never kept."""
    try:
        with open(os.path.join(pid_dir, "environ"), "rb") as f:
            raw = f.read(ENVIRON_LIMIT)
    except OSError:
        return {}
    env = {}
    for item in raw.split(b"\0"):
        key, sep, value = item.partition(b"=")
        if sep:
            name = key.decode("utf-8", errors="replace")
            if name in ENV_KEYS:
                env[name] = value.decode("utf-8", errors="replace")
    return env


def _exe_path(pid_dir) -> str:
    try:
        return os.readlink(os.path.join(pid_dir, "exe")).removesuffix(" (deleted)")
    except OSError:
        return ""


def _start_time(pid_dir) -> str:
    """Field 22 of /proc/PID/stat: tells a reused pid from the process that had it before."""
    stat = _read(pid_dir, "stat")
    fields = stat.rpartition(")")[2].split()
    return fields[19] if len(fields) > 19 else ""


def _cached_environ(pid_dir, argv: list[str], seen: set[int] | None) -> dict[str, str]:
    try:
        pid = int(os.path.basename(pid_dir))
    except ValueError:
        return _environ(pid_dir)
    key = (_start_time(pid_dir), "\0".join(argv))     # exec (and Wine) rewrites the command line
    if seen is not None:
        seen.add(pid)
    cached = _env_cache.get(pid)
    if cached is not None and cached[0] == key:
        return cached[1]
    env = _environ(pid_dir)
    if len(_env_cache) >= ENV_CACHE_MAX and pid not in _env_cache:
        _env_cache.clear()
    _env_cache[pid] = (key, env)
    return env


def _steam_ids(env: dict[str, str]) -> set[str]:
    ids = set()
    app, gid = env.get("SteamAppId"), env.get("SteamGameId")
    for value in (app, gid):
        if value and value.isascii() and value.isdigit() and value != "0" and not value.startswith("0"):
            ids.add(value)
    compat = env.get("STEAM_COMPAT_DATA_PATH")
    if compat:
        last = os.path.basename(compat.rstrip("/"))
        if last.isascii() and last.isdigit() and not last.startswith("0"):
            ids.add(last)
    if gid and gid.isascii() and gid.isdigit() and len(gid) <= 20:
        number = int(gid)
        if number & 0xFFFFFFFF == SHORTCUT_LOW and number >> 32 >= SHORTCUT_MIN:
            ids.add(str(number >> 32))
    return ids


def is_game(comm: str, env: dict[str, str]) -> bool:
    if comm in NOT_GAMES:
        return False
    marked = any(env.get(key) is not None for key in _MARKS)
    return (marked or env.get("SteamAppId") not in (None, "", "0")
            or env.get("SteamGameId") not in (None, "", "0"))


def _tokens(comm: str, exe_path: str, env: dict[str, str] | None, need_path: bool) -> set[str]:
    """The reserved match forms one process answers to."""
    tokens = set()
    if need_path and exe_path:
        tokens.add(PATH + exe_path)
    if env is not None and is_game(comm, env):
        tokens.add(ANY)
        tokens.update(STEAM + value for value in _steam_ids(env))
    return tokens


def scan(matches: list[str]) -> str | None | ScanResult:
    need_env = any(m == ANY or m.startswith(STEAM) for m in matches)
    if not need_env:
        _env_cache.clear()          # no rule reads environ any more: keep nothing
    if not matches:
        return None
    need_path = any(m.startswith(PATH) for m in matches)
    seen: set[int] | None = set() if need_env else None
    found = set()
    for pid_dir in _pid_dirs():
        if pid_dir is INCOMPLETE:
            return INCOMPLETE
        if not _normal_user(pid_dir):
            continue
        comm, exe, argv = _process(pid_dir)
        names = _names(comm, exe, argv)
        if need_env or need_path:
            names = {name for name in names if not name.startswith("@")}   # a process named "@any" is not a rule
            env = _cached_environ(pid_dir, argv, seen) if need_env else None
            names |= _tokens(comm, _exe_path(pid_dir) if need_path else "", env, need_path)
        found.update(match for match in matches
                     if match in names or (not match.startswith("@") and comm and match[:15] == comm))
        if matches[0] in found:
            return matches[0]
    if seen is not None:            # a full pass: drop the processes that are gone
        for pid in [pid for pid in _env_cache if pid not in seen]:
            del _env_cache[pid]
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
