"""Painted window backgrounds for the scenic themes: trees, sparks, mountains, grids.

Each scene is drawn once per window size into a pixmap, over the theme's own background colour
or gradient, and sits behind the cards. The drawings are procedural (no image files) and seeded
by the theme name, so a theme looks the same on every start.
"""

import math
import random
import weakref

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import (QBrush, QColor, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap, QPolygonF,
                           QRadialGradient)
from PySide6.QtWidgets import QDialog

from .common import T

# A scene is a window-sized picture (about 7 MB at 1x, four times that on a 2x screen), so only the
# ones in use are kept: the main window's and a dialog or two over it. Dragging a window's edge asks
# for a new size at every step; the sizes left behind are dropped, the ones still painted stay.
_cache: dict[tuple, QPixmap] = {}
_CACHE_LIMIT = 3
# What each window is showing: (key, pixmap). While its edge is dragged the window stretches this
# picture and draws the exact one only when the size has settled.
_shown: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
_SETTLE_MS = 140


def forget() -> None:
    """Drop the kept scenes: nothing is on screen (the window went to the tray)."""
    _cache.clear()
    _shown.clear()


def _c(colour: str, alpha: int) -> QColor:
    c = QColor(colour)
    c.setAlpha(max(0, min(255, int(alpha))))
    return c


def _fade(qp, rect: QRectF, colour: str, top_alpha: int, bottom_alpha: int):
    g = QLinearGradient(rect.topLeft(), rect.bottomLeft())
    g.setColorAt(0, _c(colour, top_alpha))
    g.setColorAt(1, _c(colour, bottom_alpha))
    qp.fillRect(rect, g)


def _glow(qp, cx, cy, r, colour: str, alpha: int):
    g = QRadialGradient(QPointF(cx, cy), r)
    g.setColorAt(0, _c(colour, alpha))
    g.setColorAt(1, _c(colour, 0))
    qp.setPen(Qt.NoPen)
    qp.setBrush(QBrush(g))
    qp.drawEllipse(QPointF(cx, cy), r, r)


def _wave(w, y, amp, length, phase, step=6) -> QPainterPath:
    path = QPainterPath(QPointF(0, y + amp * math.sin(phase)))
    x = step
    while x <= w + step:
        path.lineTo(x, y + amp * math.sin(phase + x / length) + amp * 0.4 * math.sin(phase * 1.7 + x / (length * 0.37)))
        x += step
    return path


def _tree(qp, x, base, height, colour: QColor):
    """A conifer: three stacked triangles and a short trunk."""
    qp.setBrush(colour)
    half = height * 0.26
    for i in range(3):
        top = base - height + i * height * 0.24
        bottom = base - height * 0.12 + (i - 2) * height * 0.2
        spread = half * (0.55 + 0.22 * i)
        qp.drawPolygon(QPolygonF([QPointF(x, top), QPointF(x - spread, bottom), QPointF(x + spread, bottom)]))
    qp.drawRect(QRectF(x - height * 0.03, base - height * 0.14, height * 0.06, height * 0.14))


def _ridge(w, base, height, rng, roughness=0.5) -> QPainterPath:
    """A mountain silhouette by midpoint displacement."""
    pts = [0.0, 0.0]
    spread = 1.0
    for _ in range(6):
        nxt = []
        for a, b in zip(pts, pts[1:]):
            nxt += [a, (a + b) / 2 + rng.uniform(-spread, spread)]
        pts = nxt + [pts[-1]]
        spread *= roughness
    lo, hi = min(pts), max(pts)
    path = QPainterPath(QPointF(0, base))
    for i, v in enumerate(pts):
        path.lineTo(w * i / (len(pts) - 1), base - height * (0.25 + 0.75 * (v - lo) / ((hi - lo) or 1)))
    path.lineTo(w, base)
    path.closeSubpath()
    return path


