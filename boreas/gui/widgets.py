"""Shared widgets from the design: switch, segmented button, card, row, slider row."""

from __future__ import annotations

import html

from PySide6.QtCore import QByteArray, QEvent, QPoint, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (QAbstractButton, QApplication, QButtonGroup, QFrame, QHBoxLayout, QLabel,
                               QLayout, QLineEdit, QPushButton, QScrollArea, QSizePolicy, QSlider, QStyle, QToolTip,
                               QVBoxLayout, QWidget)

from .. import prefs
from ..i18n import _
from .common import T, bus, u, uv


class Switch(QAbstractButton):
    """The on/off switch from the design. Checkable like QCheckBox; clicked/toggled signals work."""

    def __init__(self, w: int = 56, h: int = 30, parent=None):
        super().__init__(parent)
        self.setCheckable(True)
        self.setFixedSize(u(w), u(h))
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.StrongFocus)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w, h = self.width(), self.height()
        col = QColor(T["blue"] if self.isChecked() else T["swOff"])
        if not self.isEnabled():
            col.setAlphaF(0.45)
        p.setPen(Qt.NoPen)
        p.setBrush(col)
        p.drawRoundedRect(QRectF(0, 0, w, h), h / 2, h / 2)
        m = max(2, round(h * 0.1))
        d = h - 2 * m
        on_right = self.isChecked() != (self.layoutDirection() == Qt.RightToLeft)  # mirrored in RTL
        x = w - m - d if on_right else m
        p.setBrush(QColor(T["knob"]))
        p.drawEllipse(QRectF(x, m, d, d))
        if self.hasFocus():
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(QColor(T["fill"]), 1.5))
            p.drawRoundedRect(QRectF(0.75, 0.75, w - 1.5, h - 1.5), h / 2, h / 2)


