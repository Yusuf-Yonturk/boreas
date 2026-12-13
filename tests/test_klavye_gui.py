"""Keyboard light controls in the window (headless): random color, gradient and zone test, keyboard
brightness per power source, keyboard light states and the screen-off option.
python3 -m unittest discover -s tests"""

import unittest
from unittest.mock import patch

try:
    from . import test_gui as tg
except ImportError:
    import test_gui as tg

from boreas import i18n  # noqa: E402
from boreas.gui import app as A  # noqa: E402
from boreas.gui import keys as K  # noqa: E402
from boreas.gui import lighting as L  # noqa: E402
from boreas.gui import profile as G  # noqa: E402
from boreas.gui import settings as S  # noqa: E402

qa = tg.qa
BASE = {**tg.TestHeldSelection.STATUS, "aura_device": True,
        "aura": {"mode": "static", "color": [255, 0, 0], "color2": None, "speed": "normal"},
        "aura_modes": ["static", "keys", "gradient", "zonetest", "breathe", "star", "rainbow", "heatmap"]}


class LightingWindow(tg.CardwireIsolation):
    """The profile editor (same controls as the keyboard card); every command recorded."""

    def setUp(self):
        super().setUp()
        self.main = A.MainWindow()
        self.main.timer.stop()
        self.w = G.ProfileEditor(self.main)
        self.w.settings = tg.FakeSettings(aura_color="#00ff00")
        self.w.color2 = None
        self.main.status = dict(BASE)
        self.main.busy = True
        self.sent = []
        self.main.action = lambda cmd, **kw: self.sent.append((cmd, kw))
        self.w.render()

    def tearDown(self):
        self.main.quitting = True
        self.main.tray.hide()
        self.w.close()

    def choose(self, mode):
        self.w.aura_mode.setCurrentIndex(self.w.aura_mode.findData(mode))
        self.w.set_aura()

    def last(self):
        return self.sent[-1][1]


class TestRandomColor(LightingWindow):
    def test_static_gets_a_new_full_hue(self):
        w = self.w
        with patch.object(L.random, "randrange", return_value=200):
            w.aura_random.click()
        color = A.QColor.fromHsv(200, 255, 255)
        self.assertEqual(self.sent[-1][0], "set_aura")
        self.assertEqual((self.last()["mode"], self.last()["color"]), ("static", list(color.getRgb()[:3])))
        self.assertEqual(w.settings.values["aura_color"], color.name())

    def test_hue_close_to_the_current_one_is_drawn_again(self):
        picks = iter([10, 20, 120])                                # red is hue 0: 10 and 20 are too close
        with patch.object(L.random, "randrange", side_effect=lambda n: next(picks)):
            self.assertEqual(L.random_hue(0), 120)
        with patch.object(L.random, "randrange", return_value=5):
            self.assertEqual(L.random_hue(0), 180)                 # never a loop without end

    def test_firmware_random_effects_send_black_and_show_a_rainbow(self):
        w = self.w
        self.choose("star")
        w.aura_random.click()
        self.assertEqual((self.last()["mode"], self.last()["color"]), ("star", [0, 0, 0]))
        self.assertIn("qlineargradient", w.aura_color.styleSheet())
        self.assertEqual(w.settings.values["aura_color"], "#00ff00")   # the swatch color is kept

    def test_leaving_a_firmware_random_effect_gives_the_saved_color_back(self):
        w = self.w
        self.main.status = {**BASE, "aura": {"mode": "star", "color": [0, 0, 0], "speed": "normal"}}
        w.render()                                                 # the status says black (random)
        self.assertEqual(w.color.getRgb()[:3], (0, 0, 0))
        self.choose("static")
        self.assertEqual(self.last()["color"], [0, 255, 0])        # not a dark keyboard
        self.assertNotIn("qlineargradient", w.aura_color.styleSheet())

    def test_black_picked_by_hand_stays(self):
        w = self.w
        self.choose("star")
        with patch.object(L.QColorDialog, "getColor", return_value=A.QColor(0, 0, 0)):
            w.pick_color()
        self.choose("static")
        self.assertEqual(self.last()["color"], [0, 0, 0])

    def test_black_picked_by_hand_stays_after_the_next_status(self):
        w = self.w
        self.choose("star")
        with patch.object(L.QColorDialog, "getColor", return_value=A.QColor(0, 0, 0)):
            w.pick_color()
        self.main.status = {**BASE, "aura": {"mode": "star", "color": [0, 0, 0], "speed": "normal"}}
        w.render()                                                 # the service now says star with black
        self.assertNotIn("qlineargradient", w.aura_color.styleSheet())
        self.choose("static")
        self.assertEqual(self.last()["color"], [0, 0, 0])

    def test_one_color_keyboard_never_gets_black(self):
        self.main.status["aura_one_color"] = True
        self.choose("breathe")
        with patch.object(L.random, "randrange", return_value=240):
            self.w.aura_random.click()
        self.assertNotEqual(self.last()["color"], [0, 0, 0])
        self.assertEqual(self.last()["color"], list(A.QColor.fromHsv(240, 255, 255).getRgb()[:3]))

    def test_hidden_where_the_effect_has_no_color(self):
        w = self.w
        for mode, shown in (("static", True), ("star", True), ("keys", False), ("heatmap", False),
                            ("zonetest", False)):
            with self.subTest(mode=mode):
                self.choose(mode)
                self.assertEqual(w.aura_random.isHidden(), not shown)
        self.assertEqual(w.aura_random.text(), i18n._("Random"))
        self.assertEqual(w.aura_random.toolTip(), i18n._("Pick a random color"))

    def test_wide_editor_keeps_random_next_to_two_colors(self):
        self.choose("breathe")
        self.assertFalse(self.w.aura_random.isHidden())

    def test_main_card_leaves_random_out_next_to_two_colors(self):
        # the main card's effect row is narrow: two swatches and Random would squeeze the effect name
        m = self.main
        for mode, color2, shown in (("static", None, True), ("breathe", [0, 0, 255], False),
                                    ("gradient", [0, 0, 255], False), ("star", None, True)):
            with self.subTest(mode=mode):
                m.status = {**BASE, "aura": {"mode": mode, "color": [255, 0, 0], "color2": color2,
                                             "speed": "normal"}}
                m._render_lighting(m)
                self.assertEqual(m.aura_mode.currentData(), mode)
                self.assertEqual(m.aura_random.isHidden(), not shown)