def _grid(qp, w, h, step, colour: str, minor: int, major: int, every=5):
    for i, x in enumerate(range(0, int(w) + 1, step)):
        qp.setPen(QPen(_c(colour, major if i % every == 0 else minor), 1))
        qp.drawLine(x, 0, x, int(h))
    for i, y in enumerate(range(0, int(h) + 1, step)):
        qp.setPen(QPen(_c(colour, major if i % every == 0 else minor), 1))
        qp.drawLine(0, y, int(w), y)


def _scanlines(qp, w, h, colour: str, alpha: int, gap=3):
    qp.setPen(QPen(_c(colour, alpha), 1))
    for y in range(0, int(h), gap):
        qp.drawLine(0, y, int(w), y)


def _floor_grid(qp, w, h, top, colour: str, alpha: int):
    """A perspective grid from `top` down to the bottom edge."""
    qp.setPen(QPen(_c(colour, alpha), 1))
    cx = w / 2
    for i in range(-12, 13):
        qp.drawLine(QPointF(cx + i * w * 0.03, top), QPointF(cx + i * w * 0.22, h))
    y, gap = top, 3.0
    while y < h:
        qp.drawLine(QPointF(0, y), QPointF(w, y))
        y += gap
        gap *= 1.32


def _sun(qp, cx, cy, r, top: str, bottom: str, alpha: int, slits=True):
    g = QLinearGradient(cx, cy - r, cx, cy + r)
    g.setColorAt(0, _c(top, alpha))
    g.setColorAt(1, _c(bottom, alpha))
    qp.setPen(Qt.NoPen)
    qp.setBrush(QBrush(g))
    path = QPainterPath()
    path.addEllipse(QPointF(cx, cy), r, r)
    if slits:
        cut = QPainterPath()
        for i in range(5):
            y = cy + r * (0.12 + i * 0.19)
            cut.addRect(QRectF(cx - r, y, 2 * r, r * (0.035 + i * 0.022)))
        path = path.subtracted(cut)
    qp.drawPath(path)


def _ribbon(qp, w, y, thickness, amp, phase, colour: str, alpha: int):
    """A soft aurora band: a wavy strip that fades out downwards."""
    top = _wave(w, y, amp, w / 4.2, phase, step=8)
    path = QPainterPath(top)
    path.lineTo(w, y + thickness + amp)
    path.lineTo(0, y + thickness + amp)
    path.closeSubpath()
    g = QLinearGradient(0, y - amp, 0, y + thickness + amp)
    g.setColorAt(0, _c(colour, 0))
    g.setColorAt(0.25, _c(colour, alpha))
    g.setColorAt(1, _c(colour, 0))
    qp.setPen(Qt.NoPen)
    qp.setBrush(QBrush(g))
    qp.drawPath(path)


def _dots(qp, rng, w, h, count, colours, alpha, size, y0=0.0, y1=1.0, square=False, bias=1.0):
    qp.setPen(Qt.NoPen)
    for _ in range(count):
        x = rng.uniform(0, w)
        y = h * (y0 + (y1 - y0) * rng.random() ** bias)
        r = rng.uniform(*size)
        qp.setBrush(_c(rng.choice(colours), rng.uniform(*alpha)))
        if square:
            s = max(2, round(r)) * 2
            qp.drawRect(QRectF(round(x), round(y), s, s))
        else:
            qp.drawEllipse(QPointF(x, y), r, r)


# ---- scenes -------------------------------------------------------------------------------

def pine(qp, w, h, rng, p):
    _fade(qp, QRectF(0, 0, w, h * 0.2), "#b9e0a8", 34, 0)
    qp.setPen(Qt.NoPen)
    for base, lo, hi, alpha, n in ((h * 0.165, 0.07, 0.13, 75, 16), (h * 0.175, 0.045, 0.09, 120, 13)):
        for i in range(n):
            x = w * (i + rng.uniform(0.1, 0.9)) / n
            _tree(qp, x, base, h * rng.uniform(lo, hi), _c("#0d2416", alpha + rng.uniform(-10, 25)))
    for i in range(11):
        x = w * (i + rng.uniform(0.1, 0.9)) / 11
        _tree(qp, x, h + 2, h * rng.uniform(0.04, 0.085), _c("#0b1f13", 120))
    _fade(qp, QRectF(0, h * 0.11, w, h * 0.075), "#9fd08f", 0, 30)


