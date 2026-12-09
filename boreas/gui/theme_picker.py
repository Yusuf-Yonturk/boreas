"""The theme picker window: every theme as a small painted preview, applied on click."""

import re

from PySide6.QtCore import QRectF, QSize, Qt
from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPainterPath, QPen, QRadialGradient
from PySide6.QtWidgets import QAbstractButton, QButtonGroup, QDialog, QGridLayout, QLabel, QVBoxLayout, QWidget

from ..i18n import _
from .common import T, bus, u, uv
from .scenes import SceneDialog, render
from .themes import DARK, GROUPS, LIGHT, THEMES, palette_for
from .widgets import scroll_page

COLUMNS = 4
_STOP = re.compile(r"stop:\s*([\d.]+)\s+(#[0-9a-fA-F]{3,8})")
_RADIAL = re.compile(r"cx:\s*([\d.]+),\s*cy:\s*([\d.]+),\s*radius:\s*([\d.]+)")
_LINE = re.compile(r"x1:\s*([\d.]+),\s*y1:\s*([\d.]+),\s*x2:\s*([\d.]+),\s*y2:\s*([\d.]+)")


def _color(value: str) -> QColor:
    """QColor from a palette value; also reads the rgba(r,g,b,a) form the stylesheet uses."""
    m = re.fullmatch(r"rgba\((\d+),\s*(\d+),\s*(\d+),\s*([\d.]+)\)", value.strip())
    if m:
        c = QColor(int(m[1]), int(m[2]), int(m[3]))
        c.setAlphaF(min(1.0, float(m[4])))
        return c
    return QColor(value)


