"""The Settings window: what happens on each power source and in a game, the games list, battery charge,
the laptop's own keys and the general options. A window of its own, built like the theme picker."""

from __future__ import annotations

import os

from PySide6.QtCore import QEvent, QObject, QSignalBlocker, Qt, QTimer
from PySide6.QtWidgets import (QCheckBox, QComboBox, QFileDialog, QFrame, QGridLayout, QHBoxLayout, QInputDialog,
                               QLabel, QMenu, QMessageBox, QPushButton, QSizePolicy, QStackedWidget, QVBoxLayout,
                               QWidget)
from shiboken6 import isValid

from .. import __version__, i18n, prefs
from ..config import GAME_ANY, GAME_PATH, GAME_STEAM, normalize_game_match
from ..i18n import _, mode_name, tr_msg
from . import ontop, tray
from . import sessionactions
from .common import T, bus, run_async, u, uv
from .dictation import DictationCard
from .desktop import DesktopCard
from .lighting import KBD_ROW_HEIGHT
from . import steam
from .scenes import SceneDialog
from .widgets import FlowLayout, Segmented, Switch, hline, info_icon, keep_right_edge, row, scroll_page

AUTOSTART = os.path.expanduser("~/.config/autostart/boreas.desktop")
AUTOSTART_ENTRY = ("[Desktop Entry]\nType=Application\nName=Boreas\n"
                   "Exec=boreas --hidden\nIcon=boreas\nX-GNOME-Autostart-enabled=true\n")


def autostart_entry(hidden: bool) -> str:
    """The login entry: started in the tray (--hidden), or with the window open."""
    return AUTOSTART_ENTRY if hidden else AUTOSTART_ENTRY.replace("Exec=boreas --hidden\n", "Exec=boreas\n")

# The two graphics choices (plugged in, on battery) that make each GPU mode. Eco on AC with Standard on
# battery does not exist, so the pairs below are the only ones.
GPU_PAIRS = {"standard": ("standard", "standard"), "optimized": ("standard", "eco"), "eco": ("eco", "eco")}
PAIR_GPU = {pair: mode for mode, pair in GPU_PAIRS.items()}

_UNSET = object()
REAPPLY_CHOICES = (("Off", 0), ("Every 10 seconds", 10), ("Every 30 seconds", 30), ("Every minute", 60),
                   ("Every 5 minutes", 300))

# What the ROG and Aura (Fn+F4) keys can do, in menu order; the fan key keeps Next mode and Nothing.
KEY_ACTION_TEXTS = (("open", "Open Boreas"), ("next_mode", "Next mode"), ("mic_mute", "Mute microphone"),
                    ("speaker_mute", "Mute speakers"), ("camera", "Toggle camera"),
                    ("touchpad", "Toggle touchpad"), ("overdrive", "Toggle panel overdrive"),
                    ("refresh_rate", "Next refresh rate"), ("kbd_brightness", "Next keyboard brightness"),
                    ("next_effect", "Next lighting effect"), ("none", "Nothing"))
SERVICE_KEY_ACTIONS = ("camera", "touchpad", "overdrive", "kbd_brightness", "next_effect")
# the Hardware switches card: (key, label, explanation)
DEVICE_ROWS = (("boot_sound", "Boot sound", "On: the ASUS startup sound plays when the laptop powers on."),
               ("camera", "Camera", "On: the camera works. Off: no app can use the built-in camera."),
               ("touchpad", "Touchpad", ""), ("touchscreen", "Touchscreen", ""),
               ("status_led", "Status LEDs", "On: the small indicator lights on the laptop body are lit."))

# the keyboard light states the service knows (aura.POWER_STATES, aura.POWER_ZONES), in column order
LIGHT_STATES = (("awake", "Awake"), ("boot", "Boot"), ("sleep", "Sleep"), ("shutdown", "Shutdown"),
                ("battery", "On battery"))
LIGHT_ZONES = (("keyboard", "Keyboard"), ("lightbar", "Lightbar"))

# The tabs under the title, in order: (key, label). The tab shown last is kept on the main window
# (settings_page) for the rest of the session.
PAGES = (("automation", "Automation"), ("battery", "Battery and hardware"), ("keyboard", "Keyboard"),
         ("voice", "Voice and desktop"), ("appearance", "Appearance"))


class Chip(QPushButton):
    """A game in the list. Checked marks the one that is running; only the status changes it."""

    def nextCheckState(self):
        pass


class KeyboardRing(QObject):
    """A tab gets a focus ring only while the keyboard brought the focus to it (Tab), not when the window
    opened or a click did: the "keyboard" property picks the ring in the style sheet."""

    KEYBOARD_REASONS = (Qt.TabFocusReason, Qt.BacktabFocusReason, Qt.ShortcutFocusReason)

    @staticmethod
    def mark(button, keyboard: bool) -> None:
        if bool(button.property("keyboard")) != keyboard:
            button.setProperty("keyboard", keyboard)
            button.style().unpolish(button)
            button.style().polish(button)
            button.update()

    def eventFilter(self, obj, e):
        if e.type() == QEvent.FocusIn:
            self.mark(obj, e.reason() in self.KEYBOARD_REASONS)
        elif e.type() == QEvent.FocusOut:
            self.mark(obj, False)
        return False


def _combo() -> QComboBox:
    combo = QComboBox()
    combo.setCursor(Qt.PointingHandCursor)
    # a long profile or mode name must not widen the window
    combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
    combo.setMinimumContentsLength(4)
    combo.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
    return combo


def _label(text: str, name: str | None = None, align=None) -> QLabel:
    label = QLabel(text)
    if name:
        label.setObjectName(name)
    if align is not None:
        label.setAlignment(align)
    return label


def _card(title: str, info: bool = False):
    """A card with a title (and a dimmed text on the right when info). (frame, layout, info label or None)"""
    frame = QFrame()
    frame.setObjectName("card")
    lay = QVBoxLayout(frame)
    lay.setContentsMargins(u(20), uv(14), u(20), uv(14))
    lay.setSpacing(uv(8))
    head = QHBoxLayout()
    head.setSpacing(u(8))
    head.addWidget(_label(title, "h2"))
    head.addStretch(1)
    right = None
    if info:
        right = _label("", "dim", Qt.AlignRight | Qt.AlignVCenter)
        right.setTextFormat(Qt.PlainText)
        head.addWidget(right)
    lay.addLayout(head)
    return frame, lay, right


def _invalidate(layout) -> None:
    """Drops the sizes a layout and every layout under it remember (a widget's own item keeps its size
    until updateGeometry)."""
    layout.invalidate()
    for i in range(layout.count()):
        item = layout.itemAt(i)
        item.invalidate()
        widget = item.widget()
        inner = item.layout() or (widget.layout() if widget is not None else None)
        if inner is not None:
            _invalidate(inner)
            if widget is not None:
                widget.updateGeometry()


def _fill(combo: QComboBox, items: list, current) -> None:
    """Show items [(text, data)] with current selected, without sending anything; an open list is left alone."""
    if combo.view().isVisible():
        return
    with QSignalBlocker(combo):
        have = [(combo.itemText(i), combo.itemData(i)) for i in range(combo.count())]
        if have != items:
            combo.clear()
            for text, data in items:
                combo.addItem(text, data)
            # wide enough for the longest item, but a long profile name must not widen the window
            combo.setMinimumContentsLength(min(9, max((len(text) for text, _data in items), default=4)))
        combo.setCurrentIndex(next((i for i, (_text, data) in enumerate(items) if data == current), -1))


