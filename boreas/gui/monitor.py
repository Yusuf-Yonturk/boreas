"""The Live monitor window: temperatures, fans, power, load, memory and core clocks over the last 5 minutes.

The window asks the service for one sample a second while it is shown (the service reads the sensors: CPU
package power needs root) and stops asking when it is hidden. The history lives as long as the window object.
"""

from __future__ import annotations

import math
import re
import time
from collections import deque

from PySide6.QtCore import QByteArray, QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QGridLayout, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from .. import prefs
from ..i18n import _, tr_msg
from .common import T, bus, fs, run_async, u, uv
from .scenes import SceneDialog
from .widgets import card, fan_icon

POLL_MS = 1000
SPAN_S = 300.0      # the last 5 minutes
MIN_SPAN_S = 15.0   # the closest zoom
ZOOM_STEP = 1.25    # one notch of the wheel
HISTORY = 300       # one point a second
LEFT = 58           # room for the axis labels, up to "112.5 W"
GAP_S = 3.5         # a longer step between two points breaks the line (a pause, a hidden window, a slow reply)

# Fixed colors: the theme keys cpu/gpu/mid are one grey in the light and dark themes.
COLORS = {"cpu": "#4cc2ff", "gpu": "#ff5c5c", "igpu": "#b48cff", "mid": "#5ad17a",
          "power": "#ff9f43", "battery": "#f2c94c"}

# Translated series names (the test_i18n catalog check reads this table).
LABELS = {
    "fan_cpu": "CPU fan", "fan_gpu": "GPU fan", "fan_mid": "Mid fan",
    "cpu_w": "Package power", "battery_w": "Battery drain",
    "cpu_load": "CPU load", "gpu_load": "GPU load",
    "ram": "RAM", "vram": "Video memory",
}
# Names that are the same in every language.
PLAIN = {"cpu_temp": "CPU", "igpu_temp": "iGPU", "gpu_temp": "GPU", "gpu_w": "GPU", "cpu_w_ppt": "PPT"}
CARD_TITLES = {"temp": "Temperature", "fans": "Fan speed", "power": "Power and load", "memory": "Memory"}
GPU_REASONS = {"asleep": "GPU is asleep, not read so it can stay asleep", "off": "GPU is off"}
GPU_SERIES = ("gpu_temp", "gpu_w", "gpu_load", "vram")

# card -> graphs; graph = (scale, [(series key, color)])
CARDS = {
    "temp": [("temp", [("cpu_temp", "cpu"), ("igpu_temp", "igpu"), ("gpu_temp", "gpu")])],
    "fans": [("rpm", [("fan_cpu", "cpu"), ("fan_gpu", "gpu"), ("fan_mid", "mid")])],
    "power": [("watts", [("cpu_w", "cpu"), ("gpu_w", "gpu"), ("battery_w", "battery")]),
              ("percent", [("cpu_load", "cpu"), ("gpu_load", "gpu")])],
    "memory": [("percent", [("ram", "cpu"), ("vram", "gpu")])],
}
SERIES = [key for graphs in CARDS.values() for _scale, series in graphs for key, _c in series]
CORE_KEY = re.compile(r"core_\d+")  # one series per physical core, named after its lowest CPU number
CORE_COLUMNS = 6  # more would make the window wider

_MONITOR_SVG = (
    "<svg xmlns='http://www.w3.org/2000/svg' width='16' height='16' viewBox='0 0 16 16' fill='none' "
    "stroke='{c}' stroke-width='1.3' stroke-linecap='round' stroke-linejoin='round'>"
    "<path d='M2 2.5v11h12'/><path d='M4.2 10.6l2.6-3.4 2.3 2 3.4-4.6'/></svg>"
)


def monitor_icon(color: str):
    """The header button's small line chart."""
    return fan_icon(color, _MONITOR_SVG)


def _num(v) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        return None
    return float(v)


def _pct(used, total) -> float | None:
    used, total = _num(used), _num(total)
    return used * 100 / total if used is not None and total else None


