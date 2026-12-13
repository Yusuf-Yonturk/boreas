"""The on-screen keyboard: a window of its own that never takes the focus, typing through /dev/uinput.

It runs as a separate process (python -m boreas.gui.osk). On a Wayland desktop that process uses XWayland,
where a window can ask not to be focused (WM_HINTS input=False); Qt's Wayland plugin cannot ask for that.
On KDE a window rule can force it as well (Settings, Fix focus on KDE), only after the user agrees.
The main app starts the process, or asks the running one to close (a second call toggles)."""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import tempfile
import time

from PySide6.QtCore import QProcess, QProcessEnvironment, QSettings, Qt, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QVBoxLayout, QWidget

from .. import i18n, inject, osk_layouts
from ..i18n import _
from .common import T, apply_theme, fs, private_socket, u, uv

SIZE_MIN, SIZE_MAX, SIZE_DEFAULT = 80, 150, 100
WINDOW_TITLE = "boreas-osk"   # also what the KDE window rule matches
REPEAT_FIRST_MS, REPEAT_MS = 400, 80
CAPS_DOUBLE_SECONDS = 0.4
KWIN_GROUP = "boreas-osk"


def server_name() -> str:
    return private_socket("boreas-osk")


def norm_size(value) -> int:
    """osk_size: 80..150 (clamped), 100 when it is not a number."""
    try:
        return max(SIZE_MIN, min(SIZE_MAX, int(str(value).strip())))
    except (TypeError, ValueError):
        return SIZE_DEFAULT


def norm_layout(value) -> str:
    return osk_layouts.norm_layout(value)


def kde_layouts(timeout: float = 1.0):
    """(layouts, index) from KDE's keyboard daemon, or None outside KDE. Read only."""
    def ask(method):
        out = subprocess.run(["busctl", "--user", "--json=short", "call", "org.kde.keyboard", "/Layouts",
                              "org.kde.KeyboardLayouts", method], capture_output=True, text=True, timeout=timeout)
        if out.returncode != 0:
            return None
        return json.loads(out.stdout)["data"][0]
    try:
        layouts, index = ask("getLayoutsList"), ask("getLayout")
    except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError):
        return None
    if layouts is None or index is None:
        return None
    return layouts, index


def layout_for(settings) -> tuple[str, bool]:
    """(layout to draw, labels fall back to US) for the stored choice."""
    setting = norm_layout(settings.value("osk_layout", "auto"))
    detected = osk_layouts.detect(kde=kde_layouts()) if setting == "auto" else None
    return osk_layouts.choose_layout(setting, detected)


# ---- starting and stopping the separate process ----

def send(message: bytes, wait_ms: int = 300) -> bool:
    """Hand a message to the running keyboard; False when none runs."""
    sock = QLocalSocket()
    sock.connectToServer(server_name())
    if not sock.waitForConnected(wait_ms):
        return False
    sock.write(message)
    sock.waitForBytesWritten(wait_ms)
    sock.disconnectFromServer()
    return True


def package_root() -> str:
    """The folder that holds the boreas package (/usr/lib/boreas when installed): the launcher adds it to
    sys.path itself, so the child process needs it in PYTHONPATH."""
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def child_environment(env: dict) -> dict:
    env = dict(env)
    root = package_root()
    old = env.get("PYTHONPATH")
    env["PYTHONPATH"] = root + (os.pathsep + old if old else "")
    if env.get("WAYLAND_DISPLAY"):
        env["QT_QPA_PLATFORM"] = "xcb;wayland"  # XWayland honours "do not focus"; Wayland when it is missing
    return env


def launch() -> bool:
    proc = QProcess()
    env = QProcessEnvironment()
    for key, value in child_environment(dict(os.environ)).items():
        env.insert(key, value)
    proc.setProcessEnvironment(env)
    proc.setProgram(sys.executable)
    proc.setArguments(["-m", "boreas.gui.osk"])
    result = proc.startDetached()  # PySide6 gives a bool here; some bindings give (ok, pid)
    return bool(result[0] if isinstance(result, tuple) else result)


def toggle() -> bool:
    """Close the running keyboard, or start one."""
    if send(b"toggle"):
        return True
    return launch()


def reload() -> None:
    """The running keyboard reads its layout and size again (no-op when none runs)."""
    send(b"reload", 100)


# ---- KDE window rule (only on the user's request) ----

def kwinrules_path() -> str:
    return os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "kwinrulesrc")


def _split_groups(text: str) -> list:
    """[(header or None, [lines])] in file order."""
    groups, header, lines = [], None, []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            groups.append((header, lines))
            header, lines = stripped, []
        else:
            lines.append(line)
    groups.append((header, lines))
    return groups


