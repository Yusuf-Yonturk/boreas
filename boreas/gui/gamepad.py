"""Moving through Boreas's windows with a gamepad. Off by default (Settings, Gamepad navigation).

Reads gamepads through evdev without grabbing them, so games keep them. Acts only while a Boreas window is
the active one: D-pad or left stick moves the focus, A presses, B goes back, X opens the on-screen keyboard,
the right stick scrolls."""

from __future__ import annotations

import errno
import fcntl
import glob
import os
import struct
import time

from PySide6.QtCore import QEvent, QObject, QSocketNotifier, Qt, QTimer
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QAbstractButton, QApplication, QScrollArea

from .. import hw
from ..keys import INPUT_EVENT

EV_KEY, EV_ABS = 0x01, 0x03
BTN_SOUTH, BTN_EAST, BTN_NORTH, BTN_WEST = 0x130, 0x131, 0x133, 0x134
BTN_DPAD_UP, BTN_DPAD_DOWN, BTN_DPAD_LEFT, BTN_DPAD_RIGHT = 0x220, 0x221, 0x222, 0x223
ABS_X, ABS_Y, ABS_RX, ABS_RY = 0x00, 0x01, 0x03, 0x04
ABS_HAT0X, ABS_HAT0Y = 0x10, 0x11

THRESHOLD = 0.5
REPEAT_FIRST, REPEAT_NEXT = 0.400, 0.170
RESCAN_MS = 5000
TICK_MS = 30
ABSINFO = struct.Struct("iiiiii")  # value, minimum, maximum, fuzz, flat, resolution
LONG_BITS = struct.calcsize("l") * 8

STICK_RANGE = (-32768, 32767)
HAT_RANGE = (-1, 1)


def EVIOCGABS(axis: int) -> int:
    return 0x80000000 | (ABSINFO.size << 16) | (ord("E") << 8) | (0x40 + axis)


def norm_bool(value, default: bool = False) -> bool:
    """QSettings gives back 'true'/'false' strings from the file and bools from memory."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value if value is not None else "").strip().lower()
    if text in ("true", "1", "yes", "on"):
        return True
    if text in ("false", "0", "no", "off"):
        return False
    return default


def enabled(settings) -> bool:
    return norm_bool(settings.value("gamepad_nav", False))


def bits(text: str) -> set:
    """The set bits of a sysfs capability bitmap (hex words, the most significant first)."""
    found = set()
    for index, word in enumerate(reversed((text or "").split())):
        try:
            value = int(word, 16)
        except ValueError:
            return set()
        n = 0
        while value:
            if value & 1:
                found.add(index * LONG_BITS + n)
            value >>= 1
            n += 1
    return found


def _read(path: str) -> str:
    with open(path) as f:
        return f.read()


def discover() -> list:
    """[(/dev/input/eventN, name)] for the devices that look like gamepads: a south button and sticks or a hat."""
    pads = []
    for device in sorted(glob.glob(hw.p("/sys/class/input/event*/device"))):
        try:
            keys = bits(_read(os.path.join(device, "capabilities/key")))
            axes = bits(_read(os.path.join(device, "capabilities/abs")))
        except OSError:
            continue
        if BTN_SOUTH not in keys or not ({ABS_X, ABS_Y} <= axes or {ABS_HAT0X, ABS_HAT0Y} <= axes):
            continue
        try:
            name = _read(os.path.join(device, "name")).strip()
        except OSError:
            name = ""
        event = os.path.basename(os.path.dirname(device))
        pads.append(("/dev/input/" + event, name or event))
    return pads


class Translator:
    """Turns evdev events into actions: up, down, left, right, accept, back, osk, scroll_up, scroll_down.
    A held direction repeats after 400 ms and then every 170 ms."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.ranges: dict = {}
        self.held: dict = {}        # source --> action of a direction held now
        self.next_at: dict = {}     # source --> when it repeats

    def set_range(self, axis: int, lo: int, hi: int) -> None:
        if hi > lo:
            self.ranges[axis] = (lo, hi)

    def norm(self, axis: int, value: int) -> float:
        lo, hi = self.ranges.get(axis, HAT_RANGE if axis in (ABS_HAT0X, ABS_HAT0Y) else STICK_RANGE)
        mid, half = (lo + hi) / 2, (hi - lo) / 2
        return max(-1.0, min(1.0, (value - mid) / half))

    def _hold(self, source, action) -> list:
        if action is None:
            self.held.pop(source, None)
            self.next_at.pop(source, None)
            return []
        if self.held.get(source) == action:
            return []
        self.held[source] = action
        self.next_at[source] = self.clock() + REPEAT_FIRST
        return [action]

    def feed(self, event_type: int, code: int, value: int) -> list:
        if event_type == EV_KEY:
            buttons = {BTN_SOUTH: "accept", BTN_EAST: "back", BTN_NORTH: "osk", BTN_WEST: "osk"}
            if code in buttons:
                return [buttons[code]] if value == 1 else []
            dpad = {BTN_DPAD_UP: "up", BTN_DPAD_DOWN: "down", BTN_DPAD_LEFT: "left", BTN_DPAD_RIGHT: "right"}
            if code in dpad:
                return self._hold(code, dpad[code] if value else None)
            return []
        if event_type != EV_ABS:
            return []
        names = {ABS_X: ("left", "right"), ABS_HAT0X: ("left", "right"), ABS_Y: ("up", "down"),
                 ABS_HAT0Y: ("up", "down"), ABS_RY: ("scroll_up", "scroll_down")}
        if code not in names:
            return []
        n = self.norm(code, value)
        action = names[code][1] if n > THRESHOLD else names[code][0] if n < -THRESHOLD else None
        return self._hold(("abs", code), action)

    def tick(self) -> list:
        now = self.clock()
        out = []
        for source, action in list(self.held.items()):
            if now >= self.next_at[source]:
                out.append(action)
                self.next_at[source] = now + REPEAT_NEXT
        return out

    def release_all(self) -> None:
        self.held.clear()
        self.next_at.clear()