def extract(sample: dict) -> dict:
    """The value of every series in one service sample (None when it is not known)."""
    fans = sample.get("fans") if isinstance(sample.get("fans"), dict) else {}
    g = sample.get("gpu") if isinstance(sample.get("gpu"), dict) else {}
    return {
        "cpu_temp": _num(sample.get("cpu_temp")),
        "igpu_temp": _num(sample.get("igpu_temp")),
        "gpu_temp": _num(sample.get("gpu_temp")),
        "fan_cpu": _num(fans.get("cpu")),
        "fan_gpu": _num(fans.get("gpu")),
        "fan_mid": _num(fans.get("mid")),
        "cpu_w": _num(sample.get("cpu_w")),
        "gpu_w": _num(sample.get("gpu_w")),
        "battery_w": _num(sample.get("battery_w")),
        "cpu_load": _num(sample.get("cpu_load")),
        "gpu_load": _num(g.get("load")),
        "ram": _pct(sample.get("ram_used_kb"), sample.get("ram_total_kb")),
        "vram": _pct(g.get("mem_used_mb"), g.get("mem_total_mb")),
    }


def extract_cores(sample: dict) -> dict:
    """{series key: MHz} of every physical core; empty with a service older than the window."""
    cores = {}
    for entry in sample.get("core_mhz") if isinstance(sample.get("core_mhz"), list) else []:
        if isinstance(entry, (list, tuple)) and len(entry) == 2:
            cpu, mhz = _num(entry[0]), _num(entry[1])
            if cpu is not None and cpu >= 0 and mhz is not None:
                cores[f"core_{cpu:.0f}"] = mhz
    return cores


def core_color(i: int, count: int) -> str:
    """Evenly spread hues, so neighbouring cores can be told apart."""
    return QColor.fromHsvF(i / max(count, 1), 0.65, 0.92).name()


def scale_top(scale: str, peak: float | None) -> float:
    peak = peak or 0
    if scale == "temp":
        return 100 if peak <= 100 else 120  # grid lines on whole steps (20 or 25 degrees)
    if scale == "percent":
        return 100
    if scale == "rpm":
        return math.ceil(max(peak, 6000) / 1000) * 1000
    if scale == "mhz":
        return math.ceil(max(peak, 4000) / 1000) * 1000
    return max(30, math.ceil(peak / 10) * 10)  # watts


def scale_bottom(scale: str) -> float:
    return 20 if scale == "temp" else 0


def axis_label(scale: str, v: float) -> str:
    """One grid line's label. The temperature scale stays in Celsius; only its label follows the unit."""
    if scale in ("rpm", "mhz"):
        return f"{v / 1000:g}k" if v else "0"
    if scale == "temp" and prefs.TEMP_UNIT == "f":
        return f"{prefs.temp_number(v)}°"
    return f"{v:g}" + {"temp": "°", "percent": "%", "watts": " W"}.get(scale, "")


def line_runs(points, now: float) -> list:
    """The connected pieces of one series inside the last SPAN_S: a missing value or a step longer
    than GAP_S between two points starts a new piece."""
    runs, run, prev_t = [], [], None
    for t, v in points:
        if now - t > SPAN_S or v is None or (prev_t is not None and t - prev_t > GAP_S):
            if run:
                runs.append(run)
            run = []
        if now - t > SPAN_S or v is None:
            prev_t = None
            continue
        run.append((t, v))
        prev_t = t
    if run:
        runs.append(run)
    return runs


def ago(seconds: float) -> str:
    """A time before now, the same in every language: -1:05."""
    s = round(seconds)
    return f"-{s // 60}:{s % 60:02d}" if s else "0:00"


