"""The System card and the battery details in the Settings window, and the charge presets (headless)."""

import os
import unittest
from unittest.mock import patch

try:
    from . import test_gui as TG
except ImportError:
    import test_gui as TG

from boreas import i18n  # noqa: E402

SYSTEM = {"mem_sleep": {"options": ["s2idle", "deep"], "current": "s2idle", "wanted": None, "supported": True},
          "lid": {"present": True, "keep_awake": False, "held": False, "logind": "ignore"},
          "powerd": {"installed": True, "stop_on_battery": False, "stopped": False},
          "mode_usbc": None, "charger": "barrel", "usbc_possible": True}


class TestSystemCard(TG.TestSettingsWindow):
    """Reuses the Settings window fixture; only the tests below run here (see load_tests)."""

    def setUp(self):
        patcher = patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "GNOME"})
        patcher.start()
        self.addCleanup(patcher.stop)
        super().setUp()

    def full(self, **extra):
        return {**self.FULL, **SYSTEM, **extra}

    def window(self, status=None):
        """The System card and the Charge card are on the Battery and system page: show that page."""
        sw = super().window(status)
        sw.show_page("battery")
        return sw

    def test_old_status_hides_the_card(self):
        sw = self.window(self.OLD)
        self.assertTrue(sw.system_card.isHidden())
        sw = self.window(self.FULL)  # the battery and keys of a newer service, no System keys
        self.assertTrue(sw.system_card.isHidden())

    def test_full_status_shows_every_row(self):
        sw = self.window(self.full())
        self.assertTrue(sw.system_card.isVisible())
        for row in (sw.mem_sleep_row, sw.lid_row, sw.powerd_row, sw.usbc_row):
            self.assertTrue(row.isVisible(), row)
        self.assertEqual(self.sent, [])

    def test_sleep_type(self):
        sw = self.window(self.full())
        self.assertEqual(self.items(sw.mem_sleep), [(i18n._("Default"), None), ("s2idle", "s2idle"), ("deep", "deep")])
        self.assertIsNone(sw.mem_sleep.currentData())
        self.pick(sw.mem_sleep, "deep")
        self.pick(sw.mem_sleep, None)
        self.assertEqual(self.sent, [("set_mem_sleep", {"hold": ("mem_sleep", "deep"), "value": "deep"}),
                                     ("set_mem_sleep", {"hold": ("mem_sleep", None), "value": None})])
        # stored, but the firmware no longer offers it: still listed, so Default can clear it
        self.w.status = self.full(mem_sleep={"options": ["s2idle"], "current": "s2idle", "wanted": "deep",
                                             "supported": False})
        self.w.hold.clear()
        self.w.render()
        self.assertTrue(sw.mem_sleep_row.isVisible())
        self.assertEqual([d for _t, d in self.items(sw.mem_sleep)], [None, "s2idle", "deep"])
        self.assertEqual(sw.mem_sleep.currentData(), "deep")
        status = self.full()
        del status["mem_sleep"]
        self.w.status = status
        self.w.render()
        self.assertTrue(sw.mem_sleep_row.isHidden())

    def test_lid_switch_and_hints(self):
        sw = self.window(self.full())
        self.assertTrue(sw.lid_switch.isEnabled())
        self.assertTrue(sw.lid_hint.isVisible())
        self.assertEqual(sw.lid_hint.text(), i18n._("The system already ignores the lid (logind)."))
        sw.lid_switch.click()
        self.assertEqual(self.sent, [("set_lid_keep_awake", {"hold": ("lid_keep_awake", True), "value": True})])
        self.w.status = self.full(lid={"present": True, "keep_awake": False, "held": False, "logind": "suspend"})
        self.w.hold.clear()
        self.w.render()
        self.assertTrue(sw.lid_hint.isHidden())
        self.w.status = self.full(lid={"present": False, "keep_awake": False, "held": False, "logind": None})
        self.w.render()
        self.assertTrue(sw.lid_row.isHidden() and sw.lid_hint.isHidden())
        status = self.full()
        del status["lid"]
        self.w.status = status
        self.w.render()
        self.assertTrue(sw.lid_row.isHidden())

    def test_on_kde_the_switch_only_turns_off(self):
        with patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "KDE"}):
            sw = self.window(self.full())
            self.assertFalse(sw.lid_switch.isEnabled())
            self.assertIn(i18n._("KDE may still sleep on lid close. Set it in System Settings --> Power Management."),
                          sw.lid_hint.text())
            self.w.status = self.full(lid={"present": True, "keep_awake": True, "held": True, "logind": None})
            self.w.render()
            self.assertTrue(sw.lid_switch.isEnabled() and sw.lid_switch.isChecked())
            sw.lid_switch.click()
        self.assertEqual(self.sent, [("set_lid_keep_awake", {"hold": ("lid_keep_awake", False), "value": False})])

    def test_powerd_switch(self):
        sw = self.window(self.full())
        sw.powerd_switch.click()
        self.assertEqual(self.sent, [("set_powerd_battery", {"hold": ("powerd_battery_stop", True), "value": True})])
        status = self.full()
        del status["powerd"]
        self.w.status = status
        self.w.render()
        self.assertTrue(sw.powerd_row.isHidden())

    def test_usbc_mode(self):
        sw = self.window(self.full())
        self.assertEqual(self.items(sw.mode_usbc)[0], (i18n._("Same as on AC"), None))
        self.assertEqual([d for _t, d in self.items(sw.mode_usbc)[1:]], [m["id"] for m in self.FULL["modes"]])
        self.pick(sw.mode_usbc, 2)
        self.assertEqual(self.sent, [("set_source_mode", {"hold": ("mode_usbc", 2), "source": "usbc", "mode": 2})])
        self.w.status = self.full(usbc_possible=False)
        self.w.render()
        self.assertTrue(sw.usbc_row.isHidden())

    def test_only_one_row_shown_has_no_line_above_it(self):
        status = self.full(usbc_possible=False, lid={"present": False})
        del status["mem_sleep"]
        sw = self.window(status)
        name, row, line, _extra = next(r for r in sw.system_rows if r[0] == "powerd")
        self.assertTrue(row.isVisible() and line.isHidden())

    def test_battery_details(self):
        battery = {**self.FULL["battery"], "voltage_v": 16.75, "manufacturer": "AS3GWAF3KC", "technology": "Li-ion"}
        sw = self.window({**self.FULL, "battery": battery})
        text = sw.charge_detail2.text()
        for part in ("9.5 W", i18n._("Voltage {v} V").format(v=16.75),
                     i18n._("Manufacturer {name}").format(name="AS3GWAF3KC"),
                     i18n._("Technology {name}").format(name="Li-ion")):
            self.assertIn(part, text)
        self.assertTrue(sw.charge_detail2.isVisible())
        old = {k: v for k, v in self.FULL["battery"].items() if k != "power_w"}
        self.w.status = {**self.FULL, "battery": old}
        self.w.render()
        self.assertTrue(sw.charge_detail2.isHidden())
        self.assertEqual(sw.charge_detail.text(), i18n._("{full} of {design} Wh").format(full="52.3", design="66.0")
                         + " · " + i18n._("{n} cycles").format(n=212))

    def test_charge_presets_on_the_battery_card(self):
        w = self.w
        self.assertEqual([b.text() for b in w.charge_preset_buttons.values()], ["60%", "80%", "100%"])
        self.assertFalse(w.charge_presets.isHidden())
        self.assertTrue(w.charge_preset_buttons[80].isChecked())
        self.assertFalse(w.charge_preset_buttons[60].isChecked())
        self.assertEqual(w.charge_preset_buttons[60].toolTip(), i18n._("Stop charging at {n}%").format(n=60))
        w.charge_preset_buttons[60].click()
        self.assertEqual(self.sent, [("set_charge_limit", {"hold": ("charge", 60), "value": 60})])
        self.assertEqual(w.charge.value(), 60)
        self.assertTrue(w.charge_preset_buttons[60].isChecked())
        self.assertFalse(w.charge_preset_buttons[80].isChecked())
        w.status = {**self.FULL, "battery": {**self.FULL["battery"], "limit": 100}}
        w.render()
        self.assertTrue(w.charge_preset_buttons[100].isChecked())
        w.status = {**self.FULL, "battery": {"capacity": 70}}
        w.render()
        self.assertTrue(w.charge_presets.isHidden())


def load_tests(loader, tests, pattern):
    """Only the tests written here: the inherited Settings window tests run in test_gui."""
    own = sorted(n for n, v in vars(TestSystemCard).items() if n.startswith("test_") and callable(v))
    return unittest.TestSuite(TestSystemCard(name) for name in own)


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

