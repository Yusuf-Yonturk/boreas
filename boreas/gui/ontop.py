"""Keep the Boreas windows above the others.

X11 and XWayland: the Qt window flag. Wayland has no protocol for it; under KDE a small KWin script
sets keepAbove on the windows whose desktop file is "boreas". Other Wayland desktops: not offered.
The script text is fixed: nothing the user typed goes into it."""

from __future__ import annotations

import os

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

SCRIPT_NAME = "boreas-on-top"

# Plasma 6 has workspace.windowList(), Plasma 5 workspace.clientList(); both have keepAbove
_SCRIPT = """function f(w) { if (w && w.desktopFileName === 'boreas') w.keepAbove = %s; }
try { workspace.windowList().forEach(f); } catch (e) { try { workspace.clientList().forEach(f); } catch (e2) {} }
try { workspace.windowAdded.connect(f); } catch (e) { try { workspace.clientAdded.connect(f); } catch (e2) {} }
"""


def build_script(on: bool) -> str:
    return _SCRIPT % ("true" if on else "false")


def platform() -> str:
    app = QApplication.instance()
    return app.platformName() if app is not None else ""


def is_wayland() -> bool:
    return platform().startswith("wayland")


def _kde() -> bool:
    return "KDE" in os.environ.get("XDG_CURRENT_DESKTOP", "").upper().split(":")


def script_path() -> str | None:
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if not runtime or not os.path.isdir(runtime):
        return None  # no private folder for the script: on top is not offered
    return os.path.join(runtime, SCRIPT_NAME + ".js")


def write_script(on: bool) -> str | None:
    """Writes the script readable by this user only. None when there is no place for it."""
    path = script_path()
    if path is None:
        return None
    try:
        os.unlink(path)  # a link or someone else's file in its place is never followed
    except FileNotFoundError:
        pass
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as f:
        os.fchmod(f.fileno(), 0o600)
        f.write(build_script(on))
    return path


def _kwin_call(method: str, *args):
    """One call to KWin's scripting interface on the session bus. None when KWin does not answer."""
    from PySide6.QtDBus import QDBusConnection, QDBusInterface, QDBusMessage
    bus = QDBusConnection.sessionBus()
    if not bus.isConnected():
        return None
    iface = QDBusInterface("org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting", bus)
    if not iface.isValid():
        return None
    reply = iface.call(method, *args)
    if reply.type() == QDBusMessage.ErrorMessage:
        return None
    values = reply.arguments()
    return values[0] if values else True


def kwin_available() -> bool:
    try:
        return _kwin_call("isScriptLoaded", SCRIPT_NAME) is not None
    except Exception:
        return False


def on_top_supported() -> bool:
    """X11/XWayland (and every other Qt platform) take the window flag; Wayland only under KDE."""
    if not is_wayland():
        return True
    return _kde() and script_path() is not None and kwin_available()


def kwin_apply(on: bool) -> bool:
    """Loads the script that sets keepAbove for the Boreas windows (true or false). The false one stays
    loaded until quit too: KWin may run a script after start() returns, so it is not unloaded at once."""
    try:
        path = write_script(on)
        if path is None:
            return False
        _kwin_call("unloadScript", SCRIPT_NAME)
        if _kwin_call("loadScript", path, SCRIPT_NAME) is None:
            return False
        _kwin_call("start")
        return True
    except Exception:
        return False


def kwin_unload() -> None:
    """At quit: the script is not left loaded in KWin."""
    try:
        _kwin_call("unloadScript", SCRIPT_NAME)
    except Exception:
        pass
    path = script_path()
    if path:
        try:
            os.unlink(path)
        except OSError:
            pass


def set_flag(window, on: bool) -> None:
    """The Qt flag; a changed flag hides the window, so a shown one is shown again."""
    if bool(window.windowFlags() & Qt.WindowStaysOnTopHint) == on:
        return
    shown = window.isVisible()
    window.setWindowFlag(Qt.WindowStaysOnTopHint, on)
    if shown:
        window.show()