class LineGraph(QWidget):
    """Lines over the last 5 minutes, drawn against the time each point arrived. The wheel zooms the time
    axis of every graph (at the pointer while paused), sideways or with Shift it moves, a double click shows all."""

    def __init__(self, window, scale: str, series: list, parent=None, width: float = 2):
        super().__init__(parent)
        self.window_ = window
        self.scale = scale
        self.series = series
        self.line_width = width
        self.setMinimumHeight(uv(120))
        bus.changed.connect(self.update)

    def _area(self) -> QRectF:
        return QRectF(u(LEFT), uv(8), self.width() - u(LEFT) - u(8), self.height() - uv(8) - uv(10))

    def shown(self) -> list:
        w = self.window_
        return [(k, c) for k, c in self.series if k not in w.hidden and w.has_data(k)]

    def top(self) -> float:
        now = self.window_.last_t
        peak = max((v for k, _c in self.shown() for t, v in self.window_.history[k]
                    if v is not None and now is not None and now - t <= SPAN_S), default=0)
        return scale_top(self.scale, peak)

    def wheelEvent(self, e):
        d, a = e.angleDelta(), self._area()
        if a.width() <= 0 or d.isNull():
            return
        w = self.window_
        if abs(d.x()) > abs(d.y()) or e.modifiers() & Qt.ShiftModifier:
            w.pan((d.x() or d.y()) / 120 * w.span / 10)
        else:
            w.zoom(ZOOM_STEP ** (-d.y() / 120), (a.right() - e.position().x()) / a.width())
        e.accept()

    def mouseDoubleClickEvent(self, _e):
        self.window_.zoom_reset()

    def paintEvent(self, _e):
        qp = QPainter(self)
        qp.setRenderHint(QPainter.Antialiasing)
        a = self._area()
        lo, hi = scale_bottom(self.scale), self.top()
        small = QFont(self.font())
        small.setPixelSize(fs(12, 11))
        qp.setFont(small)
        grid = QPen(QColor(T["grid"]))
        for i in range(5):
            v = lo + (hi - lo) * i / 4
            y = a.bottom() - i / 4 * a.height()
            qp.setPen(grid)
            qp.drawLine(QPointF(a.left(), y), QPointF(a.right(), y))
            qp.setPen(QColor(T["dim"]))
            text = axis_label(self.scale, v)
            qp.drawText(QRectF(0, y - 8, u(LEFT - 4), 16), Qt.AlignRight | Qt.AlignVCenter, text)
        span = self.window_.span
        step = next(s for s in (5, 10, 15, 30, 60) if span / s <= 6)
        for i in range(int(span // step) + 1):
            x = a.right() - i * step / span * a.width()
            qp.setPen(grid)
            qp.drawLine(QPointF(x, a.top()), QPointF(x, a.bottom()))
        now = self.window_.last_t
        if now is None:
            return
        end = now - self.window_.behind
        if span < SPAN_S:  # the lines go on outside the part that is shown
            qp.setClipRect(a.adjusted(0, -self.line_width, 0, self.line_width))
        for key, color in self.shown():
            path = QPainterPath()
            for run in line_runs(self.window_.history[key], now):
                for i, (t, v) in enumerate(run):
                    x = a.right() - (end - t) / span * a.width()
                    y = a.bottom() - (min(max(v, lo), hi) - lo) / (hi - lo) * a.height()
                    if i == 0:
                        path.moveTo(x, y)
                    else:
                        path.lineTo(x, y)
            pen = QPen(QColor(COLORS.get(color, color)), self.line_width)
            pen.setJoinStyle(Qt.RoundJoin)
            pen.setCapStyle(Qt.RoundCap)
            qp.setPen(pen)
            qp.setBrush(Qt.NoBrush)
            qp.drawPath(path)


class LegendItem(QLabel):
    """A colored dot, the series name and its live value. A click hides or shows the series."""

    def __init__(self, window, key: str, color: str):
        super().__init__()
        self.window_, self.key, self.color = window, key, color
        self.setCursor(Qt.PointingHandCursor)
        self.setTextFormat(Qt.RichText)

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self.window_.toggle(self.key)

    def render(self, name: str, value: str, hidden: bool):
        dot = COLORS.get(self.color, self.color) if not hidden else T["dim"]
        mark = "○" if hidden else "●"
        style = f"color:{T['dim']};" if hidden else ""
        self.setText(f'<span style="color:{dot};">{mark}</span> <span style="{style}">{name}</span> '
                     f'<span style="color:{T["dim"]};">{value}</span>')


class MonitorWindow(SceneDialog):
    """Non-modal, resizable. Built once by the main window and shown again."""

    def __init__(self, main):
        super().__init__(None, Qt.Window)
        self.main = main
        self.settings = main.settings
        self.setObjectName("root")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setWindowIcon(main.windowIcon())
        self.setWindowTitle(_("Live monitor"))
        self.setModal(False)
        self.setSizeGripEnabled(True)
        self.history = {k: deque(maxlen=HISTORY) for k in SERIES}
        self.sample: dict = {}
        self.last_t: float | None = None
        self.span = SPAN_S                  # the seconds the graphs show
        self.behind = 0.0                   # from their right edge to now; the graphs move on with it
        self.busy = False
        self.paused = False
        self.error = ""
        hidden = self.settings.value("monitor_hidden", [])
        if isinstance(hidden, str):
            hidden = [hidden]
        self.hidden = {k for k in (hidden or []) if k in SERIES or CORE_KEY.fullmatch(str(k))}

        root = QVBoxLayout(self)
        root.setContentsMargins(u(20), uv(18), u(20), uv(20))
        root.setSpacing(uv(12))
        head = QHBoxLayout()
        title = QLabel(_("Live monitor"))
        title.setObjectName("title")
        head.addWidget(title)
        head.addStretch(1)
        self.span_text = QLabel()
        self.span_text.setObjectName("dim")
        head.addWidget(self.span_text)
        self.pause_btn = QPushButton(_("Pause"))
        self.pause_btn.setObjectName("btn")
        self.pause_btn.setCursor(Qt.PointingHandCursor)
        self.pause_btn.clicked.connect(self.toggle_pause)
        head.addWidget(self.pause_btn)
        root.addLayout(head)
        self.note = QLabel()
        self.note.setObjectName("dim")
        self.note.setTextFormat(Qt.PlainText)
        self.note.setWordWrap(True)
        self.note.hide()
        root.addWidget(self.note)

        grid = QGridLayout()
        grid.setSpacing(u(12))
        self.cards: dict = {}
        self.graphs: list = []
        self.legend: dict = {}
        for i, (name, graphs) in enumerate(CARDS.items()):
            frame, lay, info = card(_(CARD_TITLES[name]))
            if name == "temp":
                self.temp_info = info
            lay.addSpacing(uv(8))
            for scale, series in graphs:
                legend = QHBoxLayout()
                legend.setSpacing(u(14))
                for key, color in series:
                    item = LegendItem(self, key, color)
                    self.legend[key] = item
                    legend.addWidget(item)
                legend.addStretch(1)
                lay.addLayout(legend)
                graph = LineGraph(self, scale, series)
                self.graphs.append(graph)
                lay.addWidget(graph, 1)
            self.cards[name] = frame
            grid.addWidget(frame, i // 2, i % 2)
        self.core_card, lay, self.core_info = card(_("CPU core clocks"))
        lay.addSpacing(uv(8))
        self.core_legend = QGridLayout()
        self.core_legend.setHorizontalSpacing(u(14))
        self.core_legend.setVerticalSpacing(uv(2))
        lay.addLayout(self.core_legend)
        self.core_graph = LineGraph(self, "mhz", [], width=1.4)
        self.graphs.append(self.core_graph)
        lay.addWidget(self.core_graph, 1)
        self.core_card.hide()  # until the service sends core clocks
        grid.addWidget(self.core_card, 2, 0, 1, 2)
        for r in range(2):
            grid.setRowStretch(r, 1)
        root.addLayout(grid, 1)

        self.timer = QTimer(self)
        self.timer.setInterval(POLL_MS)
        self.timer.timeout.connect(self.tick)
        bus.changed.connect(self.render)
        geometry = self.settings.value("monitor_geometry")
        if not (isinstance(geometry, QByteArray) and self.restoreGeometry(geometry)):
            self.resize(u(720), uv(800))
        self.render()

    # ---- polling ----

    def showEvent(self, e):
        super().showEvent(e)
        if not self.paused:
            self.timer.start()
            self.tick()

    def hideEvent(self, e):
        super().hideEvent(e)
        self.timer.stop()
        self.settings.setValue("monitor_geometry", self.saveGeometry())

    def closeEvent(self, e):
        self.timer.stop()
        super().closeEvent(e)

    def tick(self):
        if self.busy:
            return  # a slow reply: never stack requests
        self.busy = True
        run_async(lambda: self.main.call("monitor", timeout=5), self._got)

    def _got(self, r):
        self.busy = False
        if isinstance(r, Exception) or not isinstance(r, dict):
            self.error = tr_msg(str(r))  # the history stays; the next tick tries again
            self.render()
            return
        self.error = ""
        self.add_sample(r, time.monotonic())

    def add_sample(self, sample: dict, now: float):
        for key, value in extract(sample).items():
            self.history[key].append((now, value))
        cores = extract_cores(sample)
        if cores.keys() - self.history.keys():
            self._add_cores(cores)
        for key, _color in self.core_graph.series:
            self.history[key].append((now, cores.get(key)))  # None: the core is switched off
        self.sample = sample
        self.last_t = now
        self.render()

    def _add_cores(self, cores: dict):
        """Entries for the cores in the first sample, and for a core that was switched on later."""
        known = {k for k, _c in self.core_graph.series} | set(cores)
        keys = sorted(known, key=lambda k: int(k.split("_")[1]))
        while self.core_legend.count():
            self.core_legend.takeAt(0).widget().deleteLater()
        self.core_graph.series = [(k, core_color(i, len(keys))) for i, k in enumerate(keys)]
        for i, (key, color) in enumerate(self.core_graph.series):
            self.history.setdefault(key, deque(maxlen=HISTORY))
            item = self.legend[key] = LegendItem(self, key, color)
            self.core_legend.addWidget(item, i // CORE_COLUMNS, i % CORE_COLUMNS)

    def toggle_pause(self):
        self.paused = not self.paused
        if self.paused:
            self.timer.stop()
        else:
            self.behind = 0.0  # back to now
            if self.isVisible():
                self.timer.start()
                self.tick()
        self.render()

    def toggle(self, key: str):
        self.hidden ^= {key}
        self.settings.setValue("monitor_hidden", sorted(self.hidden))
        self.render()

    def has_data(self, key: str) -> bool:
        return any(v is not None for _t, v in self.history[key])

    # ---- zoom ----

    def _view(self, span: float, behind: float):
        self.span = min(max(span, MIN_SPAN_S), SPAN_S)
        self.behind = min(max(behind, 0.0), SPAN_S - self.span)
        self.render()

    def zoom(self, factor: float, at: float):
        """at: the place that stays under the pointer, 0 at the right edge and 1 at the left one. Graphs that
        show now go on showing it, wherever the pointer is; paused ones have nothing new to show."""
        at = min(max(at, 0.0), 1.0) if self.paused or self.behind else 0.0
        span = min(max(self.span * factor, MIN_SPAN_S), SPAN_S)
        self._view(span, self.behind + at * (self.span - span))

    def pan(self, seconds: float):
        """Positive: back in time."""
        self._view(self.span, self.behind + seconds)

    def zoom_reset(self):
        self._view(SPAN_S, 0.0)

    # ---- drawing ----

    def gpu_state(self) -> str | None:
        g = self.sample.get("gpu")
        return g.get("state") if isinstance(g, dict) else None

    def name(self, key: str) -> str:
        if key == "cpu_w" and self.sample.get("cpu_w_src") == "amdgpu":
            return PLAIN["cpu_w_ppt"]
        if CORE_KEY.fullmatch(key):
            return "CPU" + key.split("_")[1]
        return _(LABELS[key]) if key in LABELS else PLAIN[key]

    def value_text(self, key: str) -> str:
        if key in GPU_SERIES and self.gpu_state() not in (None, "ok"):
            return "-"
        if CORE_KEY.fullmatch(key):
            mhz = extract_cores(self.sample).get(key)
            return "-" if mhz is None else f"{mhz:.0f}"
        v = extract(self.sample).get(key) if self.sample else None
        if v is None:
            return "-"
        s, g = self.sample, self.sample.get("gpu") or {}
        if key.endswith("_temp"):
            return f"{prefs.temp_number(v)}{prefs.temp_unit_symbol()}"
        if key.startswith("fan_"):
            return f"{v:.0f} rpm"
        if key.endswith("_w"):
            return f"{v:.1f} W"
        if key == "cpu_load":
            mhz = _num(s.get("cpu_mhz"))
            return f"{v:.0f}%" + (f" · {mhz:.0f} MHz" if mhz else "")
        if key == "gpu_load":
            mhz = _num(g.get("clock_mhz"))
            return f"{v:.0f}%" + (f" · {mhz:.0f} MHz" if mhz else "")
        if key == "ram":
            return f"{v:.0f}% · {s['ram_used_kb'] / 1048576:.1f} / {s['ram_total_kb'] / 1048576:.1f} GB"
        if key == "vram":
            return f"{v:.0f}% · {g['mem_used_mb']:.0f} / {g['mem_total_mb']:.0f} MB"
        return f"{v:g}"

    def render(self):
        self.pause_btn.setText(_("Resume") if self.paused else _("Pause"))
        self.span_text.setText(f"{ago(self.behind + self.span)} / {ago(self.behind)}" if self.span < SPAN_S
                               else _("Last 5 minutes"))
        reason = GPU_REASONS.get(self.gpu_state() or "")
        note = self.error or (_(reason) if reason else "")
        self.note.setText(note)
        self.note.setVisible(bool(note))
        for key, item in self.legend.items():
            # a series with no reading at all is not on this laptop; a GPU one stays while the GPU sleeps
            known = self.has_data(key) or (key in GPU_SERIES and self.gpu_state() not in (None, "missing", "skipped"))
            item.setVisible(known)
            item.render(self.name(key), self.value_text(key), key in self.hidden)
        for name, frame in self.cards.items():
            keys = [k for _s, series in CARDS[name] for k, _c in series]
            frame.setVisible(self.last_t is None or any(not self.legend[k].isHidden() for k in keys))
        cores = extract_cores(self.sample)
        mean = _num(self.sample.get("cpu_mhz"))  # the same mean as next to the CPU load
        self.core_card.setVisible(bool(self.core_graph.series))
        text = _("Highest {top} MHz, average {avg} MHz").format(
            top=f"{max(cores.values()):.0f}", avg=f"{mean:.0f}") if cores and mean else ""
        # over every core, one hidden in the graph too: the highest reading while the window was open
        peak = max((v for key, _c in self.core_graph.series for t, v in self.history[key]
                    if v is not None and self.last_t - t <= SPAN_S), default=None)
        if text and peak:
            text += " · " + _("Peak {peak} MHz").format(peak=f"{peak:.0f}")
        self.core_info.setText(text)
        ccds = self.sample.get("ccd_temps")
        self.temp_info.setText(" · ".join(
            f"CCD{c[0]} {prefs.temp_number(c[1])}{prefs.temp_unit_symbol()}"
            for c in (ccds if isinstance(ccds, list) else ())
            if isinstance(c, list) and len(c) == 2 and all(type(x) is int for x in c)))
        for graph in self.graphs:
            graph.update()

    def reveal(self):
        if self.isMinimized():
            self.showNormal()
        else:
            self.show()
        self.raise_()
        self.activateWindow()