class SettingsWindow(SceneDialog):
    """Non-modal. Built once by the main window and drawn again from main.status on every status refresh."""

    def __init__(self, main):
        super().__init__(None, Qt.Window)
        self.main = main
        self.settings = main.settings
        self._running_request = None
        self._chip_names: list | None = None
        self._steam_names: dict | None = None      # app id --> name, loaded once a Steam game is listed
        self._steam_request = None
        self.setObjectName("root")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setWindowIcon(main.windowIcon())
        self.setWindowTitle(_("Settings"))
        self.setModal(False)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        head = QHBoxLayout()
        head.setContentsMargins(u(20), uv(18), u(20), uv(10))
        head.addWidget(_label(_("Settings"), "title"))
        head.addStretch(1)
        self.game_now = _label("", "dim")
        self.game_now.setTextFormat(Qt.PlainText)
        head.addWidget(self.game_now)
        outer.addLayout(head)

        # the pages as tabs under the title, built like the Fans and power window's: each page scrolls on its
        # own, a tab with nothing on this machine is hidden and a single tab needs no tab bar (_sync_pages)
        self.tab_seg = Segmented(self._page_clicked, width=0)
        self.tab_seg.setProperty("nav", True)
        self.tab_ring = KeyboardRing(self)
        self.tab_buttons: dict = {}   # key --> tab button
        self.stack = QStackedWidget()
        self.pages: dict = {}         # key --> (scroll area, content widget)
        lays = {}
        for key, label in PAGES:
            button = self.tab_seg.add(key, _(label), stretch=0)
            button.installEventFilter(self.tab_ring)
            self.tab_buttons[key] = button
            content = QWidget()
            lay = QVBoxLayout(content)
            lay.setContentsMargins(u(20), uv(4), u(20), uv(20))
            lay.setSpacing(uv(12))
            scroll = scroll_page(content)
            scroll.setObjectName(f"page_{key}")
            keep_right_edge(scroll, lay, u(20))
            self.stack.addWidget(scroll)
            self.pages[key] = (scroll, content)
            lays[key] = lay
        self.tab_bar = QWidget()
        bar = QHBoxLayout(self.tab_bar)
        bar.setContentsMargins(u(20), 0, u(20), uv(12))
        bar.addWidget(self.tab_seg)
        outer.addWidget(self.tab_bar)
        outer.addWidget(self.stack, 1)

        self._build_matrix(lays["automation"])
        self._build_games(lays["automation"])
        self._build_charge(lays["battery"])
        self._build_system(lays["battery"])
        self._build_keys(lays["keyboard"])
        self._build_kbd_light(lays["keyboard"])
        self._build_devices(lays["battery"])
        self._build_dictation(lays["voice"])
        self._build_mic(lays["voice"])
        self.desktop_card = DesktopCard(self.settings)
        lays["voice"].addWidget(self.desktop_card)
        self._build_general(lays["appearance"])
        self._build_interface(lays["appearance"])
        self._build_about(lays["appearance"])
        for lay in lays.values():
            lay.addStretch(1)
        self.show_page(self.last_page())
        bus.changed.connect(self._style_chips)
        self.ensurePolished()
        self.render()

    @property
    def status(self) -> dict:
        return self.main.status

    # ---- building ----

    def _build_matrix(self, root):
        card = QFrame()
        card.setObjectName("card")
        self.matrix_card = card
        grid = QGridLayout(card)
        grid.setContentsMargins(u(20), uv(14), u(20), uv(16))
        grid.setHorizontalSpacing(u(10))
        grid.setVerticalSpacing(uv(8))
        grid.addWidget(_label(_("What happens when"), "h2"), 0, 0)
        self.matrix_heads = {}
        for column, name in enumerate((_("Plugged in"), _("On battery"), _("In game")), start=1):
            head = _label(name, "dim", Qt.AlignHCenter | Qt.AlignVCenter)
            self.matrix_heads[column] = head
            grid.addWidget(head, 0, column)
        grid.setColumnStretch(0, 3)
        for column in (1, 2, 3):
            grid.setColumnStretch(column, 4)
        self.matrix_labels = {}
        self.cells: dict = {}
        for r, (key, name) in enumerate((("mode", _("Mode")), ("gpu", _("Graphics card")),
                                         ("screen", _("Refresh rate")), ("kbd", _("Keyboard lighting")),
                                         ("kbdlevel", _("Keyboard brightness"))), start=1):
            label = _label(name)
            self.matrix_labels[key] = label
            grid.addWidget(label, r, 0)
            for column in (1, 2, 3):
                combo, dot = _combo(), _label("·", "dim", Qt.AlignCenter)
                # both sit in the same cell; whichever the status can fill is shown
                grid.addWidget(combo, r, column)
                grid.addWidget(dot, r, column)
                self.cells[(key, column)] = (combo, dot)
        # which column decides right now, and the mode it gives: answers "why is it in Turbo?"
        self.matrix_now = _label("", "dim")
        self.matrix_now.setTextFormat(Qt.PlainText)
        self.matrix_now.hide()
        grid.addWidget(self.matrix_now, 6, 0, 1, 4)
        root.addWidget(card)

        c = self.cells
        self.mode_ac, self.mode_battery, self.mode_game = (c[("mode", i)][0] for i in (1, 2, 3))
        # the game runs on the dGPU: Eco would end it and Ultimate needs a reboot
        c[("gpu", 3)][1].setToolTip(_("Cannot be changed while a game is running"))
        self.gpu_ac, self.gpu_battery = c[("gpu", 1)][0], c[("gpu", 2)][0]
        self.screen_ac, self.screen_battery = c[("screen", 1)][0], c[("screen", 2)][0]
        self.kbd_ac, self.kbd_battery, self.kbd_game = (c[("kbd", i)][0] for i in (1, 2, 3))
        self.mode_ac.activated.connect(lambda i: self.set_source_mode("ac", self.mode_ac.itemData(i)))
        self.mode_battery.activated.connect(lambda i: self.set_source_mode("battery", self.mode_battery.itemData(i)))
        self.mode_game.activated.connect(lambda i: self._game_defaults(mode=self.mode_game.itemData(i)))
        self.gpu_ac.activated.connect(lambda _i: self._gpu_changed("ac"))
        self.gpu_battery.activated.connect(lambda _i: self._gpu_changed("battery"))
        self.screen_ac.activated.connect(lambda i: self.main.set_screen_rate("ac", self.screen_ac.itemData(i)))
        self.screen_battery.activated.connect(
            lambda i: self.main.set_screen_rate("battery", self.screen_battery.itemData(i)))
        self.kbd_ac.activated.connect(lambda i: self.main.apply_kbd_profile_id(self.kbd_ac.itemData(i)))
        self.kbd_battery.activated.connect(lambda i: self.set_battery_kbd(self.kbd_battery.itemData(i)))
        self.kbd_game.activated.connect(lambda i: self._game_defaults(profile=self.kbd_game.itemData(i)))
        self.kbd_level_ac, self.kbd_level_battery = c[("kbdlevel", 1)][0], c[("kbdlevel", 2)][0]
        self.kbd_level_ac.activated.connect(lambda i: self.set_kbd_level("ac", self.kbd_level_ac.itemData(i)))
        self.kbd_level_battery.activated.connect(
            lambda i: self.set_kbd_level("battery", self.kbd_level_battery.itemData(i)))

    def _build_games(self, root):
        card, lay, _info = _card(_("Games"))
        lay.itemAt(0).layout().addWidget(_label(_("the In game column applies when one is running"), "dim"))
        self.chips = QWidget()
        self.chip_flow = FlowLayout(self.chips, margin=0, hspacing=u(8), vspacing=uv(8))
        self.add_game_button = QPushButton(_("Add game..."))
        self.add_game_button.setObjectName("btn")
        self.add_game_button.setCursor(Qt.PointingHandCursor)
        self.add_game_button.setStyleSheet("QPushButton::menu-indicator { image:none; width:0; }")
        self.add_game_menu = QMenu(self.add_game_button)
        self.add_game_button.setMenu(self.add_game_menu)
        self.pick_running_action = self.add_game_menu.addAction(_("Pick running game..."), self.pick_running)
        self.add_any_action = self.add_game_menu.addAction(_("Any game"), self.add_any)
        self.add_any_action.setToolTip(_("Any game started by Steam, Heroic or Lutris"))
        self.add_game_menu.setToolTipsVisible(True)
        self.add_steam_action = self.add_game_menu.addAction(_("Steam game..."), self.add_steam)
        self.add_path_action = self.add_game_menu.addAction(_("Program path..."), self.add_path)
        self.add_executable_action = self.add_game_menu.addAction(_("Add executable..."), self.add_executable)
        self.chip_flow.addWidget(self.add_game_button)
        lay.addWidget(self.chips)
        self.games_card = card
        root.addWidget(card)

    def _build_charge(self, root):
        card, lay, self.health = _card(_("Charge"), info=True)
        self.charge_detail = _label("", "dim")
        self.charge_detail.setTextFormat(Qt.PlainText)
        self.charge_detail.setWordWrap(True)
        lay.addWidget(self.charge_detail)
        # live watts, voltage, maker and chemistry: whatever the battery reports
        self.charge_detail2 = _label("", "dim")
        self.charge_detail2.setTextFormat(Qt.PlainText)
        self.charge_detail2.setWordWrap(True)
        lay.addWidget(self.charge_detail2)
        self.charge_once = QPushButton()
        self.charge_once.setObjectName("btn")
        self.charge_once.setCursor(Qt.PointingHandCursor)
        self.charge_once.clicked.connect(self.toggle_full_once)
        lay.addWidget(self.charge_once)
        self.charge_note = _label(_("Charging to 100% once"), "dim")
        self.charge_note.setWordWrap(True)
        lay.addWidget(self.charge_note)
        lay.addStretch(1)
        self.charge_card = card
        card.hide()      # until a status says there is something to show (render)
        root.addWidget(card)

    def _build_keys(self, root):
        card, lay, _info = _card(_("Keys"))
        lay.setSpacing(0)
        self.key_rows = []
        all_actions = tuple((value, _(text)) for value, text in KEY_ACTION_TEXTS)
        for key, label, choices in (
                ("rog_key", _("ROG key"), all_actions),
                ("fan_key", _("Fan key"), (("next_mode", _("Next mode")), ("none", _("Nothing")))),
                ("aura_key", _("Aura key (Fn+F4)"), all_actions)):
            combo = _combo()
            combo.setSizeAdjustPolicy(QComboBox.AdjustToContents)
            for value, text in choices:
                combo.addItem(text, value)
            setattr(self, key, combo)
            combo.activated.connect(lambda _index, key=key: self.set_keyboard_option(key))
            if self.key_rows:
                self.key_rows.append(hline())
            self.key_rows.append(row(label, combo, height=KBD_ROW_HEIGHT))
        self.aura_key_line, self.aura_key_row = self.key_rows[-2:]
        self.fan_led = _combo()
        self.fan_led.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        self.fan_led.addItem(_("Follows mode"), "mode")
        self.fan_led.addItem(_("Off"), "off")
        self.fan_led.activated.connect(lambda _index: self.set_keyboard_option("fan_led"))
        self.fan_led_line = hline()
        self.fan_led_row = row(_("Fan key color"), self.fan_led, height=KBD_ROW_HEIGHT)
        for widget in (*self.key_rows, self.fan_led_line, self.fan_led_row):
            lay.addWidget(widget)
            widget.hide()
        self._build_fn_lock(lay)
        lay.addStretch(1)
        self.keys_card = card
        card.hide()
        root.addWidget(card)

    def _build_fn_lock(self, lay):
        """The keyboard's own Fn lock: shown only when the service found a keyboard that has one."""
        self.fn_lock = Switch(44, 24)
        self.fn_lock.clicked.connect(self.set_fn_lock)
        self.fn_lock_line = hline()
        self.fn_lock_row = row(_("Fn lock"), self.fn_lock, height=KBD_ROW_HEIGHT)
        self.fn_lock_hint = _label(_("On: media keys work without Fn. Off: F1-F12 work without Fn. "
                                     "Fn+Esc changes it too."), "dim")
        self.fn_lock_hint.setWordWrap(True)
        for widget in (self.fn_lock_line, self.fn_lock_row, self.fn_lock_hint):
            lay.addWidget(widget)
            widget.hide()

    def _build_devices(self, root):
        """Boot sound, camera, touchpad, touchscreen and status LEDs: a row only for what this laptop has."""
        card, lay, _info = _card(_("Hardware switches"))
        lay.setSpacing(0)
        self.device_switches, self.device_rows, self.device_lines = {}, {}, {}
        for key, label, explanation in DEVICE_ROWS:
            switch = Switch(44, 24)
            switch.clicked.connect(lambda _checked=False, key=key: self.set_device_switch(key))
            line = hline()
            line_row = row(_(label), switch, height=KBD_ROW_HEIGHT, info=_(explanation) if explanation else "")
            for widget in (line, line_row):
                lay.addWidget(widget)
                widget.hide()
            self.device_switches[key], self.device_rows[key], self.device_lines[key] = switch, line_row, line
        self.device_hint = _label(_("The touchpad and touchscreen switch back on after a restart"), "dim")
        self.device_hint.setWordWrap(True)
        self.device_hint.hide()
        lay.addWidget(self.device_hint)
        self.devices_card = card
        card.hide()
        root.addWidget(card)

    def device_value(self, key, s):
        """The switch state the status reports: None hides the row (an older service reports nothing)."""
        if key == "boot_sound":
            attr = (s.get("attrs") or {}).get("boot_sound")
            return None if not isinstance(attr, dict) or attr.get("current") is None else bool(attr["current"])
        if key == "status_led":
            return s.get("status_led")
        return (s.get("devices") or {}).get(key)

    def _render_devices(self, s):
        shown = 0
        off_input = False
        for key, _label, _explanation in DEVICE_ROWS:
            value = self.device_value(key, s)
            visible = isinstance(value, bool)
            self.device_rows[key].setVisible(visible)
            self.device_lines[key].setVisible(visible and shown > 0)  # a line only between two rows
            shown += visible
            if visible:
                checked = bool(self.main._held("dev_" + key, value))
                self.device_switches[key].setChecked(checked)
                off_input |= key in ("touchpad", "touchscreen") and not checked
        self.device_hint.setVisible(off_input)
        self.devices_card.setVisible(shown > 0)

    def set_device_switch(self, key):
        on = self.device_switches[key].isChecked()
        hold = ("dev_" + key, on)
        if key == "boot_sound":
            self.main.action("set_boot_sound", hold=hold, value=int(on))
        elif key == "status_led":
            self.main.action("set_status_led", hold=hold, value=on)
        else:
            self.main.action("set_device", hold=hold, name=key, enabled=on)

    def _build_kbd_light(self, root):
        """Which keyboard lights stay on in each state (sent to the keyboard, which keeps them), and the
        keyboard light while the screen is off."""
        card, lay, _info = _card(_("Keyboard light states"))
        self.kbd_light_title = lay.itemAt(0).layout().itemAt(0).widget()
        self.light_hint = _label(_("Which lights stay on in each state"), "dim")
        self.light_hint.setWordWrap(True)
        lay.addWidget(self.light_hint)
        self.light_grid_box = QWidget()
        grid = QGridLayout(self.light_grid_box)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(u(10))
        grid.setVerticalSpacing(uv(6))
        for column, (_state, name) in enumerate(LIGHT_STATES, start=1):
            grid.addWidget(_label(_(name), "dim", Qt.AlignHCenter | Qt.AlignVCenter), 0, column)
        grid.setColumnStretch(0, 3)
        self.light_boxes: dict = {}
        self.light_labels: dict = {}
        for r, (zone, name) in enumerate(LIGHT_ZONES, start=1):
            label = _label(_(name))
            self.light_labels[zone] = label
            grid.addWidget(label, r, 0)
            for column, (state, _name) in enumerate(LIGHT_STATES, start=1):
                box = QCheckBox()
                box.setCursor(Qt.PointingHandCursor)
                box.toggled.connect(lambda _on: self.set_light_states())
                grid.addWidget(box, r, column, Qt.AlignHCenter)
                self.light_boxes[(zone, state)] = box
        lay.addWidget(self.light_grid_box)
        self.light_battery_hint = _label(_("On battery replaces Awake while unplugged"), "dim")
        self.light_battery_hint.setWordWrap(True)
        lay.addWidget(self.light_battery_hint)
        self.light_reset = QPushButton(_("Restore defaults"))
        self.light_reset.setObjectName("btn")
        self.light_reset.setCursor(Qt.PointingHandCursor)
        self.light_reset.clicked.connect(self.reset_light_states)
        lay.addWidget(self.light_reset, alignment=Qt.AlignLeft)
        self.light_widgets = (self.light_hint, self.light_grid_box, self.light_battery_hint, self.light_reset)
        self.keep_lit_line = hline()
        lay.addWidget(self.keep_lit_line)
        self.keep_lit = Switch(44, 24)
        self.keep_lit.clicked.connect(self.set_keep_lit)
        self.keep_lit_row = row(_("Keep the keyboard light on when the screen is off"), self.keep_lit,
                                height=KBD_ROW_HEIGHT)
        lay.addWidget(self.keep_lit_row)
        self.kbd_light_card = card
        card.hide()
        root.addWidget(card)

    def _build_general(self, root):
        card = QFrame()
        card.setObjectName("card")
        outer = QVBoxLayout(card)
        outer.setContentsMargins(u(20), uv(12), u(20), uv(12))
        outer.setSpacing(uv(6))
        line = QHBoxLayout()
        line.setSpacing(u(12))
        self.language = _combo()
        self.language.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        self.language.setToolTip(_("Language"))
        for code, native in i18n.LANGUAGES.items():
            self.language.addItem(native, code)
        stored = i18n.normalize(self.settings.value("language", ""))
        self.language.setCurrentIndex(self.language.findData(stored or i18n.current))
        self.language.setEnabled(not os.environ.get("BOREAS_LANG"))  # the variable wins over the setting
        self.language.activated.connect(lambda i: self.set_language(self.language.itemData(i)))
        self.theme_button = QPushButton(_("Theme"))
        self.theme_button.setObjectName("btn")
        self.theme_button.setCursor(Qt.PointingHandCursor)
        self.theme_button.clicked.connect(self.main.open_theme_picker)
        self.autostart = Switch(44, 24)
        self.autostart.setChecked(os.path.exists(AUTOSTART))
        self.autostart.clicked.connect(self.set_autostart)
        line.addWidget(self.language)
        line.addWidget(self.theme_button)
        line.addStretch(1)
        line.addWidget(_label(_("Start at login")))
        line.addWidget(self.autostart)
        outer.addLayout(line)
        self.language_hint = _label(_("Applies after a restart"), "dim")
        self.language_hint.hide()
        outer.addWidget(self.language_hint)
        self.general_card = card
        root.addWidget(card)

    def _build_about(self, root):
        """The version and the two information windows, on one row so the window stays short."""
        card = QFrame()
        card.setObjectName("card")
        line = QHBoxLayout(card)
        line.setContentsMargins(u(20), uv(10), u(20), uv(10))
        line.setSpacing(u(10))
        version = _label(f"Boreas v{__version__}", "dim")
        version.setTextFormat(Qt.PlainText)
        line.addWidget(version)
        line.addStretch(1)
        self.system_info_button = QPushButton(_("System information…"))
        self.updates_button = QPushButton(_("Updates and files…"))
        for button, slot in ((self.system_info_button, self.main.open_system_info),
                             (self.updates_button, self.main.open_updates)):
            button.setObjectName("btn")
            button.setCursor(Qt.PointingHandCursor)
            button.clicked.connect(slot)
            line.addWidget(button)
        self.about_card = card
        root.addWidget(card)

    def _build_interface(self, root):
        """Window and tray preferences of this user: two columns of switches, kept in QSettings."""
        card = QFrame()
        card.setObjectName("card")
        outer = QHBoxLayout(card)
        outer.setContentsMargins(u(20), uv(6), u(20), uv(6))
        outer.setSpacing(u(24))
        left, right = QVBoxLayout(), QVBoxLayout()
        for column in (left, right):
            column.setSpacing(0)
            outer.addLayout(column, 1)

        def switch(on, handler):
            sw = Switch(44, 24)
            sw.setChecked(on)
            sw.clicked.connect(lambda checked: handler(checked))
            return sw

        self.fahrenheit = switch(prefs.TEMP_UNIT == "f", lambda on: self.main.set_temp_unit("f" if on else "c"))
        self.on_top = switch(prefs.get_bool(self.settings, "always_on_top", False), self.main.set_on_top)
        self.on_top_supported = ontop.on_top_supported()
        if not self.on_top_supported:
            # a switch saved on (on another desktop) stays usable, so it can be turned off here
            self.on_top.setEnabled(self.on_top.isChecked())
            self.on_top.setToolTip(_("Not available on this desktop"))
        self.notifications = switch(prefs.get_bool(self.settings, "notifications", True), self.main.set_notifications)
        self.start_in_tray = switch(prefs.get_bool(self.settings, "start_in_tray", True), self.set_start_in_tray)
        self.start_in_tray.setToolTip(_("Used with Start at login"))
        self.on_top_row = row(_("Keep the window on top"), self.on_top, height=44)
        if not self.on_top_supported:
            self.on_top_row.setToolTip(_("Not available on this desktop"))
        self.start_in_tray_row = row(_("Start in the tray"), self.start_in_tray, height=44)
        self.start_in_tray_row.setToolTip(_("Used with Start at login"))
        if not tray.tray_available():
            # no tray to open it from: a hidden start would leave no way to the window
            self.start_in_tray.setToolTip(_("Not available on this desktop"))
            self.start_in_tray_row.setToolTip(_("Not available on this desktop"))
        for i, widget in enumerate((row(_("Show temperatures in Fahrenheit"), self.fahrenheit, height=44),
                                    self.on_top_row,
                                    row(_("Show notifications"), self.notifications, height=44),
                                    self.start_in_tray_row)):
            if i:
                left.addWidget(hline())
            left.addWidget(widget)

        self.tray_style = _combo()
        self.tray_style.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        for text, style in ((_("Colored"), "color"), (_("White"), "light"), (_("Black"), "dark")):
            self.tray_style.addItem(text, style)
        self.tray_style.setCurrentIndex(self.tray_style.findData(prefs.tray_style(self.settings)))
        self.tray_style.activated.connect(lambda i: self.main.set_tray_style(self.tray_style.itemData(i)))
        self.tray_cpu = switch(prefs.get_bool(self.settings, "tray_cpu_temp", False),
                               lambda on: self.main.set_tray_temp("cpu", on))
        self.tray_gpu = switch(prefs.get_bool(self.settings, "tray_gpu_temp", False),
                               lambda on: self.main.set_tray_temp("gpu", on))
        self.tray_gpu_line = hline()
        self.tray_gpu_row = row(_("Show GPU temperature in the tray"), self.tray_gpu, height=44)
        for widget in (row(_("Tray icon"), self.tray_style, height=44), hline(),
                       row(_("Show CPU temperature in the tray"), self.tray_cpu, height=44),
                       self.tray_gpu_line, self.tray_gpu_row):
            right.addWidget(widget)
        for widget in (self.tray_gpu_line, self.tray_gpu_row):  # until a status reports a GPU
            widget.hide()
        right.addStretch(1)
        self.interface_card = card
        root.addWidget(card)

    def _build_dictation(self, root):
        # its own settings, not the service's: drawn by the card itself, never from the status
        self.dictation_card = DictationCard(self.main.dictation)
        root.addWidget(self.dictation_card)

    def _build_system(self, root):
        """Sleep type, the lid, nvidia-powerd on battery and the USB-C charger mode. Each row only when the
        service reports it; the card only when one row is there."""
        card, lay, _info = _card(_("System"))
        lay.setSpacing(0)
        self.mem_sleep = _combo()
        self.mem_sleep.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        self.mem_sleep.activated.connect(lambda i: self.set_mem_sleep(self.mem_sleep.itemData(i)))
        self.mem_sleep_row = row(_("Sleep type"), self.mem_sleep, height=KBD_ROW_HEIGHT, info=_(
            "s2idle wakes fast but uses more battery while asleep. deep saves battery but wakes slower."))
        self.lid_switch = Switch(44, 24)
        self.lid_switch.clicked.connect(self.set_lid_keep_awake)
        self.lid_row = row(_("Keep running with the lid closed"), self.lid_switch, height=KBD_ROW_HEIGHT, info=_(
            "On: the laptop keeps running when you close the lid, even with the Boreas window closed."))
        self.lid_hint = _label("", "dim")
        self.lid_hint.setWordWrap(True)
        self.powerd_switch = Switch(44, 24)
        self.powerd_switch.clicked.connect(self.set_powerd_battery)
        self.powerd_row = row(_("Stop nvidia-powerd on battery"), self.powerd_switch, height=KBD_ROW_HEIGHT, info=_(
            "Saves a little power. The service starts again when the charger is connected."))
        self.mode_usbc = _combo()
        self.mode_usbc.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        self.mode_usbc.activated.connect(lambda i: self.set_source_mode("usbc", self.mode_usbc.itemData(i)))
        self.usbc_row = row(_("USB-C charger"), self.mode_usbc, height=KBD_ROW_HEIGHT,
                            info=_("Mode used when only a USB-C charger is connected."))
        # (name, row, its line above, widgets shown with it)
        self.system_rows = []
        for name, widget, extra in (("mem_sleep", self.mem_sleep_row, ()), ("lid", self.lid_row, (self.lid_hint,)),
                                    ("powerd", self.powerd_row, ()), ("usbc", self.usbc_row, ())):
            line = hline()
            for w in (line, widget, *extra):
                lay.addWidget(w)
                w.hide()
            self.system_rows.append((name, widget, line, extra))
        self._build_reapply(lay)
        self.system_card = card
        card.hide()
        root.addWidget(card)

    def _build_mic(self, root):
        """The virtual microphone: on/off here, the chain in its own window. Reads and writes the user's
        settings only (never the status, never the service)."""
        from . import mic
        self.mic = mic.controller(self.main)
        card = QFrame()
        card.setObjectName("card")
        line = QHBoxLayout(card)
        line.setContentsMargins(u(20), uv(12), u(20), uv(12))
        line.setSpacing(u(12))
        line.addWidget(_label(_("Virtual microphone")))
        line.addWidget(info_icon(_("On: apps get a new microphone called Boreas Microphone, your microphone with "
                                   "the effects you chose.")))
        line.addStretch(1)
        self.mic_settings = QPushButton(_("Settings..."))
        self.mic_settings.setObjectName("btn")
        self.mic_settings.setCursor(Qt.PointingHandCursor)
        self.mic_settings.clicked.connect(lambda: mic.open_window(self.main))
        self.mic_switch = Switch(44, 24)
        self.mic_switch.setChecked(self.mic.cfg["enabled"])
        self.mic_switch.clicked.connect(lambda: self.mic.update(enabled=self.mic_switch.isChecked()))
        self.mic.changed.connect(lambda: isValid(self.mic_switch) and self.mic_switch.setChecked(
            self.mic.cfg["enabled"]))
        line.addWidget(self.mic_settings)
        line.addWidget(self.mic_switch)
        self.mic_card = card
        root.addWidget(card)

    def _build_reapply(self, lay):
        """How often the service checks the power limits and fan curves against the firmware."""
        self.reapply = _combo()
        self.reapply.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        self.reapply.activated.connect(lambda i: self.set_reapply(self.reapply.itemData(i)))
        self.reapply_line = hline()
        self.reapply_row = row(_("Rewrite power and fan limits"), self.reapply, height=KBD_ROW_HEIGHT,
                               info=_("Checks the saved power limits and fan curves at this interval and writes them again only if the firmware has changed them. Use it if the BIOS overrides your limits."))
        for widget in (self.reapply_line, self.reapply_row):
            lay.addWidget(widget)
            widget.hide()

    # ---- drawing ----

    def render(self):
        """Draw from the main window's status. Nothing here sends a command."""
        s = self.status
        if not s:
            # no service yet: the cards that need one stay hidden, and so do their tabs
            self._sync_pages()
            self.fit()
            return
        held = self.main._held
        game = s.get("game_active")
        self.game_now.setText(_("now: {game}").format(game=self.game_label(game["match"])) if game else "")
        self.game_now.setVisible(bool(game))
        self._render_matrix_now(s, game)

        # Mode
        mode_items = [(mode_name(m), m["id"]) for m in s.get("modes", [])]
        # a service from before the In game mode has no set_source_mode either: the row is hidden
        has_modes = "game_mode" in s and ("mode_ac" in s or "mode_battery" in s)
        self._cell("mode", 1, has_modes, mode_items, held("mode_ac", s.get("mode_ac")))
        self._cell("mode", 2, has_modes, mode_items, held("mode_battery", s.get("mode_battery")))
        self._cell("mode", 3, has_modes, [(_("Unchanged"), None)] + mode_items,
                   held("game_mode", s.get("game_mode")))
        self._row_visible("mode", has_modes)

        self._render_gpu(s.get("gpu"))

        # Refresh rate: the two stored choices, or the current rate until one is stored
        rates = list(getattr(self.main, "screen_rates", []) or [])
        stored_ac, stored_battery = self.main.stored_screen_rates()
        current = getattr(self.main, "screen_current", None)
        rate_items = [(f"{rate} Hz", rate) for rate in rates]
        self._cell("screen", 1, bool(rates), rate_items, stored_ac if stored_ac is not None else current)
        self._cell("screen", 2, bool(rates), rate_items, stored_battery if stored_battery is not None else current)
        self._cell("screen", 3, False, [], None)
        self._row_visible("screen", bool(rates))

        # Keyboard lighting
        profiles = sorted(s.get("kbd_profiles", []), key=lambda p: p["name"].casefold())
        named = [(p["name"], p["id"]) for p in profiles]
        has_kbd = bool(s.get("aura_device"))
        self._cell("kbd", 1, has_kbd, [(_("Default"), None)] + named,
                   held("kbd_profile", s.get("kbd_profile_active")))
        self._cell("kbd", 2, has_kbd and "battery_kbd_profile" in s, [(_("Unchanged"), None)] + named,
                   held("battery_kbd_profile", s.get("battery_kbd_profile")))
        self._cell("kbd", 3, has_kbd and "game_profile" in s, [(_("Unchanged"), None)] + named,
                   held("game_profile", s.get("game_profile")))
        self._row_visible("kbd", has_kbd)
        self._render_kbd_levels(s)

        self._render_games(s)
        self._render_charge(s.get("battery") or {})
        self._render_keys(s)
        self._render_devices(s)
        self._render_system(s)
        self._render_reapply(s)
        self._render_kbd_light(s)
        self.autostart.setChecked(os.path.exists(AUTOSTART))
        self._render_interface(s)
        self._sync_pages()
        self.fit()
        # a row hidden in this pass only invalidates its layout on the next event-loop turn: measure again then
        QTimer.singleShot(0, self, self.fit)

    def _render_interface(self, s):
        self.start_in_tray.setEnabled(self.autostart.isChecked())
        has_gpu = bool(s.get("gpu"))
        self.tray_gpu_line.setVisible(has_gpu)
        self.tray_gpu_row.setVisible(has_gpu)

    def _cell(self, key, column, available, items, current):
        combo, dot = self.cells[(key, column)]
        combo.setVisible(available)
        dot.setVisible(not available)
        if available:
            _fill(combo, items, current)

    def _row_visible(self, key, visible):
        self.matrix_labels[key].setVisible(visible)
        for column in (1, 2, 3):
            combo, dot = self.cells[(key, column)]
            if not visible:
                combo.hide()
                dot.hide()

    def _gpu_shown(self, g) -> str:
        """The GPU mode the card on the main page shows: the choice in flight, else the target."""
        active = g["mode"]
        target = self.status.get("gpu_target") or active
        if target == "optimized" and not g.get("has_optimized", g.get("has_eco")):
            target = active
        return self.main._held("gpu", target if target == "optimized" else active)

    def _render_gpu(self, g):
        offered = bool(g) and bool(g.get("has_eco") or g.get("mode") in ("ultimate", "smart"))
        if not offered:
            self._cell("gpu", 1, False, [], None)
            self._cell("gpu", 2, False, [], None)
            self._cell("gpu", 3, False, [], None)
            self._row_visible("gpu", False)
            return
        shown = self._gpu_shown(g)
        if shown in GPU_PAIRS:
            items = [(_("Standard"), "standard")] + ([(_("Eco"), "eco")] if g.get("has_eco") else [])
            ac, battery = GPU_PAIRS[shown]
            enabled = True
        else:
            # Ultimate (and Smart) are not a pair of choices: both show the mode and cannot be changed here
            name = {"ultimate": _("Ultimate"), "smart": _("Smart")}.get(shown, shown)
            items, ac, battery, enabled = [(name, shown)], shown, shown, False
        self._cell("gpu", 1, True, items, ac)
        self._cell("gpu", 2, True, items, battery)
        self.gpu_ac.setEnabled(enabled)
        self.gpu_battery.setEnabled(enabled)
        self._cell("gpu", 3, False, [], None)
        self._row_visible("gpu", True)

    def _render_games(self, s):
        bindings = s.get("game_profiles", [])
        names = [b["match"] for b in bindings]
        if self._steam_names is None and self._steam_request is None \
                and any(name.startswith(GAME_STEAM) for name in names):
            self._load_steam_names()
        if names != self._chip_names and not any(c.menu() is not None and c.menu().isVisible()
                                                 for c in self._chips()):
            for chip in self._chips():
                self.chip_flow.removeWidget(chip)
                chip.hide()
                chip.deleteLater()
            self.chip_flow.takeAt(self.chip_flow.count() - 1)  # the add button goes last again
            for name in names:
                chip = Chip(self.game_label(name).replace("&", "&&"))
                chip.setProperty("match", name)
                chip.setObjectName("btn")
                chip.setCheckable(True)
                chip.setCursor(Qt.PointingHandCursor)
                chip.setToolTip(self.game_tooltip(name))
                menu = QMenu(chip)
                menu.aboutToShow.connect(lambda menu=menu, name=name: self._fill_game_menu(menu, name))
                self._fill_game_menu(menu, name)
                chip.setMenu(menu)
                self.chip_flow.addWidget(chip)
                # shown now, also while its tab is not the one open: the window's height counts it
                chip.show()
            self.chip_flow.addWidget(self.add_game_button)
            self._chip_names = names
            self._style_chips()
        active = (s.get("game_active") or {}).get("match")
        for chip in self._chips():
            chip.setChecked(chip.property("match") == active)
        # a service from before the game modes cannot take a binding with a mode
        self.add_game_button.setEnabled("game_mode" in s)
        self.pick_running_action.setEnabled(self._running_request is None)
        # a service from before the game rules would store "@any" as a program name
        rules = bool(s.get("game_rules"))
        self.add_any_action.setEnabled(rules and GAME_ANY not in names)
        self.add_steam_action.setEnabled(rules and self._steam_request is None)
        self.add_path_action.setEnabled(rules)

    def _chips(self) -> list:
        return [item.widget() for item in (self.chip_flow.itemAt(i) for i in range(self.chip_flow.count()))
                if item.widget() is not None and item.widget() is not self.add_game_button]

    def _style_chips(self):
        # no rule for a checked button exists in the shared style: the running game gets an accent border
        for chip in self._chips():
            chip.setStyleSheet(f"QPushButton:checked {{ border-color:{T['blue']}; font-weight:600; }}"
                               "QPushButton::menu-indicator { image:none; width:0; }")

    def _render_charge(self, bat):
        has_limit = bool(bat.get("limit"))
        self.charge_card.setVisible(has_limit)
        if not has_limit:
            return
        health = bat.get("health")
        self.health.setText(_("Health {n}%").format(n=health) if health is not None else "")
        full, design, cycles = bat.get("energy_full_wh"), bat.get("energy_design_wh"), bat.get("cycles")
        detail = []
        if full is not None and design is not None:
            detail.append(_("{full} of {design} Wh").format(full=f"{full:.1f}", design=f"{design:.1f}"))
        if cycles is not None:
            detail.append(_("{n} cycles").format(n=cycles))
        self.charge_detail.setText(" · ".join(detail))
        self.charge_detail.setVisible(bool(detail))
        detail2 = [f"{bat['power_w']} W"] if bat.get("power_w") else []
        if bat.get("voltage_v"):
            detail2.append(_("Voltage {v} V").format(v=bat["voltage_v"]))
        if bat.get("manufacturer"):
            detail2.append(_("Manufacturer {name}").format(name=bat["manufacturer"]))
        if bat.get("technology"):
            detail2.append(_("Technology {name}").format(name=bat["technology"]))
        self.charge_detail2.setText(" · ".join(detail2))
        self.charge_detail2.setVisible(bool(detail2))
        once = bool(self.main._held("full_once", bool(bat.get("full_once"))))
        self.charge_once.setText(_("Cancel") if once else _("Charge to 100% once"))
        # a service from before this button does not report full_once; on battery the service refuses to
        # start it (Cancel always works)
        self.charge_once.setVisible("full_once" in bat)
        self.charge_once.setEnabled(once or bool(self.status.get("ac", True)))
        self.charge_note.setVisible(once)
        # an older service gives none of these: an empty card says nothing
        self.charge_card.setVisible(health is not None or bool(detail) or bool(detail2) or "full_once" in bat)

    def _render_keys(self, s):
        keys_listening = bool(s.get("keys_listening"))
        has_layout = bool(s.get("aura_layout"))  # the service names a layout only for per-key keyboards
        for widget in self.key_rows:
            widget.setVisible(keys_listening)
        self.fan_led_row.setVisible(has_layout)
        # the Fan key color needs a line above it only under the key rows
        self.fan_led_line.setVisible(has_layout and keys_listening)
        fn_lock = s.get("fn_lock") or {}
        fn_lock_available = bool(fn_lock.get("available"))
        self.fn_lock_line.setVisible(fn_lock_available and (keys_listening or has_layout))
        self.fn_lock_row.setVisible(fn_lock_available)
        self.fn_lock_hint.setVisible(fn_lock_available)
        with QSignalBlocker(self.fn_lock):  # None: Boreas does not know the state, shown off
            self.fn_lock.setChecked(self.main._held("fn_lock", fn_lock.get("value")) is True)
        self.keys_card.setVisible(keys_listening or has_layout or fn_lock_available)
        for key, default in (("rog_key", "open"), ("fan_key", "next_mode"), ("aura_key", "none"),
                             ("fan_led", "mode")):
            combo = getattr(self, key)
            current = self.main._held(key, s.get(key, default))
            if key in ("rog_key", "aura_key"):
                # an action this laptop or session cannot run is left out, unless it is the one set
                _fill(combo, [(_(text), value) for value, text in KEY_ACTION_TEXTS
                              if value == current or self.key_action_available(value, s)], current)
            elif not combo.view().isVisible():
                with QSignalBlocker(combo):
                    combo.setCurrentIndex(combo.findData(current))
        # a service from before the Aura key does not report it: no row
        self.aura_key_row.setVisible(keys_listening and "aura_key" in s)
        self.aura_key_line.setVisible(keys_listening and "aura_key" in s)

    def key_action_available(self, action, s) -> bool:
        if action in SERVICE_KEY_ACTIONS:
            return action in (s.get("key_actions") or ())
        if action in ("mic_mute", "speaker_mute"):
            return sessionactions.audio_available()
        if action == "refresh_rate":
            return bool(getattr(self.main, "screen_rates", None))
        return True

    def _render_system(self, s):
        held = self.main._held
        ms = s.get("mem_sleep")
        if ms:
            wanted = held("mem_sleep", ms.get("wanted"))
            options = list(ms.get("options") or [])
            if ms.get("wanted") and ms["wanted"] not in options:
                options.append(ms["wanted"])  # no longer offered: still shown, so it can be cleared
            _fill(self.mem_sleep, [(_("Default"), None)] + [(o, o) for o in options], wanted)
        lid = s.get("lid") or {}
        has_lid = bool(lid.get("present"))
        if has_lid:
            on = bool(held("lid_keep_awake", lid.get("keep_awake")))
            self.lid_switch.setChecked(on)
            hints = []
            if lid.get("logind") == "ignore":
                hints.append(_("The system already ignores the lid (logind)."))
            kde = "KDE" in os.environ.get("XDG_CURRENT_DESKTOP", "").upper().split(":")
            if kde:
                # PowerDevil holds its own lid block and acts on the lid itself: the service's block changes
                # nothing there. The switch stays usable only to turn it off.
                hints.append(_("KDE may still sleep on lid close. Set it in System Settings --> Power Management."))
            self.lid_switch.setEnabled(on or not kde)
            self.lid_hint.setText("\n".join(hints))
        pd = s.get("powerd")
        if pd:
            self.powerd_switch.setChecked(bool(held("powerd_battery_stop", pd.get("stop_on_battery"))))
        usbc = bool(s.get("usbc_possible")) and "mode_usbc" in s
        if usbc:
            modes = [(mode_name(m), m["id"]) for m in s.get("modes", [])]
            _fill(self.mode_usbc, [(_("Same as on AC"), None)] + modes, held("mode_usbc", s.get("mode_usbc")))
        shown = False
        wanted_rows = {"mem_sleep": bool(ms), "lid": has_lid, "powerd": bool(pd), "usbc": usbc}
        for name, widget, line, extra in self.system_rows:
            visible = wanted_rows[name]
            widget.setVisible(visible)
            line.setVisible(visible and shown)
            for w in extra:
                w.setVisible(visible and bool(w.text()))
            shown = shown or visible
        self._system_rows_shown = shown
        self.system_card.setVisible(shown)

    def _render_reapply(self, s):
        # an older service has no such setting; a machine without power limits or fan curves has nothing to check
        attrs = s.get("attrs") or {}
        shown = "reapply_seconds" in s and (any(n.startswith(("ppt_", "nv_")) for n in attrs)
                                            or bool(s.get("fan_curves")))
        rows_above = getattr(self, "_system_rows_shown", False)
        self.reapply_line.setVisible(shown and rows_above)   # a line only under another row of the System card
        self.reapply_row.setVisible(shown)
        self.system_card.setVisible(rows_above or shown)
        if not shown:
            return
        current = self.main._held("reapply_seconds", s.get("reapply_seconds") or 0)
        items = [(_(text), value) for text, value in REAPPLY_CHOICES]
        if current not in [value for _text, value in items]:
            items.append((_("Every {n} seconds").format(n=current), current))  # set from the command line
        _fill(self.reapply, items, current)

    def _render_kbd_levels(self, s):
        """Keyboard brightness plugged in and on battery: only with a backlight and a service that has both."""
        held = self.main._held
        top = min(3, (s.get("kbd") or {}).get("max") or 0)
        shown = bool(top) and "kbd_brightness_battery" in s
        levels = [(_("Off"), 0)] + [(str(n), n) for n in range(1, top + 1)]
        ac_level = held("kbd_brightness_ac", s.get("kbd_brightness_ac"))
        if ac_level is None and s.get("ac", True):
            ac_level = (s.get("kbd") or {}).get("brightness")     # never set in Boreas: what the keyboard shows
        self._cell("kbdlevel", 1, shown, levels, ac_level)
        self._cell("kbdlevel", 2, shown, [(_("Unchanged"), None)] + levels,
                   held("kbd_brightness_battery", s.get("kbd_brightness_battery")))
        self._cell("kbdlevel", 3, False, [], None)
        self._row_visible("kbdlevel", shown)

    def _render_kbd_light(self, s):
        zones = list(s.get("kbd_power_zones") or [])
        has_kbd = bool(s.get("aura_device")) or bool((s.get("kbd") or {}).get("max"))
        has_keep = has_kbd and "kbd_keep_lit" in s
        for widget in self.light_widgets:
            widget.setVisible(bool(zones))
        self.keep_lit_line.setVisible(bool(zones) and has_keep)
        self.keep_lit_row.setVisible(has_keep)
        self.kbd_light_card.setVisible(bool(zones) or has_keep)
        # without light states the card holds only the screen-off switch: a title that says so
        self.kbd_light_title.setText(_("Keyboard light states") if zones else _("Keyboard lighting"))
        table = self.main._held("kbd_power", s.get("kbd_power")) or {}
        for (zone, state), box in self.light_boxes.items():
            box.setVisible(zone in zones)
            with QSignalBlocker(box):
                box.setChecked(bool((table.get(zone) or {}).get(state, True)))
        for zone, label in self.light_labels.items():
            label.setVisible(zone in zones)
        reports = s.get("screen_awake") is not None
        with QSignalBlocker(self.keep_lit):
            self.keep_lit.setChecked(bool(self.main._held("kbd_keep_lit", s.get("kbd_keep_lit"))))
        self.keep_lit.setEnabled(reports)
        self.keep_lit_row.setToolTip("" if reports else _("This screen does not report its power state"))

    # ---- pages ----

    PAGE_CARDS = {"automation": ("matrix_card", "games_card"),
                  "battery": ("charge_card", "system_card", "devices_card"),
                  "keyboard": ("keys_card", "kbd_light_card"),
                  "voice": ("dictation_card", "mic_card", "desktop_card"),
                  "appearance": ("general_card", "interface_card", "about_card")}

    def page_shown(self, key) -> bool:
        """A tab is listed while one of its cards is shown on this machine."""
        return any(not getattr(self, name).isHidden() for name in self.PAGE_CARDS[key])

    def visible_pages(self) -> list:
        return [key for key, _label in PAGES if not self.tab_buttons[key].isHidden()]

    def current_page(self) -> str:
        page = self.stack.currentWidget()
        return next((key for key, (scroll, _content) in self.pages.items() if scroll is page), PAGES[0][0])

    def _sync_pages(self):
        shown = [key for key, _label in PAGES if self.page_shown(key)]
        for key, button in self.tab_buttons.items():
            button.setVisible(key in shown)
        self.tab_bar.setVisible(len(shown) > 1)
        if self.current_page() not in shown and shown:
            # the tab shown has emptied: the remembered one if it is back, else the first one listed
            last = self.last_page()
            self.show_page(last if last in shown else shown[0], remember=False)

    def show_page(self, key, remember: bool = True):
        keys = [k for k, _label in PAGES]
        if key not in keys:
            key = keys[0]
        if self.tab_buttons[key].isHidden():
            shown = self.visible_pages()
            key = shown[0] if shown else key
        self.tab_seg.set_checked(key)
        self.stack.setCurrentWidget(self.pages[key][0])
        if remember:
            self.main.settings_page = key
        if self.isVisible():
            self.fit()   # the same size unless the tab's content changed while it was not shown

    def last_page(self) -> str:
        """The tab chosen last in this session (the main window lives as long as the session)."""
        return getattr(self.main, "settings_page", None) or PAGES[0][0]

    def _page_clicked(self, key):
        self.show_page(key)

    def page_height(self, key, width: int) -> int:
        """The height a tab's content needs at the window width, so it shows without scrolling."""
        _scroll, content = self.pages[key]
        # a tab that is not shown does not update its layouts by itself: measure it afresh
        _invalidate(content.layout())
        content.layout().activate()
        return max(content.heightForWidth(width), content.sizeHint().height(), content.minimumSizeHint().height())

    def _match_combo_widths(self):
        """The drop-downs of one card are as wide as the widest of them, so their left edges line up too
        (each one follows its own longest entry)."""
        groups = ((self.rog_key, self.fan_key, self.aura_key, self.fan_led),
                  (self.mem_sleep, self.mode_usbc, self.reapply))
        for group in groups:
            for combo in group:
                combo.setMinimumWidth(0)
            width = max(combo.sizeHint().width() for combo in group)
            for combo in group:
                combo.setMinimumWidth(width)

    def fit(self):
        """A fixed size: as wide as the widest tab's content needs (the automation table never clipped) and as
        tall as the tallest tab shown on this machine, so the window does not jump between tabs and a short tab
        does not leave a large empty area. Never taller than 90 % of the screen's free height: a taller tab
        scrolls on its own."""
        self._match_combo_widths()
        need = 0
        for key, (scroll, content) in self.pages.items():
            lay = content.layout()
            lay.activate()
            need = max(need, lay.minimumSize().width() + scroll.verticalScrollBar().sizeHint().width())
        margins = self.layout().contentsMargins()
        self.tab_seg.ensurePolished()
        bar = self.tab_seg.minimumSizeHint().width() + u(40)
        width = max(u(720), need + margins.left() + margins.right(), bar)
        # the title row and the tab bar above the pages
        chrome = margins.top() + margins.bottom()
        for item in (self.layout().itemAt(i) for i in range(self.layout().count())):
            if item.widget() is not self.stack and (item.widget() is None or not item.widget().isHidden()):
                chrome += item.sizeHint().height()
        tallest = max((self.page_height(key, width) for key in self.visible_pages()), default=0)
        height = max(uv(320), chrome + tallest)
        screen = self.screen()
        if screen is not None:
            free = screen.availableGeometry()
            height = min(height, max(uv(320), int(free.height() * 0.9)))
            width = min(width, max(u(550), int(free.width() * 0.95)))
        if (self.width(), self.height()) != (width, height) or self.minimumSize() != self.maximumSize():
            self.setFixedSize(width, height)

    def reveal(self):
        self.render()
        if self.isMinimized():
            self.showNormal()
        else:
            self.show()
        self.raise_()
        self.activateWindow()

    # ---- the grid ----

    def set_source_mode(self, source, mode):
        self.main.action("set_source_mode", hold=(f"mode_{source}", mode), source=source, mode=mode)

    def _game_defaults(self, mode=_UNSET, profile=_UNSET):
        """Both fields go every time: the service replaces the pair."""
        s, held = self.status, self.main._held
        new_mode = held("game_mode", s.get("game_mode")) if mode is _UNSET else mode
        new_profile = held("game_profile", s.get("game_profile")) if profile is _UNSET else profile
        hold = ("game_mode", new_mode) if mode is not _UNSET else ("game_profile", new_profile)
        self.main.action("set_game_defaults", hold=hold, mode=new_mode, profile=new_profile)

    def set_battery_kbd(self, profile):
        self.main.action("set_battery_kbd_profile", hold=("battery_kbd_profile", profile), profile=profile)

    def _gpu_changed(self, source):
        """Plugged in Eco forces Eco on battery, and Standard on battery forces Standard when plugged in. Without
        Optimized the two move together."""
        g = self.status.get("gpu") or {}
        has_optimized = g.get("has_optimized", g.get("has_eco"))
        ac, battery = self.gpu_ac.currentData(), self.gpu_battery.currentData()
        if source == "ac":
            if ac == "eco":
                battery = "eco"
            elif not has_optimized:
                battery = "standard"
        else:
            if battery == "standard":
                ac = "standard"
            elif not has_optimized:
                ac = "eco"
        target = PAIR_GPU.get((ac, battery))
        for combo, value in ((self.gpu_ac, ac), (self.gpu_battery, battery)):
            with QSignalBlocker(combo):
                combo.setCurrentIndex(combo.findData(value))
        if target is not None and target != self._gpu_shown(g):
            self.main.set_gpu(target)

    # ---- games ----

    def _binding(self, match):
        return next((b for b in self.status.get("game_profiles", []) if b["match"] == match), None)

    def _fill_game_menu(self, menu, match):
        s = self.status
        menu.clear()
        binding = self._binding(match) or {}
        modes = [(_("Default"), None)] + [(mode_name(m), m["id"]) for m in s.get("modes", [])]
        profiles = [(_("Default"), None)] + [
            (p["name"], p["id"]) for p in sorted(s.get("kbd_profiles", []), key=lambda p: p["name"].casefold())]
        for title, field, choices in ((_("Mode while playing"), "mode", modes),
                                      (_("Keyboard lighting"), "profile", profiles)):
            sub = menu.addMenu(title)
            if field == "mode" and "game_mode" not in s:
                sub.setEnabled(False)
            for text, value in choices:
                action = sub.addAction(text.replace("&", "&&"))
                action.setCheckable(True)
                action.setChecked(binding.get(field) == value)
                action.triggered.connect(lambda _checked=False, f=field, v=value: self.bind_game(match, **{f: v}))
        menu.addAction(_("Remove"), lambda: self.unbind_game(match))

    def bind_game(self, match, mode=_UNSET, profile=_UNSET):
        """Upsert: both fields go every time, the one not being changed as it is now."""
        try:
            match = normalize_game_match(match)     # the service stores the name this way: look up the same one
        except ValueError:
            pass                                    # let the service refuse it with its own message
        binding = self._binding(match) or {}
        self.main.action("game_bind", match=match,
                         profile=binding.get("profile") if profile is _UNSET else profile,
                         mode=binding.get("mode") if mode is _UNSET else mode)

    def unbind_game(self, match):
        self.main.action("game_unbind", match=match)

    def _add_game(self, match):
        # a program already in the list keeps what it has
        self.bind_game(match)

    def add_executable(self):
        path, _filter = QFileDialog.getOpenFileName(self, _("Add executable..."))
        if path:
            self._add_game(os.path.basename(path.replace("\\", "/")))

    def _render_matrix_now(self, s, game):
        """Mark the column that applies now (In game while a bound game runs, else by the power source) and say
        which mode is running. Without a power source the service is too old to say: nothing is marked."""
        if game:
            column, where = 3, f'{_("In game")} ({self.game_label(game["match"])})'
        elif isinstance(s.get("ac"), bool):
            column, where = (1, _("Plugged in")) if s["ac"] else (2, _("On battery"))
        else:
            column, where = None, ""
        for c, head in self.matrix_heads.items():
            name = "" if c == column else "dim"
            if head.objectName() != name:
                head.setObjectName(name)
                head.style().unpolish(head)
                head.style().polish(head)
        mode = next((m for m in s.get("modes", []) if m.get("id") == s.get("mode")), None)
        parts = [where] + ([f'{_("Mode")}: {mode_name(mode)}'] if mode else [])
        self.matrix_now.setText(_("In effect now: {what}").format(what=" · ".join(parts)) if column else "")
        self.matrix_now.setVisible(column is not None)

    def game_label(self, match):
        """What a chip shows for a binding: the reserved forms get a readable name."""
        if match == GAME_ANY:
            return _("Any game")
        if match.startswith(GAME_STEAM):
            appid = match[len(GAME_STEAM):]
            name = (self._steam_names or {}).get(appid)
            return "Steam: " + name if name else _("Steam game {id}").format(id=appid)
        if match.startswith(GAME_PATH):
            return os.path.basename(match[len(GAME_PATH):])
        return match

    def game_tooltip(self, match):
        if match == GAME_ANY:
            return _("Any game started by Steam, Heroic or Lutris")
        if match.startswith(GAME_PATH):
            return match[len(GAME_PATH):]
        return self.game_label(match)

    def _load_steam_names(self):
        token = object()
        self._steam_request = token

        def done(reply):
            if self._steam_request is not token:
                return
            self._steam_request = None
            self._steam_names = reply if isinstance(reply, dict) else {}
            self._chip_names = None             # draw the chips again with the names
            if isValid(self):
                self.render()
        run_async(steam.names, done)

    def add_any(self):
        self._add_game(GAME_ANY)

    def add_steam(self):
        token = object()
        self._steam_request = token
        self.add_steam_action.setEnabled(False)

        def done(reply):
            if self._steam_request is not token:
                return
            self._steam_request = None
            self.add_steam_action.setEnabled(True)
            found = reply if isinstance(reply, list) else []
            self._steam_names = dict(found)
            if not found:
                QMessageBox.information(self, _("Games"), _("No Steam games found."))
                return
            items = [f"{name} ({appid})" for appid, name in found]
            choice, accepted = QInputDialog.getItem(self, _("Steam game..."), _("Games"), items, 0, False)
            if accepted and choice in items:
                self._chip_names = None
                self._add_game(GAME_STEAM + found[items.index(choice)][0])
        run_async(steam.installed, done)

    def add_path(self):
        path, _filter = QFileDialog.getOpenFileName(self, _("Program path..."))
        if not path:
            return
        path = os.path.realpath(path)
        if path.lower().endswith(".exe"):
            # a Windows game runs as wine-preloader: its own path never shows up, its name does
            self._add_game(os.path.basename(path))
            return
        try:
            with open(path, "rb") as f:
                magic = f.read(11)
        except OSError:
            magic = b""
        if magic[8:10] == b"AI" or path.lower().endswith(".appimage"):
            # an AppImage runs from a temporary mount, so its path never shows up
            QMessageBox.information(self, _("Games"), _("Start the AppImage, then pick it with {action}")
                                    .format(action=_("Pick running game...")))
            return
        if magic[:4] != b"\x7fELF":
            # a script never is /proc/PID/exe, its interpreter is
            QMessageBox.warning(self, _("Games"), _("Pick a program file, not a script."))
            return
        self._add_game(GAME_PATH + path)

    def pick_running(self):
        token = object()
        self._running_request = token
        self.pick_running_action.setEnabled(False)

        def done(reply):
            if self._running_request is not token:
                return
            self._cancel_running()
            if isinstance(reply, Exception):
                QMessageBox.warning(self, _("Games"), tr_msg(str(reply)))
                return
            candidates = reply.get("processes", [])
            if not candidates:
                QMessageBox.information(self, _("Games"), _("No running programs found."))
                return
            match, accepted = QInputDialog.getItem(
                self, _("Pick running game..."), _("Executable"), candidates, 0, False)
            if accepted and match in candidates:
                self._add_game(match)
        run_async(lambda: self.main.call("processes"), done)

    def _cancel_running(self):
        self._running_request = None
        if isValid(self.pick_running_action):
            self.pick_running_action.setEnabled(True)

    def done(self, result):
        # closing the window drops a process list still on its way
        self._cancel_running()
        if self._steam_request is not None:     # and a Steam library read
            self._steam_request = None
            if isValid(self.add_steam_action):
                self.add_steam_action.setEnabled(True)
        super().done(result)

    # ---- charge, keys, general ----

    def toggle_full_once(self):
        once = bool(self.main._held("full_once", bool((self.status.get("battery") or {}).get("full_once"))))
        self.main.action("charge_full_once", hold=("full_once", not once), on=not once)

    def set_kbd_level(self, source, level):
        if source == "ac":
            self.main.action("set_kbd_ac", hold=("kbd_brightness_ac", level), brightness=level)
        else:
            self.main.action("set_kbd_battery", hold=("kbd_brightness_battery", level), brightness=level)

    def set_keep_lit(self):
        on = self.keep_lit.isChecked()
        self.main.action("set_kbd_keep_lit", hold=("kbd_keep_lit", on), value=on)

    def set_light_states(self):
        """Any box: the whole table goes (the zones this keyboard has)."""
        zones = list(self.status.get("kbd_power_zones") or [])
        if not zones:
            return       # no light states known: an empty table would mean nothing
        full = {zone: {state: self.light_boxes[(zone, state)].isChecked() for state, _name in LIGHT_STATES}
                for zone, _name in LIGHT_ZONES}
        table = {zone: states for zone, states in full.items() if zone in zones}
        self.main.action("set_kbd_power", hold=("kbd_power", full), table=table)

    def reset_light_states(self):
        full = {zone: {state: True for state, _name in LIGHT_STATES} for zone, _name in LIGHT_ZONES}
        self.main.action("set_kbd_power", hold=("kbd_power", full), table=None)

    def set_keyboard_option(self, key):
        value = getattr(self, key).currentData()
        self.main.action("set_" + key, hold=(key, value), value=value)

    def set_fn_lock(self):
        value = self.fn_lock.isChecked()
        self.main.action("set_fn_lock", hold=("fn_lock", value), value=value)

    def set_mem_sleep(self, value):
        self.main.action("set_mem_sleep", hold=("mem_sleep", value), value=value)

    def set_lid_keep_awake(self):
        on = self.lid_switch.isChecked()
        self.main.action("set_lid_keep_awake", hold=("lid_keep_awake", on), value=on)

    def set_powerd_battery(self):
        on = self.powerd_switch.isChecked()
        self.main.action("set_powerd_battery", hold=("powerd_battery_stop", on), value=on)
    def set_reapply(self, value):
        self.main.action("set_reapply", hold=("reapply_seconds", value), value=value)

    def set_language(self, code):
        """Only saves the choice: the language changes at the next start."""
        self.settings.setValue("language", code)
        self.settings.sync()
        self.language_hint.setVisible(code != i18n.current)
        self.fit()

    def set_autostart(self):
        if self.autostart.isChecked():
            os.makedirs(os.path.dirname(AUTOSTART), exist_ok=True)
            with open(AUTOSTART, "w") as f:
                f.write(autostart_entry(prefs.get_bool(self.settings, "start_in_tray", True)))
        elif os.path.exists(AUTOSTART):
            os.remove(AUTOSTART)
        self.start_in_tray.setEnabled(self.autostart.isChecked())

    def set_start_in_tray(self, on):
        """Saved, and the login entry follows it if Boreas wrote that entry (one edited by hand is left alone)."""
        self.settings.setValue("start_in_tray", bool(on))
        try:
            with open(AUTOSTART) as f:
                current = f.read()
        except OSError:
            return
        if current in (autostart_entry(True), autostart_entry(False)) and current != autostart_entry(on):
            with open(AUTOSTART, "w") as f:
                f.write(autostart_entry(on))
