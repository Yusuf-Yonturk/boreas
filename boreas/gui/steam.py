"""Installed Steam games, read from the user's own Steam library files.

The service cannot read them (it runs with ProtectHome=yes), so the window lists them and the service
only ever gets an app id."""

from __future__ import annotations

import glob
import os
import re

ROOTS = ("~/.local/share/Steam", "~/.steam/steam", "~/.var/app/com.valvesoftware.Steam/.local/share/Steam")
# Runtimes and tools Steam installs like games: never something a user plays
SKIP = ("Proton", "Steam Linux Runtime", "Steamworks Common")
MAX_FILE = 1 << 20

_PATH = re.compile(r'"path"\s+"([^"]+)"')
_APPID = re.compile(r'"appid"\s+"(\d+)"')
_NAME = re.compile(r'"name"\s+"([^"]+)"')


def _text(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read(MAX_FILE)
    except OSError:
        return ""


def _root() -> str | None:
    for root in ROOTS:
        path = os.path.expanduser(root)
        if os.path.isdir(path):
            return path
    return None


def libraries(root: str) -> list[str]:
    libs = [root]
    for path in _PATH.findall(_text(os.path.join(root, "steamapps", "libraryfolders.vdf"))):
        path = path.replace("\\\\", "/")
        if path not in libs:
            libs.append(path)
    return libs


def installed() -> list[tuple[str, str]]:
    """(app id, name) of every installed game, sorted by name."""
    root = _root()
    if root is None:
        return []
    games = {}
    for lib in libraries(root):
        try:
            manifests = sorted(glob.glob(os.path.join(glob.escape(lib), "steamapps", "appmanifest_*.acf")))
        except OSError:
            continue
        for manifest in manifests:
            text = _text(manifest)
            appid, name = _APPID.search(text), _NAME.search(text)
            if not appid or not name:
                continue
            appid, name = appid.group(1), name.group(1).strip()
            if appid == "0" or appid.startswith("0") or not name or name.startswith(SKIP) or appid in games:
                continue
            games[appid] = name
    return sorted(games.items(), key=lambda item: (item[1].casefold(), item[0]))


def names() -> dict[str, str]:
    return dict(installed())