def ember(qp, w, h, rng, p):
    _glow(qp, w * 0.85, h * 1.02, w * 0.75, "#ff5a1f", 95)
    _glow(qp, w * 0.1, h * 1.05, w * 0.5, "#ff8a2a", 45)
    _glow(qp, w * 0.95, 0, w * 0.45, "#ff6a2a", 40)
    warm = ("#ffb347", "#ff7a2a", "#ffd27a", "#ff5a1f")
    _dots(qp, rng, w, h, 150, warm, (40, 230), (0.5, 1.9), y0=0.0, y1=1.0, bias=0.35)
    for _ in range(22):  # a few larger sparks with a halo
        x, y = rng.uniform(0, w), h * (1 - rng.random() ** 2.2 * 0.6)
        _glow(qp, x, y, rng.uniform(4, 9), rng.choice(warm), rng.uniform(60, 130))


def mountain_dusk(qp, w, h, rng, p):
    band = h * 0.2
    g = QLinearGradient(0, 0, 0, band)
    for pos, colour, alpha in ((0, "#3b2a6b", 220), (0.45, "#b0507a", 200), (0.75, "#f08a5d", 190), (1, "#f6b26b", 0)):
        g.setColorAt(pos, _c(colour, alpha))
    qp.fillRect(QRectF(0, 0, w, band), g)
    _sun(qp, w * 0.72, band * 0.74, w * 0.07, "#ffe2a8", "#ffb070", 200, slits=False)
    qp.setPen(Qt.NoPen)
    for base, height, colour, alpha in ((band * 0.92, band * 0.5, "#5b3b78", 200), (band * 1.0, band * 0.42, "#35285a", 235),
                                        (band * 1.08, band * 0.3, p["win"], 255)):
        qp.setBrush(_c(colour, alpha))
        qp.drawPath(_ridge(w, base, height, rng))
    _fade(qp, QRectF(0, band * 1.02, w, band * 0.25), p["win"], 255, 0)
    qp.setBrush(_c("#241c45", 200))
    qp.drawPath(_ridge(w, h + 2, h * 0.05, rng))


def north_wind(qp, w, h, rng, p):
    for i in range(26):
        y = h * rng.uniform(-0.02, 1.02)
        qp.setPen(QPen(_c("#bfe9ff", rng.uniform(14, 52)), rng.uniform(0.8, 2.2)))
        qp.drawPath(_wave(w, y, h * rng.uniform(0.008, 0.03), w / rng.uniform(1.6, 4.5), rng.uniform(0, 6.3)))
    _glow(qp, w * 0.15, h * 0.05, w * 0.6, "#8fd3ff", 40)


def glacier(qp, w, h, rng, p):
    qp.setPen(Qt.NoPen)
    for _ in range(16):
        cx, cy = rng.uniform(0, w), rng.uniform(0, h)
        size = w * rng.uniform(0.18, 0.5)
        pts = [QPointF(cx + size * math.cos(a), cy + size * math.sin(a))
               for a in sorted(rng.uniform(0, 6.283) for _ in range(3))]
        qp.setBrush(_c(rng.choice(("#ffffff", "#9fe3ff", "#0a2a4a")), rng.uniform(8, 26)))
        qp.drawPolygon(QPolygonF(pts))
    for _ in range(9):
        x = rng.uniform(-w * 0.3, w)
        qp.setPen(QPen(_c("#dff6ff", rng.uniform(18, 46)), rng.uniform(1, 2.5)))
        qp.drawLine(QPointF(x, 0), QPointF(x + h * 0.45, h))


