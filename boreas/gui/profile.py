"""Non-modal editor for the selected keyboard profile and its games."""

from __future__ import annotations

import os

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QDialog, QFileDialog, QFrame, QHBoxLayout, QInputDialog, QListWidget,
                               QListWidgetItem, QMenu, QMessageBox, QPushButton, QVBoxLayout, QWidget)
from shiboken6 import isValid

from ..i18n import _, tr_msg
from .common import run_async, u, uv
from .keys import KeyColorsEditor
from .lighting import KeyboardLighting
from .scenes import SceneDialog
from .widgets import card, scroll_page


def profile_button(symbol):
    button = QPushButton(symbol)
    button.setObjectName("btn")
    button.setFixedSize(uv(42), uv(42))
    button.setCursor(Qt.PointingHandCursor)
    button.setStyleSheet("QPushButton { padding:0; }")
    return button


def confirm_plain(parent, title: str, text: str) -> bool:
    """A yes/no question whose text is never read as markup.

    QMessageBox.question guesses the format: a name that comes from the service and looks like
    HTML would be rendered, and an <img> in it makes the window read a local file."""
    box = QMessageBox(QMessageBox.Question, title, text, QMessageBox.Yes | QMessageBox.No, parent)
    box.setTextFormat(Qt.PlainText)
    return box.exec() == QMessageBox.Yes


def profile_name(parent, title, initial=""):
    name, accepted = QInputDialog.getText(parent, title, _("Profile name:"), text=initial)
    if not accepted:
        return None
    name = name.strip()
    if not 1 <= len(name) <= 40:
        QMessageBox.warning(parent, title, _("Profile name must be 1 to 40 characters."))
        return None
    return name


