"""Lighting controls shared by the keyboard card and the profile editor."""

import random

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QColorDialog, QComboBox, QHBoxLayout, QPushButton, QSizePolicy, QSlider, QWidget

from ..i18n import _
from .common import T, u, uv
from .widgets import hint, hline, row


KBD_ROW_HEIGHT = 46
KBD_COLUMN_WIDTH = 340


def fixed_combo(width: int) -> QComboBox:
    combo = QComboBox()
    combo.setFixedWidth(u(width))
    combo.setCursor(Qt.PointingHandCursor)
    return combo


AURA_MODES = [("static", "Static"), ("breathe", "Breathe"), ("cycle", "Color cycle"),
              ("rainbow", "Rainbow"), ("strobe", "Strobe")]   # until the service says what the keyboard has
AURA_LABELS = {**dict(AURA_MODES), "zones": "Zones", "star": "Star", "rain": "Rain", "highlight": "Highlight",
               "laser": "Laser", "ripple": "Ripple", "comet": "Comet", "flash": "Flash",
               "heatmap": "Heatmap", "gpu": "GPU mode", "battery": "Battery",
               "keys": "Per-key colors", "ambient": "Screen colors",
               "gradient": "Gradient", "zonetest": "Zone test"}
AURA_ZONE_COUNT = 4
AURA_TWO_COLORS = ("breathe", "gradient")  # the effects that use the second color
# effects whose black color asks the keyboard for random colors (the firmware flag, as in G-Helper)
RANDOM_FIRMWARE_MODES = ("star", "highlight", "laser", "ripple")
RANDOM_MIN_HUE_STEP = 40  # a random pick differs this much from the color before it


def aura_two_colors(mode, status) -> bool:
    """Whether the effect takes a second color. The firmware path of a TUF keyboard takes one, also for breathe."""
    return mode in AURA_TWO_COLORS and not (status or {}).get("aura_one_color")


AURA_NO_COLOR = ("zones", "heatmap", "gpu", "battery", "keys", "zonetest")  # colors have their own controls
# Screen colors keep the color button: it is the color shown until the first frame arrives
AURA_NO_SPEED = ("static", "zones", "keys", "heatmap", "gpu", "battery", "ambient",
                 "gradient", "zonetest")  # nothing moves, so no speed


def firmware_random(mode, status) -> bool:
    """Whether a black color in this effect makes the keyboard pick random colors itself."""
    return mode in RANDOM_FIRMWARE_MODES and not (status or {}).get("aura_one_color")


def random_hue(current: int) -> int:
    """A hue at least RANDOM_MIN_HUE_STEP degrees from current (-1 = no hue: any)."""
    for _try in range(20):
        hue = random.randrange(360)
        if current < 0 or min(abs(hue - current), 360 - abs(hue - current)) >= RANDOM_MIN_HUE_STEP:
            return hue
    return (max(current, 0) + 180) % 360


AURA_SPEEDS = [("slow", "Slow"), ("normal", "Normal"), ("fast", "Fast")]