def snowstorm(qp, w, h, rng, p):
    _dots(qp, rng, w, h, 110, ("#ffffff",), (150, 255), (1.0, 3.2))
    _dots(qp, rng, w, h, 150, ("#7f9cc4", "#9db4d6"), (45, 120), (0.7, 2.4))
    _fade(qp, QRectF(0, h * 0.86, w, h * 0.14), "#ffffff", 0, 150)


def polar_night(qp, w, h, rng, p):
    _ribbon(qp, w, h * 0.02, h * 0.14, h * 0.025, 0.6, "#46e6a6", 75)
    _ribbon(qp, w, h * 0.06, h * 0.1, h * 0.02, 2.4, "#6aa8ff", 55)
    _dots(qp, rng, w, h, 170, ("#ffffff", "#cfe3ff"), (40, 220), (0.4, 1.3))
    qp.setPen(Qt.NoPen)
    qp.setBrush(_c("#050b18", 210))
    qp.drawPath(_ridge(w, h + 2, h * 0.045, rng))


def northern_sea(qp, w, h, rng, p):
    for i in range(18):
        y = h * (0.72 + 0.3 * i / 18)
        qp.setPen(QPen(_c("#7fe3d4", 22 + i * 4), 1.2 + i * 0.06))
        qp.drawPath(_wave(w, y, h * (0.004 + i * 0.0007), w / (5 - i * 0.12), i * 0.9 + rng.uniform(0, 1)))
    for i in range(7):
        qp.setPen(QPen(_c("#a8f0e4", 24), 1))
        qp.drawPath(_wave(w, h * (0.03 + i * 0.022), h * 0.006, w / 3.2, i * 1.3))
    _glow(qp, w * 0.8, h * 0.02, w * 0.5, "#9af0df", 38)


def aurora(qp, w, h, rng, p):
    _ribbon(qp, w, h * 0.0, h * 0.2, h * 0.03, 0.3, "#3ff2b0", 95)
    _ribbon(qp, w, h * 0.05, h * 0.16, h * 0.035, 1.9, "#8b6bff", 80)
    _ribbon(qp, w, h * 0.82, h * 0.2, h * 0.03, 4.0, "#2bd6c0", 60)
    _dots(qp, rng, w, h, 90, ("#ffffff",), (30, 170), (0.4, 1.2))


def synthwave(qp, w, h, rng, p):
    qp.save()
    qp.setClipRect(QRectF(0, 0, w, h * 0.86))  # a half sun on the horizon, clear of the header
    _sun(qp, w * 0.5, h * 0.86, w * 0.2, "#ffd84a", "#ff3d8a", 150, slits=False)
    qp.restore()
    _fade(qp, QRectF(0, h * 0.8, w, h * 0.2), "#ff2fa0", 0, 70)
    _floor_grid(qp, w, h, h * 0.86, "#ff4fc3", 150)
    _dots(qp, rng, w, h * 0.3, 40, ("#ffffff", "#ffc6f0"), (40, 180), (0.4, 1.1))


def vaporwave(qp, w, h, rng, p):
    qp.save()
    qp.setClipRect(QRectF(0, 0, w, h * 0.88))
    _sun(qp, w * 0.5, h * 0.88, w * 0.18, "#ff9ad5", "#ffd9a0", 130, slits=False)
    qp.restore()
    _glow(qp, w * 0.1, h * 0.35, w * 0.6, "#7fe7ff", 70)
    _glow(qp, w * 0.9, h * 0.7, w * 0.6, "#ff9be0", 70)
    _floor_grid(qp, w, h, h * 0.88, "#b05cff", 95)


def blueprint(qp, w, h, rng, p):
    _grid(qp, w, h, 12, "#ffffff", 16, 44)
    qp.setPen(QPen(_c("#ffffff", 70), 1))
    qp.setBrush(Qt.NoBrush)
    qp.drawEllipse(QPointF(w * 0.86, h * 0.055), w * 0.09, w * 0.09)
    qp.drawEllipse(QPointF(w * 0.86, h * 0.055), w * 0.05, w * 0.05)
    qp.drawLine(QPointF(w * 0.72, h * 0.055), QPointF(w, h * 0.055))
    qp.drawLine(QPointF(w * 0.86, 0), QPointF(w * 0.86, h * 0.13))