class TestPaintModesInTheWindow(LightingWindow):
    def test_gradient_offers_two_colors_and_no_speed(self):
        w = self.w
        self.assertEqual(w.aura_mode.itemText(w.aura_mode.findData("gradient")), i18n._("Gradient"))
        self.choose("gradient")
        self.assertFalse(w.aura_color.isHidden())
        self.assertFalse(w.aura_color2.isHidden())
        self.assertFalse(w.aura_speed.isEnabled())

    def test_gradient_without_a_second_color_sends_one(self):
        self.choose("gradient")
        self.assertEqual(self.last()["color"], [255, 0, 0])
        self.assertEqual(self.last()["color2"], list(A.QColor.fromHsv(120, 255, 255).getRgb()[:3]))

    def test_zone_test_has_no_color_no_speed_and_explains_itself(self):
        w = self.w
        index = w.aura_mode.findData("zonetest")
        self.assertEqual(w.aura_mode.itemText(index), i18n._("Zone test"))
        hint = i18n._("Paints eight colors from left to right to check the zones")
        self.assertEqual(w.aura_mode.itemData(index, tg.Qt.ToolTipRole), hint)
        self.choose("zonetest")
        self.assertTrue(w.aura_color.isHidden() and w.aura_color2.isHidden())
        self.assertFalse(w.aura_speed.isEnabled())
        self.assertEqual(w.aura_mode.toolTip(), hint)
        self.assertEqual(self.last()["mode"], "zonetest")
        self.choose("static")
        self.assertEqual(w.aura_mode.toolTip(), "")

    def test_not_offered_when_the_service_does_not_list_them(self):
        self.main.status = {**BASE, "aura_modes": ["static", "breathe"]}
        self.w.render()
        self.assertLess(self.w.aura_mode.findData("gradient"), 0)


class TestRandomKeyColors(tg.CardwireIsolation):
    def test_selected_keys_get_their_own_colors_until_apply(self):
        applied = []
        editor = K.KeyColorsEditor("strix17", {}, lambda colors, done: applied.append(colors))
        self.addCleanup(editor.close)
        self.assertEqual(editor.random_button.text(), i18n._("Random colors"))
        editor.random_button.click()
        self.assertFalse(editor.dirty)                             # nothing selected: nothing changes
        for key in ("esc", "w", "space"):
            editor.buttons[key].click()
        hues = iter([0, 120, 240])
        with patch.object(K.random, "randrange", side_effect=lambda n: next(hues)):
            editor.random_button.click()
        self.assertTrue(editor.dirty)
        self.assertEqual([editor.colors[k] for k in ("esc", "w", "space")],
                         [[255, 0, 0], [0, 255, 0], [0, 0, 255]])
        self.assertTrue(all(c == [0, 0, 0] for k, c in editor.colors.items() if k not in ("esc", "w", "space")))
        self.assertEqual(applied, [])
        editor.apply_button.click()
        self.assertEqual(applied[0]["w"], [0, 255, 0])


