"""Static key color editor. Nothing reaches the keyboard until Apply."""

from __future__ import annotations

import random

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QColorDialog, QHBoxLayout, QLabel, QPushButton,
                               QSizePolicy, QVBoxLayout, QWidget)
from shiboken6 import isValid

from ..i18n import _, tr_msg
from ..keylayout import LAYOUTS


class KeyboardCanvas(QWidget):
    def __init__(self, layout: dict, colors: dict, parent=None):
        super().__init__(parent)
        self.layout_data = layout
        self.colors = colors
        self.buttons = {}
        self.key_font_size = 12
        self.setLayoutDirection(Qt.LeftToRight)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        for row in layout["rows"]:
            for key, label, _width, _gap in row:
                text = label.replace("Num ", "Num\n").replace("Right ", "")
                button = QPushButton(text, self)
                button.setToolTip(f"{label} ({key})")
                button.setCheckable(True)
                button.setCursor(Qt.PointingHandCursor)
                button.toggled.connect(lambda _checked, key=key: self.paint_key(key))
                self.buttons[key] = button
        self.paint_colors()

    def paint_colors(self):
        for key in self.buttons:
            self.paint_key(key)

    def paint_key(self, key):
        button = self.buttons[key]
        color = QColor(*self.colors[key])
        # Relative luminance gives labels and selection borders enough contrast.
        channels = [v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4
                    for v in color.getRgbF()[:3]]
        light = sum(v * w for v, w in zip(channels, (0.2126, 0.7152, 0.0722)))
        ink = "#000000" if light > 0.179 else "#ffffff"
        border = f"3px solid {ink}" if button.isChecked() else "1px solid #777777"
        button.setStyleSheet(f"QPushButton {{ background:{color.name()}; color:{ink};"
                             f" border:{border}; border-radius:4px; padding:0;"
                             f" font-size:{self.key_font_size}px; }}")

    def resizeEvent(self, event):
        super().resizeEvent(event)
        data = self.layout_data
        widest = max(sum(width + gap for _key, _label, width, gap in row) for row in data["rows"])
        ux, uy = self.width() / widest, self.height() / sum(data["row_heights"])
        self.key_font_size = max(9, min(14, round(ux * 0.26)))
        y = 0
        for row, height, top in zip(data["rows"], data["row_heights"], data["row_tops"]):
            x = 0
            for key, _label, width, gap in row:
                x += gap
                h, offset = data["key_geometry"].get(key, (height - top, top))
                button = self.buttons[key]
                button.setGeometry(round(x * ux) + 2, round((y + offset) * uy) + 2,
                                   max(1, round(width * ux) - 4), max(1, round(h * uy) - 4))
                x += width
            y += height
        self.paint_colors()


class KeyColorsEditor(QWidget):
    def __init__(self, layout_name: str, colors: dict, apply_colors, parent=None):
        super().__init__(parent)
        self.apply_colors = apply_colors
        self.dirty = False
        self._revision = 0
        self._source_colors = None
        data = LAYOUTS[layout_name]
        self.colors = {key: list(colors.get(key, [0, 0, 0])) for key in data["leds"]}
        self.keyboard = KeyboardCanvas(data, self.colors, self)
        self.buttons = self.keyboard.buttons
        body = QVBoxLayout(self)
        body.addWidget(self.keyboard, 1)
        tools = QHBoxLayout()
        self.color_button = QPushButton(_("Color…"))
        self.off_button = QPushButton(_("Turn off"))
        self.all_button = QPushButton(_("All keys"))
        self.clear_button = QPushButton(_("Clear selection"))
        self.random_button = QPushButton(_("Random colors"))
        for button in (self.color_button, self.random_button, self.off_button, self.all_button, self.clear_button):
            tools.addWidget(button)
        body.addLayout(tools)
        actions = QHBoxLayout()
        actions.addStretch(1)
        self.apply_button = QPushButton(_("Apply"))
        actions.addWidget(self.apply_button)
        body.addLayout(actions)
        self.error_label = QLabel()
        self.error_label.setTextFormat(Qt.PlainText)
        self.error_label.setWordWrap(True)
        self.error_label.hide()
        body.addWidget(self.error_label)
        for button in (self.color_button, self.off_button, self.all_button, self.clear_button, self.apply_button,
                       self.random_button):
            button.setObjectName("btn")
        self.color_button.clicked.connect(self.pick_color)
        self.random_button.clicked.connect(self.random_colors)
        self.off_button.clicked.connect(lambda: self.set_color([0, 0, 0]))
        self.all_button.clicked.connect(lambda: self.select_all(True))
        self.clear_button.clicked.connect(lambda: self.select_all(False))
        self.apply_button.clicked.connect(self.apply)
        self.keyboard.setMinimumHeight(260)

    def select_all(self, selected: bool):
        for button in self.buttons.values():
            with QSignalBlocker(button):
                button.setChecked(selected)
        self.keyboard.paint_colors()

    def set_color(self, color: list[int]):
        selected = [key for key, button in self.buttons.items() if button.isChecked()]
        if not selected:
            return
        self.dirty = True
        self._revision += 1
        for key in selected:
            self.colors[key] = list(color)
        self.keyboard.paint_colors()

    def random_colors(self):
        """Every selected key its own random full color; nothing reaches the keyboard until Apply."""
        selected = [key for key, button in self.buttons.items() if button.isChecked()]
        if not selected:
            return
        self.dirty = True
        self._revision += 1
        for key in selected:
            color = QColor.fromHsv(random.randrange(360), 255, 255)
            self.colors[key] = [color.red(), color.green(), color.blue()]
        self.keyboard.paint_colors()

    def pick_color(self):
        selected = [key for key, button in self.buttons.items() if button.isChecked()]
        if selected:
            color = QColorDialog.getColor(QColor(*self.colors[selected[0]]), self, _("Keyboard color"))
            if color.isValid():
                self.set_color([color.red(), color.green(), color.blue()])

    def load_colors(self, colors, *, default=(0, 0, 0), force=False):
        """A status poll must never replace an unfinished edit or clear a selection."""
        colors = {key: list(colors.get(key, default)) for key in self.colors}
        if force or (not self.dirty and colors != self._source_colors):
            self.colors.update(colors)
            self.keyboard.paint_colors()
            self._source_colors = colors
            if force:
                self.discard_edits()
                self.select_all(False)
                self.error_label.hide()

    def discard_edits(self):
        if self.dirty and self._source_colors is not None:
            self.colors.update(self._source_colors)
        self.dirty = False
        self._revision += 1

    def copy_colors(self):
        return {key: list(color) for key, color in self.colors.items()}

    def apply(self):
        revision = self._revision
        def done(result):
            if not isValid(self) or revision != self._revision:
                return
            if not isinstance(result, Exception):
                self.dirty = False
            self.show_apply_result(result)
        self.apply_colors(self.copy_colors(), done)

    def show_apply_result(self, result):
        if not isValid(self):  # an in-flight Apply may finish after Close
            return
        error = tr_msg(str(result)) if isinstance(result, Exception) else ""
        self.error_label.setText(error)
        self.error_label.setVisible(bool(error))