class ThemeTile(QAbstractButton):
    """One theme: its background, a card, a mode switch and a slider, drawn in the theme's own colours."""

    def __init__(self, theme_id: str, name: str, palette: dict):
        super().__init__()
        self.theme_id = theme_id
        self.palette_ = palette
        self.setText(name)
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedSize(u(166), uv(124))
        self.setToolTip(name)
        self._scene = None  # the theme's painted background, drawn small on first paint

    def sizeHint(self) -> QSize:
        return self.size()

    def _background(self, rect: QRectF):
        bg = self.palette_.get("_bg", self.palette_["win"])
        stops = _STOP.findall(bg)
        if not stops:
            return _color(self.palette_["win"])
        if radial := _RADIAL.search(bg):
            cx, cy, radius = (float(v) for v in radial.groups())
            grad = QRadialGradient(rect.left() + cx * rect.width(), rect.top() + cy * rect.height(),
                                   radius * max(rect.width(), rect.height()))
        else:
            line = _LINE.search(bg)
            x1, y1, x2, y2 = (float(v) for v in line.groups()) if line else (0.0, 0.0, 1.0, 1.0)
            grad = QLinearGradient(rect.left() + x1 * rect.width(), rect.top() + y1 * rect.height(),
                                   rect.left() + x2 * rect.width(), rect.top() + y2 * rect.height())
        for pos, colour in stops:
            grad.setColorAt(min(1.0, float(pos)), QColor(colour))
        return grad

    def paintEvent(self, _event):
        p = self.palette_
        shape = p.get("_shape", {})
        k = float(shape.get("radius", 1.0))
        qp = QPainter(self)
        qp.setRenderHint(QPainter.Antialiasing)
        m = u(4)
        outer = QRectF(self.rect()).adjusted(m, m, -m, -m)
        r = u(10) * min(k, 1.6)

        qp.setPen(QPen(_color(T["border"]), 1))
        qp.setBrush(self._background(outer))
        qp.drawRoundedRect(outer, r, r)
        if self._scene is None:
            # drawn at window width so it looks like the real thing, kept at the tile's own size
            full = render(self.theme_id, 570, round(570 * outer.height() / outer.width()), 1.0, p)
            dpr = self.devicePixelRatioF()
            self._scene = False
            if full is not None:
                self._scene = full.scaled(round(outer.width() * dpr), round(outer.height() * dpr),
                                          Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
        if self._scene:
            qp.save()
            clip = QPainterPath()
            clip.addRoundedRect(outer, r, r)
            qp.setClipPath(clip)
            qp.setRenderHint(QPainter.SmoothPixmapTransform)
            qp.drawPixmap(outer, self._scene, QRectF(self._scene.rect()))
            qp.restore()

        # card
        card = outer.adjusted(u(8), uv(9), -u(8), -uv(9))
        cr = u(7) * min(k, 1.6)
        qp.setPen(QPen(_color(p["border"]), max(1, int(shape.get("border", 1)))))
        card_colour = _color(p["card"])
        if (alpha := shape.get("card_alpha")) is not None:
            card_colour.setAlphaF(alpha)
        qp.setBrush(card_colour)
        qp.drawRoundedRect(card, cr, cr)

        # name, in the theme's own text colour
        f = self.font()
        f.setBold(True)
        f.setPixelSize(max(10, u(12)))
        qp.setFont(f)
        qp.setPen(_color(p["text"]))
        text_rect = card.adjusted(u(8), uv(7), -u(6), 0)
        text_rect.setHeight(uv(20))
        name = qp.fontMetrics().elidedText(self.text(), Qt.ElideRight, int(text_rect.width()))
        qp.drawText(text_rect, Qt.AlignLeft | Qt.AlignVCenter, name)

        # mode switch: three segments, the middle one on
        seg = QRectF(card.left() + u(9), text_rect.bottom() + uv(8), card.width() - u(18), uv(20))
        sr = u(5) * min(k, 1.6)
        qp.setPen(QPen(_color(p["segBorder"]), 1))
        qp.setBrush(_color(p["seg"]))
        qp.drawRoundedRect(seg, sr, sr)
        third = seg.width() / 3
        on = QRectF(seg.left() + third, seg.top() + 2, third, seg.height() - 4)
        qp.setPen(Qt.NoPen)
        qp.setBrush(_color(p["segOn"]))
        qp.drawRoundedRect(on, max(0.0, sr - 1), max(0.0, sr - 1))
        qp.setBrush(_color(p["segText"]))
        for i in (0, 2):
            bar = QRectF(seg.left() + i * third + third * 0.28, seg.center().y() - 1.5, third * 0.44, 3)
            qp.drawRoundedRect(bar, 1.5, 1.5)
        qp.setBrush(_color(p["segOnText"]))
        qp.drawRoundedRect(QRectF(on.left() + on.width() * 0.28, on.center().y() - 1.5, on.width() * 0.44, 3),
                           1.5, 1.5)

        # slider
        y = seg.bottom() + uv(15)
        left, right = card.left() + u(9), card.right() - u(9)
        knob = left + (right - left) * 0.62
        qp.setPen(QPen(_color(p["track"]), 3, Qt.SolidLine, Qt.RoundCap))
        qp.drawLine(int(knob), int(y), int(right), int(y))
        qp.setPen(QPen(_color(p["fill"]), 3, Qt.SolidLine, Qt.RoundCap))
        qp.drawLine(int(left), int(y), int(knob), int(y))
        qp.setPen(QPen(_color(p["handleBorder"]), 1))
        qp.setBrush(_color(p["handle"]))
        hr = u(5)
        if k < 0.4:
            qp.drawRect(QRectF(knob - hr, y - hr, 2 * hr, 2 * hr))
        else:
            qp.drawEllipse(QRectF(knob - hr, y - hr, 2 * hr, 2 * hr))

        # selection / hover / focus ring, in the colours of the theme in use
        if self.isChecked() or self.underMouse() or self.hasFocus():
            ring = _color(T["blue"] if self.isChecked() else T["dim"])
            qp.setPen(QPen(ring, 3 if self.isChecked() else 1.5))
            qp.setBrush(Qt.NoBrush)
            inset = 1.5
            qp.drawRoundedRect(QRectF(self.rect()).adjusted(inset, inset, -inset, -inset), r + m - inset, r + m - inset)
        qp.end()

    def enterEvent(self, event):
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.update()
        super().leaveEvent(event)


class ThemePicker(SceneDialog):
    """A separate window with every theme; a click applies and saves it at once."""

    def __init__(self, main):
        super().__init__(None, Qt.Window)
        self.main = main
        self.setObjectName("root")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setWindowIcon(main.windowIcon())
        self.setWindowTitle(_("Themes"))
        self.setModal(False)

        self.group = QButtonGroup(self)
        self.group.setExclusive(True)
        self.tiles: dict[str, ThemeTile] = {}

        content = QWidget()
        body = QVBoxLayout(content)
        body.setContentsMargins(u(20), uv(16), u(20), uv(20))
        body.setSpacing(uv(8))
        titles = {"dark": _("Dark themes"), "light": _("Light themes"), "color": _("Colorful themes")}
        builtin = {"dark": ("dark", _("Dark"), {**DARK, "_shape": {}, "_bg": DARK["win"]}),
                   "light": ("light", _("Light"), {**LIGHT, "_shape": {}, "_bg": LIGHT["win"]})}
        for group in GROUPS:
            heading = QLabel(titles[group])
            heading.setObjectName("h2")
            body.addWidget(heading)
            grid = QGridLayout()
            grid.setContentsMargins(0, 0, 0, uv(10))
            grid.setSpacing(u(6))
            entries = [builtin[group]] if group in builtin else []
            entries += [(tid, spec["name"], palette_for(tid)) for tid, spec in THEMES.items()
                        if spec["group"] == group]
            for i, (theme_id, name, palette) in enumerate(entries):
                tile = ThemeTile(theme_id, name, palette)
                tile.clicked.connect(lambda _checked=False, t=theme_id: self.main._set_theme(t))
                self.group.addButton(tile)
                self.tiles[theme_id] = tile
                grid.addWidget(tile, i // COLUMNS, i % COLUMNS)
            grid.setColumnStretch(COLUMNS, 1)
            body.addLayout(grid)
        body.addStretch(1)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.scroll = scroll_page(content)
        outer.addWidget(self.scroll)
        self.resize(COLUMNS * (u(166) + u(6)) + u(40) + u(14), uv(640))
        bus.changed.connect(self.sync)
        self.sync()

    def sync(self):
        """Mark the tile of the theme in use; none when the choice is Auto."""
        current = self.main._theme_pref()
        self.group.setExclusive(False)
        for theme_id, tile in self.tiles.items():
            tile.setChecked(theme_id == current)
            tile.update()
        self.group.setExclusive(True)

    def reveal(self):
        self.sync()
        self.show()
        self.raise_()
        self.activateWindow()
        tile = self.tiles.get(self.main._theme_pref())
        if tile is not None:
            self.scroll.ensureWidgetVisible(tile)