def _join(groups) -> str:
    out = []
    for header, lines in groups:
        if header is not None:
            out.append(header)
        out.extend(lines)
    text = "\n".join(out).strip("\n")
    return text + "\n" if text else ""


def _set_general(groups, change) -> list:
    """Edit the rule list in [General] (rules=a,b and count=n) with change(list) --> list."""
    found = False
    result = []
    for header, lines in groups:
        if header == "[General]":
            found = True
            rules = []
            for line in lines:
                if line.strip().startswith("rules="):
                    rules = [r for r in line.split("=", 1)[1].strip().split(",") if r]
            rules = change(rules)
            kept = [line for line in lines if not line.strip().startswith(("rules=", "count="))]
            while kept and not kept[-1].strip():
                kept.pop()
            lines = kept + [f"count={len(rules)}", "rules=" + ",".join(rules), ""]
        result.append((header, lines))
    if not found:
        rules = change([])
        result.insert(1, ("[General]", [f"count={len(rules)}", "rules=" + ",".join(rules), ""]))
    return result


def has_kwin_rule(text: str) -> bool:
    return any(header == f"[{KWIN_GROUP}]" for header, _lines in _split_groups(text or ""))


def remove_kwin_rule(text: str) -> str:
    """The file without Boreas's own group; every other rule stays as it was."""
    groups = [(h, lines) for h, lines in _split_groups(text or "") if h != f"[{KWIN_GROUP}]"]
    if not any(h == "[General]" for h, _lines in groups):
        return _join(groups)
    return _join(_set_general(groups, lambda rules: [r for r in rules if r != KWIN_GROUP]))


def add_kwin_rule(text: str) -> str:
    groups = _split_groups(remove_kwin_rule(text))
    groups = _set_general(groups, lambda rules: [r for r in rules if r != KWIN_GROUP] + [KWIN_GROUP])
    if groups and groups[-1][1] and groups[-1][1][-1].strip():
        groups[-1][1].append("")
    groups.append((f"[{KWIN_GROUP}]", ["Description=Boreas on-screen keyboard", "acceptfocus=false",
                                       "acceptfocusrule=2", f"title={WINDOW_TITLE}", "titlematch=1", ""]))
    return _join(groups)


def kwin_rule_present() -> bool:
    try:
        with open(kwinrules_path(), encoding="utf-8") as f:
            return has_kwin_rule(f.read())
    except OSError:
        return False


def reconfigure_kwin() -> None:
    try:
        from PySide6.QtDBus import QDBus, QDBusConnection, QDBusMessage
        msg = QDBusMessage.createMethodCall("org.kde.KWin", "/KWin", "org.kde.KWin", "reconfigure")
        QDBusConnection.sessionBus().call(msg, QDBus.NoBlock)
    except Exception:
        pass


def set_kwin_rule(on: bool) -> None:
    """Add or remove only Boreas's own rule in ~/.config/kwinrulesrc, then ask KWin to read it again."""
    path = kwinrules_path()
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        text = ""
    new = add_kwin_rule(text) if on else remove_kwin_rule(text)
    if new != text:
        target = os.path.realpath(path)  # a linked file (dotfiles) stays linked: write where it points
        os.makedirs(os.path.dirname(target), exist_ok=True)
        try:
            mode = os.stat(target).st_mode & 0o7777  # keep the user's permissions (KDE makes it 0600)
        except FileNotFoundError:
            mode = 0o600
        tmp = target + ".boreas-tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(new)
        os.chmod(tmp, mode)
        os.replace(tmp, target)
    reconfigure_kwin()


def lock_path() -> str:
    folder = os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()
    return os.path.join(folder, f"boreas-osk-{os.getuid()}.lock")