def hud(qp, w, h, rng, p):
    _grid(qp, w, h, 24, "#35e0e8", 12, 26, every=4)
    qp.setPen(QPen(_c("#35e0e8", 150), 2))
    m, arm = 6, w * 0.07
    for x, y, dx, dy in ((m, m, 1, 1), (w - m, m, -1, 1), (m, h - m, 1, -1), (w - m, h - m, -1, -1)):
        qp.drawLine(QPointF(x, y), QPointF(x + dx * arm, y))
        qp.drawLine(QPointF(x, y), QPointF(x, y + dy * arm))
    _scanlines(qp, w, h, "#000000", 28, gap=4)


def terminal(qp, w, h, rng, p):
    _scanlines(qp, w, h, "#3dff7a", 16, gap=3)
    _glow(qp, w / 2, h / 2, max(w, h) * 0.75, "#1aff66", 26)
    _fade(qp, QRectF(0, 0, w, h * 0.12), "#000000", 110, 0)
    _fade(qp, QRectF(0, h * 0.88, w, h * 0.12), "#000000", 0, 110)


def cyberpunk(qp, w, h, rng, p):
    _glow(qp, w, 0, w * 0.7, "#ff2bd1", 70)
    _glow(qp, 0, h, w * 0.7, "#19e6ff", 55)
    for i in range(7):
        x = w * (0.45 + i * 0.09)
        qp.setPen(QPen(_c("#ff2bd1" if i % 2 else "#19e6ff", 120 - i * 8), 1.5))
        qp.drawLine(QPointF(x, 0), QPointF(x + h * 0.09, h * 0.09))
    _floor_grid(qp, w, h, h * 0.9, "#19e6ff", 70)
    _scanlines(qp, w, h, "#000000", 30, gap=4)