KEYS = {"up": Qt.Key_Backtab, "down": Qt.Key_Tab, "left": Qt.Key_Left, "right": Qt.Key_Right,
        "accept": Qt.Key_Space, "back": Qt.Key_Escape}


POPUP_KEYS = {"up": Qt.Key_Up, "down": Qt.Key_Down, "accept": Qt.Key_Return, "back": Qt.Key_Escape}


def key_for(action: str, widget, popup: bool = False) -> int | None:
    """The key a gamepad action stands for, on the widget that has the focus (in an open list: up and down)."""
    if popup:
        return POPUP_KEYS.get(action)
    if action in ("left", "right") and isinstance(widget, QAbstractButton):
        # buttons (segmented choices, the tabs of Fans and power and of Settings, switches) have no left/right:
        # step to the neighbour instead; A opens the tab, and stepping on from the last tab goes into the page
        return Qt.Key_Backtab if action == "left" else Qt.Key_Tab
    return KEYS.get(action)


class GamepadNav(QObject):
    def __init__(self, on_osk=None, parent=None):
        super().__init__(parent)
        self.on_osk = on_osk
        self.devices: dict = {}      # path --> (fd, notifier, name)
        self.translators: dict = {}  # path --> Translator: each pad has its own axis ranges and held directions
        self.state = "none"          # none | denied | found
        self.rescan_timer = QTimer(self)
        self.rescan_timer.timeout.connect(self.rescan)
        self.tick_timer = QTimer(self)
        self.tick_timer.setInterval(TICK_MS)
        self.tick_timer.timeout.connect(self._tick)

    def start(self) -> None:
        self.rescan()
        self.rescan_timer.start(RESCAN_MS)

    def stop(self) -> None:
        self.rescan_timer.stop()
        self.tick_timer.stop()
        for path in list(self.devices):
            self._close(path)

    def release_all(self) -> None:
        for translator in self.translators.values():
            translator.release_all()
        self._sync_tick()

    def _sync_tick(self) -> None:
        """The repeat clock runs only while a direction is held: no wakeups while idle or hidden."""
        held = any(t.held for t in self.translators.values())
        if held and not self.tick_timer.isActive():
            self.tick_timer.start()
        elif not held and self.tick_timer.isActive():
            self.tick_timer.stop()

    def names(self) -> list:
        return [name for _fd, _n, name in self.devices.values()]

    def _close(self, path) -> None:
        fd, notifier, _name = self.devices.pop(path)
        self.translators.pop(path, None)
        self._sync_tick()
        notifier.setEnabled(False)
        notifier.deleteLater()
        try:
            os.close(fd)
        except OSError:
            pass

    @staticmethod
    def _ranges(fd, translator) -> None:
        for axis in (ABS_X, ABS_Y, ABS_RY, ABS_HAT0X, ABS_HAT0Y):
            try:
                info = ABSINFO.unpack(fcntl.ioctl(fd, EVIOCGABS(axis), bytes(ABSINFO.size)))
            except OSError:
                continue
            translator.set_range(axis, info[1], info[2])

    def rescan(self) -> None:
        found = dict(discover())
        denied = False
        for path in list(self.devices):
            if path not in found:
                self._close(path)
        for path, name in found.items():
            if path in self.devices:
                continue
            try:
                fd = os.open(hw.p(path), os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)  # no EVIOCGRAB: games keep it
            except OSError as e:
                denied = denied or e.errno in (errno.EACCES, errno.EPERM)
                continue
            translator = Translator()
            self._ranges(fd, translator)
            self.translators[path] = translator
            notifier = QSocketNotifier(fd, QSocketNotifier.Read, self)
            notifier.activated.connect(lambda _s=None, p=path: self._read(p))
            self.devices[path] = (fd, notifier, name)
        self.state = "found" if self.devices else ("denied" if denied else "none")

    def _read(self, path) -> None:
        if path not in self.devices:
            return
        fd = self.devices[path][0]
        try:
            data = os.read(fd, INPUT_EVENT.size * 64)
        except BlockingIOError:
            return
        except OSError:
            self._close(path)
            return
        if not data:
            self._close(path)
            return
        usable = len(data) - len(data) % INPUT_EVENT.size
        for _s, _us, event_type, code, value in INPUT_EVENT.iter_unpack(data[:usable]):
            for action in self.translators[path].feed(event_type, code, value):
                self.act(action)
                if path not in self.translators:  # the action closed the device (Boreas stopped navigating)
                    return
        self._sync_tick()

    def _tick(self) -> None:
        for translator in list(self.translators.values()):
            for action in translator.tick():
                self.act(action)
        self._sync_tick()

    def act(self, action: str) -> bool:
        """Do an action in the active Boreas window; nothing happens while another app has the focus."""
        popup = QApplication.activePopupWidget()
        window = QApplication.activeWindow()
        if popup is not None and action in POPUP_KEYS:
            target = QApplication.focusWidget() or popup
            for kind in (QEvent.KeyPress, QEvent.KeyRelease):
                QApplication.postEvent(target, QKeyEvent(kind, key_for(action, target, True), Qt.NoModifier))
            return True
        if window is None:
            self.release_all()
            return False
        if action == "osk":
            if self.on_osk:
                self.on_osk()
            return True
        widget = QApplication.focusWidget()
        if action in ("scroll_up", "scroll_down"):
            area = widget
            while area is not None and not isinstance(area, QScrollArea):
                area = area.parentWidget()
            if area is None:
                # the focus is outside every scroll area (a mode row, a tab bar): scroll the page
                # that is shown, not one on a hidden tab
                shown = [a for a in window.findChildren(QScrollArea) if a.isVisible()]
                area = next((a for a in shown if a.verticalScrollBar().maximum() > 0), shown[0] if shown else None)
            if area is None:
                return False
            bar = area.verticalScrollBar()
            bar.setValue(bar.value() + (bar.singleStep() * 3) * (1 if action == "scroll_down" else -1))
            return True
        if widget is None or widget.window() is not window:
            window.focusNextChild()
            widget = QApplication.focusWidget()
            if action in ("up", "down", "left", "right") or widget is None:
                return True
        if action in ("left", "right") and isinstance(widget, QAbstractButton) and self._step_row(widget, action):
            return True
        key = key_for(action, widget)
        if key is None:
            return False
        modifiers = Qt.ShiftModifier if key == Qt.Key_Backtab else Qt.NoModifier
        for kind in (QEvent.KeyPress, QEvent.KeyRelease):
            QApplication.postEvent(widget, QKeyEvent(kind, key, modifiers))
        return True


    @staticmethod
    def _step_row(button, action: str) -> bool:
        """Move to the neighbour in a row of buttons (tabs, segmented choices) directly, in screen order.

        A Tab key would follow the focus chain, and Qt 6.11 and older leave the unchecked tabs out of it, so
        Tab went from a tab into the page. At either end of the row the key is used after all."""
        parent = button.parentWidget()
        if parent is None:
            return False
        # any focusable button: Qt 6.11 and older take Tab focus from the unchecked buttons of an exclusive
        # group (the tabs), so the Tab key skipped them and the row has to be walked here
        row = [b for b in parent.findChildren(QAbstractButton, options=Qt.FindDirectChildrenOnly)
               if b.isVisible() and b.isEnabled() and b.focusPolicy() != Qt.NoFocus]
        if button not in row:
            return False
        row.sort(key=lambda b: (b.y(), b.x()))
        i = row.index(button) + (1 if action == "right" else -1)
        if not 0 <= i < len(row):
            return False
        row[i].setFocus(Qt.TabFocusReason if action == "right" else Qt.BacktabFocusReason)
        return True


_nav: GamepadNav | None = None


def current() -> GamepadNav | None:
    return _nav


def ensure(on: bool, on_osk=None) -> GamepadNav | None:
    """Start or stop the one navigator of this app. The focus ring shows only while it runs."""
    global _nav
    from . import common
    if on and _nav is None:
        _nav = GamepadNav(on_osk)
        _nav.start()
    elif not on and _nav is not None:
        _nav.stop()
        _nav.deleteLater()
        _nav = None
    if common.FOCUS_RING != on:
        common.FOCUS_RING = on
        app = QApplication.instance()
        if app is not None:
            common.apply_theme(app)
    return _nav