class CheckDot(QWidget):
    """Check mark in a circle, for the status row."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(u(20), u(20))

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.scale(self.width() / 20, self.height() / 20)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(T["checkBg"]))
        p.drawEllipse(QRectF(1, 1, 18, 18))
        path = QPainterPath()
        path.moveTo(6.2, 10.3)
        path.lineTo(8.7, 12.8)
        path.lineTo(13.7, 7.4)
        pen = QPen(QColor(T["onAccent"]), 1.7)
        pen.setCapStyle(Qt.RoundCap)
        pen.setJoinStyle(Qt.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.NoBrush)
        p.drawPath(path)


class FlowLayout(QLayout):
    """Layout that wraps items that do not fit onto the next line (Qt FlowLayout example)."""

    def __init__(self, parent=None, margin: int = 0, hspacing: int = 6, vspacing: int = 6):
        super().__init__(parent)
        self._items: list = []
        self._h, self._v = hspacing, vspacing
        self.setContentsMargins(margin, margin, margin, margin)

    def addItem(self, item):
        self._items.append(item)

    def count(self):
        return len(self._items)

    def itemAt(self, i):
        return self._items[i] if 0 <= i < len(self._items) else None

    def takeAt(self, i):
        return self._items.pop(i) if 0 <= i < len(self._items) else None

    def expandingDirections(self):
        return Qt.Orientation(0)

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, w):
        return self._do(QRect(0, 0, w, 0), True)

    def setGeometry(self, rect):
        super().setGeometry(rect)
        self._do(rect, False)

    def sizeHint(self):
        return self.minimumSize()

    def minimumSize(self):
        size = QSize()
        for it in self._items:
            size = size.expandedTo(it.minimumSize())
        m = self.contentsMargins()
        return size + QSize(m.left() + m.right(), m.top() + m.bottom())

    def _do(self, rect, test):
        m = self.contentsMargins()
        eff = rect.adjusted(m.left(), m.top(), -m.right(), -m.bottom())
        x, y, line_h = eff.x(), eff.y(), 0
        parent = self.parentWidget()
        direction = parent.layoutDirection() if parent is not None else QApplication.layoutDirection()
        for it in self._items:
            sz = it.sizeHint()
            if x + sz.width() > eff.right() + 1 and line_h > 0:
                x, y, line_h = eff.x(), y + line_h + self._v, 0
            if not test:
                # right-to-left languages fill each line from the right edge
                it.setGeometry(QStyle.visualRect(direction, eff, QRect(QPoint(x, y), sz)))
            x += sz.width() + self._h
            line_h = max(line_h, sz.height())
        return y + line_h - rect.y() + m.bottom()


class Segmented(QFrame):
    """Segmented button (Silent | Balanced | Turbo). The choice is marked from outside with set_checked."""

    def __init__(self, on_click=None, width: int = 340, flow: bool = False, parent=None):
        width = u(width) if width else 0
        super().__init__(parent)
        self.setObjectName("seg")
        self.on_click = on_click
        self.flow = flow
        self.group = QButtonGroup(self)
        self.group.setExclusive(False)
        if flow:
            FlowLayout(self, margin=2, hspacing=2, vspacing=2)
        else:
            lay = QHBoxLayout(self)
            lay.setContentsMargins(2, 2, 2, 2)
            lay.setSpacing(0)
        if width:
            self.setFixedWidth(width)

    def add(self, key, label: str, stretch: int = 1) -> QPushButton:
        b = QPushButton(label)
        b.setCheckable(True)
        b.setCursor(Qt.PointingHandCursor)
        b.setProperty("key", key)
        b.setFixedHeight(uv(34))
        b.clicked.connect(lambda _=False, k=key: self._clicked(k))
        self.group.addButton(b)
        if self.flow:
            b.setSizePolicy(QSizePolicy.Minimum, QSizePolicy.Fixed)
            self.layout().addWidget(b)
        elif stretch == 0:
            b.setSizePolicy(QSizePolicy.MinimumExpanding, QSizePolicy.Fixed)
            self.layout().addWidget(b)
        else:
            b.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)  # width comes only from the stretch factor
            self.layout().addWidget(b, stretch)
        return b

    def buttons(self):
        return self.group.buttons()

    def clear(self):
        for b in list(self.group.buttons()):
            self.group.removeButton(b)
            self.layout().removeWidget(b)
            b.deleteLater()

    def _clicked(self, key):
        # the group is not exclusive (nothing may be selected); make the clicked one the only one right away,
        # otherwise the old choice stays checked with it until the service replies
        self.set_checked(key)
        if self.on_click:
            self.on_click(key)

    def set_checked(self, key):
        for b in self.group.buttons():
            b.setChecked(b.property("key") == key)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        if self.flow:  # wrapped rows should add to the height (HBox does not pass heightForWidth on)
            h = self.layout().heightForWidth(self.width())
            if h > 0 and h != self.minimumHeight():
                self.setMinimumHeight(h)


class LinkButton(QPushButton):
    """A flat button that reads as a link; its colour follows the theme."""

    def __init__(self, text: str, parent=None):
        super().__init__(text, parent)
        self.setObjectName("link")
        self.setFlat(True)
        self.setCursor(Qt.PointingHandCursor)
        bus.changed.connect(self.restyle)
        self.restyle()

    def restyle(self):
        self.setStyleSheet(f"QPushButton#link {{ background:transparent; border:none; padding:0; "
                           f"color:{T['link']}; text-align:left; }}")


def link_button(text: str) -> QPushButton:
    return LinkButton(text)


def hline() -> QFrame:
    f = QFrame()
    f.setObjectName("hline")
    f.setFixedHeight(1)
    return f


def card(title: str) -> tuple[QFrame, QVBoxLayout, QLabel]:
    """Card with a header row (title left, info right) and dividers. (card, layout, info label)"""
    frame = QFrame()
    frame.setObjectName("card")
    lay = QVBoxLayout(frame)
    lay.setContentsMargins(u(20), uv(16), u(20), uv(6))
    lay.setSpacing(0)
    head = QWidget()
    h = QHBoxLayout(head)
    h.setContentsMargins(0, 0, 0, uv(12))
    t = QLabel(title)
    t.setObjectName("h2")
    info = QLabel()
    info.setObjectName("dim")
    info.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
    # with long translations the info text must not widen the card; it fits the space left
    info.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
    info.setMinimumWidth(u(40))
    h.addWidget(t)
    h.addWidget(info, 1)
    lay.addWidget(head)
    lay.addWidget(hline())
    return frame, lay, info


def row(label, control=None, height: int = 58, info: str = "") -> QWidget:
    """Label on the left, control on the right. label can be a str or a QWidget; info adds an info icon."""
    w = QWidget()
    w.setFixedHeight(uv(height))
    h = QHBoxLayout(w)
    h.setContentsMargins(0, 0, 0, 0)
    h.setSpacing(u(12))
    if isinstance(label, str):
        label = QLabel(label)
        label.setWordWrap(True)  # a long translation wraps to two lines instead of pushing the control out of the window
    if info:
        label = with_info(label, info)
        w.info = label.info
    h.addWidget(label, 1)
    if control is not None:
        if isinstance(control, QWidget):
            h.addWidget(control, 0, Qt.AlignVCenter)  # do not stretch over the row and touch the dividers
        else:
            h.addLayout(control)
    return w


def set_info(icon: QLabel, text: str) -> None:
    """Tooltip text for an info icon; paragraphs are separated by a blank line. Rich text, so it wraps."""
    icon.setToolTip("".join(f"<p>{html.escape(t)}</p>" for t in text.split("\n\n")))


class InfoIcon(QLabel):
    """Shows its tooltip as soon as the pointer enters it, and on a click: no hover delay."""

    def _show_tip(self):
        if self.toolTip():
            # below the icon; stays while the pointer is on the icon
            QToolTip.showText(self.mapToGlobal(QPoint(0, self.height() + 2)), self.toolTip(), self, self.rect(), 60000)

    def enterEvent(self, e):
        self._show_tip()
        super().enterEvent(e)

    def mousePressEvent(self, e):
        self._show_tip()
        super().mousePressEvent(e)


def info_icon(text: str) -> QLabel:
    """A circled "i" that shows the explanation on hover, so the text stays out of the layout."""
    lb = InfoIcon("i")
    lb.setObjectName("info")
    lb.setFixedSize(u(16), u(16))
    lb.setAlignment(Qt.AlignCenter)
    lb.setCursor(Qt.WhatsThisCursor)
    set_info(lb, text)
    return lb


def with_info(label: QWidget, text: str) -> QWidget:
    """label followed by an info icon; the icon is reachable as the returned widget's info."""
    w = _labelled(label, info_icon(text))
    w.info = w.icon
    return w


