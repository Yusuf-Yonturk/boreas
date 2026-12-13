"""The Desktop card of the Settings window: on-screen keyboard and gamepad navigation.

Everything here belongs to the user's session: the choices live in QSettings, nothing goes to the service."""

from __future__ import annotations

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QComboBox, QFrame, QHBoxLayout, QLabel, QMessageBox, QPushButton, QVBoxLayout

from .. import inject
from ..i18n import _
from . import gamepad, osk
from .common import u, uv
from .widgets import Switch, ValueSlider, info_icon

LAYOUT_CHOICES = (("auto", "Auto"), ("us", "English (US)"), ("tr", "Turkish"))
STATUS_MS = 5000


def _dim(text: str = "") -> QLabel:
    label = QLabel(text)
    label.setObjectName("dim")
    label.setTextFormat(Qt.PlainText)
    label.setWordWrap(True)
    return label


def gamepad_status(nav) -> str:
    if nav is None:
        return ""
    if nav.state == "found" and nav.names():
        return _("Gamepad: {name}").format(name=nav.names()[0])
    if nav.state == "denied":
        return _("No permission to read /dev/input")
    return _("No gamepad found")


class DesktopCard(QFrame):
    def __init__(self, settings, parent=None):
        super().__init__(parent)
        self.settings = settings
        self.setObjectName("card")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(u(20), uv(14), u(20), uv(14))
        lay.setSpacing(uv(8))
        title = QLabel(_("Desktop"))
        title.setObjectName("h2")
        lay.addWidget(title)

        line = QHBoxLayout()
        line.setSpacing(u(12))
        line.addWidget(QLabel(_("On-screen keyboard")))
        line.addStretch(1)
        self.layout_combo = QComboBox()
        self.layout_combo.setCursor(Qt.PointingHandCursor)
        self.layout_combo.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        for value, text in LAYOUT_CHOICES:
            self.layout_combo.addItem(_(text), value)
        self.layout_combo.setCurrentIndex(
            self.layout_combo.findData(osk.norm_layout(settings.value("osk_layout", "auto"))))
        self.layout_combo.activated.connect(self.set_layout)
        self.show_button = QPushButton(_("Show"))
        self.show_button.setObjectName("btn")
        self.show_button.setCursor(Qt.PointingHandCursor)
        self.show_button.clicked.connect(self.toggle_osk)
        line.addWidget(self.layout_combo)
        line.addWidget(self.show_button)
        lay.addLayout(line)
        self.osk_reason = _dim()
        lay.addWidget(self.osk_reason)

        self.size_slider = ValueSlider(_("Keyboard size"), osk.SIZE_MIN, osk.SIZE_MAX,
                                       osk.norm_size(settings.value("osk_size", osk.SIZE_DEFAULT)), "%")
        self.size_slider.slider.valueChanged.connect(self.set_size)
        self.size_slider.slider.sliderReleased.connect(osk.reload)
        lay.addWidget(self.size_slider)

        self.kde_line = QHBoxLayout()
        self.kde_label = QLabel(_("Fix focus on KDE"))
        self.kde_switch = Switch(44, 24)
        self.kde_switch.setChecked(osk.kwin_rule_present())
        self.kde_switch.clicked.connect(self.set_kde_rule)
        self.kde_line.addWidget(self.kde_label)
        self.kde_info = info_icon(_("On: the on-screen keyboard does not take the focus, so keys go to the app you "
                                    "are typing in."))
        self.kde_line.addWidget(self.kde_info)
        self.kde_line.addStretch(1)
        self.kde_line.addWidget(self.kde_switch)
        lay.addLayout(self.kde_line)
        kde = osk.is_kde()
        self.kde_label.setVisible(kde)
        self.kde_info.setVisible(kde)
        self.kde_switch.setVisible(kde)

        pad = QHBoxLayout()
        pad.setSpacing(u(12))
        pad.addWidget(QLabel(_("Gamepad navigation")))
        pad.addWidget(info_icon(_("On: you can move through Boreas windows with a gamepad. X or Y opens the "
                                  "on-screen keyboard.")))
        pad.addStretch(1)
        self.gamepad_state = _dim()
        self.gamepad_state.setWordWrap(False)
        pad.addWidget(self.gamepad_state)
        self.gamepad_switch = Switch(44, 24)
        self.gamepad_switch.setChecked(gamepad.enabled(settings))
        self.gamepad_switch.clicked.connect(self.set_gamepad)
        pad.addWidget(self.gamepad_switch)
        lay.addLayout(pad)

        self.status_timer = QTimer(self)     # runs only while the card is shown (showEvent / hideEvent)
        self.status_timer.setInterval(STATUS_MS)
        self.status_timer.timeout.connect(self.refresh)
        self.refresh()

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh()
        self.status_timer.start()

    def hideEvent(self, event):
        super().hideEvent(event)
        self.status_timer.stop()

    def refresh(self) -> None:
        reason = inject.probe()
        self.show_button.setEnabled(reason is None)
        self.osk_reason.setText(_(inject.REASONS[reason]) if reason else "")
        self.osk_reason.setVisible(bool(reason))
        text = gamepad_status(gamepad.current())
        self.gamepad_state.setText(text)
        self.gamepad_state.setVisible(bool(text))

    def toggle_osk(self) -> None:
        osk.toggle()

    def set_layout(self, index: int) -> None:
        self.settings.setValue("osk_layout", osk.norm_layout(self.layout_combo.itemData(index)))
        self.settings.sync()
        osk.reload()

    def set_size(self, value: int) -> None:
        self.settings.setValue("osk_size", osk.norm_size(value))
        if not self.size_slider.slider.isSliderDown():
            self.settings.sync()
            osk.reload()

    def set_kde_rule(self) -> None:
        on = self.kde_switch.isChecked()
        if on:
            answer = QMessageBox.question(self, _("Fix focus on KDE"), _(
                "Adds a window rule for the keyboard to ~/.config/kwinrulesrc. Turning it off removes only that rule."))
            if answer != QMessageBox.Yes:
                self.kde_switch.setChecked(False)
                return
        try:
            osk.set_kwin_rule(on)
        except OSError as e:
            QMessageBox.warning(self, _("Fix focus on KDE"), str(e))
        self.kde_switch.setChecked(osk.kwin_rule_present())

    def set_gamepad(self) -> None:
        on = self.gamepad_switch.isChecked()
        self.settings.setValue("gamepad_nav", on)
        self.settings.sync()
        gamepad.ensure(on, osk.toggle)
        self.refresh()
