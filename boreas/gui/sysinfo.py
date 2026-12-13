"""The System information window: the laptop, the system and Boreas on one page, with a Copy button that
puts the same text (in English) on the clipboard for a bug report."""

from __future__ import annotations

import re

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QApplication, QFrame, QGridLayout, QHBoxLayout, QLabel, QPushButton, QScrollArea,
                               QVBoxLayout, QWidget)

from .. import hw, sysinfo
from ..i18n import _
from .common import run_async, u, uv
from .scenes import SceneDialog
from .settings import _card, _label


def _button(text: str, slot) -> QPushButton:
    b = QPushButton(text)
    b.setObjectName("btn")
    b.setCursor(Qt.PointingHandCursor)
    b.clicked.connect(slot)
    return b


# English values of sysinfo rows the window translates (the copied text keeps them in English)
VALUE_WORDS = ("found", "not found", "loaded", "not loaded", "one color", "unknown", "Wi-Fi", "Ethernet",
               "active", "suspended", "suspending", "resuming", "unsupported")
BATTERY_STATES = ("charging", "discharging", "full", "not charging")
VALUE_PATTERNS = ((re.compile(r"package \((.+)\)"), "package ({owner})", "owner"),
                  (re.compile(r"per-key \((.+)\)"), "per-key ({layout})", "layout"),
                  (re.compile(r"(\d+) attributes"), "{n} attributes", "n"))
VALUE_TEXTS = VALUE_WORDS + tuple(text for _rx, text, _key in VALUE_PATTERNS) + ("{n} cycles", "removable")


def _value_part(part: str) -> str:
    if part in VALUE_WORDS:
        return _(part)
    for rx, text, key in VALUE_PATTERNS:
        m = rx.fullmatch(part)
        if m:
            return _(text).format(**{key: m.group(1)})
    part = re.sub(r"\b(\d+) cycles\b", lambda m: _("{n} cycles").format(n=m.group(1)), part)
    part = re.sub(r", removable$", lambda m: ", " + _("removable"), part)
    m = re.fullmatch(r"(\d+%) \(([A-Za-z ]+)\)", part)  # battery charge: "80% (Charging)"
    if m and m.group(2).lower() in BATTERY_STATES:
        return f"{m.group(1)} ({_(m.group(2).lower())})"
    return part


def display_value(value: str) -> str:
    """A row's value in the window's language: known words and patterns only, names stay as they are."""
    return " · ".join(_value_part(p) for p in value.split(" · "))


def _value(text: str) -> QLabel:
    label = QLabel(display_value(text))
    label.setTextFormat(Qt.PlainText)
    label.setTextInteractionFlags(Qt.TextSelectableByMouse)
    label.setWordWrap(True)
    return label


class SystemInfoWindow(SceneDialog):
    """Non-modal. Built once by the main window; every reveal reads the system again."""

    def __init__(self, main):
        super().__init__(None, Qt.Window)
        self.main = main
        self.sections: list = []
        self.cards: dict = {}
        self._token = None
        self.setObjectName("root")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setWindowIcon(main.windowIcon())
        self.setWindowTitle(_("System information"))
        self.setModal(False)

        root = QVBoxLayout(self)
        root.setContentsMargins(u(20), uv(18), u(20), uv(20))
        root.setSpacing(uv(12))
        head = QVBoxLayout()
        head.setSpacing(uv(2))
        head.addWidget(_label(_("System information"), "title"))
        self.model = _label(hw.model(), "dim")
        self.model.setTextFormat(Qt.PlainText)
        head.addWidget(self.model)
        root.addLayout(head)

        self.state = _label(_("Reading the system…"), "dim")
        root.addWidget(self.state)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.body = QWidget()
        self.body_layout = QVBoxLayout(self.body)
        self.body_layout.setContentsMargins(0, 0, u(6), 0)
        self.body_layout.setSpacing(uv(12))
        self.body_layout.addStretch(1)
        self.scroll.setWidget(self.body)
        root.addWidget(self.scroll, 1)

        foot = QHBoxLayout()
        foot.setSpacing(u(10))
        self.copy_button = _button(_("Copy"), self.copy)
        self.refresh_button = _button(_("Refresh"), self.refresh)
        self.diagnostics_button = _button(_("Diagnostics…"), self.main.open_diagnostics)
        foot.addWidget(self.copy_button)
        foot.addWidget(self.refresh_button)
        foot.addStretch(1)
        foot.addWidget(self.diagnostics_button)
        root.addLayout(foot)
        self.copy_button.setEnabled(False)
        self.setFixedWidth(u(560))
        self.resize(u(560), uv(640))

    def refresh(self):
        """Reads again in the background (pci.ids takes a moment); a newer read wins."""
        token = self._token = object()
        self.state.setText(_("Reading the system…"))
        self.state.show()
        self.refresh_button.setEnabled(False)
        # a stale status from before the service went away would show an old version and mode
        status = dict(self.main.status) if self.main.status and not self.main.status_error else None

        def done(result):
            if self._token is not token:
                return
            self.refresh_button.setEnabled(True)
            if isinstance(result, Exception):
                self.state.setText(str(result))
                return
            self.show_sections(result)
        run_async(lambda: sysinfo.collect(status), done)

    def show_sections(self, sections: list):
        self.sections = sections
        while self.body_layout.count() > 1:
            item = self.body_layout.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        self.cards = {}
        for sec in sections:
            if not sec["rows"]:
                continue
            frame, lay, _info = _card(_(sec["title"]))
            grid = QGridLayout()
            grid.setHorizontalSpacing(u(14))
            grid.setVerticalSpacing(uv(4))
            grid.setColumnStretch(1, 1)
            for r, (label, value) in enumerate(sec["rows"]):
                name = _label(_(label), "dim", Qt.AlignLeft | Qt.AlignTop)
                name.setTextFormat(Qt.PlainText)
                grid.addWidget(name, r, 0)
                grid.addWidget(_value(value), r, 1)
            lay.addLayout(grid)
            self.body_layout.insertWidget(self.body_layout.count() - 1, frame)
            # A widget added to a shown window stays hidden until the next event loop pass, and fit() below
            # would measure the page without it: the window shrank to its minimum on Refresh.
            frame.show()
            self.cards[sec["id"]] = frame
        self.state.hide()
        self.copy_button.setEnabled(bool(self.cards))
        self.fit()

    def fit(self):
        """As tall as the content, up to 80 % of the screen; the rest scrolls."""
        screen = self.screen().availableGeometry().height() if self.screen() else uv(900)
        self.body.adjustSize()
        want = self.body.sizeHint().height() + uv(18) + uv(20) + uv(150)
        self.resize(u(560), max(uv(320), min(int(screen * 0.8), want)))

    def text(self) -> str:
        return sysinfo.to_text(self.sections)

    def copy(self):
        QApplication.clipboard().setText(self.text())
        self.copy_button.setText(_("Copied"))
        QTimer.singleShot(2000, self, lambda: self.copy_button.setText(_("Copy")))

    def reveal(self):
        self.refresh()
        if self.isMinimized():
            self.showNormal()
        else:
            self.show()
        self.raise_()
        self.activateWindow()