def _fit_label(label) -> None:
    if isinstance(label, QLabel):
        label.ensurePolished()
        fm = label.fontMetrics()
        label.setMaximumWidth(fm.horizontalAdvance(label.text()) + fm.horizontalAdvance(" ") + 2)


def refit_text_widths(widgets) -> None:
    """Measure again every width that was taken from the font: a theme may bring its own typeface."""
    groups = {}
    for w in widgets:
        if isinstance(w, (ValueSlider, ControlRow)):
            _fit_label(w.name)
            if isinstance(w, ValueSlider):
                w.value.setFixedWidth(w.value_width())
            if (group := getattr(w, "_aligned", None)) is not None:
                groups[id(group)] = group
        elif isinstance(getattr(w, "label", None), QLabel) and hasattr(w, "icon"):
            _fit_label(w.label)
    for group in groups.values():
        align_sliders(group)


def _labelled(label: QWidget, icon: QLabel | None = None) -> QWidget:
    """label, then an optional icon right after its text, then the free space.

    A word-wrapped label would otherwise be laid out at its size hint, which wraps it earlier than the
    room allows and cuts the last letter of a right-to-left line. It may use the whole width, capped at
    the width of its text on one line, so the icon stays next to the text."""
    w = QWidget()
    h = QHBoxLayout(w)
    h.setContentsMargins(0, 0, 0, 0)
    h.setSpacing(u(6))
    w.label = label
    _fit_label(label)
    h.addWidget(label, 100)
    w.icon = icon
    if icon is not None:
        h.addWidget(icon, 0, Qt.AlignVCenter)
    h.addStretch(1)
    return w


def align_sliders(sliders) -> None:
    """Give the sliders of a page one label column and one value column, so their grooves line up."""
    sliders = [s for s in sliders if s is not None]
    if not sliders:
        return
    head = max(s.head_width() for s in sliders)
    value = max((s.value_width() for s in sliders if isinstance(s, ValueSlider)), default=0)
    for s in sliders:
        s._aligned = sliders
        s.head.setFixedWidth(head)
        if isinstance(s, ValueSlider):
            s.value.setFixedWidth(value)


def hint(text: str = "") -> QLabel:
    lb = QLabel(text)
    lb.setObjectName("hint")
    lb.setWordWrap(True)
    lb.setContentsMargins(0, 2, 0, uv(12))
    return lb


def scroll_page(content: QWidget) -> QScrollArea:
    sa = QScrollArea()
    sa.setWidgetResizable(True)
    sa.setFrameShape(QFrame.NoFrame)
    sa.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    sa.setWidget(content)
    return sa


