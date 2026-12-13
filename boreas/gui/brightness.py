"""Built-in display brightness. KDE's powerdevil over the user's D-Bus first (so KDE's own slider and OSD stay in
step); where that is missing, the service writes the kernel backlight. Runs in the user session."""

from __future__ import annotations

import re
import subprocess
import time

from PySide6.QtCore import QObject, QSignalBlocker, QTimer

from .common import run_async

TIMEOUT = 3
SERVICE = "org.kde.org_kde_powerdevil"
PATH = "/org/kde/Solid/PowerManagement/Actions/BrightnessControl"
INTERFACE = "org.kde.Solid.PowerManagement.Actions.BrightnessControl"
MIN_PERCENT = 5  # the slider's floor: the panel can never be dimmed to black through Boreas
WRITE_DELAY_MS = 60  # while dragging, at most one write per this many ms
READ_EVERY = 6.0  # seconds between two reads while the window is shown (a change made by the desktop)


def _busctl(method: str, *args: str) -> str | None:
    try:
        r = subprocess.run(["busctl", "--user", "call", SERVICE, PATH, INTERFACE, method, *args],
                           capture_output=True, text=True, timeout=TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


def _int_reply(text: str | None) -> int | None:
    m = re.fullmatch(r"\s*i\s+(-?\d+)\s*", text or "")
    return int(m.group(1)) if m else None


def read() -> tuple[int, int, int] | None:
    """(value, lowest safe value, max) from powerdevil, or None without it."""
    value, mx = _int_reply(_busctl("brightness")), _int_reply(_busctl("brightnessMax"))
    if value is None or not mx or mx <= 0:
        return None
    low = _int_reply(_busctl("knownSafeBrightnessMin"))
    return value, max(1, low or 0), mx


def write(value: int) -> bool:
    """setBrightnessSilent: no on-screen display while the slider is dragged."""
    return _busctl("setBrightnessSilent", "i", str(int(value))) is not None


def to_percent(value: int, mx: int) -> int:
    return max(MIN_PERCENT, min(100, round(value * 100 / mx)))


def to_value(percent: int, low: int, mx: int) -> int:
    return max(low, 1, min(mx, round(mx * max(MIN_PERCENT, min(100, percent)) / 100)))


class BrightnessControl(QObject):
    """Drives the brightness slider of the Built-in display card.

    One write runs at a time and only the newest value waits behind it, so a drag cannot leave the panel at an
    older value that happened to finish last. fallback(percent, done) asks the service when powerdevil does not
    answer and must call done() once the service answered, so service writes keep the same order.
    """

    def __init__(self, slider, label, fallback, parent=None):
        super().__init__(parent)
        self.slider, self.label, self.fallback = slider, label, fallback
        self.range: tuple[int, int] | None = None  # powerdevil's (lowest safe, max) once it answered
        self.dbus = False  # powerdevil answered the last read
        self.pending: int | None = None
        self.writing = False
        self.reading = False
        self.last_read = 0.0
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.flush)
        slider.valueChanged.connect(self._changed)

    @property
    def available(self) -> bool:
        return self.dbus

    def show_percent(self, percent: int) -> None:
        self.label.setText(f"{percent}%")
        if self.slider.isSliderDown() or self.pending is not None or self.writing:
            return
        with QSignalBlocker(self.slider):
            self.slider.setValue(max(MIN_PERCENT, min(100, percent)))

    def _changed(self, value: int) -> None:
        # only the user moves the slider: refreshes set it with the signals blocked
        self.label.setText(f"{value}%")
        self.pending = value
        self.timer.start(WRITE_DELAY_MS)

    def flush(self) -> None:
        if self.writing or self.pending is None:
            return
        percent, self.pending = self.pending, None
        self.writing = True
        rng = self.range

        def work():
            if rng is None:
                return False
            return write(to_value(percent, *rng))
        run_async(work, lambda ok: self._written(percent, ok))

    def _written(self, percent: int, ok) -> None:
        if ok is not True:
            self.fallback(percent, self._fallback_done)  # still writing until the service answered
            return
        self._fallback_done()

    def _fallback_done(self) -> None:
        self.writing = False
        if self.pending is not None:
            self.flush()

    def refresh(self, force: bool = False, done=None) -> None:
        """Read powerdevil off the UI thread; done() runs after the answer (the row's visibility may change)."""
        now = time.monotonic()
        if self.reading or (not force and now - self.last_read < READ_EVERY):
            return
        self.reading, self.last_read = True, now

        def finished(info):
            self.reading = False
            if isinstance(info, tuple):
                value, low, mx = info
                self.range, self.dbus = (low, mx), True
                self.show_percent(to_percent(value, mx))
            else:
                self.dbus = False
            if done:
                done()
        run_async(read, finished)
