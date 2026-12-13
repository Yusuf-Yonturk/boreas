"""Screen colors for the keyboard: capture the screen in the user's session and send a few colors.

Only the window (or tray) process can see the screen: on Wayland the desktop asks the user once through
xdg-desktop-portal, and Qt Multimedia reads the frames over PipeWire. Each frame is reduced here to
COLUMNS average colors of the upper three quarters of the screen; only those (at most 32 x 3 numbers)
go to the root service with aura_frame, which writes them to the keyboard. Frames never leave this process.

The capture needs Qt Multimedia with its FFmpeg backend (on Arch: qt6-multimedia, qt6-multimedia-ffmpeg).
Without it start() fails and the window says screen capture is not available.
"""

from __future__ import annotations

import time

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QGuiApplication, QImage

COLUMNS = 16
FRAME_GAP = 0.1      # seconds: frames closer than this are dropped before they are converted (CPU guard)
FRAME_SLACK = 0.01   # a 10 fps capture delivers frames a little early or late; do not drop every other one
SEND_STEP = 6        # a column has to move this far in one channel before the colors are sent again
SATURATION = 1.3     # screen colors are pale on keys; make them a little stronger
TOP_PART = 0.75      # the bottom of the screen is mostly a panel or a task bar
TICK_MS = 100        # while running, a timer sends what the frames could not (a still screen sends no frames)
KEEPALIVE = 1.5      # seconds: the last colors are sent again this often, so the service can put them back
ERROR_RETRY = 3.0    # seconds: after a failed call (service busy or restarting) the colors are sent again


def boost(color: tuple[int, int, int], factor: float = SATURATION) -> tuple[int, int, int]:
    c = QColor(*color)
    h, s, v, _a = c.getHsv()
    if h < 0:  # gray has no hue: nothing to boost
        return color
    return QColor.fromHsv(h, min(255, round(s * factor)), v).getRgb()[:3]


def screen_columns(image: QImage, columns: int = COLUMNS) -> list[list[int]]:
    """The average color of each column of the upper part of the image, left to right, saturation boosted."""
    width, height = image.width(), image.height()
    if width <= 0 or height <= 0:
        return []
    # A cheap first step to about 256 pixels across, then a smooth one: averaging a 4K frame pixel by
    # pixel in Python would cost far more than the keyboard is worth.
    small_w = min(width, 256)
    small_h = max(1, round(height * small_w / width))
    small = image.scaled(small_w, small_h, Qt.IgnoreAspectRatio, Qt.FastTransformation)
    top = small.copy(0, 0, small_w, max(1, int(small_h * TOP_PART)))
    tiny = top.scaled(columns, 4, Qt.IgnoreAspectRatio, Qt.SmoothTransformation).convertToFormat(QImage.Format_RGB32)
    out = []
    for x in range(tiny.width()):
        pixels = [QColor(tiny.pixel(x, y)) for y in range(tiny.height())]
        mean = tuple(round(sum(getattr(p, ch)() for p in pixels) / len(pixels)) for ch in ("red", "green", "blue"))
        out.append(list(boost(mean)))
    return out


class QtScreenBackend:
    """Qt Multimedia's screen capture (through the desktop portal on Wayland)."""

    def __init__(self, on_frame, on_error):
        from PySide6.QtMultimedia import QMediaCaptureSession, QScreenCapture, QVideoSink
        self.capture = QScreenCapture()
        screen = QGuiApplication.primaryScreen()
        if screen is not None:
            self.capture.setScreen(screen)
        if hasattr(self.capture, "setMaximumFrameRate"):
            self.capture.setMaximumFrameRate(1 / FRAME_GAP)
        self.session = QMediaCaptureSession()
        self.session.setScreenCapture(self.capture)
        self.sink = QVideoSink()
        self.session.setVideoSink(self.sink)
        self.sink.videoFrameChanged.connect(on_frame)
        self.capture.errorOccurred.connect(lambda _error, text: on_error(text))

    def start(self):
        self.capture.setActive(True)
        if self.capture.error() != self.capture.Error.NoError:
            raise RuntimeError(self.capture.errorString() or "screen capture failed")

    def stop(self):
        self.capture.setActive(False)