def keep_right_edge(page: QScrollArea, lay, margin: int) -> None:
    """While the page's scroll bar is shown it takes its width from the right margin, so the cards keep the
    right edge of the tab bar above them."""
    bar = page.verticalScrollBar()

    def sync(_lo=0, hi=0):
        right = max(0, margin - bar.sizeHint().width()) if hi > 0 else margin
        m = lay.contentsMargins()
        if m.right() != right:
            lay.setContentsMargins(m.left(), m.top(), right, m.bottom())
    bar.rangeChanged.connect(sync)


def footer_bar(inner: QHBoxLayout) -> QWidget:
    """Bottom bar, 72 px high, with a thin line on top."""
    outer = QWidget()
    v = QVBoxLayout(outer)
    v.setContentsMargins(u(24), 0, u(24), 0)
    v.setSpacing(0)
    v.addWidget(hline())
    body = QWidget()
    body.setFixedHeight(uv(71))
    inner.setContentsMargins(0, 0, 0, 0)
    body.setLayout(inner)
    v.addWidget(body)
    return outer


def _head_width(info: QLabel | None) -> int:
    """The label column, plus the icon's footprint so the icon takes nothing from the label."""
    return u(176) + (u(6) + info.width() if info is not None else 0)


class ControlRow(QWidget):
    """A control in the sliders' columns: the label takes the label column and the control starts where
    the grooves start and runs to the card's edge. Goes through align_sliders with the sliders."""

    def __init__(self, label: str, control: QWidget, height: int = 56, info: str = ""):
        super().__init__()
        self.setFixedHeight(uv(height))
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(u(20))
        self.name = QLabel(label)
        self.name.setWordWrap(True)
        self.info: QLabel | None = info_icon(info) if info else None
        self.head = _labelled(self.name, self.info)
        self.head.setFixedWidth(self.head_width())
        lay.addWidget(self.head)
        lay.addWidget(control, 1, Qt.AlignVCenter)

    def head_width(self) -> int:
        return _head_width(self.info)