class SettingsLight(tg.CardwireIsolation):
    FULL = {**tg.TestSettingsWindow.FULL, "kbd": {"brightness": 2, "max": 3},
            "kbd_brightness_ac": 2, "kbd_brightness_battery": None,
            "kbd_keep_lit": False, "screen_awake": True,
            "kbd_power": {"keyboard": {s: True for s in ("boot", "awake", "sleep", "shutdown", "battery")},
                          "lightbar": {s: True for s in ("boot", "awake", "sleep", "shutdown", "battery")}},
            "kbd_power_zones": ["keyboard", "lightbar"]}

    def setUp(self):
        super().setUp()
        patcher = patch.object(A, "run_async", lambda *a, **k: None)
        patcher.start()
        self.addCleanup(patcher.stop)
        with patch.object(A, "QSettings", lambda *args: tg.FakeSettings()), \
                patch.object(A.QTimer, "singleShot", lambda *args: None):
            self.w = A.MainWindow()
        self.w.timer.stop()
        self.w.update_timer.stop()
        self.w.busy = False
        self.w.status = dict(self.FULL)
        self.sent = []
        self.w.action = lambda cmd, after=None, **kw: self.sent.append((cmd, kw))
        self.w._apply_rate = lambda hz: None
        self.w.render()

    def tearDown(self):
        if self.w.settings_window is not None:
            self.w.settings_window.close()
        self.w.quitting = True
        self.w.tray.hide()
        self.w.close()

    def window(self, **status):
        self.w.status = {**self.FULL, **status}
        self.w.open_settings()
        return self.w.settings_window

    pick = staticmethod(tg.TestSettingsWindow.pick)
    items = staticmethod(tg.TestSettingsWindow.items)


class TestKeyboardBrightnessRow(SettingsLight):
    def test_row_shows_both_levels(self):
        sw = self.window()
        self.assertFalse(sw.matrix_labels["kbdlevel"].isHidden())
        self.assertEqual(sw.matrix_labels["kbdlevel"].text(), i18n._("Keyboard brightness"))
        self.assertEqual(self.items(sw.kbd_level_ac), [(i18n._("Off"), 0), ("1", 1), ("2", 2), ("3", 3)])
        self.assertEqual(self.items(sw.kbd_level_battery)[0], (i18n._("Unchanged"), None))
        self.assertEqual((sw.kbd_level_ac.currentData(), sw.kbd_level_battery.currentData()), (2, None))
        self.assertTrue(sw.cells[("kbdlevel", 3)][0].isHidden())
        self.assertEqual(self.sent, [])

    def test_hidden_without_a_backlight_or_on_an_older_service(self):
        sw = self.window(kbd={"brightness": None, "max": None})
        self.assertTrue(sw.matrix_labels["kbdlevel"].isHidden())
        self.assertTrue(sw.kbd_level_ac.isHidden() and sw.kbd_level_battery.isHidden())
        old = {k: v for k, v in self.FULL.items() if k != "kbd_brightness_battery"}
        self.w.status = old
        self.w.render()
        self.assertTrue(sw.matrix_labels["kbdlevel"].isHidden())

    def test_cells_send_their_own_commands(self):
        sw = self.window()
        self.pick(sw.kbd_level_battery, 1)
        self.assertEqual(self.sent[-1],
                         ("set_kbd_battery", {"hold": ("kbd_brightness_battery", 1), "brightness": 1}))
        self.pick(sw.kbd_level_battery, None)
        self.assertEqual(self.sent[-1][1]["brightness"], None)
        self.pick(sw.kbd_level_ac, 0)
        self.assertEqual(self.sent[-1], ("set_kbd_ac", {"hold": ("kbd_brightness_ac", 0), "brightness": 0}))