class KeyboardLighting:
    def _build_lighting(self, lay, edit_keys=None):
        main_card = edit_keys is not None
        self.aura_keys_button = None
        self.aura_mode = QComboBox()
        self.aura_mode.setCursor(Qt.PointingHandCursor)
        if main_card:
            self.aura_mode.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        else:
            self.aura_mode.setFixedWidth(u(266))
        for k, label in AURA_MODES:
            self.aura_mode.addItem(_(label), k)
        self.aura_speed = fixed_combo(KBD_COLUMN_WIDTH)
        for k, label in AURA_SPEEDS:
            self.aura_speed.addItem(_(label), k)
        self.aura_color = QPushButton()
        self.aura_color.setFixedSize(u(60), uv(40))
        self.aura_color.setCursor(Qt.PointingHandCursor)
        self.aura_color.clicked.connect(self.pick_color)
        self.color = QColor(self.settings.value("aura_color", "#ff0000"))
        # the second color of the effects that fade between two; None = the same as the first
        self.aura_color2 = QPushButton()
        self.aura_color2.setFixedSize(u(60), uv(40))
        self.aura_color2.setCursor(Qt.PointingHandCursor)
        self.aura_color2.setToolTip(_("Second color"))
        self.aura_color2.clicked.connect(self.pick_color2)
        saved = self.settings.value("aura_color2", "")
        self.color2 = QColor(saved) if saved and QColor(saved).isValid() else None
        # one color per keyboard zone, left to right
        saved = [QColor(x) for x in str(self.settings.value("aura_zones", "")).split(",") if x]
        ok = len(saved) == AURA_ZONE_COUNT and all(c.isValid() for c in saved)
        self.zone_colors = saved if ok else [QColor(self.color) for _i in range(AURA_ZONE_COUNT)]
        self.aura_zone_buttons = []
        zones = QHBoxLayout()
        zones.setSpacing(0 if main_card else u(10))
        for i in range(AURA_ZONE_COUNT):
            if main_card and i:
                zones.addStretch(1)
            b = QPushButton()
            b.setFixedSize(u(60), uv(40))
            b.setCursor(Qt.PointingHandCursor)
            b.setToolTip(_("Zone {n}").format(n=i + 1))
            b.clicked.connect(lambda _checked=False, i=i: self.pick_zone(i))
            zones.addWidget(b)
            self.aura_zone_buttons.append(b)
        self.kbd_level = QSlider(Qt.Horizontal)
        self.kbd_level.setFixedSize(u(KBD_COLUMN_WIDTH), max(u(28), 22))  # do not clip the handle
        self.kbd_level.setRange(0, 3)
        self.kbd_level.setPageStep(1)
        self.kbd_level.sliderReleased.connect(self.set_kbd)
        self.kbd_level.actionTriggered.connect(self._brightness_action)
        effect = QHBoxLayout()
        effect.setSpacing(u(8 if main_card else 14))
        effect.addWidget(self.aura_mode, int(main_card))
        self.aura_random = QPushButton(_("Random"))
        self.aura_random.setObjectName("btn")
        self.aura_random.setFixedHeight(uv(40))
        self.aura_random.setCursor(Qt.PointingHandCursor)
        self.aura_random.setToolTip(_("Pick a random color"))
        self.aura_random.clicked.connect(self.random_color)
        effect.addWidget(self.aura_random)
        effect.addWidget(self.aura_color)
        effect.addWidget(self.aura_color2)
        self._firmware_random = False  # the color is the black that asks the keyboard for random colors
        self._picked_black = False     # black was picked by hand: never taken for the random colors
        self._narrow_effect_row = bool(main_card)  # the main card has no room for Random next to two colors
        effect_controls, zone_controls = effect, zones
        if main_card:
            self.aura_keys_button = QPushButton(_("Edit..."))
            self.aura_keys_button.setObjectName("btn")
            self.aura_keys_button.setFixedHeight(uv(40))
            self.aura_keys_button.setCursor(Qt.PointingHandCursor)
            self.aura_keys_button.setToolTip(_("Edit key colors…"))
            self.aura_keys_button.clicked.connect(edit_keys)
            effect.addWidget(self.aura_keys_button)
            effect_controls, zone_controls = QWidget(), QWidget()
            for controls, layout in ((effect_controls, effect), (zone_controls, zones)):
                controls.setFixedWidth(u(KBD_COLUMN_WIDTH))
                layout.setContentsMargins(0, 0, 0, 0)
                controls.setLayout(layout)
        self.effect_row = row(_("Effect"), effect_controls, height=KBD_ROW_HEIGHT if main_card else 60)
        self.aura_zone_row = row(_("Zone colors"), zone_controls, height=KBD_ROW_HEIGHT if main_card else 60)
        self.aura_zone_line = hline()
        self.speed_row = row(_("Speed"), self.aura_speed, height=KBD_ROW_HEIGHT if main_card else 58)
        self.brightness_row = row(_("Brightness"), self.kbd_level, height=KBD_ROW_HEIGHT if main_card else 56)
        for widget in (self.effect_row, hline(), self.aura_zone_row, self.aura_zone_line,
                       self.speed_row, hline(), self.brightness_row):
            lay.addWidget(widget)
        # the keyboard card says when screen colors work; the profile editor has no capture of its own
        self.aura_ambient_hint = None
        if main_card:
            self.aura_ambient_hint = hint()
            lay.insertWidget(lay.indexOf(self.effect_row) + 1, self.aura_ambient_hint)
        self.aura_mode.activated.connect(self.set_aura)
        self.aura_speed.activated.connect(self.set_speed)

    def _render_lighting(self, main, *, profile_changed=False, keep_effect=False):
        status = self.status
        available = bool(status.get("aura_device"))
        for control in (self.effect_row, self.aura_zone_row, self.speed_row):
            control.setEnabled(available)
        if self.aura_keys_button is not None:
            self.aura_keys_button.setEnabled(available and bool(status.get("aura_layout")))

        aura = status.get("aura")
        if profile_changed or not self.aura_mode.view().isVisible():
            self._offer_modes(status.get("aura_modes"))
            if not keep_effect:
                mode = aura["mode"] if aura else "static"
                self.aura_mode.setCurrentIndex(max(0, self.aura_mode.findData(mode)))
            if aura:
                self.color = QColor(*aura["color"])
                black = list(aura["color"]) == [0, 0, 0]
                if profile_changed or not black:
                    self._picked_black = False
                self._firmware_random = aura["mode"] in RANDOM_FIRMWARE_MODES and black and not self._picked_black
                if profile_changed or aura["mode"] in AURA_TWO_COLORS:
                    self.color2 = None
                if aura.get("color2"):
                    self.color2 = QColor(*aura["color2"])
                if aura.get("zones"):
                    self.zone_colors = [QColor(*z) for z in aura["zones"]]
            self._paint_color()
        if profile_changed or not self.aura_speed.view().isVisible():
            speed = main._held(("aura_speed", status.get("kbd_profile_active")), (aura or {}).get("speed", "normal"))
            self.aura_speed.setCurrentIndex(max(0, self.aura_speed.findData(speed)))

        kb = status.get("kbd", {})
        self.kbd_level.setEnabled((kb.get("max") or 0) > 0)
        if not self.kbd_level.isSliderDown():
            self.kbd_level.setMaximum(kb.get("max") or 3)
            if "kbd" in main.hold:
                self.kbd_level.setValue(main._held("kbd", self.kbd_level.value()))
            elif kb.get("brightness") is not None:
                self.kbd_level.setValue(kb["brightness"])
        self._show_color2()

    def _paint_color(self):
        corner = round(8 * T.get("_shape", {}).get("radius", 1.0))
        for button, color in ((self.aura_color, self.color), (self.aura_color2, self.color2 or self.color),
                              *zip(self.aura_zone_buttons, self.zone_colors)):
            background = color.name()
            if button is self.aura_color and self._shows_firmware_random():
                # the keyboard picks the colors: the swatch shows a rainbow, not black
                background = ("qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #ff0000, stop:0.2 #ffff00,"
                              " stop:0.4 #00ff00, stop:0.6 #00ffff, stop:0.8 #0000ff, stop:1 #ff00ff)")
            button.setStyleSheet(f"QPushButton {{ background:{background}; border:1px solid rgba(0,0,0,0.15);"
                                 f" border-radius:{corner}px; padding:0; }}")

    def _shows_firmware_random(self) -> bool:
        return (self.color.getRgb()[:3] == (0, 0, 0) and not getattr(self, "_picked_black", False)
                and firmware_random(self.aura_mode.currentData(), getattr(self, "status", None)))

    def _show_color2(self):
        """Only the color controls the chosen effect uses are on screen."""
        mode = self.aura_mode.currentData()
        self.aura_color.setVisible(mode not in AURA_NO_COLOR)
        self.aura_random.setVisible(mode not in AURA_NO_COLOR and not (
            getattr(self, "_narrow_effect_row", False) and aura_two_colors(mode, self.status)))
        # the zone test explains itself where the effect is chosen (the card's rows stay as they are)
        hint = _("Paints eight colors from left to right to check the zones")
        self.aura_mode.setToolTip(hint if mode == "zonetest" else "")
        self.aura_speed.setEnabled(mode not in AURA_NO_SPEED)
        self.aura_color2.setVisible(aura_two_colors(mode, self.status))
        self.aura_zone_row.setVisible(mode == "zones")
        self.aura_zone_line.setVisible(mode == "zones")
        if self.aura_keys_button is not None:
            self.aura_keys_button.setVisible(mode == "keys")
        if getattr(self, "aura_ambient_hint", None) is not None:
            self.aura_ambient_hint.setVisible(mode == "ambient")

    def _offer_modes(self, modes):
        """The effect list is what the service says this keyboard has."""
        modes = [m for m in modes or () if m in AURA_LABELS]
        have = [self.aura_mode.itemData(i) for i in range(self.aura_mode.count())]
        if not modes or modes == have:
            return
        current = self.aura_mode.currentData()
        self.aura_mode.clear()
        for m in modes:
            self.aura_mode.addItem(_(AURA_LABELS[m]), m)
            if m == "zonetest":
                hint = _("Paints eight colors from left to right to check the zones")
                self.aura_mode.setItemData(self.aura_mode.count() - 1, hint, Qt.ToolTipRole)
        self.aura_mode.setCurrentIndex(max(0, self.aura_mode.findData(current)))

    def _color_target(self):
        return None

    def pick_zone(self, i: int):
        target = self._color_target()
        c = QColorDialog.getColor(self.zone_colors[i], self, _("Zone {n}").format(n=i + 1))
        if c.isValid() and target == self._color_target():
            self.zone_colors[i] = c
            self.settings.setValue("aura_zones", ",".join(z.name() for z in self.zone_colors))
            self._paint_color()
            self.set_aura()

    def pick_color(self):
        target = self._color_target()
        c = QColorDialog.getColor(self.color, self, _("Keyboard color"))
        if c.isValid() and target == self._color_target():
            self.color = c
            self._firmware_random = False   # a black picked by hand is the user's own choice
            self._picked_black = c.getRgb()[:3] == (0, 0, 0)
            self.settings.setValue("aura_color", c.name())
            self._paint_color()
            self.set_aura()

    def pick_color2(self):
        target = self._color_target()
        c = QColorDialog.getColor(self.color2 or self.color, self, _("Second color"))
        if c.isValid() and target == self._color_target():
            self.color2 = c
            self.settings.setValue("aura_color2", c.name())
            self._paint_color()
            self.set_aura()

    def random_color(self):
        """The firmware's own random colors in the effects that have them, else a new random hue."""
        mode = self.aura_mode.currentData()
        self._picked_black = False
        if firmware_random(mode, self.status):
            self.color = QColor(0, 0, 0)       # not saved as the swatch color: that one is kept for later
            self._firmware_random = True
        else:
            self.color = QColor.fromHsv(random_hue(self.color.hsvHue()), 255, 255)
            self._firmware_random = False
            self.settings.setValue("aura_color", self.color.name())
        self._paint_color()
        self.set_aura()

    def _leave_firmware_random(self, mode):
        """Black asks for random colors only in RANDOM_FIRMWARE_MODES; elsewhere it would be a dark keyboard,
        so another effect gets the saved swatch color back."""
        if self._firmware_random and not firmware_random(mode, self.status):
            saved = QColor(self.settings.value("aura_color", "#ff0000"))
            self.color = saved if saved.isValid() and saved.getRgb()[:3] != (0, 0, 0) else QColor("#ff0000")
            self._firmware_random = False
            self._paint_color()

    def _second_color_for(self, mode):
        """A gradient always has two colors: without a picked one, the first turned a third of the wheel."""
        if mode == "gradient" and self.color2 is None and aura_two_colors(mode, self.status):
            self.color2 = QColor.fromHsv((max(self.color.hsvHue(), 0) + 120) % 360, 255, 255)
            self._paint_color()

    def _shown_aura(self, mode):
        if getattr(self, "_firmware_random", False):
            self._leave_firmware_random(mode)
        if mode == "gradient" and self.color2 is None:
            self._second_color_for(mode)
        two = self.color2 if aura_two_colors(mode, self.status) else None
        return {"mode": mode, "color": list(self.color.getRgb()[:3]),
                "color2": list(two.getRgb()[:3]) if two else None,
                "zones": [list(z.getRgb()[:3]) for z in self.zone_colors] if mode == "zones" else None,
                "speed": self.aura_speed.currentData()}