class TypedValue(QLabel):
    """The value next to a slider. A click on it, or a digit or Enter on the slider, opens a field for an
    exact number: Enter or leaving the field takes it, Escape does not."""

    typed = Signal()  # after slider.valueChanged; a slider that acts on its release needs it

    def __init__(self, slider: QSlider, unit: str = "", owner: ValueSlider | None = None):
        super().__init__()
        self.slider, self.unit, self.owner = slider, unit, owner
        self.leaving = False  # valueChanged comes from the field losing the focus, maybe in a mouse press
        self.setCursor(Qt.IBeamCursor)
        self.setToolTip(_("Click to type a value"))
        self.edit = QLineEdit(self)
        self.edit.setStyleSheet("QLineEdit{padding:0 2px}")
        self.edit.setLayoutDirection(Qt.LeftToRight)  # "-12" keeps its order
        self.edit.setAccessibleName(slider.accessibleName())
        self.edit.hide()
        self.edit.installEventFilter(self)
        slider.installEventFilter(self)
        slider.valueChanged.connect(self.cancel)
        slider.rangeChanged.connect(self.cancel)

    def open(self, text: str | None = None) -> None:
        if not self.slider.isEnabled():
            return
        if not self.edit.isHidden():
            self.edit.setFocus()  # a click next to the field keeps what was typed
            return
        v = self.slider.value()
        shown = str(prefs.temp_number(v) if self.owner is not None and self.owner.temperature else v)
        if self._word_at_minimum() and v == self.slider.minimum():
            shown = self.owner.min_text  # the number there is not one the setting can have
        rtl = self.layoutDirection() == Qt.RightToLeft
        self.edit.setAlignment((Qt.AlignLeft if rtl else Qt.AlignRight) | Qt.AlignVCenter)
        self.edit.setText(shown)
        self._place()
        self.edit.show()
        self.edit.setFocus()
        self.edit.selectAll()
        if text:
            self.edit.insert(text)

    def cancel(self, *_args) -> None:
        self.close_edit(self.edit.hasFocus())

    def close_edit(self, focus: bool) -> None:
        if self.edit.isHidden():
            return
        self.edit.setModified(False)  # losing the focus must not take the text
        if focus:
            self.slider.setFocus()
        self.edit.hide()

    def commit(self, leaving: bool = False) -> None:
        v = self.parse(self.edit.text()) if self.edit.isModified() else self.slider.value()
        if v is None and not leaving:
            self.edit.selectAll()  # not a value: the field stays open
            return
        self.close_edit(not leaving)  # first: a question the new value opens takes the focus
        if v is None:
            return
        v = max(self.slider.minimum(), min(self.slider.maximum(), v))
        if v != self.slider.value():
            self.leaving = leaving
            try:
                self.slider.setValue(v)
            finally:
                self.leaving = False
            self.typed.emit()

    def _word_at_minimum(self) -> bool:
        """The lowest position means "no limit" (Off, Default), not the lowest limit."""
        return self.owner is not None and bool(self.owner.min_text)

    def parse(self, text: str) -> int | None:
        """A number, with or without the unit, or one of the words the slider shows at its ends."""
        text = text.strip().casefold()
        o = self.owner
        for i, word in o.words() if o is not None else ():
            if word and text == word.casefold():
                return i
        temperature = o is not None and o.temperature
        unit = (prefs.temp_unit_symbol() if temperature else o.unit if o is not None else self.unit).strip().casefold()
        for suffix in (unit, unit.lstrip("°")):
            if suffix and text.endswith(suffix):
                text = text[:-len(suffix)].strip()
                break
        try:
            v = int(text)
        except ValueError:
            return None
        if temperature:
            return prefs.temp_celsius(v)
        if v and self._word_at_minimum():
            return max(v, self.slider.minimum() + 1)  # too low a limit is the lowest one, not none; 0 is none
        return v

    def _place(self) -> None:
        h = min(self.height(), uv(28))
        self.edit.setGeometry(0, (self.height() - h) // 2, self.width(), h)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._place()

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self.open()
        else:
            super().mousePressEvent(e)

    def eventFilter(self, obj, e):
        edit = self.__dict__.get("edit")
        if edit is None:
            return False  # Qt still asks while the page is being deleted, when the attributes are gone
        kind = e.type()
        if obj is edit:
            if edit.isHidden():
                return False
            if kind == QEvent.FocusOut and e.reason() != Qt.PopupFocusReason:
                if e.reason() == Qt.ActiveWindowFocusReason:
                    self.slider.setFocus()  # where the focus is when the window comes back
                self.commit(leaving=True)
            elif kind in (QEvent.KeyPress, QEvent.ShortcutOverride) and e.key() in (
                    Qt.Key_Escape, Qt.Key_Return, Qt.Key_Enter):
                e.accept()  # a dialog around it must not close
                if kind == QEvent.KeyPress:
                    if e.key() == Qt.Key_Escape:
                        self.cancel()
                    else:
                        self.commit()
                return True
        elif kind == QEvent.KeyPress and not e.modifiers() & (
                Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier):
            text = e.text()
            if e.key() in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_F2):
                self.open()
                return True
            if text and (text.isdigit() or text == "-"):
                self.open(text)
                return True
        return False


class ValueSlider(QWidget):
    def __init__(self, label: str, lo: int, hi: int, value: int, unit: str, max_text: str = "", min_text: str = "",
                 info: str = "", temperature: bool = False):
        super().__init__()
        self.unit, self.max_text, self.min_text = unit, max_text, min_text
        # temperature: the value stays in Celsius, the caption follows the unit the window shows (prefs)
        self.temperature = temperature
        self.setFixedHeight(uv(46))
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(u(20))
        self.name = QLabel(label)
        self.name.setWordWrap(True)  # long translations wrap to two lines
        self.info: QLabel | None = info_icon(info) if info else None
        self.head = _labelled(self.name, self.info)
        self.head.setFixedWidth(self.head_width())
        self.slider = QSlider(Qt.Horizontal)
        self.slider.setFixedHeight(max(u(28), 22))  # do not clip the handle (negative margin)
        self.slider.setRange(lo, hi)
        self.slider.setValue(value)
        self.slider.setAccessibleName(label)
        self.value = TypedValue(self.slider, owner=self)
        # wide enough for the longest caption and fixed: a width that followed the text would resize the
        # slider under the pointer in the middle of a drag
        self.value.setFixedWidth(self.value_width())
        self.value.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.slider.valueChanged.connect(self._show)
        lay.addWidget(self.head)
        lay.addWidget(self.slider, 1)
        lay.addWidget(self.value)
        self._show(value)

    def head_width(self) -> int:
        return _head_width(self.info)

    def value_width(self) -> int:
        self.value.ensurePolished()
        fm = self.value.fontMetrics()
        texts = [t for t in (self.max_text, self.min_text) if t]
        texts += [self._caption(v, unit) for v in (self.slider.minimum(), self.slider.maximum())
                  for unit in (prefs.TEMP_UNITS if self.temperature else (None,))]
        return max(u(60), max(fm.horizontalAdvance(t) for t in texts) + 2)

    def words(self) -> list[tuple[int, str]]:
        """(value, text) where the slider shows a word instead of the number."""
        return [(self.slider.maximum(), self.max_text), (self.slider.minimum(), self.min_text)]

    def _caption(self, v, unit=None) -> str:
        if self.temperature:
            return f"{prefs.temp_number(v, unit)}{prefs.temp_unit_symbol(unit)}"
        return f"{v}{self.unit}"

    def _show(self, v):
        if self.max_text and v >= self.slider.maximum():
            self.value.setText(self.max_text)
        elif self.min_text and v <= self.slider.minimum():
            self.value.setText(self.min_text)
        else:
            self.value.setText(self._caption(v))

    def refresh(self):
        """Draw the caption again (the temperature unit changed)."""
        self._show(self.slider.value())