class TestLightStatesCard(SettingsLight):
    def boxes(self, sw, zone):
        return [sw.light_boxes[(zone, state)] for state, _name in S.LIGHT_STATES]

    def test_card_with_both_rows(self):
        sw = self.window()
        sw.show()
        sw.show_page("keyboard")
        qa.processEvents()
        self.assertTrue(sw.kbd_light_card.isVisible())
        self.assertTrue(all(b.isVisible() and b.isChecked() for zone in ("keyboard", "lightbar")
                            for b in self.boxes(sw, zone)))
        self.assertTrue(sw.light_reset.isVisible())
        self.assertEqual(self.sent, [])

    def test_lightbar_row_only_when_listed_and_card_hidden_without_anything(self):
        sw = self.window(kbd_power_zones=["keyboard"])
        sw.show()
        qa.processEvents()
        self.assertTrue(all(b.isHidden() for b in self.boxes(sw, "lightbar")))
        self.assertTrue(sw.light_labels["lightbar"].isHidden())
        self.assertFalse(sw.light_labels["keyboard"].isHidden())
        self.w.status = {k: v for k, v in self.FULL.items()
                         if k not in ("kbd_keep_lit", "kbd_power", "kbd_power_zones")}
        self.w.render()
        self.assertTrue(sw.kbd_light_card.isHidden())
        self.w.status = {**self.FULL, "kbd_power_zones": []}
        self.w.render()
        self.assertFalse(sw.kbd_light_card.isHidden())             # the screen-off option is left
        self.assertEqual(sw.kbd_light_title.text(), i18n._("Keyboard lighting"))
        self.w.status = dict(self.FULL)
        self.w.render()
        self.assertEqual(sw.kbd_light_title.text(), i18n._("Keyboard light states"))
        self.w.status = {**self.FULL, "kbd_power_zones": []}
        self.w.render()
        self.assertTrue(sw.light_reset.isHidden())
        self.assertTrue(sw.light_grid_box.isHidden())

    def test_one_box_sends_the_whole_table_of_listed_zones(self):
        sw = self.window(kbd_power_zones=["keyboard"])
        sw.light_boxes[("keyboard", "sleep")].click()
        cmd, kw = self.sent[-1]
        self.assertEqual(cmd, "set_kbd_power")
        expected = {s: s != "sleep" for s in ("awake", "boot", "sleep", "shutdown", "battery")}
        self.assertEqual(kw["table"], {"keyboard": expected})
        self.assertEqual(kw["hold"][0], "kbd_power")
        self.assertFalse(kw["hold"][1]["keyboard"]["sleep"])
        self.assertEqual(len(self.sent), 1)

    def test_status_is_drawn_without_sending(self):
        power = {**self.FULL["kbd_power"], "keyboard": {**self.FULL["kbd_power"]["keyboard"], "boot": False}}
        sw = self.window(kbd_power=power)
        self.assertFalse(sw.light_boxes[("keyboard", "boot")].isChecked())
        self.assertTrue(sw.light_boxes[("keyboard", "awake")].isChecked())
        self.assertEqual(self.sent, [])

    def test_restore_defaults(self):
        sw = self.window()
        sw.light_reset.click()
        cmd, kw = self.sent[-1]
        self.assertEqual((cmd, kw["table"]), ("set_kbd_power", None))
        self.assertTrue(all(all(states.values()) for states in kw["hold"][1].values()))


class TestKeepLitSwitch(SettingsLight):
    def test_switch_follows_status_and_sends(self):
        sw = self.window(kbd_keep_lit=True)
        self.assertTrue(sw.keep_lit.isChecked())
        self.assertTrue(sw.keep_lit.isEnabled())
        sw.keep_lit.click()
        self.assertEqual(self.sent[-1], ("set_kbd_keep_lit", {"hold": ("kbd_keep_lit", False), "value": False}))

    def test_disabled_when_the_screen_does_not_report(self):
        sw = self.window(screen_awake=None)
        self.assertFalse(sw.keep_lit.isEnabled())
        self.assertEqual(sw.keep_lit_row.toolTip(), i18n._("This screen does not report its power state"))

    def test_hidden_without_a_keyboard_light(self):
        sw = self.window(aura_device=False, kbd={}, kbd_power_zones=[])
        self.assertTrue(sw.kbd_light_card.isHidden())


def tearDownModule():
    """Delete the windows these tests opened, as test_gui does: later setStyleSheet calls in the
    same process (the theme tests) would otherwise restyle every leftover widget."""
    from PySide6.QtCore import QEvent
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance()
    if app is None:
        return
    for window in app.topLevelWidgets():
        window.close()
        window.deleteLater()
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


if __name__ == "__main__":
    unittest.main()