def comic(qp, w, h, rng, p):
    qp.setPen(Qt.NoPen)
    step = 9
    for corner_x, corner_y, colour in ((0, 0, "#e53935"), (w, h, "#fff176")):
        reach = w * 0.75
        for gx in range(0, int(w) + step, step):
            for gy in range(0, int(h) + step, step):
                d = math.hypot(gx - corner_x, gy - corner_y)
                if d < reach:
                    r = 3.3 * (1 - d / reach)
                    qp.setBrush(_c(colour, 85))
                    qp.drawEllipse(QPointF(gx + (step / 2 if (gy // step) % 2 else 0), gy), r, r)


def holographic(qp, w, h, rng, p):
    g = QLinearGradient(0, 0, w, h)
    stops = ("#ff6ad5", "#7afcff", "#fff27a", "#a77bff", "#6affb0", "#ff6ad5", "#7afcff")
    for i, colour in enumerate(stops):
        g.setColorAt(i / (len(stops) - 1), _c(colour, 62))
    qp.fillRect(QRectF(0, 0, w, h), g)
    for _ in range(7):
        x = rng.uniform(-w * 0.4, w)
        qp.setPen(QPen(_c("#ffffff", rng.uniform(16, 44)), rng.uniform(6, 26)))
        qp.drawLine(QPointF(x, 0), QPointF(x + h * 0.5, h))


def mesh(qp, w, h, rng, p):
    for cx, cy, r, colour, alpha in ((0.05, 0.1, 0.8, "#b31cff", 120), (0.95, 0.05, 0.7, "#ff5a1f", 120),
                                     (0.9, 0.95, 0.8, "#ff2b88", 100), (0.05, 0.95, 0.7, "#2b6bff", 110)):
        _glow(qp, w * cx, h * cy, w * r, colour, alpha)


def glass(qp, w, h, rng, p):
    for cx, cy, r, colour, alpha in ((0.2, 0.15, 0.5, "#ffffff", 46), (0.85, 0.4, 0.55, "#ff9bd8", 70),
                                     (0.2, 0.85, 0.6, "#7fb6ff", 70)):
        _glow(qp, w * cx, h * cy, w * r, colour, alpha)


def rgb_edge(qp, w, h, rng, p):
    rainbow = ("#ff2d55", "#ff9500", "#ffe600", "#34ff7a", "#19c8ff", "#8b5bff", "#ff2dc8")
    for y0, sign in ((h, -1), (0, 1)):
        g = QLinearGradient(0, 0, w, 0)
        for i, colour in enumerate(rainbow):
            g.setColorAt(i / (len(rainbow) - 1), QColor(colour))
        qp.fillRect(QRectF(0, y0 - 3 if sign < 0 else y0, w, 3), g)
        for i, colour in enumerate(rainbow):
            _glow(qp, w * i / (len(rainbow) - 1), y0, w * 0.26, colour, 58)


def racing(qp, w, h, rng, p):
    qp.setPen(Qt.NoPen)
    for offset, width, alpha in ((0.5, 0.05, 75), (0.575, 0.018, 55)):
        x = w * offset
        qp.setBrush(_c(p["blue"], alpha))
        qp.drawPolygon(QPolygonF([QPointF(x, 0), QPointF(x + w * width, 0),
                                  QPointF(x + w * width - h * 0.05, h * 0.05), QPointF(x - h * 0.05, h * 0.05)]))
    cell = 9
    for row in range(2):
        for col in range(int(w // cell) + 1):
            if (row + col) % 2:
                qp.setBrush(_c("#ffffff", 46))
                qp.drawRect(QRectF(col * cell, h - (2 - row) * cell, cell, cell))


def carbon(qp, w, h, rng, p):
    cell = 8
    for gy in range(0, int(h) + cell, cell):
        for gx in range(0, int(w) + cell, cell):
            even = ((gx // cell) + (gy // cell)) % 2 == 0
            g = QLinearGradient(gx, gy, gx + (cell if even else 0), gy + (0 if even else cell))
            g.setColorAt(0, _c("#ffffff", 20))
            g.setColorAt(1, _c("#000000", 46))
            qp.fillRect(QRectF(gx, gy, cell, cell), g)
    _glow(qp, w, 0, w * 0.6, p["blue"], 46)


def chalkboard(qp, w, h, rng, p):
    for _ in range(140):
        x, y = rng.uniform(0, w), rng.uniform(0, h)
        length, angle = rng.uniform(20, 120), rng.uniform(-0.25, 0.25)
        qp.setPen(QPen(_c("#ffffff", rng.uniform(5, 16)), rng.uniform(2, 9), Qt.SolidLine, Qt.RoundCap))
        qp.drawLine(QPointF(x, y), QPointF(x + length * math.cos(angle), y + length * math.sin(angle)))
    _dots(qp, rng, w, h, 260, ("#ffffff",), (14, 60), (0.4, 1.1))


def pixel(qp, w, h, rng, p):
    _dots(qp, rng, w, h, 70, ("#ffe600", "#ffffff", "#5ad1ff"), (70, 210), (1.0, 2.0), square=True)
    qp.setPen(Qt.NoPen)
    step = 6
    heights = []
    level = 3
    for _ in range(int(w // step) + 2):
        level = max(1, min(8, level + rng.choice((-1, 0, 0, 1))))
        heights.append(level)
    qp.setBrush(_c("#1b2a6b", 220))
    for i, level in enumerate(heights):
        qp.drawRect(QRectF(i * step, h - level * step, step, level * step))


def rog(qp, w, h, rng, p):
    _glow(qp, w, 0, w * 0.75, "#ff1f3d", 60)
    for i in range(9):
        x = w * (0.5 + i * 0.065)
        qp.setPen(QPen(_c("#ff2a45", 105 - i * 8), 2))
        qp.drawLine(QPointF(x + h * 0.1, 0), QPointF(x, h * 0.1))
    for i in range(6):
        x = w * (0.02 + i * 0.05)
        qp.setPen(QPen(_c("#ff2a45", 70 - i * 8), 2))
        qp.drawLine(QPointF(x + h * 0.06, h * 0.94), QPointF(x, h))


def tuf(qp, w, h, rng, p):
    qp.setPen(Qt.NoPen)
    stripe = 12
    band = h * 0.016
    for y in (0, h - band):
        x = -band
        while x < w:
            qp.setBrush(_c("#ffb000", 120))
            qp.drawPolygon(QPolygonF([QPointF(x, y + band), QPointF(x + stripe, y + band),
                                      QPointF(x + stripe + band, y), QPointF(x + band, y)]))
            x += stripe * 2
    _glow(qp, w, 0, w * 0.6, "#ffb000", 34)


SCENES = {
    "pine": pine, "ember": ember, "mountain-dusk": mountain_dusk, "north-wind": north_wind, "glacier": glacier,
    "snowstorm": snowstorm, "polar-night": polar_night, "northern-sea": northern_sea, "aurora": aurora,
    "synthwave": synthwave, "vaporwave": vaporwave, "blueprint": blueprint, "hud": hud, "terminal": terminal,
    "cyberpunk": cyberpunk, "comic": comic, "holographic": holographic, "mesh": mesh, "glass": glass,
    "rgb-edge": rgb_edge, "racing": racing, "carbon": carbon, "chalkboard": chalkboard, "pixel": pixel,
    "rog": rog, "tuf": tuf,
}


def render(name: str, w: int, h: int, dpr: float = 1.0, palette: dict | None = None) -> QPixmap | None:
    """The scene of the named theme as a transparent pixmap, or None when the theme has none.

    With `palette` the scene is drawn in that theme's colours (not the one in use) and is not kept."""
    draw = SCENES.get(name)
    if draw is None or w <= 0 or h <= 0:
        return None
    key = (name, w, h, dpr)
    pm = _cache.pop(key, None) if palette is None else None
    if pm is None:
        pm = QPixmap(round(w * dpr), round(h * dpr))
        pm.setDevicePixelRatio(dpr)
        pm.fill(Qt.transparent)
        qp = QPainter(pm)
        qp.setRenderHint(QPainter.Antialiasing)
        draw(qp, float(w), float(h), random.Random(name), T if palette is None else palette)
        qp.end()
        if palette is not None:
            return pm
        while len(_cache) >= _CACHE_LIMIT:
            _cache.pop(next(iter(_cache)))
    _cache[key] = pm  # last in the dict: the one used longest ago goes first
    return pm


def paint_scene(widget) -> None:
    """Call from a root window's paintEvent: draws the scene of the theme in use over the background."""
    name = T.get("name", "")
    if name not in SCENES or widget.width() <= 0 or widget.height() <= 0:
        _shown.pop(widget, None)
        return
    key = (name, widget.width(), widget.height(), widget.devicePixelRatioF())
    held = _shown.get(widget)
    stretch = False
    if held is None or held[0] != key:
        same_picture = held is not None and (held[0][0], held[0][3]) == (key[0], key[3])
        if same_picture and not getattr(widget, "_scene_due", False):
            timer = getattr(widget, "_scene_timer", None)
            if timer is None:
                timer = widget._scene_timer = QTimer(widget)
                timer.setSingleShot(True)
                timer.setInterval(_SETTLE_MS)

                def settle(w=widget):
                    w._scene_due = True
                    w.update()
                timer.timeout.connect(settle)
            timer.start()
            stretch = True
        else:
            widget._scene_due = False
            held = _shown[widget] = (key, render(*key))
    qp = QPainter(widget)
    if stretch:
        qp.setRenderHint(QPainter.SmoothPixmapTransform)
        qp.drawPixmap(QRectF(widget.rect()), held[1], QRectF(held[1].rect()))
    else:
        qp.drawPixmap(0, 0, held[1])
    qp.end()


class SceneDialog(QDialog):
    """A dialog window that carries the theme's scene, like the main window."""

    def paintEvent(self, event):
        super().paintEvent(event)
        paint_scene(self)