class ProfileEditor(SceneDialog, KeyboardLighting):
    def __init__(self, main):
        super().__init__(None, Qt.Window)
        self.main = main
        self.settings = main.settings
        self.profile_id = None
        self._loaded = False
        self._keys_staged = False
        self._running_request = None
        self.key_editor = None
        self._layout_name = None
        self._content_height = None
        self._brightness_drag = None
        self.setObjectName("root")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setWindowIcon(main.windowIcon())
        self.setModal(False)
        outer = QVBoxLayout(self)
        content = QWidget()
        self.body = QVBoxLayout(content)
        self.more_button = profile_button("⋯")
        self.more_button.setStyleSheet(self.more_button.styleSheet() +
                                       "QPushButton::menu-indicator { image:none; width:0; }")
        self.profile_menu = QMenu(self.more_button)
        self.more_button.setMenu(self.profile_menu)
        self.rename_action = self.profile_menu.addAction(_("Rename"), self.rename_profile)
        self.duplicate_action = self.profile_menu.addAction(_("Duplicate"), self.duplicate_profile)
        self.delete_action = self.profile_menu.addAction(_("Delete"), self.delete_profile)
        self.body.addWidget(self.more_button, alignment=Qt.AlignRight | Qt.AlignAbsolute)

        self.lighting_card = QFrame()
        self.lighting_card.setObjectName("card")
        lighting = QVBoxLayout(self.lighting_card)
        lighting.setContentsMargins(u(20), uv(6), u(20), uv(6))
        lighting.setSpacing(0)
        self._build_lighting(lighting)
        self.kbd_level.sliderPressed.connect(self._start_brightness_drag)
        self.body.addWidget(self.lighting_card)

        self.games_card, games, self.game_now = card(_("Games"))
        self.game_now.setObjectName("dim")
        self.game_now.setTextFormat(Qt.PlainText)
        self.bindings = QListWidget()
        self.fit_bindings()
        games.addWidget(self.bindings)
        footer = QHBoxLayout()
        self.add_game_button = QPushButton(_("Add game..."))
        self.add_game_button.setObjectName("btn")
        self.add_game_menu = QMenu(self.add_game_button)
        self.add_game_button.setMenu(self.add_game_menu)
        self.pick_running_action = self.add_game_menu.addAction(_("Pick running game..."), self.pick_running)
        self.add_executable_action = self.add_game_menu.addAction(_("Add executable..."), self.add_executable)
        self.remove_btn = QPushButton(_("Remove"))
        self.remove_btn.setObjectName("btn")
        self.remove_btn.clicked.connect(self.remove_binding)
        self.bindings.currentItemChanged.connect(self._remove_enabled)
        footer.addWidget(self.add_game_button)
        footer.addStretch(1)
        footer.addWidget(self.remove_btn)
        games.addLayout(footer)
        self.body.addWidget(self.games_card)
        self.body.addStretch(1)
        self.scroll = scroll_page(content)
        outer.addWidget(self.scroll)
        self.finished.connect(self._discard_edits)
        self.setScreen(main.screen())
        available = self.screen().availableGeometry()
        self.setFixedWidth(min(u(780), max(1, available.width() - 40)))
        self.setMaximumHeight(max(1, available.height() - 40))
        self.setMinimumHeight(min(uv(280), self.maximumHeight()))
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.ensurePolished()
        self.render()

    @property
    def status(self):
        return self.main.status

    def selected_profile(self):
        return next((p for p in self.status.get("kbd_profiles", []) if p["id"] == self.profile_id), None)

    def render(self):
        selected = self.status.get("kbd_profile_active")
        if not any(p["id"] == selected for p in self.status.get("kbd_profiles", [])):
            selected = None
        changed = not self._loaded or selected != self.profile_id
        if changed:
            self._cancel_running()
            self._keys_staged = False
        self.profile_id = selected
        profile = self.selected_profile()
        available = bool(self.status.get("aura_device"))
        name = profile["name"] if profile else _("Default")
        self.setWindowTitle(_("Profile: {name}").format(name=name))
        self.games_card.setVisible(profile is not None)
        self.games_card.setEnabled(available)
        # Default cannot be renamed, deleted or bound to a game.
        self.more_button.setVisible(profile is not None)
        self.more_button.setEnabled(available and profile is not None)
        for action in self.profile_menu.actions():
            action.setEnabled(self.more_button.isEnabled())

        aura = self.status.get("aura") or {}
        if aura.get("mode") == "keys":
            self._keys_staged = False
        self._render_lighting(self.main, profile_changed=changed, keep_effect=self._keys_staged)
        self._render_keys(aura, changed)
        self._render_games()
        self._fit_content()
        self._loaded = True

    def _fit_content(self):
        if self._content_height is None or self.height() == self._content_height:
            margins = self.layout().contentsMargins()
            height = self.body.sizeHint().height() + margins.top() + margins.bottom()
            self.resize(self.width(), min(height, self.maximumHeight()))
            self._content_height = self.height()

    def showEvent(self, event):
        super().showEvent(event)
        # Qt can update the size hint when it first lays out the visible rows.
        QTimer.singleShot(0, self, self._fit_content)

    def _discard_edits(self, _result):
        self._cancel_running()
        self._keys_staged = False
        self._loaded = False
        self._brightness_drag = None
        if self.key_editor is not None:
            self.key_editor.discard_edits()

    def _render_keys(self, aura, profile_changed):
        layout = self.status.get("aura_layout")
        if layout and layout != self._layout_name:
            if self.key_editor is not None:
                self.body.removeWidget(self.key_editor)
                self.key_editor.hide()
                self.key_editor.deleteLater()
            self._layout_name = layout
            self.key_editor = KeyColorsEditor(layout, {}, self.apply_key_colors, self)
            self.body.insertWidget(1, self.key_editor)
            profile_changed = True
        if self.key_editor is not None:
            self.key_editor.setVisible(bool(layout))
            self.key_editor.setEnabled(bool(layout and self.status.get("aura_device")))
            # The per-key layout has no hardware zone mapping. Use the main color for zones.
            colors = {} if aura.get("mode") in ("static", "zones") else aura.get("keys") or {}
            color = (0, 0, 0) if colors else aura.get("color", self.color.getRgb()[:3])
            self.key_editor.load_colors(colors, default=color, force=profile_changed)

    def _color_target(self):
        return self.profile_id

    def _start_brightness_drag(self):
        self._brightness_drag = (self.profile_id,)  # None is a valid profile during a drag

    def set_kbd(self):
        profile_id = self._brightness_drag[0] if self._brightness_drag else self.profile_id
        self._brightness_drag = None
        self._write_brightness(self.kbd_level.value(), profile_id)

    def _brightness_action(self, action):
        # Qt has updated the slider position but has not yet propagated the value.
        value, profile_id = self.kbd_level.sliderPosition(), self.profile_id
        self.main._slider_action(action, lambda: self._write_brightness(value, profile_id))

    def _write_brightness(self, value, profile_id):
        hold = ("kbd", value) if profile_id == self.profile_id else None
        self.main.action("set_kbd", hold=hold, brightness=value, profile=profile_id)

    def fit_bindings(self):
        """Three rows tall in the typeface of the theme in use."""
        self.bindings.ensurePolished()
        self.bindings.setFixedHeight(3 * (self.bindings.fontMetrics().height() + uv(5))
                                     + 2 * self.bindings.frameWidth())

    def staged_aura(self):
        if not self.isVisible() or not self._keys_staged:
            return None
        editor = self.key_editor
        if editor is not None and (editor.dirty or any(any(rgb) for rgb in editor.colors.values())):
            return {**self._shown_aura("keys"), "keys": editor.copy_colors()}
        return self._shown_aura("static")

    def rename_profile(self):
        profile = self.selected_profile()
        if profile:
            name = profile_name(self, _("Rename"), profile["name"])
            if name is not None:
                self.main.action("kbd_profile_rename", id=profile["id"], name=name)

    def duplicate_profile(self):
        profile = self.selected_profile()
        if profile:
            name = profile_name(self, _("Duplicate"), _("{name} copy").format(name=profile["name"]))
            if name is not None:
                self.main.action("kbd_profile_duplicate", id=profile["id"], name=name)

    def delete_profile(self):
        profile = self.selected_profile()
        if profile and confirm_plain(self, _("Delete"), _("Delete keyboard profile {name}?").format(
                name=profile["name"])):
            self.main.action("kbd_profile_delete", id=profile["id"])

    def _render_games(self):
        selected = self.bindings.currentItem()
        match = selected.data(Qt.UserRole) if selected else None
        rows = [b["match"] for b in self.status.get("game_profiles", []) if b["profile"] == self.profile_id]
        if rows != [self.bindings.item(i).text() for i in range(self.bindings.count())]:
            self.bindings.clear()
            for name in rows:
                item = QListWidgetItem(name)
                item.setData(Qt.UserRole, name)
                self.bindings.addItem(item)
                if name == match:
                    self.bindings.setCurrentItem(item)
        active = self.status.get("game_active")
        now = _("now: {game}").format(game=active["match"]) if active and active["profile"] == self.profile_id else ""
        self.game_now.setText(now)
        self.game_now.setVisible(bool(now))
        self._remove_enabled()
        available = bool(self.selected_profile() and self.status.get("aura_device"))
        self.add_executable_action.setEnabled(available)
        self.pick_running_action.setEnabled(available and self._running_request is None)

    def _remove_enabled(self, *_args):
        self.remove_btn.setEnabled(self.bindings.currentItem() is not None)

    def _bind(self, match, profile_id):
        if profile_id is not None and profile_id == self.profile_id and self.selected_profile():
            self.main.action("game_bind", match=match, profile=profile_id)

    def add_executable(self):
        if not self.selected_profile():
            return
        profile_id = self.profile_id
        path, _filter = QFileDialog.getOpenFileName(self, _("Add executable..."))
        if path:
            self._bind(os.path.basename(path.replace("\\", "/")), profile_id)

    def pick_running(self):
        if not self.selected_profile():
            return
        token = object()
        profile_id = self.profile_id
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
                self._bind(match, profile_id)
        run_async(lambda: self.main.call("processes"), done)

    def _cancel_running(self):
        self._running_request = None
        if isValid(self.pick_running_action):
            self.pick_running_action.setEnabled(bool(self.selected_profile() and self.status.get("aura_device")))

    def remove_binding(self):
        current = self.bindings.currentItem()
        if self.selected_profile() and current is not None:
            self.main.action("game_unbind", match=current.data(Qt.UserRole))

    def set_aura(self, *_args):
        self._show_color2()
        self._fit_content()
        # Entering per-key mode stages the drawing; Apply is the only key-color write.
        mode = self.aura_mode.currentData()
        self._keys_staged = mode == "keys" and (self.status.get("aura") or {}).get("mode") != "keys"
        if mode != "keys":
            self.main.action("set_aura", profile=self.profile_id, **self._shown_aura(mode))

    def set_speed(self, *_args):
        speed = self.aura_speed.currentData()
        mode = self.aura_mode.currentData()
        if self._keys_staged:
            # Change the speed of the live effect while the drawing waits for Apply.
            lighting = dict(self.status.get("aura") or self._shown_aura("static"))
            lighting.pop("keys", None)
        elif mode == "keys":
            lighting = {"mode": mode}  # the daemon retains the stored key colors
        else:
            lighting = self._shown_aura(mode)
        lighting["speed"] = speed
        self.main.action("set_aura", profile=self.profile_id, hold=(("aura_speed", self.profile_id), speed), **lighting)

    def apply_key_colors(self, colors, completed):
        self.main.action("set_aura", mode="keys", keys=colors, speed=self.aura_speed.currentData(),
                         profile=self.profile_id, completed=completed)