def take_lock(path: str | None = None):
    """The one-keyboard lock (an open file held for the life of the process), or None when another keyboard
    holds it. Two quick clicks start two processes; the second one then closes quietly."""
    try:
        fd = os.open(path or lock_path(), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def is_kde() -> bool:
    return "KDE" in os.environ.get("XDG_CURRENT_DESKTOP", "").upper().split(":")


# ---- the window ----

class OskWindow(QWidget):
    """Keys never take the focus; a click types into the window that has it."""

    clock = staticmethod(time.monotonic)

    def __init__(self, injector_factory=inject.Uinput, layout: str = "us", size: int = SIZE_DEFAULT,
                 us_fallback: bool = False, on_close=None):
        super().__init__(None, Qt.Tool | Qt.WindowStaysOnTopHint | Qt.FramelessWindowHint
                         | Qt.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setObjectName("osk")
        self.setWindowTitle(WINDOW_TITLE)
        self.setFocusPolicy(Qt.NoFocus)
        # the rows follow the physical keyboard in every language (Arabic too); only the notice follows the text
        self.setLayoutDirection(Qt.LeftToRight)
        self.on_close = on_close
        self.layout_name, self.size_pct = layout, norm_size(size)
        self.page = "letters"
        self.sticky: set = set()
        self.caps = False
        self._shift_at = None
        self.buttons: list = []
        self.injector = None
        self.repeat = QTimer(self)
        self.repeat.timeout.connect(self._repeat_tick)
        self._repeat_code = None

        root = QVBoxLayout(self)
        root.setContentsMargins(u(10), uv(8), u(10), uv(10))
        root.setSpacing(uv(6))
        self.notice = QLabel("")
        self.notice.setObjectName("dim")
        self.notice.setTextFormat(Qt.PlainText)
        self.notice.setLayoutDirection(Qt.RightToLeft if i18n.is_rtl() else Qt.LeftToRight)
        root.addWidget(self.notice)
        self.rows = QVBoxLayout()
        self.rows.setSpacing(uv(6))
        root.addLayout(self.rows)
        self.us_fallback = us_fallback
        try:
            self.injector = injector_factory()
            self._notice("")
        except OSError as e:
            self._notice(_(inject.REASONS[inject.reason_for(e.errno)]))
        self._restyle()
        self.build()

    def _notice(self, error: str) -> None:
        text = error or (_("Labels show the US layout") if self.us_fallback else "")
        self.notice.setText(text)
        self.notice.setVisible(bool(text))

    def _scale(self, n: float) -> int:
        return max(1, round(n * self.size_pct / 100))

    def _restyle(self) -> None:
        self.setStyleSheet(
            f"QWidget#osk {{ background:{T['win']}; border:1px solid {T['border']}; }}"
            f"QPushButton#oskkey {{ background:{T['input']}; color:{T['text']}; border:1px solid {T['inputBorder']};"
            f" border-radius:{u(7)}px; padding:0; font-size:{self._scale(fs(17))}px; }}"
            f"QPushButton#oskkey:hover {{ background:{T['hover']}; }}"
            f"QPushButton#oskkey:checked {{ background:{T['fill']}; color:{T['onAccent']}; }}")

    def configure(self, layout: str, size: int, us_fallback: bool) -> None:
        self.layout_name, self.size_pct, self.us_fallback = layout, norm_size(size), us_fallback
        if self.injector is not None:
            self._notice("")
        self._restyle()
        self.build()
        self.place()

    # ---- keys ----

    def keys(self):
        return osk_layouts.LAYOUTS.get(self.layout_name, osk_layouts.LAYOUTS["us"])[self.page]

    def build(self) -> None:
        self.repeat.stop()
        while self.rows.count():
            item = self.rows.takeAt(0)
            row = item.layout()
            while row is not None and row.count():
                w = row.takeAt(0).widget()
                if w is not None:
                    w.hide()  # deleted on the next event-loop turn; hidden now so it is not drawn meanwhile
                    w.deleteLater()
        self.buttons = []
        height = self._scale(uv(52))
        for keys in self.keys():
            line = QHBoxLayout()
            line.setSpacing(u(6))
            for key in keys:
                b = QPushButton()
                b.setObjectName("oskkey")
                b.setFocusPolicy(Qt.NoFocus)
                b.setFixedHeight(height)
                b.setMinimumWidth(self._scale(u(34)))
                b.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
                b.setProperty("key", key)
                label, _shift, code, kind = key
                if kind == "mod":
                    b.setCheckable(True)
                if kind == "key" and code == osk_layouts.KEY_BACKSPACE:
                    b.pressed.connect(lambda c=code: self._repeat_start(c))
                    b.released.connect(self.repeat.stop)
                else:
                    b.clicked.connect(lambda _=False, k=key: self.press(k))
                stretch = 5 if code == osk_layouts.KEY_SPACE else (2 if kind in ("mod", "page") or len(label) > 2
                                                                   else 1)
                line.addWidget(b, stretch)
                self.buttons.append(b)
            self.rows.addLayout(line)
        self.refresh()

    def refresh(self) -> None:
        upper = self.caps or osk_layouts.KEY_LEFTSHIFT in self.sticky
        for b in self.buttons:
            label, shift_label, code, kind = b.property("key")
            if kind == "mod":
                b.setChecked(code in self.sticky or (code == osk_layouts.KEY_LEFTSHIFT and self.caps))
            text = shift_label if kind == "key" and self.page == "letters" and upper else label
            b.setText(text.replace("&", "&&"))  # a lone & would mark a shortcut letter and not show

    def button(self, label: str) -> QPushButton | None:
        return next((b for b in self.buttons if b.property("key")[0] == label), None)

    def _send(self, code: int, mods) -> None:
        if self.injector is None:
            return
        try:
            self.injector.tap(code, mods)
        except OSError as e:
            self._notice(_(inject.REASONS[inject.reason_for(e.errno)]))

    def press(self, key) -> None:
        label, shift_label, code, kind = key
        if kind == "close":
            self.close()
            return
        if kind == "page":
            self.page = shift_label if shift_label in osk_layouts.PAGES else "letters"
            self.sticky.discard(osk_layouts.KEY_LEFTSHIFT)  # the new page's labels would not show the Shift
            self.build()
            return
        if kind == "mod":
            now = self.clock()
            if code == osk_layouts.KEY_LEFTSHIFT:
                if self.caps:
                    self.caps = False
                    self.sticky.discard(code)
                elif code in self.sticky and self._shift_at is not None and now - self._shift_at < CAPS_DOUBLE_SECONDS:
                    self.caps = True
                    self.sticky.discard(code)
                elif code in self.sticky:
                    self.sticky.discard(code)
                else:
                    self.sticky.add(code)
                self._shift_at = now
            else:
                self.sticky ^= {code}
            self.refresh()
            return
        others = [m for m in sorted(self.sticky) if m != osk_layouts.KEY_LEFTSHIFT]
        if kind == "shift":
            mods = [osk_layouts.KEY_LEFTSHIFT] + others
        elif kind == "altgr":
            mods = [osk_layouts.KEY_RIGHTALT] + others
        else:
            # Caps Lock turns only letters to capitals (a letter has a different Shift label), like a real one
            letter = self.page == "letters" and label != shift_label
            shifted = osk_layouts.KEY_LEFTSHIFT in self.sticky or (self.caps and letter)
            mods = ([osk_layouts.KEY_LEFTSHIFT] if shifted else []) + others
        self._send(code, mods)
        self.sticky.clear()
        self.refresh()

    def _repeat_start(self, code: int) -> None:
        self._repeat_code = code
        self._send(code, [])
        self.repeat.start(REPEAT_FIRST_MS)

    def _repeat_tick(self) -> None:
        if self._repeat_code is not None:
            self._send(self._repeat_code, [])
        self.repeat.setInterval(REPEAT_MS)

    # ---- window ----

    def place(self) -> None:
        screen = self.screen() or QGuiApplication.primaryScreen()
        self.adjustSize()
        if screen is None:
            return
        area = screen.availableGeometry()
        width = min(area.width(), round(area.width() * 0.7 * self.size_pct / 100))
        self.resize(width, self.sizeHint().height())
        self.move(area.x() + (area.width() - width) // 2, area.y() + area.height() - self.height())

    def closeEvent(self, e):
        self.repeat.stop()
        if self.injector is not None:
            self.injector.close()
            self.injector = None
        super().closeEvent(e)
        if self.on_close:
            self.on_close()


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("boreas-osk")
    app.setDesktopFileName("boreas")
    settings = QSettings("boreas", "boreas")
    i18n.set_language(i18n.choose(settings))
    if i18n.is_rtl():
        app.setLayoutDirection(Qt.RightToLeft)  # the window keeps its rows left to right (OskWindow)
    apply_theme(app)
    # one keyboard: a second start closes the running one
    if send(b"toggle"):
        return 0
    lock = take_lock()
    if lock is None:  # another keyboard is starting right now; removing its socket would orphan it
        return 0
    QLocalServer.removeServer(server_name())
    server = QLocalServer()
    server.setSocketOptions(QLocalServer.UserAccessOption)
    if not server.listen(server_name()):  # the keyboard still opens; a second toggle cannot reach it
        print(f"boreas-osk: cannot listen on {server_name()}: {server.errorString()}", file=sys.stderr)
    layout, fallback = layout_for(settings)
    window = OskWindow(layout=layout, size=norm_size(settings.value("osk_size", SIZE_DEFAULT)),
                       us_fallback=fallback, on_close=app.quit)

    def message():
        conn = server.nextPendingConnection()
        if conn is None:
            return

        def read():
            data = bytes(conn.readAll())
            if b"toggle" in data:
                window.close()
            elif b"reload" in data:
                settings.sync()
                name, us = layout_for(settings)
                window.configure(name, norm_size(settings.value("osk_size", SIZE_DEFAULT)), us)
        conn.readyRead.connect(read)
        if conn.bytesAvailable():
            read()
    server.newConnection.connect(message)
    window.place()
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