class AmbientCapture(QObject):
    """Runs while the lighting in use is "ambient". send(cols, done) asks the service in the background
    and calls done with the answer or the exception. backend_factory(on_frame, on_error) makes the capture,
    so the tests can run without a portal.

    The service may not write a frame (too soon after the last one) and may put the saved color back at any
    time (a new color, resume, another set_aura): the latest colors are kept and sent again by tick(), soon
    when they were not written and every KEEPALIVE seconds otherwise. A failed call is retried; only the
    service saying another lighting is in use (active False) stops the capture."""

    changed = Signal()

    def __init__(self, send, backend_factory=None, clock=time.monotonic, parent=None):
        super().__init__(parent)
        self._send = send
        self._factory = backend_factory or QtScreenBackend
        self._clock = clock
        self.backend = None
        self.error = ""         # the capture itself failed (no Qt Multimedia, no portal, refused)
        self.send_error = ""    # the last call to the service failed; cleared by the next answer
        self.released = False   # stopped because the service said another lighting is in use
        self.got_frame = False
        self._last_frame = float("-inf")
        self._reset()
        self.timer = QTimer(self)
        self.timer.setInterval(TICK_MS)
        self.timer.timeout.connect(self.tick)

    def _reset(self) -> None:
        self._latest: list | None = None    # the newest columns from a frame
        self._sent: list | None = None      # the columns the service last wrote (or already showed)
        self._pending: list | None = None   # the columns of the call in flight
        self._in_flight = False
        self._last_send = float("-inf")
        self._retry_at = float("-inf")

    @property
    def running(self) -> bool:
        return self.backend is not None

    def start(self) -> None:
        if self.backend is not None:
            return
        self.error = ""
        self.send_error = ""
        self.released = False
        self._last_frame = float("-inf")
        self._reset()
        try:
            self.backend = self._factory(self.offer, self.fail)
            self.backend.start()
        except Exception as e:  # no Qt Multimedia, no portal, the user said no
            self._drop_backend()
            self.error = str(e) or type(e).__name__
        if self.backend is not None:
            self.timer.start()
        self.changed.emit()

    def _drop_backend(self) -> None:
        self.timer.stop()
        backend, self.backend = self.backend, None
        if backend is not None:
            try:
                backend.stop()
            except Exception:
                pass

    def stop(self) -> None:
        if self.backend is None:
            return
        self._drop_backend()
        self.send_error = ""
        self.changed.emit()

    def fail(self, message: str = "") -> None:
        self._drop_backend()
        self.error = message or "screen capture failed"
        self.changed.emit()

    def offer(self, frame) -> None:
        """One frame from the backend: anything with toImage()."""
        if self.backend is None:
            return
        now = self._clock()
        if now - self._last_frame < FRAME_GAP - FRAME_SLACK:
            return
        self._last_frame = now
        image = frame.toImage()
        if image is None or image.isNull():
            return
        cols = screen_columns(image)
        if not cols:
            return
        if not self.got_frame:
            self.got_frame = True
            self.changed.emit()
        self._latest = cols
        self._flush(now)

    def tick(self) -> None:
        """The timer: send the latest colors if they are due (not written yet, or a keepalive)."""
        if self.backend is not None:
            self._flush(self._clock())

    def _flush(self, now: float) -> None:
        cols = self._latest
        if cols is None or self._in_flight or now < self._retry_at:
            return
        sent = self._sent
        same = sent is not None and len(sent) == len(cols) and all(
            max(abs(a - b) for a, b in zip(c, s)) < SEND_STEP for c, s in zip(cols, sent))
        if same and now - self._last_send < KEEPALIVE:
            return
        self._in_flight = True
        self._pending = cols
        self._last_send = now
        self._send(cols, self._answered)

    def _answered(self, reply) -> None:
        self._in_flight = False
        if self.backend is None:
            return
        now = self._clock()
        if isinstance(reply, Exception):
            # The service is busy (a GPU switch holds its lock), restarting or full: keep capturing, try again
            self._retry_at = now + ERROR_RETRY
            message = str(reply) or type(reply).__name__
            if message != self.send_error:
                self.send_error = message
                self.changed.emit()
            return
        if self.send_error:
            self.send_error = ""
            self.changed.emit()
        if not (isinstance(reply, dict) and reply.get("active")):
            self.released = True
            self.stop()  # another lighting took over
            return
        if reply.get("written", True):
            self._sent = self._pending
        else:
            # Too soon after the last write: the tick sends it again once the service can take it
            retry = reply.get("retry")
            self._retry_at = now + (min(1.0, max(0.0, retry)) if isinstance(retry, (int, float)) else FRAME_GAP)