_FAN_SVG = (
    "<svg xmlns='http://www.w3.org/2000/svg' width='16' height='16' viewBox='0 0 16 16' fill='none' "
    "stroke='{c}' stroke-width='1.3' stroke-linecap='round' stroke-linejoin='round'>"
    "<circle cx='8' cy='8' r='1.4'/><path d='M8 6.6C7.6 3.4 9.6 1.8 11.4 2.6c1.6.7.6 3.5-2.2 4.6'/>"
    "<path d='M9.3 8.6c2.9 1.4 3.3 3.9 1.8 5-1.4 1-3.3-1.2-2.9-4.1'/>"
    "<path d='M6.7 8.5C4.2 10.4 1.8 9.6 1.7 7.8c-.1-1.7 2.8-2 5-.3'/></svg>"
)


_THEME_SVG = {
    "light": ("<svg xmlns='http://www.w3.org/2000/svg' width='16' height='16' viewBox='0 0 16 16' fill='none' "
              "stroke='{c}' stroke-width='1.3' stroke-linecap='round' stroke-linejoin='round'>"
              "<circle cx='8' cy='8' r='3'/><path d='M8 1.5v1.6M8 12.9v1.6M1.5 8h1.6M12.9 8h1.6M3.4 3.4l1.1 1.1"
              "M11.5 11.5l1.1 1.1M3.4 12.6l1.1-1.1M11.5 4.5l1.1-1.1'/></svg>"),
    "dark": ("<svg xmlns='http://www.w3.org/2000/svg' width='16' height='16' viewBox='0 0 16 16' fill='none' "
             "stroke='{c}' stroke-width='1.3' stroke-linecap='round' stroke-linejoin='round'>"
             "<path d='M13.2 9.6A5.6 5.6 0 0 1 6.4 2.8a5.6 5.6 0 1 0 6.8 6.8z'/></svg>"),
    "auto": ("<svg xmlns='http://www.w3.org/2000/svg' width='16' height='16' viewBox='0 0 16 16' fill='none' "
             "stroke='{c}' stroke-width='1.3' stroke-linecap='round' stroke-linejoin='round'>"
             "<circle cx='8' cy='8' r='5.5'/><path d='M8 2.5a5.5 5.5 0 0 1 0 11z' fill='{c}'/></svg>"),
    "lang": ("<svg xmlns='http://www.w3.org/2000/svg' width='16' height='16' viewBox='0 0 16 16' fill='none' "
             "stroke='{c}' stroke-width='1.3' stroke-linecap='round' stroke-linejoin='round'>"
             "<circle cx='8' cy='8' r='6'/><path d='M2 8h12M8 2c1.7 1.7 2.5 3.7 2.5 6S9.7 12.3 8 14"
             "M8 2C6.3 3.7 5.5 5.7 5.5 8s.8 4.3 2.5 6'/></svg>"),
}


def theme_icon(kind: str, color: str) -> QIcon | None:
    """kind: auto | light | dark | lang (language button)"""
    return fan_icon(color, _THEME_SVG[kind])


def fan_icon(color: str, svg: str | None = None) -> QIcon | None:
    try:
        from PySide6.QtSvg import QSvgRenderer
    except ImportError:
        return None
    r = QSvgRenderer(QByteArray((svg or _FAN_SVG).format(c=color).encode()))
    side = u(18)
    pm = QPixmap(side * 2, side * 2)
    pm.setDevicePixelRatio(2)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    r.render(p, QRectF(0, 0, side, side))
    p.end()
    return QIcon(pm)
