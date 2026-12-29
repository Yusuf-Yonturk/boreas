"""UI tests (headless): python3 -m unittest discover -s tests"""

import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
# do not connect to the real service: a path in a private folder, where no socket exists
os.environ.setdefault("BOREAS_SOCKET", os.path.join(tempfile.mkdtemp(prefix="boreas-nosock-"), "sock"))
os.environ["BOREAS_NO_UPDATE_CHECK"] = "1"  # the tests stay offline
# a private config folder: no test reads or writes the real user settings (the refresh rate is migrated into them)
os.environ["XDG_CONFIG_HOME"] = tempfile.mkdtemp(prefix="boreas-config-")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from PySide6.QtCore import QEvent, QRect, QSettings, QThreadPool, QTimer, Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget  # noqa: E402
from PySide6.QtGui import QFont, QFontMetrics  # noqa: E402

from boreas import i18n  # noqa: E402
try:
    from .test_gpu_engine import CardwireIsolation
except ImportError:
    from test_gpu_engine import CardwireIsolation
from boreas.gui import app as A  # noqa: E402
from boreas.gui import lighting as L  # noqa: E402
from boreas.gui import profile as G  # noqa: E402
from boreas.gui import settings as S  # noqa: E402
from boreas.gui import brightness as BR  # noqa: E402
from boreas.gui import sessionactions as SA  # noqa: E402

# hermetic: no test asks the desktop's powerdevil; the brightness tests give their own answers
REAL_BUSCTL = BR._busctl
BR._busctl = lambda *args: None

i18n.set_language("tr")  # tested with the Turkish texts, which tests the translation as well

qa = QApplication.instance() or QApplication(sys.argv)
qa.setQuitOnLastWindowClosed(False)


def tearDownModule():
    """Delete the windows these tests opened: tens of thousands of widgets stay alive otherwise,
    and every later setStyleSheet in the same process (the theme tests) restyles each of them."""
    for window in qa.topLevelWidgets():
        window.close()
        window.deleteLater()
    qa.sendPostedEvents(None, QEvent.DeferredDelete)
    qa.processEvents()


class TestWindow(CardwireIsolation):
    def test_close_hides_to_tray(self):
        w = A.MainWindow()
        w.show()
        w.close()
        self.assertFalse(w.isVisible())
        w.quitting = True
        w.tray.hide()

    def test_quit_exits_even_when_visible(self):
        w = A.MainWindow()
        w.show()
        # with the fans window open, the old closeEvent usually cancelled the exit
        w.status = {"mode": 0, "modes": [{"id": 0, "name": "Dengeli", "base": 0, "builtin": True}],
                    "fan_curves": ["cpu"], "attrs": {}}
        w.busy = True  # a status refresh must not overwrite the fake status
        w.fans_window = A.FansWindow(w)
        w.fans_window.show()
        QTimer.singleShot(200, w.quit_app)
        QTimer.singleShot(3000, lambda: qa.exit(3))  # if quit is cancelled
        self.assertEqual(qa.exec(), 0)

    def test_quit_exits_even_if_a_window_refuses(self):
        w = A.MainWindow()
        w.busy = True

        class Stubborn(QWidget):
            def closeEvent(self, e):
                e.ignore()
        s = Stubborn()
        s.show()
        QTimer.singleShot(100, w.quit_app)
        QTimer.singleShot(6000, lambda: qa.exit(3))
        rc = qa.exec()
        s.hide()
        w.tray.hide()
        self.assertEqual(rc, 0)


class FakeSettings:
    def __init__(self, **values):
        self.values = values

    def value(self, key, default=None, type=None):
        return self.values.get(key, default)

    def setValue(self, key, value):
        self.values[key] = value

    def sync(self):
        pass


def on_page(sw, widget) -> bool:
    """The Settings window shows widget on its own page (whichever page is selected now)."""
    scroll = next(scroll for scroll, _content in sw.pages.values() if scroll.isAncestorOf(widget))
    return widget.isVisibleTo(scroll)


SPL = {"current": 55, "min": 30, "max": 130, "default": 120, "choices": None}


class TestPanels(CardwireIsolation):
    def _battery_power_panel(self, entry=None, ac=True):
        self.w.status.update(ac=ac, battery={"capacity": 76, "limit": 80})
        with patch.object(sys.modules[A.FansWindow.__module__], "run_async"):
            f = A.FansWindow(self.w)
        f._show_entry({"mode": entry or {"fans_apply": False, "power_apply": True,
                       "ppt": {"ppt_pl1_spl": 80}, "nv": {}, "battery": None}})
        return f

    def _power_apply_data(self, f):
        sent = []
        with patch.object(self.w, "call", lambda cmd, **kw: sent.append((cmd, kw)) or {}), \
                patch.object(self.w, "refresh"), \
                patch.object(sys.modules[A.FansWindow.__module__], "run_async", lambda fn, cb: cb(fn())):
            f._apply()
        return next(kw["data"] for cmd, kw in sent if cmd == "update_mode")

    def test_power_source_selector_requires_battery_and_sliders(self):
        for battery, attrs, shown in (({}, {"ppt_pl1_spl": SPL}, False),
                                      ({"capacity": None, "limit": None}, {"ppt_pl1_spl": SPL}, False),
                                      ({"capacity": 0}, {"ppt_pl1_spl": SPL}, True),
                                      ({"limit": 80}, {"ppt_pl1_spl": SPL}, True),
                                      ({"capacity": 76}, {}, False)):
            with self.subTest(battery=battery, attrs=attrs):
                self.w.status.update(battery=battery, attrs=attrs)
                with patch.object(sys.modules[A.FansWindow.__module__], "run_async"):
                    f = A.FansWindow(self.w)
                self.assertEqual(not f.power_source_controls.isHidden(), shown)

    def test_power_source_selector_starts_on_current_source(self):
        entry = {"fans_apply": False, "power_apply": True, "ppt": {"ppt_pl1_spl": 80}, "nv": {},
                 "battery": {"ppt": {"ppt_pl1_spl": 35}, "nv": {}}}
        for ac in (False, True):
            with self.subTest(ac=ac):
                f = self._battery_power_panel(entry, ac=ac)
                checked = [b.property("key") for b in f.power_source_seg.buttons() if b.isChecked()]
                self.assertEqual(checked, [ac])
                self.assertEqual(f.sliders["ppt_pl1_spl"].slider.value(), 80 if ac else 35)
                self.assertEqual(f.same_as_ac_row.isHidden(), ac)

    def test_hidden_power_source_selector_edits_ac_without_a_battery(self):
        for battery in (None, {"ppt": {"ppt_pl1_spl": 35}, "nv": {}}):
            with self.subTest(battery=battery):
                self.w.status.update(ac=False, battery={})
                with patch.object(sys.modules[A.FansWindow.__module__], "run_async"):
                    f = A.FansWindow(self.w)
                f._show_entry({"mode": {"fans_apply": False, "power_apply": True,
                                        "ppt": {"ppt_pl1_spl": 80}, "nv": {}, "battery": battery}})
                self.assertTrue(f.power_source_controls.isHidden())
                self.assertTrue(f._power_source_ac)
                self.assertTrue(all(s.isEnabled() for s in f.sliders.values()))
                f.sliders["ppt_pl1_spl"].slider.setValue(85)
                data = self._power_apply_data(f)
                self.assertEqual(data["ppt"], {"ppt_pl1_spl": 85})
                self.assertEqual(data["battery"], battery)
                f.close()

    def test_status_refresh_hiding_power_source_selector_restores_ac_editing(self):
        for battery in (None, {"ppt": {"ppt_pl1_spl": 35}, "nv": {}}):
            with self.subTest(battery=battery):
                f = self._battery_power_panel({"fans_apply": False, "power_apply": True,
                                              "ppt": {"ppt_pl1_spl": 80}, "nv": {}, "battery": battery}, ac=False)
                if battery is not None:
                    f.sliders["ppt_pl1_spl"].slider.setValue(40)
                edits = f.edits
                self.w.status.update(ac=False, battery={})
                self.w.fans_window = f
                self.w.render()
                self.assertTrue(f.power_source_controls.isHidden())
                self.assertTrue(f._power_source_ac)
                self.assertTrue(all(s.isEnabled() for s in f.sliders.values()))
                self.assertEqual(f.edits, edits)
                self.assertEqual(f.sliders["ppt_pl1_spl"].slider.value(), 80)
                f.sliders["ppt_pl1_spl"].slider.setValue(85)
                data = self._power_apply_data(f)
                self.assertEqual(data["ppt"], {"ppt_pl1_spl": 85})
                self.assertEqual(data["battery"], None if battery is None else
                                 {"ppt": {"ppt_pl1_spl": 40}, "nv": {}})
                f.close()

    def test_hidden_power_source_selector_without_sliders_uses_ac(self):
        self.w.status.update(ac=False, battery={"capacity": 76}, attrs={})
        with patch.object(sys.modules[A.FansWindow.__module__], "run_async"):
            f = A.FansWindow(self.w)
        self.assertTrue(f.power_source_controls.isHidden())
        self.assertTrue(f._power_source_ac)
        f.close()

    def test_missing_ac_limit_on_battery_uses_firmware_default_then_min(self):
        entry = {"fans_apply": False, "power_apply": True, "ppt": {}, "nv": {},
                 "battery": {"ppt": {"ppt_pl1_spl": 35}, "nv": {}}}
        for default, expected in ((120, 120), (None, 30)):
            with self.subTest(default=default):
                self.w.status["attrs"]["ppt_pl1_spl"] = {**SPL, "current": 35, "default": default}
                f = self._battery_power_panel(entry, ac=False)
                f.power_source_seg.buttons()[0].click()
                self.assertEqual(f.sliders["ppt_pl1_spl"].slider.value(), expected)
                data = self._power_apply_data(f)
                self.assertEqual(data["ppt"], {"ppt_pl1_spl": expected})
                self.assertEqual(data["battery"], entry["battery"])
                f.close()

    def test_missing_ac_limit_on_ac_keeps_current_hardware_fallback(self):
        self.w.status["attrs"]["ppt_pl1_spl"] = {**SPL, "current": 90}
        f = self._battery_power_panel({"fans_apply": False, "power_apply": True, "ppt": {}, "nv": {}})
        self.assertEqual(self._power_apply_data(f)["ppt"], {"ppt_pl1_spl": 90})
        f.close()

    def test_power_source_selector_precedes_gpu_temperature_target(self):
        self.w.status["cpu_temp"] = {"min": 75, "max": 96}
        self.w.status["attrs"]["nv_temp_target"] = {"current": 87, "min": 75, "max": 87}
        f = self._battery_power_panel(ac=False)
        f.resize(600, 1500)
        f.show()
        qa.processEvents()
        top = lambda w: w.mapTo(f, w.rect().topLeft()).y()  # noqa: E731
        self.assertLess(top(f.cpu_temp), top(f.cpu_floor))
        self.assertLess(top(f.cpu_floor), top(f.power_source_seg))
        self.assertLess(top(f.power_source_seg), top(f.same_as_ac_row))
        self.assertLess(top(f.same_as_ac_row), top(f.sliders["nv_temp_target"]))
        self.assertLess(top(f.power_source_seg), top(f.sliders["nv_temp_target"]))
        f.close()

    def test_same_as_ac_disables_battery_sliders_and_shows_ac(self):
        self.w.status["attrs"]["nv_temp_target"] = {"current": 87, "min": 75, "max": 87}
        f = self._battery_power_panel({"fans_apply": False, "power_apply": True,
                                      "ppt": {"ppt_pl1_spl": 80}, "nv": {"nv_temp_target": 82}}, ac=False)
        self.assertTrue(f.same_as_ac.isChecked())
        for name, value in (("ppt_pl1_spl", 80), ("nv_temp_target", 82)):
            self.assertEqual(f.sliders[name].slider.value(), value)
            self.assertFalse(f.sliders[name].isEnabled())
        f.power_source_seg.buttons()[0].click()
        self.assertTrue(all(s.isEnabled() for s in f.sliders.values()))

    def test_disabling_same_as_ac_copies_ac_limits(self):
        f = self._battery_power_panel(ac=False)
        f.same_as_ac.setChecked(False)
        self.assertTrue(f.sliders["ppt_pl1_spl"].isEnabled())
        self.assertEqual(f.sliders["ppt_pl1_spl"].slider.value(), 80)
        data = self._power_apply_data(f)
        self.assertEqual(data["battery"], {"ppt": {"ppt_pl1_spl": 80}, "nv": {}})
        self.assertEqual(data["ppt"], {"ppt_pl1_spl": 80})

    def test_edit_battery_then_apply_preserves_ac_limits(self):
        f = self._battery_power_panel(ac=False)
        f.same_as_ac.setChecked(False)
        f.sliders["ppt_pl1_spl"].slider.setValue(35)
        data = self._power_apply_data(f)
        self.assertEqual(data["battery"], {"ppt": {"ppt_pl1_spl": 35}, "nv": {}})
        self.assertEqual(data["ppt"], {"ppt_pl1_spl": 80})
        self.assertEqual(data["nv"], {})
        self.assertTrue(data["power_apply"])
        self.assertFalse(f.unsaved)

    def test_power_source_switch_preserves_unsaved_edits(self):
        f = self._battery_power_panel()
        spl = f.sliders["ppt_pl1_spl"].slider
        spl.setValue(85)
        f.power_source_seg.buttons()[1].click()
        f.same_as_ac.setChecked(False)
        spl.setValue(35)
        edits = f.edits
        f.power_source_seg.buttons()[0].click()
        self.assertEqual(spl.value(), 85)
        f.power_source_seg.buttons()[1].click()
        self.assertEqual(spl.value(), 35)
        self.assertEqual(f.edits, edits)
        self.assertTrue(f.unsaved)
        data = self._power_apply_data(f)
        self.assertEqual(data["ppt"], {"ppt_pl1_spl": 85})
        self.assertEqual(data["battery"]["ppt"], {"ppt_pl1_spl": 35})

    def test_power_source_switch_does_not_mark_dirty(self):
        f = self._battery_power_panel()
        edits = f.edits
        for button in reversed(f.power_source_seg.buttons()):
            button.click()
            self.assertFalse(f.unsaved)
            self.assertEqual(f.edits, edits)

    def test_same_as_ac_apply_clears_battery_limits(self):
        f = self._battery_power_panel(ac=False)
        f.same_as_ac.setChecked(False)
        f.sliders["ppt_pl1_spl"].slider.setValue(35)
        f.same_as_ac.setChecked(True)
        self.assertEqual(f.sliders["ppt_pl1_spl"].slider.value(), 80)
        self.assertFalse(f.sliders["ppt_pl1_spl"].isEnabled())
        self.assertIsNone(self._power_apply_data(f)["battery"])

    def test_factory_curve_keeps_battery_limits(self):
        f = self._battery_power_panel(ac=False)
        f.same_as_ac.setChecked(False)
        f.sliders["ppt_pl1_spl"].slider.setValue(35)
        before = self._power_apply_data(f)
        f._factory()
        self.assertTrue(f.unsaved)
        data = self._power_apply_data(f)
        self.assertFalse(f.same_as_ac.isChecked())
        self.assertEqual(data["battery"]["ppt"], {"ppt_pl1_spl": 35})
        for key in ("battery", "power_apply", "ppt", "nv"):
            self.assertEqual(data[key], before[key], key)

    def test_battery_unset_attribute_shows_ac_without_overwriting_fallback(self):
        self.w.status["attrs"]["nv_temp_target"] = {"current": 87, "min": 75, "max": 87}
        entry = {"fans_apply": False, "power_apply": True, "ppt": {"ppt_pl1_spl": 80},
                 "nv": {"nv_temp_target": 82}, "battery": {"ppt": {"ppt_pl1_spl": None}, "nv": {}}}
        f = self._battery_power_panel(entry, ac=False)
        self.assertEqual(f.sliders["ppt_pl1_spl"].slider.value(), 80)
        self.assertEqual(f.sliders["nv_temp_target"].slider.value(), 82)
        self.assertEqual(self._power_apply_data(f)["battery"], entry["battery"])
        f.power_source_seg.buttons()[0].click()
        f.sliders["ppt_pl1_spl"].slider.setValue(85)
        f.power_source_seg.buttons()[1].click()
        self.assertEqual(f.sliders["ppt_pl1_spl"].slider.value(), 85)

    def test_loading_modes_keeps_battery_limits_separate(self):
        entry = {"fans_apply": False, "power_apply": True, "ppt": {"ppt_pl1_spl": 80}, "nv": {},
                 "battery": {"ppt": {"ppt_pl1_spl": 35}, "nv": {}}}
        f = self._battery_power_panel(entry, ac=False)
        f.sliders["ppt_pl1_spl"].slider.setValue(40)
        self.assertEqual(entry["battery"]["ppt"]["ppt_pl1_spl"], 35)
        f.mode_id = 1
        f._show_entry({"mode": {"fans_apply": False, "power_apply": True,
                                "ppt": {"ppt_pl1_spl": 90}, "nv": {}}})
        self.assertEqual(f.sliders["ppt_pl1_spl"].slider.value(), 90)
        self.assertTrue(f.same_as_ac.isChecked())
        self.assertFalse(f.unsaved)
        self.assertIsNone(self._power_apply_data(f)["battery"])

    def test_battery_limits_survive_unadjustable_slider_range(self):
        self.w.status["attrs"]["nv_dynamic_boost"] = {"current": 0, "min": 0, "max": 0}
        entry = {"fans_apply": False, "power_apply": True, "ppt": {"ppt_pl1_spl": 80},
                 "nv": {"nv_dynamic_boost": 20}, "battery": {"nv": {"nv_dynamic_boost": 10}}}
        f = self._battery_power_panel(entry, ac=False)
        f.power_source_seg.buttons()[0].click()
        f.power_source_seg.buttons()[1].click()
        data = self._power_apply_data(f)
        self.assertEqual(data["nv"], {"nv_dynamic_boost": 20})
        self.assertEqual(data["battery"], {"nv": {"nv_dynamic_boost": 10}})

    def setUp(self):
        super().setUp()
        self.w = A.MainWindow()
        self.w.busy = True
        self.w.status = {"mode": 0, "fan_curves": [], "attrs": {"ppt_pl1_spl": SPL},
                         "modes": [{"id": 0, "name": "Dengeli", "base": 0, "builtin": True},
                                   {"id": 1, "name": "Turbo", "base": 1, "builtin": True}]}

    def tearDown(self):
        self.w.quitting = True
        self.w.tray.hide()

    def test_slider_drag_does_not_write_on_every_step(self):
        # actionTriggered carries a plain int; a drag (SliderMove) is applied by sliderReleased only
        applied = []
        with patch.object(A.QTimer, "singleShot", lambda ms, fn: fn()):
            self.w._slider_action(int(A.QSlider.SliderMove.value), lambda: applied.append("move"))
            self.w._slider_action(A.QSlider.SliderMove, lambda: applied.append("move"))
            self.w._slider_action(int(A.QSlider.SliderSingleStepAdd.value), lambda: applied.append("key"))
            self.w._slider_action(int(A.QSlider.SliderPageStepSub.value), lambda: applied.append("click"))
        self.assertEqual(applied, ["key", "click"])

    def test_apply_does_not_save_another_modes_curve_while_the_default_is_loading(self):
        jobs, sent = [], []
        curve = [30, 40, 50, 60, 70, 80, 90, 100, 10, 20, 30, 40, 50, 60, 70, 80]
        default = [40, 50, 60, 65, 70, 80, 90, 100, 5, 10, 20, 30, 40, 50, 60, 70]
        entry = {"fans_apply": True, "power_apply": False, "ppt": {}, "nv": {}}
        self.w.status["fan_curves"] = ["cpu"]
        with patch.object(sys.modules[A.FansWindow.__module__], "run_async", lambda fn, cb=None: jobs.append((fn, cb))):
            f = A.FansWindow(self.w)
            jobs.clear()
            f._select_mode(0)
            jobs.pop()[1]({"mode": {**entry, "fan_cpu": curve}})
            f._select_mode(1)
            jobs.pop()[1]({"mode": {**entry, "fan_cpu": None}})  # no curve saved: the default is asked for
            self.assertEqual(f.editors["cpu"].curve, curve)      # mode 0's curve is still drawn
            self.w.call = lambda cmd, **kw: sent.append((cmd, kw)) or {}
            f._apply()
            jobs[-1][0]()
            self.assertIsNone([kw for cmd, kw in sent if cmd == "update_mode"][-1]["data"]["fan_cpu"])
            jobs[-2][1](A.DaemonError("timed out"))              # the default failed: said, and still not saved
            self.assertIn("timed out", f.result.text())
            f._apply()
            jobs[-1][0]()
            self.assertIsNone([kw for cmd, kw in sent if cmd == "update_mode"][-1]["data"]["fan_cpu"])
            f._load_default("cpu")
            jobs[-1][1]({"curve": default})
            f._apply()
            jobs[-1][0]()
            self.assertEqual([kw for cmd, kw in sent if cmd == "update_mode"][-1]["data"]["fan_cpu"], default)

    def _fans(self, jobs, curve=None):
        entry = {"fans_apply": True, "power_apply": False, "ppt": {}, "nv": {}, "fan_cpu": curve}
        self.w.status["fan_curves"] = ["cpu"]
        f = A.FansWindow(self.w)
        jobs.clear()
        f._select_mode(0)
        jobs.pop()[1]({"mode": entry})
        return f

    def test_saved_is_not_claimed_for_a_change_made_while_applying(self):
        jobs = []
        curve = [30, 40, 50, 60, 70, 80, 90, 100, 10, 20, 30, 40, 50, 60, 70, 80]
        with patch.object(sys.modules[A.FansWindow.__module__], "run_async", lambda fn, cb=None: jobs.append((fn, cb))):
            f = self._fans(jobs, curve)
            self.assertFalse(f.unsaved)
            f.fans_apply.setChecked(False)
            f._dirty()
            self.w.call = lambda cmd, **kw: {}
            f._apply()
            f._dirty()                       # edited again before the answer
            jobs[-1][1]({})
            self.assertTrue(f.unsaved)
            self.assertFalse(f.result_icon.isVisibleTo(f))
            f._apply()
            jobs[-1][1]({})                  # nothing changed in between this time
            self.assertFalse(f.unsaved)

    def test_fans_page_follows_a_mode_change_made_elsewhere(self):
        jobs = []
        with patch.object(sys.modules[A.FansWindow.__module__], "run_async", lambda fn, cb=None: jobs.append((fn, cb))):
            f = self._fans(jobs)
            self.w.fans_window = f
            f.follow_mode(1)                 # the tray switched to Turbo
            self.assertEqual(f.mode_id, 1)
            jobs.pop()[1]({"mode": {"fans_apply": False, "power_apply": False, "ppt": {}, "nv": {}}})
            f._dirty()                       # unsaved work on the page is not thrown away
            f.follow_mode(0)
            self.assertEqual(f.mode_id, 1)
            f.follow_mode(99)                # a mode this page does not know
            self.assertEqual(f.mode_id, 1)
        self.w.fans_window = None

    def test_points_on_top_of_each_other_can_be_pulled_apart(self):
        from PySide6.QtCore import QPointF
        ed = sys.modules[A.FansWindow.__module__].CurveEditor("CPU", "cpu")
        ed.resize(600, 300)
        ed.set_curve([20] * 8 + [100] * 8)

        class Ev:
            def __init__(self, p):
                self.p = p

            def position(self):
                return self.p
        at = ed._pt(0)
        ed.mousePressEvent(Ev(at))
        ed.mouseMoveEvent(Ev(QPointF(at.x() + 200, at.y())))   # to the right: the last of the pile moves
        ed.mouseReleaseEvent(None)
        self.assertEqual(ed.curve[:7], [20] * 7)
        self.assertGreater(ed.curve[7], 20)
        ed.set_curve([60] * 8 + [100] * 8)
        at = ed._pt(3)
        ed.mousePressEvent(Ev(at))
        ed.mouseMoveEvent(Ev(QPointF(at.x() - 150, at.y())))   # to the left: the first one moves
        ed.mouseReleaseEvent(None)
        self.assertLess(ed.curve[0], 60)
        self.assertEqual(ed.curve[1:8], [60] * 7)

    def test_theme_assets_fall_back_when_the_cache_folder_is_not_writable(self):
        from boreas.gui import common
        with patch.object(common.os, "makedirs", side_effect=PermissionError("read-only")):
            chev, check = common._assets({"name": "dark", "text": "#ffffff"})
        self.assertTrue(os.path.isfile(chev) and os.path.isfile(check))
        self.assertNotIn(os.path.expanduser("~/.cache"), chev)

    def test_late_reply_of_another_mode_is_dropped_and_apply_waits(self):
        jobs, sent = [], []
        with patch.object(sys.modules[A.FansWindow.__module__], "run_async", lambda fn, cb=None: jobs.append((fn, cb))):
            f = A.FansWindow(self.w)                 # built inside the patch: no real job outlives the test
            jobs.clear()
            f._select_mode(0)
            f._select_mode(1)
            self.w.call = lambda cmd, **kw: sent.append(cmd) or {}
            f._apply()                               # mode 1 is not on screen yet: asked for again, not saved
            self.assertEqual((sent, len(jobs)), ([], 3))
            jobs.pop()
            entry = {"fans_apply": False, "power_apply": True, "ppt": {"ppt_pl1_spl": 90}, "nv": {}}
            jobs[1][1]({"mode": {**entry, "ppt": {"ppt_pl1_spl": 40}}})
            jobs[0][1]({"mode": entry})              # mode 0 answers last and must not replace mode 1
            self.assertEqual(f.sliders["ppt_pl1_spl"].slider.value(), 40)
            f._apply()
            self.assertEqual(len(jobs), 3)
            f._select_mode(0)
            jobs[-1][1](A.DaemonError("timed out"))  # the fetch failed: Apply fetches again instead of doing nothing
            n = len(jobs)
            f._apply()
            self.assertEqual((len(jobs), f.loaded_mode), (n + 1, None))
            jobs[-1][1]({"mode": entry})
            self.assertEqual(f.loaded_mode, 0)

    def test_power_sliders_do_not_leak_between_modes(self):
        f = A.FansWindow(self.w)
        spl = f.sliders["ppt_pl1_spl"].slider
        entry = {"fans_apply": False, "power_apply": True, "ppt": {"ppt_pl1_spl": 90}, "nv": {}}
        f.mode_id = 1
        f._show_entry({"mode": entry})
        self.assertEqual(spl.value(), 90)
        f._show_entry({"mode": {**entry, "ppt": {}}})
        self.assertEqual(spl.value(), 120)  # another mode: firmware default
        f.mode_id = 0
        f._show_entry({"mode": {**entry, "ppt": {}}})
        self.assertEqual(spl.value(), 55)  # active mode: the current value

    def test_factory_curve_changes_only_the_fans(self):
        self.w.status.update(cpu_temp={"min": 75, "max": 96, "target": None, "state": "off"},
                             cpu_governors=["default", "performance"], fan_curves=["cpu", "gpu"],
                             fan_response={"supported": True, "default_up": 2, "default_down": 4})
        f = A.FansWindow(self.w)
        f.mode_id = 0
        curve = [30, 40, 50, 60, 70, 80, 90, 100, 100, 100, 100, 100, 100, 100, 100, 100]
        factory = [30, 40, 50, 60, 70, 80, 90, 100, 1, 5, 10, 20, 30, 40, 50, 60]
        entry = {"fans_apply": True, "power_apply": True, "ppt": {"ppt_pl1_spl": 90}, "nv": {},
                 "cpu_temp": 85, "cpu_temp_floor_w": 45, "cpu_governor": "performance", "cpu_boost": "disabled",
                 "fan_cpu": curve, "fan_gpu": curve, "hyst_up": 7, "hyst_down": 8}
        f._show_entry({"mode": entry})
        f.mode_command.setText("echo hi")
        sent = []
        self.w.call = lambda cmd, **kw: ({"curve": factory} if cmd == "default_curve"
                                         else sent.append(kw["data"]) or {})
        with patch("boreas.gui.fans.run_async", lambda fn, done: done(fn())), \
                patch.object(self.w, "refresh", lambda *a: None):
            f._apply()
            f._factory()
            self.assertEqual(f.mode_command.text(), "echo hi")
            f._apply()
        before, after = sent
        self.assertEqual({k for k in before if before[k] != after[k]},
                         {"fans_apply", "fan_cpu", "fan_gpu", "hyst_up", "hyst_down"})
        self.assertFalse(after["fans_apply"])
        self.assertEqual((after["fan_cpu"], after["fan_gpu"]), (factory, factory))
        self.assertEqual((after["hyst_up"], after["hyst_down"]), (None, None))
        self.assertEqual((after["cpu_temp"], after["cpu_temp_floor_w"], after["ppt"]), (85, 45, {"ppt_pl1_spl": 90}))

    def _late_curve_page(self):
        """A page whose requests wait in the returned list until the test answers them."""
        self.w.status["fan_curves"] = ["cpu"]
        f = A.FansWindow(self.w)
        f.mode_id = 0
        jobs = []
        p = patch("boreas.gui.fans.run_async", lambda fn, done: jobs.append((fn, done)))
        p.start()
        self.addCleanup(p.stop)
        p = patch.object(self.w, "refresh", lambda *a: None)
        p.start()
        self.addCleanup(p.stop)
        self.w.call = lambda cmd, **kw: {"curve": list(range(16))} if cmd == "default_curve" else {}
        f._show_entry({"mode": {"fans_apply": False, "power_apply": False, "ppt": {}, "nv": {}}})
        return f, jobs

    @staticmethod
    def _answer(job):
        fn, done = job
        done(fn())

    def test_apply_before_the_curve_arrived_does_not_stay_saved(self):
        f, jobs = self._late_curve_page()
        f.fans_apply.setChecked(True)
        f._apply()
        curve_job, apply_job = jobs
        self._answer(apply_job)
        self._answer(curve_job)  # now the page draws a curve the mode was saved without
        self.assertTrue(f.unsaved)
        self.assertEqual(f.result.text(), "Kaydedilmedi")
        f._apply()
        self._answer(jobs[-1])
        self.assertFalse(f.unsaved)
        self.assertEqual(f.result.text(), "Kaydedildi")

    def test_opening_a_mode_without_a_curve_is_not_an_edit(self):
        f, jobs = self._late_curve_page()
        self._answer(jobs[0])
        self.assertFalse(f.unsaved)

    def test_late_factory_curve_does_not_replace_a_dragged_one(self):
        f, jobs = self._late_curve_page()
        f.editors["cpu"].curve = [50] * 16
        f.editors["cpu"].changed.emit()
        self._answer(jobs[0])
        self.assertEqual(list(f.editors["cpu"].curve), [50] * 16)

    def test_saved_without_the_fan_switch_a_late_curve_changes_nothing(self):
        f, jobs = self._late_curve_page()
        for on in (True, False):
            f.fans_apply.setChecked(on)
            f._apply()
            self._answer(jobs[-1])
        self._answer(jobs[0])
        self.assertFalse(f.unsaved)

    def test_failed_factory_curve_keeps_the_own_curve(self):
        f, jobs = self._late_curve_page()
        f._show_entry({"mode": {"fans_apply": True, "power_apply": False, "ppt": {}, "nv": {}, "fan_cpu": [50] * 16}})
        f._factory()
        jobs[-1][1](RuntimeError("timeout"))
        self.assertIn("cpu", f.curve_ready)
        self.assertEqual(list(f.editors["cpu"].curve), [50] * 16)

    def _own_curve_page(self):
        f, jobs = self._late_curve_page()
        f._show_entry({"mode": {"fans_apply": True, "power_apply": False, "ppt": {}, "nv": {}, "fan_cpu": [50] * 16}})
        jobs.clear()
        return f, jobs

    def test_the_second_factory_request_counts(self):
        f, jobs = self._own_curve_page()
        f._factory()
        f._factory()
        jobs[0][1](RuntimeError("timeout"))
        self._answer(jobs[1])
        self.assertEqual(list(f.editors["cpu"].curve), list(range(16)))
        self.assertIn("cpu", f.curve_ready)

    def test_two_failed_factory_requests_keep_the_own_curve(self):
        f, jobs = self._own_curve_page()
        f._factory()
        f._factory()
        for job in jobs:
            job[1](RuntimeError("timeout"))
        self.assertIn("cpu", f.curve_ready)
        self.assertEqual(list(f.editors["cpu"].curve), [50] * 16)

    def test_a_failed_factory_curve_after_apply_is_not_saved(self):
        f, jobs = self._own_curve_page()
        f._factory()
        f.fans_apply.setChecked(True)
        f._apply()
        self._answer(jobs[1])
        self.assertFalse(f.unsaved)
        jobs[0][1](RuntimeError("timeout"))  # the page draws the own curve, the mode was stored without it
        self.assertTrue(f.unsaved)
        self.assertEqual(f.result.text(), "timeout")

    def test_apply_shows_what_the_hardware_refused(self):
        f, jobs = self._late_curve_page()
        self.w.call = lambda cmd, **kw: {"mode": {}, "error": "Could not write the cpu fan curve: x"}
        f._apply()
        self._answer(jobs[-1])
        self.assertNotEqual(f.result.text(), "Kaydedildi")
        self.assertIn(": x", f.result.text())
        self.assertFalse(f.result_icon.isVisibleTo(f))

    def test_power_card_layout(self):
        self.w.status.update(cpu_governors=["default", "powersave"], cpu_temp={"min": 75, "max": 96})
        self.w.status["attrs"]["nv_temp_target"] = {"current": 87, "min": 75, "max": 87, "default": 87, "choices": None}
        f = A.FansWindow(self.w)
        f.mode_id = 0
        f.resize(600, 1200)
        f.show()
        qa.processEvents()
        spl, target = f.sliders["ppt_pl1_spl"], f.cpu_temp
        # the selectors are on the Processor tab, the targets and limits on the Power tab
        for cb in (f.cpu_boost_cb, f.cpu_governor_cb):
            self.assertTrue(f.tab_pages["processor"].isAncestorOf(cb))
        for w in (spl, target, f.sliders["nv_temp_target"], f.power_apply):
            self.assertTrue(f.tab_pages["power"].isAncestorOf(w))
        left = lambda w, key: w.mapTo(f.tab_pages[key], w.rect().topLeft()).x()  # noqa: E731
        f._select_tab("power")
        qa.processEvents()
        groove = left(spl.slider, "power")
        f._select_tab("processor")
        qa.processEvents()
        for cb in (f.cpu_boost_cb, f.cpu_governor_cb):
            self.assertEqual(left(cb, "processor"), groove)  # the combo boxes start where the grooves start
        f._select_tab("power")
        qa.processEvents()
        top = lambda w: w.mapTo(f, w.rect().topLeft()).y()  # noqa: E731
        self.assertLess(top(target), top(f.sliders["nv_temp_target"]))  # temperature targets, then power
        self.assertLess(top(f.power_apply), top(f.sliders["nv_temp_target"]))
        # the switch sits above the limits it applies, and they are idle while it is off
        self.assertLess(f.power_apply.mapTo(f, f.power_apply.rect().topLeft()).y(),
                        spl.mapTo(f, spl.rect().topLeft()).y())
        self.assertFalse(f.power_apply.isChecked())
        self.assertFalse(spl.isEnabled())
        self.assertTrue(target.isEnabled())  # the temperature targets do not depend on the switch
        self.assertTrue(f.sliders["nv_temp_target"].isEnabled())
        self.assertFalse(f.cpu_floor.isEnabled())  # no target set: the floor has nothing to hold
        f._show_entry({"mode": {"fans_apply": False, "power_apply": True, "ppt": {}, "nv": {}}})
        self.assertTrue(spl.isEnabled())
        f.power_apply.setChecked(False)
        self.assertFalse(spl.isEnabled())
        f.close()

    def test_cpu_temp_slider(self):
        self.assertIsNone(A.FansWindow(self.w).cpu_temp)  # unsupported CPU: hidden
        self.w.status["cpu_temp"] = {"min": 75, "max": 96, "applied": 96, "cpu": "Dragon Range"}
        f = A.FansWindow(self.w)
        entry = {"fans_apply": False, "power_apply": False, "ppt": {}, "nv": {}, "cpu_temp": 85}
        f._show_entry({"mode": entry})
        self.assertEqual(f.cpu_temp.value.text(), "85°C")
        self.assertIn("Hedefe doğru", f.cpu_temp.info.toolTip())  # no power profile selector: the plain explanation
        self.assertNotIn("EPP düşürülemez", f.cpu_temp.info.toolTip())
        sent = []
        self.w.call = lambda cmd, **kw: sent.append(kw["data"]) or {}
        with patch("boreas.gui.fans.run_async", lambda fn, done: done(fn())), \
                patch.object(self.w, "refresh", lambda *a: None):
            f._apply()
            f._show_entry({"mode": {**entry, "cpu_temp": None}})
            self.assertEqual(f.cpu_temp.value.text(), "Varsayılan")
            f._apply()
            f._show_entry({"mode": entry})
            f._factory()
            self.assertEqual(f.cpu_temp.slider.value(), 85)  # the fan button leaves the target alone
        self.assertEqual([d["cpu_temp"] for d in sent], [85, None])

    def test_power_profile_combo(self):
        self.assertIsNone(A.FansWindow(self.w).cpu_governor_cb)  # no cpufreq governor: hidden
        self.w.status["cpu_governors"] = ["default", "performance"]
        f = A.FansWindow(self.w)
        self.assertEqual([f.cpu_governor_cb.itemData(i) for i in range(f.cpu_governor_cb.count())],
                         ["default", "performance"])  # only the advertised governors are offered
        self.assertIn("Varsayılan governor'ı sürücüye bırakır", f.cpu_governor_info.toolTip().replace("&#x27;", "'"))
        entry = {"fans_apply": False, "power_apply": False, "ppt": {}, "nv": {}, "cpu_governor": "performance"}
        f._show_entry({"mode": entry})
        self.assertEqual(f.cpu_governor_cb.currentData(), "performance")
        sent = []
        self.w.call = lambda cmd, **kw: sent.append(kw["data"]) or {}
        with patch("boreas.gui.fans.run_async", lambda fn, done: done(fn())), \
                patch.object(self.w, "refresh", lambda *a: None):
            f._apply()
            f._show_entry({"mode": {**entry, "cpu_governor": "powersave"}})  # not offered: falls back
            self.assertEqual(f.cpu_governor_cb.currentData(), "default")
            f._show_entry({"mode": entry})
            f._factory()
            self.assertEqual(f.cpu_governor_cb.currentData(), "performance")
            f.cpu_governor_cb.setCurrentIndex(f.cpu_governor_cb.findData("default"))
            f._apply()
        self.assertEqual([d["cpu_governor"] for d in sent], ["performance", "default"])

    def test_boost_list_shrinks_under_the_performance_governor(self):
        self.w.status["cpu_governors"] = ["default", "powersave", "performance"]
        f = A.FansWindow(self.w)
        boost, gov = f.cpu_boost_cb, f.cpu_governor_cb
        keys = lambda: [boost.itemData(i) for i in range(boost.count())]
        full = ["default", "disabled", "efficient", "balanced", "aggressive", "max"]
        entry = {"fans_apply": False, "power_apply": False, "ppt": {}, "nv": {},
                 "cpu_boost": "efficient", "cpu_governor": "default"}
        f._show_entry({"mode": entry})
        self.assertEqual(keys(), full)
        self.assertEqual(boost.currentData(), "efficient")
        gov.setCurrentIndex(gov.findData("performance"))  # the user picks Performance
        self.assertEqual(keys(), ["max", "disabled"])  # only boost on/off is left
        self.assertEqual(boost.currentText(), "Performans")
        self.assertEqual(f.result.text(), "Kaydedilmedi")
        gov.setCurrentIndex(gov.findData("default"))
        self.assertEqual(keys(), full)
        self.assertEqual(boost.currentData(), "max")  # carried over as the strongest EPP
        f._show_entry({"mode": {**entry, "cpu_boost": "disabled", "cpu_governor": "performance"}})
        self.assertEqual((keys(), boost.currentData()), (["max", "disabled"], "disabled"))
        f._show_entry({"mode": {**entry, "cpu_boost": "default"}})
        self.assertEqual((keys(), boost.currentData(), gov.currentData()), (full, "default", "default"))

    def test_info_icon_shows_its_tooltip_at_once(self):
        from PySide6.QtCore import QEvent, QPointF
        from PySide6.QtGui import QEnterEvent
        from boreas.gui import widgets as W
        icon = W.info_icon("first\n\nsecond <b>")
        self.assertEqual(icon.toolTip(), "<p>first</p><p>second &lt;b&gt;</p>")
        with patch.object(W.QToolTip, "showText") as show:
            QApplication.sendEvent(icon, QEnterEvent(QPointF(1, 1), QPointF(1, 1), QPointF(1, 1)))  # no hover delay
            self.assertEqual(show.call_args.args[1], icon.toolTip())
            icon.setToolTip("")
            show.reset_mock()
            QApplication.sendEvent(icon, QEvent(QEvent.Enter))
            show.assert_not_called()

    def test_slider_columns_do_not_follow_the_caption(self):
        from boreas.gui import widgets as W
        long_caption = "Predeterminado y algo más largo"
        s = W.ValueSlider("Target", 75, 96, 96, "°C", max_text=long_caption, info="why")
        plain = W.ValueSlider("CPU sustained (SPL)", 30, 130, 40, "W")
        self.assertGreaterEqual(s.value.width(), s.value.fontMetrics().horizontalAdvance(long_caption))  # not cut
        box = QWidget()
        box.resize(500, 120)
        lay = QVBoxLayout(box)
        lay.addWidget(s)
        lay.addWidget(plain)
        W.align_sliders([s, plain, None])
        box.show()
        qa.processEvents()
        at_max = s.slider.width()
        s.slider.setValue(95)  # the caption becomes "95°C"
        qa.processEvents()
        self.assertEqual(s.slider.width(), at_max)  # a drag away from the caption does not resize the slider
        self.assertEqual(s.slider.geometry().x(), plain.slider.geometry().x())  # the grooves line up
        self.assertEqual(s.slider.width(), plain.slider.width())
        self.assertGreaterEqual(s.name.maximumWidth(), s.name.fontMetrics().horizontalAdvance("Target"))
        box.close()

    def test_cpu_floor_slider(self):
        self.w.status["cpu_temp"] = {"min": 75, "max": 96, "target": None, "state": "off"}
        self.w.status["attrs"] = {}
        self.assertIsNone(A.FansWindow(self.w).cpu_floor)  # no SPL range: hidden
        self.w.status["attrs"] = {"ppt_pl1_spl": SPL}
        f = A.FansWindow(self.w)
        self.assertEqual(f.cpu_floor.value.text(), "Kapalı")
        self.assertIn("altına hiç çekmez", f.cpu_floor.info.toolTip())  # the explanation is on the info icon
        entry = {"fans_apply": False, "power_apply": False, "ppt": {}, "nv": {}, "cpu_temp": 85, "cpu_temp_floor_w": 45}
        f._show_entry({"mode": entry})
        self.assertEqual(f.cpu_floor.value.text(), "45W")
        sent = []
        self.w.call = lambda cmd, **kw: sent.append(kw["data"]) or {}
        with patch("boreas.gui.fans.run_async", lambda fn, done: done(fn())), \
                patch.object(self.w, "refresh", lambda *a: None):
            f._apply()
            f._show_entry({"mode": {**entry, "cpu_temp_floor_w": None}})
            self.assertEqual(f.cpu_floor.slider.value(), 30)
            f._apply()
            f._show_entry({"mode": entry})
            f._factory()
            self.assertEqual(f.cpu_floor.slider.value(), 45)  # the fan button leaves the floor alone
        self.assertEqual([d["cpu_temp_floor_w"] for d in sent], [45, None])

    def test_power_card_status_line(self):
        self.w.status["cpu_temp"] = {"min": 75, "max": 96, "target": None, "state": "off"}
        f = A.FansWindow(self.w)
        f.mode_id = 0
        ct = {"target": 82, "state": "limited", "error": "", "requested_w": {"ppt_pl1_spl": 30}, "ceilings_w": {"ppt_pl1_spl": 65},
              "floor_w": 30, "stage": 2, "stage_max": 4,
              "ladder": ["epp:balance_performance", "epp:balance_power", "epp:power", "boost:False"]}
        from boreas.gui.common import Hold
        with patch.object(Hold, "clock", staticmethod(lambda: 100.0)):
            f.render_cpu_temp(ct, 0)
        self.assertEqual(f.power_info.text(), "Hedef 82 °C · PL1 30 W (taban) · EPP düşürüldü")
        with patch.object(Hold, "clock", staticmethod(lambda: 200.0)):
            f.render_cpu_temp({**ct, "stage": 4, "state": "active", "requested_w": {"ppt_pl1_spl": 40}}, 0)
        self.assertEqual(f.power_info.text(), "Hedef 82 °C · PL1 40 W · EPP düşürüldü · boost kapalı")
        f.render_cpu_temp({**ct, "state": "error", "error": "Power limits changed externally; controller stopped"}, 0)
        self.assertEqual(f.power_info.text(), "Güç limitleri dışarıdan değiştirildi; denetleyici durdu")
        f.render_cpu_temp(ct, 1)  # another mode is being edited: nothing about the active one
        self.assertEqual(f.power_info.text(), "")
        f.render_cpu_temp({**ct, "target": None}, 0)
        self.assertEqual(f.power_info.text(), "")

    def test_power_card_status_line_does_not_blink(self):
        """Around the target the controller's state flips every second and a 2 W recovery step is taken
        back at once; the line must not change with each of those samples."""
        from boreas.gui.common import Hold
        self.w.status["cpu_temp"] = {"min": 75, "max": 96, "target": None, "state": "off"}
        f = A.FansWindow(self.w)
        f.mode_id = 0
        ct = {"target": 82, "error": "", "ceilings_w": {"ppt_pl1_spl": 40}, "floor_w": 30, "stage": 0, "stage_max": 4,
              "ladder": ["boost:False"]}
        samples = [("limited", 30), ("active", 30), ("active", 32), ("limited", 30), ("active", 30), ("active", 32)]
        seen = set()
        for i, (state, pl1) in enumerate(samples):
            with patch.object(Hold, "clock", staticmethod(lambda i=i: 100.0 + 2 * i)):
                f.render_cpu_temp({**ct, "state": state, "requested_w": {"ppt_pl1_spl": pl1}}, 0)
            seen.add(f.power_info.text())
        self.assertEqual(seen, {"Hedef 82 °C · PL1 30 W (taban)"})
        with patch.object(Hold, "clock", staticmethod(lambda: 130.0)):  # away from the floor for a while: the real value
            f.render_cpu_temp({**ct, "state": "active", "requested_w": {"ppt_pl1_spl": 36}}, 0)
        self.assertEqual(f.power_info.text(), "Hedef 82 °C · PL1 36 W")
        with patch.object(Hold, "clock", staticmethod(lambda: 131.0)):
            f.render_cpu_temp({**ct, "state": "limited", "requested_w": {"ppt_pl1_spl": 30}}, 0)
            f.render_cpu_temp({**ct, "target": None}, 0)  # target switched off: nothing is held over
            f.render_cpu_temp({**ct, "state": "active", "requested_w": {"ppt_pl1_spl": 40}}, 0)
        self.assertEqual(f.power_info.text(), "Hedef 82 °C · PL1 40 W")

    def test_power_card_floor_is_not_held_over_a_change(self):
        """The held "(floor)" bridges the controller's own 2 W recovery step and nothing else."""
        from boreas import thermal
        from boreas.gui import fans as F
        from boreas.gui.common import Hold
        self.assertEqual(F.FLOOR_SLACK_W, thermal.RECOVER_STEP_W)
        self.w.status["cpu_temp"] = {"min": 75, "max": 96, "target": None, "state": "off"}
        ct = {"target": 82, "error": "", "ceilings_w": {"ppt_pl1_spl": 65}, "floor_w": 30, "stage": 0, "stage_max": 4,
              "ladder": ["boost:False"], "state": "active", "requested_w": {"ppt_pl1_spl": 30}}

        def line(*samples):
            """A fresh window, at the floor at t=100, then the given (sample, mode) pairs at t=102."""
            f = A.FansWindow(self.w)
            f.mode_id = 0
            with patch.object(Hold, "clock", staticmethod(lambda: 100.0)):
                f.render_cpu_temp(ct, 0)
            self.assertEqual(f.power_info.text(), "Hedef 82 °C · PL1 30 W (taban)")  # at the floor, state "active"
            with patch.object(Hold, "clock", staticmethod(lambda: 102.0)):
                for sample, mode, edited in samples:
                    f.mode_id = edited
                    f.render_cpu_temp(sample, mode)
            return f.power_info.text()

        up = {**ct, "requested_w": {"ppt_pl1_spl": 32}}
        self.assertEqual(line((up, 0, 0)), "Hedef 82 °C · PL1 30 W (taban)")  # the recovery step: bridged
        self.assertEqual(line(({**ct, "requested_w": {"ppt_pl1_spl": 34}}, 0, 0)), "Hedef 82 °C · PL1 34 W")  # a real recovery
        self.assertEqual(line(({**ct, "requested_w": {}}, 0, 0)), "Hedef 82 °C · PL1 65 W")  # the mode was applied again
        self.assertEqual(line(({**up, "floor_w": 45}, 0, 0)), "Hedef 82 °C · PL1 32 W (taban)")  # floor raised: the real value
        self.assertEqual(line(({**ct, "requested_w": {"ppt_pl1_spl": 40}, "floor_w": 38}, 0, 0)), "Hedef 82 °C · PL1 40 W")
        self.assertEqual(line(({**up, "target": 88}, 0, 0)), "Hedef 88 °C · PL1 32 W")  # another target
        self.assertEqual(line(({**up, "target": 88}, 1, 1)), "Hedef 88 °C · PL1 32 W")  # another mode, chosen on this page
        self.assertEqual(line((up, 0, 1), (up, 0, 0)), "Hedef 82 °C · PL1 32 W")  # another mode was looked at in between
        err = {**ct, "state": "error", "error": "Power limits changed externally; controller stopped"}
        self.assertEqual(line((err, 0, 0), (up, 0, 0)), "Hedef 82 °C · PL1 32 W")  # the controller stopped in between

    def test_conflict_hint_follows_governor_and_target(self):
        self.w.status["cpu_temp"] = {"min": 75, "max": 96, "target": None, "state": "off"}
        self.w.status["cpu_governors"] = ["default", "powersave", "performance"]
        f = A.FansWindow(self.w)
        f.show()
        entry = {"fans_apply": False, "power_apply": False, "ppt": {}, "nv": {}, "cpu_temp": 82, "cpu_governor": "performance"}
        f._show_entry({"mode": entry})
        tip = lambda: f.cpu_temp.info.toolTip()  # noqa: E731
        self.assertIn("Hedefe doğru", tip())  # the target's own explanation stays
        self.assertIn("EPP düşürülemez", tip())
        f.cpu_governor_cb.setCurrentIndex(f.cpu_governor_cb.findData("default"))
        self.assertNotIn("EPP düşürülemez", tip())
        f.cpu_governor_cb.setCurrentIndex(f.cpu_governor_cb.findData("performance"))
        self.assertIn("EPP düşürülemez", tip())
        f.cpu_temp.slider.setValue(96)  # target off: no conflict
        self.assertNotIn("EPP düşürülemez", tip())
        f.close()

    def test_fans_button_switches_page(self):
        w = self.w
        w.status.update(ac=True)
        with patch("boreas.gui.fans.run_async", lambda fn, done=None: None):
            w.open_fans()
            self.assertEqual(w.page, "fan")
            self.assertEqual(w.title.text(), "Fanlar ve güç")
            self.assertTrue(w.fans_btn.isChecked())
            self.assertIs(w.stack.currentWidget(), w.fans_window)
            w.open_fans()  # on the page, the same button goes back
        self.assertEqual(w.page, "main")
        self.assertEqual(w.title.text(), "Boreas")
        self.assertFalse(w.fans_btn.isChecked())
        self.assertEqual(w.stack.currentIndex(), 0)

    def test_hidden_window_drops_the_kept_scenes(self):
        from boreas.gui import scenes
        self.addCleanup(scenes.forget)
        w = self.w
        w.show()
        scenes.render("pine", 300, 400)
        self.assertTrue(scenes._cache)
        w.hide()
        self.assertEqual(scenes._cache, {})

    def test_theme_button_cycles(self):
        from boreas.gui import common
        w = self.w
        w.settings = FakeSettings()
        names = []
        for _ in range(3):
            w.cycle_theme()
            names.append((w.settings.values["theme"], common.T["name"]))
        # auto: follows the system theme (dark offscreen), then light, then dark
        self.assertEqual([n[0] for n in names], ["light", "dark", "auto"])
        self.assertEqual(names[0][1], "light")
        self.assertEqual(names[1][1], "dark")
        self.assertIn("Otomatik", w.theme_btn.toolTip())

        common.apply_theme(A.QApplication.instance(), "dark")

    def test_language_menu_saves_and_restarts(self):
        w = self.w
        w.settings = FakeSettings()
        self.assertEqual(len(w.lang_menu.actions()), len(i18n.LANGUAGES))
        self.assertEqual([a.text() for a in w.lang_menu.actions() if a.isChecked()], ["Türkçe"])
        # with 38 languages the menu scrolls rather than running off a short screen
        from PySide6.QtWidgets import QStyle
        w.lang_menu.ensurePolished()
        self.assertEqual(w.lang_menu.style().styleHint(QStyle.SH_Menu_Scrollable, None, w.lang_menu), 1)
        calls = []
        with patch.object(A.os, "execv", lambda exe, args: calls.append(args)), \
                patch.object(A.sys, "argv", ["/usr/bin/boreas", "--hidden"]):
            w.set_language("tr")  # same language: does nothing
            self.assertEqual(calls, [])
            w.set_language("de")
        self.assertEqual(w.settings.values["language"], "de")
        self.assertEqual(calls, [[sys.executable, "/usr/bin/boreas"]])  # --hidden is dropped, the window opens

    def test_fans_status_follows_edits(self):
        entry = {"fans_apply": False, "power_apply": True, "ppt": {"ppt_pl1_spl": 90}, "nv": {}}
        f = A.FansWindow(self.w)
        f.mode_id = 0
        f._show_entry({"mode": entry})
        self.assertEqual(f.result.text(), "Kaydedildi")  # loading does not mark it "not saved"
        f.sliders["ppt_pl1_spl"].slider.setValue(70)
        self.assertEqual(f.result.text(), "Kaydedilmedi")
        f.fans_apply.setChecked(True)
        self.assertEqual(f.result.text(), "Kaydedilmedi")

    def test_auto_screen_toggles_overdrive(self):
        w = self.w
        w.settings = FakeSettings(screen_auto=True)
        w.screen_rates = [60, 240]
        w.status["attrs"]["panel_overdrive"] = {"current": 1, "min": None, "max": None,
                                                "default": None, "choices": [0, 1]}
        rates, actions = [], []
        w._apply_rate = rates.append
        w.action = lambda cmd, after=None, **kw: actions.append((cmd, kw))
        w._auto_screen(False)
        self.assertEqual(rates, [60])
        self.assertEqual(actions, [("set_overdrive", {"value": 0})])


    def test_display_card_is_hidden_when_it_has_nothing_to_show(self):
        # No supported display tool and many TUF panels have no overdrive: no empty card.
        w = self.w
        od = {"current": 1, "min": None, "max": None, "default": None, "choices": [0, 1]}
        w.status = {**TestHeldSelection.STATUS, "attrs": {}}
        w.busy = False
        with patch.object(A, "run_async", screen_job_inline), patch.object(A.screen, "internal", lambda: None), \
                patch.object(A.QTimer, "singleShot", lambda ms, fn: None):
            w._build_screen_buttons()
        w.render()
        self.assertTrue(w.screen_card.isHidden())
        w.status["attrs"]["panel_overdrive"] = od
        w.render()
        self.assertFalse(w.screen_card.isHidden())
        self.assertTrue(w.screen_div.isHidden())  # one row: no line under the missing one
        info = {"name": "eDP-1", "current": 240, "rates": {60: 1, 240: 2}}
        with patch.object(A, "run_async", screen_job_inline), patch.object(A.screen, "internal", lambda: info):
            w._build_screen_buttons()
        self.assertFalse(w.screen_card.isHidden())
        self.assertFalse(w.screen_div.isHidden())
        del w.status["attrs"]["panel_overdrive"]
        w.render()
        self.assertFalse(w.screen_card.isHidden())
        self.assertTrue(w.screen_div.isHidden())


class TestTuningCard(CardwireIsolation):
    LIMITS = {"stapm_w": {"min": 30, "max": 130, "unit": "W"}, "ppt_slow_w": {"min": 65, "max": 130, "unit": "W"},
              "ppt_fast_w": {"min": 65, "max": 130, "unit": "W"}, "stapm_time_s": {"min": 1, "max": 3600, "unit": "s"},
              "slow_time_s": {"min": 1, "max": 1000, "unit": "s"}, "tdc_a": {"min": 20, "max": 150, "unit": "A"}}
    ENTRY = {"fans_apply": False, "power_apply": False, "ppt": {}, "nv": {}}

    def setUp(self):
        super().setUp()
        self.w = A.MainWindow()
        self.w.busy = True
        self.w.status = {"mode": 0, "fan_curves": [], "attrs": {"ppt_pl1_spl": SPL},
                         "modes": [{"id": 0, "name": "Dengeli", "base": 0, "builtin": True}]}
        self.sent = []
        self.w.call = lambda cmd, **kw: self.sent.append((cmd, kw)) or (
            {"mode": dict(self.ENTRY)} if cmd == "get_mode" else {})
        for target in ("boreas.gui.fans.run_async", "boreas.gui.tuning.run_async"):
            p = patch(target, lambda fn, done=None: done(fn()) if done else fn())
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(self.w, "refresh", lambda *a: None)
        p.start()
        self.addCleanup(p.stop)

    def tearDown(self):
        self.w.quitting = True
        self.w.tray.hide()

    def tuning(self, **kw):
        t = {"supported": True, "enabled": True, "limits": self.LIMITS, "applied": {}, "unrestored": {},
             "error": "", "suspended": "", "caps": ["limits", "co"],
             "co": {"supported": True, "min": -30, "max": 0, "applied": None, "readback": None}}
        t.update(kw)
        return t

    def page(self, tuning, entry=None):
        self.w.status["tuning"] = tuning
        f = A.FansWindow(self.w)
        f._show_entry({"mode": {**self.ENTRY, **(entry or {})}})
        return f, f.tuning_card

    def apply_data(self, f):
        self.sent.clear()
        f._apply()
        return next(kw["data"] for cmd, kw in self.sent if cmd == "update_mode")

    def test_hidden_where_not_supported(self):
        for tuning in (None, {"supported": False, "enabled": False}):
            f, card = self.page(tuning)
            self.assertFalse(card.isVisibleTo(f.tab_pages["processor"]))
            self.assertNotIn("smu_limits", self.apply_data(f))

    def test_hidden_controls_keep_the_stored_values(self):
        # paused by the crash guard, or the CPU was not asked for its Curve Optimizer yet
        stored = {"smu_limits": {"stapm_w": 70, "tdc_a": 90}, "co_all": -20}
        co = {"supported": False, "min": -30, "max": 0, "applied": None, "readback": None}
        limits = {k: v for k, v in self.LIMITS.items() if k != "tdc_a"}
        for paused in ("paused", ""):
            with self.subTest(paused=paused):
                f, card = self.page(self.tuning(suspended=paused, co=co, limits=limits), stored)
                self.assertFalse(card.co_box.isVisibleTo(card))
                f.fans_apply.setChecked(True)  # any other edit
                data = self.apply_data(f)
                self.assertEqual(data["smu_limits"], stored["smu_limits"])
                self.assertNotIn("co_all", data)  # not sent: the service keeps what it has

    def test_off_state_shows_only_the_enable_button_and_asks_first(self):
        f, card = self.page(self.tuning(enabled=False))
        self.assertTrue(card.isVisibleTo(f.tab_pages["processor"]))  # shown on its tab
        self.assertTrue(card.off_box.isVisibleTo(card))
        self.assertFalse(card.on_box.isVisibleTo(card))
        self.assertEqual(card.enable_btn.text(), "CPU ayarını aç")
        self.assertNotIn("co_all", self.apply_data(f))  # stored values stay while it is off
        with patch("boreas.gui.tuning.QMessageBox.question", return_value=A.QMessageBox.No) as ask:
            card.enable_btn.click()
        self.assertIn("doğrudan işlemciye yazılır", ask.call_args.args[2])
        self.assertNotIn("tuning_enable", [c for c, _ in self.sent])
        with patch("boreas.gui.tuning.QMessageBox.question", return_value=A.QMessageBox.Yes):
            card.enable_btn.click()
        self.assertIn(("tuning_enable", {"enabled": True}), self.sent)

    def test_sliders_follow_the_mode_and_default_is_not_sent(self):
        f, card = self.page(self.tuning(), {"smu_limits": {"stapm_w": 70, "tdc_a": 100}, "co_all": None})
        self.assertEqual(len(card.sliders), len(self.LIMITS))
        self.assertEqual(card.sliders["stapm_w"].slider.value(), 70)
        self.assertEqual(card.sliders["ppt_fast_w"].value.text(), "Varsayılan")
        self.assertEqual(card.co.value.text(), "Varsayılan")
        data = self.apply_data(f)
        self.assertEqual((data["smu_limits"], data["co_all"]), ({"stapm_w": 70, "tdc_a": 100}, None))
        card.sliders["ppt_slow_w"].slider.setValue(85)
        self.assertTrue(f.unsaved)
        self.assertEqual(self.apply_data(f)["smu_limits"], {"stapm_w": 70, "ppt_slow_w": 85, "tdc_a": 100})

    def test_only_offered_limits_are_shown(self):
        f, card = self.page(self.tuning(limits={"stapm_w": self.LIMITS["stapm_w"]}),
                            {"smu_limits": {"stapm_w": 70}})
        self.assertTrue(card.sliders["stapm_w"].isVisibleTo(card))
        self.assertFalse(card.sliders["tdc_a"].isVisibleTo(card))

    def test_co_below_zero_asks_once(self):
        f, card = self.page(self.tuning())
        with patch("boreas.gui.tuning.QMessageBox.question", return_value=A.QMessageBox.No) as ask:
            card.co.slider.setValue(-5)
        ask.assert_called_once()
        self.assertEqual(card.co.slider.value(), 0)  # snapped back
        self.assertIsNone(self.apply_data(f)["co_all"])
        with patch("boreas.gui.tuning.QMessageBox.question", return_value=A.QMessageBox.Yes) as ask:
            card.co.slider.setValue(-5)
            card.co.slider.setValue(-8)
        ask.assert_called_once()  # not again in this session
        self.assertEqual(self.apply_data(f)["co_all"], -8)
        f._show_entry({"mode": {**self.ENTRY, "co_all": -12}})  # loading a mode never asks
        self.assertEqual(card.co.slider.value(), -12)

    def test_warning_and_unreadable_log_are_shown(self):
        from boreas import tuning
        co = {"supported": True, "min": -30, "max": 0, "applied": -20, "readback": None}
        f, card = self.page(self.tuning(co=co))
        self.assertFalse(card.log_text.isVisibleTo(card))
        card.render(self.tuning(warning=tuning.CORE_ERROR, co={**co, "log_unreadable": True}))
        self.assertTrue(card.log_text.isVisibleTo(card))
        self.assertTrue(card.error_text.isVisibleTo(card))
        self.assertIn("donanım hatası", card.error_text.text())
        card.render(self.tuning(warning=tuning.CORE_ERROR, error=tuning.CO_NOT_TAKEN, co=co))
        self.assertIn("kabul etmedi", card.error_text.text())  # a failure comes first

    def test_a_typed_offset_asks_once_and_no_puts_the_default_back(self):
        f, card = self.page(self.tuning())
        for answer, value in ((A.QMessageBox.No, 0), (A.QMessageBox.Yes, -12)):
            with patch.object(A.QMessageBox, "question", return_value=answer) as ask:
                card.co.value.open("-12")
                card.co.value.commit()
            ask.assert_called_once()
            self.assertEqual(card.co.slider.value(), value)
        self.assertTrue(f.unsaved)

    def test_a_typed_offset_left_by_a_click_is_asked_about_at_apply(self):
        f, card = self.page(self.tuning())
        for answer, sent in ((A.QMessageBox.No, []), (A.QMessageBox.Yes, [-12])):
            self.sent.clear()
            with patch.object(A.QMessageBox, "question", return_value=answer) as ask:
                card.co.value.open("-12")
                card.co.value.commit(leaving=True)
                ask.assert_not_called()  # not inside the click that left the field
                f._apply()
                ask.assert_called_once()
            self.assertEqual([kw["data"]["co_all"] for cmd, kw in self.sent if cmd == "update_mode"], sent)

    def test_no_question_about_an_offset_that_is_not_sent(self):
        f, card = self.page(self.tuning())
        card.co.value.open("-12")
        card.co.value.commit(leaving=True)
        card.render(self.tuning(enabled=False))
        self.sent.clear()
        with patch.object(A.QMessageBox, "question") as ask:
            f._apply()
        ask.assert_not_called()
        self.assertEqual([("co_all" in kw["data"]) for cmd, kw in self.sent if cmd == "update_mode"], [False])

    def test_a_mode_loaded_while_typing_closes_the_field(self):
        f, card = self.page(self.tuning())
        s = card.sliders["stapm_w"]
        s.value.open("95")
        f._show_entry({"mode": dict(self.ENTRY)})  # the same value in the new mode
        self.assertTrue(s.value.edit.isHidden())
        self.assertEqual(s.slider.value(), s.slider.minimum())

    def test_co_block_hidden_without_caps(self):
        f, card = self.page(self.tuning(co={"supported": False}))
        self.assertFalse(card.co_box.isVisibleTo(card))
        self.assertNotIn("co_all", self.apply_data(f))  # the stored offset stays

    def test_reset_sends_defaults_for_the_mode_on_the_page(self):
        f, card = self.page(self.tuning(), {"smu_limits": {"stapm_w": 70}, "co_all": -10})
        card.reset_btn.click()
        self.assertIn(("update_mode", {"mode": 0, "data": {"smu_limits": {}, "co_all": None}}), self.sent)
        self.assertEqual(card.sliders["stapm_w"].value.text(), "Varsayılan")
        self.assertEqual(card.co.slider.value(), 0)

    def test_paused_state_offers_turn_on_again(self):
        from boreas import tuning
        f, card = self.page(self.tuning(suspended=tuning.SUSPENDED))
        self.assertTrue(card.paused_box.isVisibleTo(card))
        self.assertIn("Son açılış tamamlanmadığı", card.paused_text.text())
        card.resume_btn.click()
        self.assertIn(("tuning_resume", {}), self.sent)

    def test_applied_readback_error_and_turn_off(self):
        f, card = self.page(self.tuning())
        f.render_cpu_temp(None, 0)
        self.assertFalse(card.applied_text.isVisibleTo(card))
        self.w.status["tuning"] = self.tuning(
            applied={"stapm_w": 70}, unrestored={"tdc_a": 100}, error="The CPU did not take the Curve Optimizer offset",
            co={"supported": True, "readback": {"ccd0": -10, "ccd1": -10}})
        f.render_cpu_temp(None, 0)
        self.assertEqual(card.applied_text.text(), "Uygulandı: Sürekli güç (STAPM) 70 W")
        self.assertIn("yeniden başlatmaya kadar", card.unrestored_text.text())
        self.assertEqual(card.readback_text.text(), "İşlemciden okunan: -10 / -10")
        self.assertEqual(card.error_text.text(), "İşlemci Curve Optimizer farkını kabul etmedi")
        card.off_btn.click()
        self.assertIn(("tuning_enable", {"enabled": False}), self.sent)

    def test_a_refused_enable_is_seen_while_the_card_is_off(self):
        from boreas import tuning
        f, card = self.page(self.tuning(enabled=False))

        def refuse(cmd, **kw):
            raise ValueError(tuning.NOT_SUPPORTED)

        def run_async(fn, done=None):
            try:
                r = fn()
            except Exception as e:  # what the real run_async hands over
                r = e
            if done:
                done(r)
        self.w.call = refuse
        with patch("boreas.gui.tuning.run_async", run_async), \
                patch("boreas.gui.tuning.QMessageBox.question", return_value=A.QMessageBox.Yes):
            card.enable_btn.click()
        self.assertTrue(card.error_text.isVisibleTo(card))
        self.assertEqual(card.error_text.text(), "CPU ayarı bu cihazda desteklenmiyor")
        card.render(self.tuning(enabled=False))  # the refresh after the request keeps it
        self.assertTrue(card.error_text.isVisibleTo(card))
        self.w.call = lambda cmd, **kw: {}
        with patch("boreas.gui.tuning.run_async", run_async), \
                patch("boreas.gui.tuning.QMessageBox.question", return_value=A.QMessageBox.Yes):
            card.enable_btn.click()
        card.render(self.tuning())
        self.assertFalse(card.error_text.isVisibleTo(card))  # a request that went through clears it

    def test_too_old_module_says_so(self):
        f, card = self.page({"supported": False, "enabled": False, "module_old": True})
        self.assertTrue(card.isVisibleTo(f.tab_pages["processor"]))
        self.assertTrue(card.old_text.isVisibleTo(card))
        self.assertIn("Bilgisayarı yeniden başlatın", card.old_text.text())
        for box in (card.off_box, card.on_box, card.paused_box, card.error_text):
            self.assertFalse(box.isVisibleTo(card))
        f, card = self.page(self.tuning())
        self.assertFalse(card.old_text.isVisibleTo(card))


class TestFansTabs(CardwireIsolation):
    """The Fans and power page: the mode and its command on top, four tabs under it, one Apply for all."""

    ENTRY = {"fans_apply": False, "power_apply": False, "ppt": {}, "nv": {}, "battery": None,
             "gpu_apply": False, "gpu_tune": {}}
    GPU_TUNE = {"supported": True, "awake": False, "name": "RTX 4060", "driver": "620", "error": "",
                "blocked": False, "core_offset": {"min": -250, "max": 250, "current": 0},
                "power_limit": {"supported": False}, "caps": {"core": 250, "mem": 500}}

    def setUp(self):
        super().setUp()
        self.w = A.MainWindow()
        self.w.busy = True
        self.w.status = {"mode": 0, "fan_curves": ["cpu"], "attrs": {"ppt_pl1_spl": SPL},
                         "cpu_governors": ["default", "powersave"],
                         "modes": [{"id": 0, "name": "Dengeli", "base": 0, "builtin": True}]}
        self.sent = []
        self.w.call = lambda cmd, **kw: self.sent.append((cmd, kw)) or (
            {"mode": dict(self.ENTRY)} if cmd == "get_mode" else {"curve": list(range(16))})
        for target in ("boreas.gui.fans.run_async", "boreas.gui.tuning.run_async", "boreas.gui.gpu_panel.run_async"):
            p = patch(target, lambda fn, done=None: done(fn()) if done else fn())
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(self.w, "refresh", lambda *a: None)
        p.start()
        self.addCleanup(p.stop)

    def tearDown(self):
        self.w.quitting = True
        self.w.tray.hide()

    def test_tabs_in_order_with_their_names(self):
        f = A.FansWindow(self.w)
        self.assertEqual([key for key, _label in sys.modules[A.FansWindow.__module__].TABS], ["fans", "power", "processor", "gpu"])
        self.assertEqual([f.tab_buttons[key].text() for key, _label in sys.modules[A.FansWindow.__module__].TABS],
                         ["Fanlar", "Güç", "İşlemci", "Ekran kartı"])
        self.assertEqual(f.tab, "fans")                      # the first tab is shown first
        self.assertIs(f.tab_stack.currentWidget(), f.tab_pages["fans"])
        f.tab_buttons["processor"].click()
        self.assertEqual(f.tab, "processor")
        self.assertIs(f.tab_stack.currentWidget(), f.tab_pages["processor"])
        self.assertTrue(f.tab_buttons["processor"].isChecked())
        self.assertFalse(f.tab_buttons["fans"].isChecked())

    def test_each_control_is_on_its_tab_and_the_command_is_above_the_tabs(self):
        self.w.status.update(gpu_tune=self.GPU_TUNE, cpu_temp={"min": 75, "max": 96})
        f = A.FansWindow(self.w)
        on = lambda key, w: f.tab_pages[key].isAncestorOf(w)  # noqa: E731
        self.assertTrue(on("fans", f.editors["cpu"]) and on("fans", f.fans_apply))
        for w in (f.power_apply, f.sliders["ppt_pl1_spl"], f.cpu_temp, f.cpu_floor, f.power_source_controls,
                  self.w.pil_card):
            self.assertTrue(on("power", w), w)
        for w in (f.cpu_governor_cb, f.cpu_boost_cb, f.tuning_card):
            self.assertTrue(on("processor", w), w)
        self.assertTrue(on("gpu", f.gpu_panel))
        # the mode's own command belongs to the whole mode: on top, under the mode selector, on no tab
        self.assertFalse(any(page.isAncestorOf(f.mode_command) for page in f.tab_pages.values()))
        f.resize(600, 900)
        f.show()
        qa.processEvents()
        top = lambda w: w.mapTo(f, w.rect().topLeft()).y()  # noqa: E731
        self.assertLess(top(f.mode_seg), top(f.mode_command))
        self.assertLess(top(f.mode_command), top(f.tab_seg))
        self.assertLess(top(f.tab_seg), top(f.tab_stack))
        f.close()

    def test_a_tab_with_nothing_on_this_hardware_is_hidden(self):
        f = A.FansWindow(self.w)
        # no GPU tuning reported: no Graphics card tab
        self.assertEqual(f.visible_tabs(), ["fans", "power", "processor"])
        f.tab_buttons["processor"].click()
        self.w.status["gpu_tune"] = self.GPU_TUNE
        f.render_gpu_tune(self.GPU_TUNE)                     # the service learns what the driver allows
        self.assertEqual(f.visible_tabs(), ["fans", "power", "processor", "gpu"])
        self.assertEqual(f.tab, "processor")                 # the tab in use stays
        f.tab_buttons["gpu"].click()
        f.render_gpu_tune(None)                              # gone again: the page moves to the first tab
        self.assertEqual(f.visible_tabs(), ["fans", "power", "processor"])
        self.assertEqual(f.tab, "fans")
        self.assertIs(f.tab_stack.currentWidget(), f.tab_pages["fans"])

    def test_processor_and_power_tabs_hide_without_their_controls(self):
        self.w.status.update(attrs={}, cpu_governors=[], cpu_boost_supported=False)
        self.w.pil_card.hide()                               # e.g. no battery charge limit
        f = A.FansWindow(self.w)
        self.assertTrue(f.cpu_card.isHidden())
        self.assertTrue(f.power_card.isHidden())             # a switch that applies nothing is not shown
        self.assertEqual(f.visible_tabs(), ["fans"])
        self.assertTrue(f.tab_seg.isHidden())                # one tab needs no tab bar
        self.w.pil_card.show()
        f.render_cpu_temp(None, 0)
        self.assertEqual(f.visible_tabs(), ["fans", "power"])
        self.assertFalse(f.tab_seg.isHidden())

    def test_the_tab_bar_is_marked_like_the_other_page_choices(self):
        f = A.FansWindow(self.w)
        self.assertTrue(f.tab_seg.property("nav"))
        self.assertFalse(f.mode_seg.property("nav"))         # the mode choice keeps the plain segment look
        from boreas.gui import common as C
        for palette in (C.LIGHT, C.DARK):                    # the chosen tab is the page colour, not plain white
            style = C.build_style(palette)
            self.assertIn(f'QFrame#seg[nav="true"] QPushButton:checked {{ background:{palette["navOn"]};', style)

    def test_tab_cards_keep_the_right_edge_of_the_mode_card(self):
        self.w.status.update(gpu_tune=self.GPU_TUNE, cpu_temp={"min": 75, "max": 96})
        f = A.FansWindow(self.w)
        f.resize(500, 380)                                   # short: the Fans tab scrolls
        f.show()
        f._select_tab("fans")
        for _ in range(3):
            qa.processEvents()
        page = f.tab_pages["fans"]
        self.assertGreater(page.verticalScrollBar().maximum(), 0)
        right = lambda w: w.mapTo(f, w.rect().topRight()).x()  # noqa: E731
        card_ = f.editors["cpu"].parentWidget()
        self.assertEqual(right(card_), right(f.tab_seg))
        f.close()

    def test_the_page_keeps_the_window_height(self):
        self.w.status.update(gpu_tune=self.GPU_TUNE, cpu_temp={"min": 75, "max": 96}, ac=True)
        self.w.show()
        self.w.open_fans()
        self.w.open_fans()                                   # back on the main page
        tall = QWidget()
        tall.setMinimumHeight(A.uv(1200))                    # a tab taller than the window
        self.w.fans_window.tab_pages["fans"].widget().layout().addWidget(tall)
        self.w.render()
        qa.processEvents()
        before = self.w.size()
        self.w.open_fans()
        qa.processEvents()
        self.assertEqual(self.w.size(), before)              # the tab scrolls instead
        self.w.open_fans()                                   # back to the main page: it is fitted again
        self.assertEqual(self.w.page, "main")
        self.w.close()

    def test_one_apply_saves_every_tab(self):
        self.w.status.update(gpu_tune=self.GPU_TUNE, cpu_temp={"min": 75, "max": 96})
        self.w.settings = FakeSettings(gpu_tune_warned=True)
        f = A.FansWindow(self.w)
        f._show_entry({"mode": dict(self.ENTRY)})
        f.tab_buttons["fans"].click()
        f.fans_apply.setChecked(True)                        # Fans tab
        f.tab_buttons["power"].click()
        f.power_apply.setChecked(True)                       # Power tab
        f.sliders["ppt_pl1_spl"].slider.setValue(77)
        f.cpu_temp.slider.setValue(85)
        f.tab_buttons["processor"].click()
        f.cpu_governor_cb.setCurrentIndex(f.cpu_governor_cb.findData("powersave"))  # Processor tab
        f.tab_buttons["gpu"].click()
        f.gpu_panel.switch.setChecked(True)                  # Graphics card tab
        f.gpu_panel.sliders["core_offset"].slider.setValue(-50)
        f.mode_command.setText("echo hi")                    # above the tabs
        self.assertTrue(f.unsaved)
        self.sent.clear()
        f._apply()
        updates = [kw["data"] for cmd, kw in self.sent if cmd == "update_mode"]
        self.assertEqual(len(updates), 1)                    # one request for the whole mode
        data = updates[0]
        self.assertTrue(data["fans_apply"])
        self.assertTrue(data["power_apply"])
        self.assertEqual(data["ppt"]["ppt_pl1_spl"], 77)
        self.assertEqual(data["cpu_temp"], 85)
        self.assertEqual(data["cpu_governor"], "powersave")
        self.assertTrue(data["gpu_apply"])
        self.assertEqual(data["gpu_tune"]["core_offset"], -50)
        self.assertFalse(f.unsaved)


class TestSettingsPages(CardwireIsolation):
    """The Settings window: a tab bar under the title, the chosen tab's page below it."""

    def setUp(self):
        super().setUp()
        patcher = patch.object(A, "run_async", lambda *a, **k: None)
        patcher.start()
        self.addCleanup(patcher.stop)
        with patch.object(A, "QSettings", lambda *args: FakeSettings()), \
                patch.object(A.QTimer, "singleShot", lambda *args: None):
            self.w = A.MainWindow()
        self.w.timer.stop()
        self.w.update_timer.stop()
        self.w.busy = False
        self.w.action = lambda cmd, after=None, **kw: None

    def tearDown(self):
        if self.w.settings_window is not None:
            self.w.settings_window.close()
        self.w.quitting = True
        self.w.tray.hide()
        self.w.close()

    def window(self, **status):
        self.w.status = {**TestSettingsWindow.FULL, **status}
        self.w.render()
        self.w.open_settings()
        return self.w.settings_window

    def test_tabs_in_order_with_their_names(self):
        from PySide6.QtWidgets import QListWidget
        sw = self.window()
        self.assertEqual([key for key, _label in S.PAGES], ["automation", "battery", "keyboard", "voice", "appearance"])
        bar = sw.tab_seg.layout()
        self.assertEqual([bar.itemAt(i).widget().text() for i in range(bar.count())],
                         ["Otomatik", "Pil ve donanım", "Klavye", "Ses ve masaüstü", "Görünüm"])
        self.assertEqual([bar.itemAt(i).widget() for i in range(bar.count())],
                         [sw.tab_buttons[key] for key, _label in S.PAGES])
        # built like the Fans and power window's tab bar
        self.assertEqual(sw.tab_seg.objectName(), "seg")
        self.assertTrue(sw.tab_seg.property("nav"))
        self.assertEqual(sw.stack.count(), len(S.PAGES))
        self.assertEqual(sw.findChildren(QListWidget), [])     # no page list on the left any more
        self.assertEqual(sw.current_page(), "automation")    # the first tab the first time
        self.assertTrue(sw.tab_buttons["automation"].isChecked())
        self.assertEqual([key for key, b in sw.tab_buttons.items() if b.isChecked()], ["automation"])
        # the tab bar sits under the title row, above the pages, as wide as the pages
        sw.show()
        qa.processEvents()

        def top(widget):
            return widget.mapTo(sw, widget.rect().topLeft()).y()
        from PySide6.QtWidgets import QLabel
        title = next(label for label in sw.findChildren(QLabel) if label.objectName() == "title")
        self.assertEqual(title.text(), "Ayarlar")
        self.assertLess(top(title) + title.height(), top(sw.tab_seg) + 1)
        self.assertLess(top(sw.tab_seg), top(sw.stack))
        self.assertGreater(sw.tab_seg.width(), sw.width() // 2)

    def test_every_card_is_on_its_tab(self):
        sw = self.window()
        pages = {"automation": (sw.matrix_card, sw.games_card),
                 "battery": (sw.charge_card, sw.system_card, sw.devices_card),
                 "keyboard": (sw.keys_card, sw.kbd_light_card),
                 "voice": (sw.dictation_card, sw.mic_card, sw.desktop_card),
                 "appearance": (sw.general_card, sw.interface_card, sw.about_card)}
        self.assertEqual(set(pages), set(sw.pages))
        for key, cards in pages.items():
            scroll, content = sw.pages[key]
            for card in cards:
                self.assertTrue(scroll.isAncestorOf(card), (key, card))
            # in this order from the top
            order = [content.layout().indexOf(card) for card in cards]
            self.assertEqual(order, sorted(order), key)
            self.assertNotIn(-1, order, key)
            for other, (other_scroll, _content) in sw.pages.items():
                if other != key:
                    for card in cards:
                        self.assertFalse(other_scroll.isAncestorOf(card), (other, card))
        # the Hardware switches card is the third card on the second tab, About the last card on the fifth
        self.assertEqual(S.PAGES[1][0], "battery")
        self.assertEqual(S.PAGES[4][0], "appearance")
        # the reapply interval moved from the General card into the System card
        self.assertTrue(sw.system_card.isAncestorOf(sw.reapply_row))
        self.assertTrue(sw.about_card.isAncestorOf(sw.system_info_button))
        self.assertTrue(sw.general_card.isAncestorOf(sw.language))
        self.assertTrue(sw.interface_card.isAncestorOf(sw.fahrenheit))
        for key in sw.device_rows:
            self.assertTrue(sw.pages["battery"][0].isAncestorOf(sw.device_switches[key]), key)

    def test_hardware_switches_show_on_the_battery_and_hardware_tab(self):
        sw = self.window(devices={"camera": True, "touchpad": False}, status_led=True)
        sw.show()
        sw.show_page("battery")
        qa.processEvents()
        self.assertFalse(sw.devices_card.isHidden())
        self.assertTrue(sw.devices_card.isVisible())
        self.assertTrue(on_page(sw, sw.device_rows["camera"]))
        # the info texts say what On and Off do
        self.assertEqual([info for key, _label, info in S.DEVICE_ROWS if info],
                         ["On: the ASUS startup sound plays when the laptop powers on.",
                          "On: the camera works. Off: no app can use the built-in camera.",
                          "On: the small indicator lights on the laptop body are lit."])
        self.assertEqual(i18n._("On: the camera works. Off: no app can use the built-in camera."),
                         "Açıkken kamera çalışır. Kapalıyken yerleşik kamerayı hiçbir uygulama kullanamaz.")
        self.assertEqual(i18n._("On: the ASUS startup sound plays when the laptop powers on."),
                         "Açıkken dizüstü açılırken ASUS açılış sesi çalar.")
        self.assertEqual(i18n._("On: the small indicator lights on the laptop body are lit."),
                         "Açıkken dizüstünün gövdesindeki küçük gösterge ışıkları yanar.")

    def test_clicking_a_tab_shows_it(self):
        sw = self.window()
        sw.show()
        qa.processEvents()
        sw.tab_buttons["keyboard"].click()                   # what a click or Space on the tab does
        self.assertEqual(sw.current_page(), "keyboard")
        self.assertIs(sw.stack.currentWidget(), sw.pages["keyboard"][0])
        self.assertTrue(sw.tab_buttons["keyboard"].isChecked())
        self.assertFalse(sw.tab_buttons["automation"].isChecked())
        self.assertEqual(self.w.settings_page, "keyboard")
        self.assertTrue(sw.keys_card.isVisible())
        self.assertFalse(sw.matrix_card.isVisible())

    def test_a_tab_with_every_card_hidden_is_not_listed(self):
        # no key listener, no per-key layout, no Fn lock and no light states: no Keyboard tab
        sw = self.window(keys_listening=False, aura_layout=None)
        self.assertTrue(sw.keys_card.isHidden() and sw.kbd_light_card.isHidden())
        self.assertNotIn("keyboard", sw.visible_pages())
        self.assertTrue(sw.tab_buttons["keyboard"].isHidden())
        self.assertFalse(sw.tab_bar.isHidden())               # four tabs left: the bar stays
        self.w.status = {**self.w.status, "keys_listening": True}
        self.w.render()
        self.assertIn("keyboard", sw.visible_pages())
        self.assertFalse(sw.tab_buttons["keyboard"].isHidden())
        sw.show_page("keyboard")
        self.assertEqual(sw.current_page(), "keyboard")
        self.w.status = {**self.w.status, "keys_listening": False}   # the keys went away while their tab was open
        self.w.render()
        self.assertNotIn("keyboard", sw.visible_pages())
        self.assertEqual(sw.current_page(), "automation")
        self.assertTrue(sw.tab_buttons["automation"].isChecked())
        # a tab that is not listed cannot be opened: the first listed tab is shown instead
        sw.show_page("keyboard")
        self.assertEqual(sw.current_page(), "automation")
        self.assertFalse(sw.tab_buttons["keyboard"].isChecked())

    def test_a_single_tab_needs_no_tab_bar(self):
        sw = self.window()
        self.assertFalse(sw.tab_bar.isHidden())
        with patch.object(sw, "page_shown", lambda key: key == "appearance"):
            sw._sync_pages()
            self.assertEqual(sw.visible_pages(), ["appearance"])
            self.assertTrue(sw.tab_bar.isHidden())
            self.assertEqual(sw.current_page(), "appearance")
        sw._sync_pages()
        self.assertFalse(sw.tab_bar.isHidden())
        self.assertEqual(sw.visible_pages(), [key for key, _label in S.PAGES])

    def test_without_a_status_only_the_tabs_of_this_program_are_listed(self):
        # opened from the tray before the service answered: the window is built and drawn without a status
        self.w.status = {}
        self.w.open_settings()
        sw = self.w.settings_window
        self.assertEqual(sw.visible_pages(), ["automation", "voice", "appearance"])
        for key in ("battery", "keyboard"):                 # their cards wait for the service
            self.assertFalse(sw.page_shown(key))
            self.assertTrue(sw.tab_buttons[key].isHidden())
        self.assertEqual(sw.current_page(), "automation")
        self.assertFalse(sw.about_card.isHidden())          # About is on the Appearance tab, always there
        # once the service answers, the tabs come back
        self.w.status = {**TestSettingsWindow.FULL, "devices": {"camera": True}}
        sw.render()
        self.assertEqual(sw.visible_pages(), [key for key, _label in S.PAGES])

    def test_the_last_tab_is_remembered_for_the_session(self):
        sw = self.window()
        sw.show_page("appearance")
        sw.close()
        self.w.open_settings()
        self.assertIs(self.w.settings_window, sw)
        self.assertEqual(sw.current_page(), "appearance")
        self.assertTrue(sw.tab_buttons["appearance"].isChecked())
        # a window built again in the same session opens on it too
        self.w.settings_window = None
        sw.deleteLater()
        self.w.open_settings()
        self.assertIsNot(self.w.settings_window, sw)
        self.assertEqual(self.w.settings_window.current_page(), "appearance")
        self.assertIs(self.w.settings_window.stack.currentWidget(), self.w.settings_window.pages["appearance"][0])
        self.assertTrue(self.w.settings_window.tab_buttons["appearance"].isChecked())

    def tall_screen(self, height=4000):
        class Screen:
            def availableGeometry(self):
                return QRect(0, 0, 2560, height)
        return Screen()

    def test_height_follows_the_tallest_tab_and_does_not_jump(self):
        sw = self.window(devices={"camera": True, "touchpad": True}, status_led=True)
        sw.show()
        qa.processEvents()
        screen = self.tall_screen()
        with patch.object(sw, "screen", lambda: screen):
            sw.fit()
            qa.processEvents()
            self.assertEqual(sw.minimumSize(), sw.maximumSize())  # a fixed size
            size = sw.size()
            heights = {}
            for key in sw.visible_pages():
                sw.tab_buttons[key].click()
                qa.processEvents()
                sw.fit()
                qa.processEvents()
                self.assertEqual(sw.size(), size, key)          # switching tabs does not move the window's edge
                scroll, content = sw.pages[key]
                # each tab shows all of its content without scrolling
                self.assertEqual(scroll.verticalScrollBar().maximum(), 0, key)
                heights[key] = sw.page_height(key, sw.width())
                self.assertLessEqual(heights[key], scroll.viewport().height(), key)
            # the tallest tab fills the page: no large empty area under it
            tallest = max(heights.values())
            viewport = sw.pages["automation"][0].viewport().height()
            self.assertLessEqual(viewport - tallest, A.uv(4))
            # a short tab really is shorter: the window is not a fixed tall size
            self.assertLess(min(heights.values()), tallest - A.uv(100))
            # a short tab grows past the tallest one (many games): the window grows with it and is again the
            # same on every tab; when they go, it is as short as before
            first = sw.height()
            self.assertNotEqual(max(heights, key=heights.get), "automation")
            games = list(self.w.status["game_profiles"])
            self.w.status["game_profiles"] = games + [{"match": f"game-number-{i}.exe", "profile": None, "mode": None}
                                                      for i in range(60)]
            self.w.render()
            qa.processEvents()
            sw.fit()
            self.assertGreater(sw.height(), first)
            size = sw.size()
            for key in sw.visible_pages():
                sw.show_page(key)
                qa.processEvents()
                sw.fit()
                self.assertEqual(sw.size(), size, key)
                self.assertEqual(sw.pages[key][0].verticalScrollBar().maximum(), 0, key)
            self.w.status["game_profiles"] = games
            self.w.render()
            qa.processEvents()
            sw.fit()
            self.assertEqual(sw.height(), first)

    def test_never_taller_than_most_of_the_screen(self):
        sw = self.window()
        screen = self.tall_screen(500)
        with patch.object(sw, "screen", lambda: screen):
            sw.fit()
            self.assertLessEqual(sw.height(), 450)            # 90 % of the free height
            self.assertGreaterEqual(sw.height(), A.uv(320))

    def test_the_automation_table_is_not_clipped(self):
        from PySide6.QtWidgets import QComboBox, QLabel
        sw = self.window()
        sw.show()
        sw.show_page("automation")
        qa.processEvents()
        sw.fit()
        qa.processEvents()
        self.assertLess(sw.width(), A.u(975))                # narrower than the window with the page list
        scroll, content = sw.pages["automation"]
        self.assertEqual(scroll.horizontalScrollBarPolicy(), Qt.ScrollBarAlwaysOff)
        self.assertGreaterEqual(scroll.viewport().width(), content.layout().minimumSize().width())
        self.assertLessEqual(content.width(), scroll.viewport().width())
        card = sw.matrix_card
        inside = card.rect()
        self.assertLessEqual(card.mapTo(scroll.viewport(), card.rect().bottomRight()).x(), scroll.viewport().width())
        shown = [w for w in card.findChildren(QComboBox) + card.findChildren(QLabel) if w.isVisible()]
        self.assertGreater(len(shown), 8)
        for widget in shown:
            box = widget.geometry()
            box.moveTopLeft(widget.mapTo(card, widget.rect().topLeft()))
            self.assertTrue(inside.contains(box), widget)
            self.assertGreaterEqual(widget.width(), widget.minimumSizeHint().width(), widget)

    def test_tab_focus_ring_only_for_the_keyboard(self):
        sw = self.window()
        sw.show()
        qa.processEvents()
        sw.activateWindow()
        tab = sw.tab_buttons["battery"]
        tab.setFocus(Qt.MouseFocusReason)
        qa.processEvents()
        self.assertFalse(tab.property("keyboard"))
        tab.clearFocus()
        tab.setFocus(Qt.TabFocusReason)
        qa.processEvents()
        self.assertTrue(tab.hasFocus())
        self.assertTrue(tab.property("keyboard"))
        tab.clearFocus()
        qa.processEvents()
        self.assertFalse(tab.property("keyboard"))      # the ring goes with the focus
        from boreas.gui.common import build_style, T
        self.assertIn('QFrame#seg[nav="true"] QPushButton[keyboard="true"]', build_style(dict(T)))
        self.assertNotIn("sidebar", build_style(dict(T)))

    def test_gamepad_moves_between_the_tabs_and_into_the_page(self):
        from boreas.gui import gamepad
        sw = self.window()
        sw.show()
        qa.processEvents()
        sw.activateWindow()
        nav = gamepad.GamepadNav()

        def act(action):
            with patch.object(gamepad.QApplication, "activeWindow", return_value=sw), \
                    patch.object(gamepad.QApplication, "activePopupWidget", return_value=None):
                self.assertTrue(nav.act(action))
            qa.processEvents()

        # a focus chain from the tab straight into its page (as Qt built it on the CI runner) must not matter
        from PySide6.QtWidgets import QWidget
        QWidget.setTabOrder(sw.tab_buttons["automation"], sw.pages["automation"][0])
        sw.tab_buttons["automation"].setFocus(Qt.TabFocusReason)
        qa.processEvents()
        act("right")                                          # to the next tab
        self.assertIs(qa.focusWidget(), sw.tab_buttons["battery"])
        self.assertEqual(sw.current_page(), "automation")    # moving does not open it yet
        act("accept")                                         # A opens it
        self.assertEqual(sw.current_page(), "battery")
        self.assertTrue(sw.tab_buttons["battery"].isChecked())
        act("left")
        self.assertIs(qa.focusWidget(), sw.tab_buttons["automation"])
        act("accept")
        self.assertEqual(sw.current_page(), "automation")
        sw.tab_buttons["appearance"].setFocus(Qt.TabFocusReason)
        qa.processEvents()
        act("accept")
        self.assertEqual(sw.current_page(), "appearance")
        act("right")                                          # on from the last tab: into the page shown
        focus = qa.focusWidget()
        scroll = sw.pages["appearance"][0]
        self.assertTrue(focus is scroll or scroll.isAncestorOf(focus), focus)
        for _ in range(3):
            act("down")
            focus = qa.focusWidget()
            self.assertTrue(focus is scroll or scroll.isAncestorOf(focus) or focus in sw.tab_buttons.values(),
                            focus)
        nav.deleteLater()


class TestRightToLeft(CardwireIsolation):
    def test_flow_layout_fills_from_the_right(self):
        from PySide6.QtCore import QRect, Qt
        from PySide6.QtWidgets import QPushButton
        from boreas.gui.widgets import FlowLayout
        for direction, first_is_left in ((Qt.LeftToRight, True), (Qt.RightToLeft, False)):
            host = QWidget()
            host.setLayoutDirection(direction)
            lay = FlowLayout(host)
            a, b = QPushButton("first"), QPushButton("second")
            lay.addWidget(a)
            lay.addWidget(b)
            lay.setGeometry(QRect(0, 0, 600, 60))
            self.assertEqual(a.x() < b.x(), first_is_left)
            self.assertTrue(0 <= min(a.x(), b.x()) and max(a.geometry().right(), b.geometry().right()) < 600)

    def test_switch_knob_is_mirrored(self):
        from PySide6.QtCore import Qt
        from boreas.gui.widgets import Switch

        def knob_on_the_right(direction, checked):
            sw = Switch()
            sw.setLayoutDirection(direction)
            sw.setChecked(checked)
            img = sw.grab().toImage()
            y = img.height() // 2
            white = [x for x in range(img.width()) if img.pixelColor(x, y).lightness() > 250]
            return sum(white) / len(white) > img.width() / 2
        self.assertTrue(knob_on_the_right(Qt.LeftToRight, True))
        self.assertFalse(knob_on_the_right(Qt.LeftToRight, False))
        self.assertFalse(knob_on_the_right(Qt.RightToLeft, True))
        self.assertTrue(knob_on_the_right(Qt.RightToLeft, False))

    def test_qt_dialog_texts_follow_the_app_language(self):
        from PySide6.QtCore import QCoreApplication, QLibraryInfo, QTranslator
        path = QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)
        has_catalog = os.path.exists(os.path.join(path, "qtbase_de.qm"))
        before = qa.findChildren(QTranslator)
        try:
            i18n.set_language("de")
            self.assertEqual(A.install_qt_translation(qa), has_catalog)
            if has_catalog:
                self.assertEqual(QCoreApplication.translate("QPlatformTheme", "Cancel"), "Abbrechen")
            i18n.set_language("hi")   # Qt ships no Hindi catalog: stays English, no error
            self.assertFalse(A.install_qt_translation(qa))
            # Traditional Chinese loads Qt's zh_TW catalog; Norwegian Bokmål has none (Qt ships only nn)
            self.assertEqual(A.QT_CATALOGS["zh_TW"], "zh_TW")
            self.assertNotIn("nb", A.QT_CATALOGS)
            with patch.dict(i18n.LANGUAGES, i18n.NAMES):
                i18n.set_language("zh_TW.UTF-8")
                self.assertEqual(i18n.current, "zh_TW")
                self.assertEqual(A.install_qt_translation(qa),
                                 os.path.exists(os.path.join(path, "qtbase_zh_TW.qm")))
                i18n.set_language("fil")  # no catalog: no error
                self.assertFalse(A.install_qt_translation(qa))
            i18n.set_language("en")
            self.assertFalse(A.install_qt_translation(qa))
        finally:
            for t in qa.findChildren(QTranslator):
                if t not in before:
                    qa.removeTranslator(t)
            i18n.set_language("tr")


class TestIcon(CardwireIsolation):
    def test_icon_is_wind_glyph(self):
        self.assertEqual(len(A._wind_paths()), 3)
        self.assertEqual(len(A._wind_paths(simple=True)), 3)
        self.assertEqual(min(s.width() for s in A.tray_icon(A.ACCENT).availableSizes()), 16)


class TestUpdateCheck(CardwireIsolation):
    def setUp(self):
        super().setUp()
        self.w = A.MainWindow()
        self.w.settings = FakeSettings()
        self.calls = []
        self.orig = A.run_async
        # offline: return the given version instead of fetching
        A.run_async = lambda fn, cb=None: (self.calls.append(fn), cb(self.remote))
        self.remote = "9.9.9"
        os.environ.pop("BOREAS_NO_UPDATE_CHECK", None)

    def tearDown(self):
        A.run_async = self.orig
        os.environ["BOREAS_NO_UPDATE_CHECK"] = "1"
        self.w.quitting = True
        self.w.tray.hide()

    def test_version_compare(self):
        from boreas import update
        self.assertTrue(update.is_newer("0.2.0", "0.1.0"))
        self.assertTrue(update.is_newer("0.10.0", "0.9.0"))
        self.assertFalse(update.is_newer("0.1", "0.1.0"))
        self.assertFalse(update.is_newer("0.1.0", "0.1.0"))
        self.assertFalse(update.is_newer(None, "0.1.0"))
        self.assertEqual(update.parse_version('"""x"""\n\n__version__ = "1.2.3"\n'), "1.2.3")
        self.assertIsNone(update.parse_version("<html>404</html>"))

    def test_newer_version_is_announced_and_can_be_dismissed(self):
        w = self.w
        w.check_updates()
        self.assertEqual(w.update_version, "9.9.9")
        text = w.update_info.text()
        self.assertIn("Boreas 9.9.9 çıktı.", text)
        for href, label in (("update", "Güncelle"), ("notes", "Sürüm notları"), ("hide", "Gizle")):
            self.assertIn(f"href='{href}'", text)
            self.assertIn(label, text)
        self.assertFalse(w.update_info.isHidden())
        w._notice_link("hide")
        self.assertEqual(w.settings.values["update_dismissed"], "9.9.9")
        self.assertTrue(w.update_info.isHidden())
        w.check_updates()  # the same version is not shown again
        self.assertEqual(w.update_version, "")

    def test_same_version_or_network_error_shows_nothing(self):
        w = self.w
        for r in (A.__version__, OSError("ağ yok"), None):
            self.remote = r
            w.check_updates()
            self.assertEqual(w.update_version, "")
        self.assertTrue(w.notice.isHidden())

    def test_update_button_installs_and_restarts(self):
        w = self.w
        w.check_updates()
        restarted = []
        with patch.object(A, "restart_app", lambda: restarted.append(1)):
            self.remote = "9.9.9"  # returned instead of run_update (fake run_async)
            w.start_update()
        self.assertEqual(restarted, [1])
        self.assertEqual(self.calls[-1].__name__, "<lambda>")
        seen = []
        with patch.object(A.update, "run_update", lambda version: seen.append(version)):
            self.calls[-1]()                # the job itself: the offered release is the one installed
        self.assertEqual(seen, ["9.9.9"])

    def test_update_cancel_and_failure_are_shown(self):
        from boreas import update
        w = self.w
        w.check_updates()
        for result, text in ((update.UpdateCancelled(), "Güncelleme iptal edildi."),
                             (update.NoAuthorization(), "Yönetici izni alınamadı (şifre penceresi açılamadı)."),
                             (RuntimeError("disk dolu"), "Güncelleme başarısız: disk dolu")):
            self.remote = result
            with patch.object(A, "restart_app", lambda: self.fail("yeniden başlamamalı")):
                w.start_update()
            self.assertFalse(w.updating)
            self.assertIn(text, w.notice.text())
            self.assertIn("href='update'", w.update_info.text())  # can be retried

    def test_service_restart_during_update_is_not_an_error(self):
        w = self.w
        w.updating = True
        w.busy = False
        self.remote = A.DaemonError("Could not connect to boreasd ([Errno 111] Connection refused). "
                                    "Is the service running?")
        w.refresh()  # fake run_async: the status query fails with "connection refused"
        self.assertEqual(w.status_error, "")
        self.assertTrue(w.notice.isHidden())
        w.updating = False
        w.refresh()  # outside an update the same error is shown
        self.assertIn("boreasd", w.notice.text())

    def test_can_be_turned_off(self):
        w = self.w
        w.set_update_check(False)
        w.check_updates()
        self.assertEqual(self.calls, [])
        os.environ["BOREAS_NO_UPDATE_CHECK"] = "1"
        w.settings.values["update_check"] = True
        w.check_updates()
        self.assertEqual(self.calls, [])


class TestPackagedCopy(CardwireIsolation):
    """A copy a package owns does not check for updates and does not offer the switch."""

    def has_switch(self, w):
        w.status = dict(TestHeldSelection.STATUS)
        w._build_tray_menu()
        return "Güncellemeleri otomatik denetle" in [a.text() for a in w.tray.contextMenu().actions()]

    def test_no_update_check_and_no_tray_switch(self):
        with patch.dict(os.environ, {"BOREAS_NO_UPDATE_CHECK": ""}):
            os.environ.pop("BOREAS_NO_UPDATE_CHECK")
            with patch.object(A.update, "packaged", return_value=None):
                w = A.MainWindow()
                w.settings = FakeSettings()
                self.assertTrue(w._updates_enabled())
                self.assertTrue(self.has_switch(w))
                w.quitting = True
                w.tray.hide()
            with patch.object(A.update, "packaged", return_value="aur"), \
                    patch.object(A.update, "fetch_latest") as fetch:
                w = A.MainWindow()
                w.settings = FakeSettings()
                self.assertFalse(w._updates_enabled())
                w.check_updates()
                fetch.assert_not_called()
                self.assertFalse(self.has_switch(w))
                w.quitting = True
                w.tray.hide()


class TestSetupPrivilegeCall(CardwireIsolation):
    def test_enable_does_not_time_out_the_password_dialog(self):
        result = A.setup.subprocess.CompletedProcess([], 0, "", "")
        with patch.object(A.setup.shutil, "which", return_value="/usr/bin/pkexec"), \
                patch.object(A.setup.subprocess, "run", return_value=result) as run:
            self.assertEqual(A.setup.enable(), "")
        self.assertEqual(run.call_args.args[0], ["/usr/bin/pkexec", A.setup.SETUP, "enable"])
        self.assertNotIn("timeout", run.call_args.kwargs)


class TestOfferSetup(CardwireIsolation):
    """After a package install the window asks before it hands the hardware to Boreas."""

    def setUp(self):
        super().setUp()
        self.w = A.MainWindow()
        self.w.settings = FakeSettings()
        self.w.busy = False
        self.jobs = []
        self.orig = A.run_async
        A.run_async = lambda fn, cb=None: self.jobs.append((fn, cb))

    def tearDown(self):
        A.run_async = self.orig
        self.w.quitting = True
        self.w.tray.hide()

    def ask(self, answer, needed=True):
        with patch.object(A.setup, "needed", return_value=needed), \
                patch.object(A.QMessageBox, "question", return_value=answer) as q:
            self.w.offer_setup()
        return q

    def test_nothing_is_asked_when_boreas_is_already_enabled(self):
        q = self.ask(A.QMessageBox.Yes, needed=False)
        q.assert_not_called()
        self.assertEqual(self.jobs, [])

    def test_the_question_says_what_will_be_masked_and_how_to_undo_it(self):
        q = self.ask(A.QMessageBox.No)
        text = q.call_args.args[2]
        for word in ("asusd", "supergfxd", "power-profiles-daemon", "sudo boreas-setup disable"):
            self.assertIn(word, text)
        self.assertEqual(self.jobs, [])                  # a no changes nothing

    def test_yes_runs_setup_and_reports_how_it_went(self):
        w = self.w
        self.ask(A.QMessageBox.Yes)
        fn, done = self.jobs.pop(0)
        self.assertIs(fn, A.setup.enable)
        done(A.setup.SetupCancelled())
        self.assertEqual(w.error, "Boreas was not enabled.")
        done(A.setup.NoAuthorization())
        self.assertIn("sudo boreas-setup enable", w.error)
        done(RuntimeError("unit not found"))
        self.assertEqual(w.error, "Could not enable Boreas: unit not found")
        self.assertEqual(i18n.tr_msg(w.error), "Boreas etkinleştirilemedi: unit not found")
        w.status_error = "Could not connect to boreasd"
        done("")
        self.assertEqual((w.error, w.status_error), ("", ""))
        done("Warning: ali is not in the 'wheel' group")
        self.assertIn("wheel", w.error)

    def test_asked_once_per_start_and_only_with_the_window_open(self):
        w = self.w
        timers = []
        with patch.object(A.QTimer, "singleShot", side_effect=lambda ms, fn: timers.append(fn)):
            w.refresh()
            self.jobs.pop(0)[1](A.DaemonError("down"))   # hidden in the tray: no dialog out of nowhere
            self.assertEqual([t for t in timers if t == w.offer_setup], [])
            w.show()
            w.refresh()
            self.jobs.pop(0)[1](A.DaemonError("down"))
            w.refresh()
            self.jobs.pop(0)[1](A.DaemonError("down"))
            self.assertEqual(len([t for t in timers if t == w.offer_setup]), 1)
        w.hide()


class TestHeldSelection(CardwireIsolation):
    """A clicked choice does not jump back until the service has applied it and a fresh status arrives."""

    STATUS = {"mode": 0, "ac": True, "attrs": {}, "temps": {}, "fans": {}, "battery": {}, "kbd": {},
              "modes": [{"id": 2, "name": "Silent", "base": 2, "builtin": True},
                        {"id": 0, "name": "Balanced", "base": 0, "builtin": True},
                        {"id": 1, "name": "Turbo", "base": 1, "builtin": True}]}

    def setUp(self):
        super().setUp()
        self.w = A.MainWindow()
        self.w.status = dict(self.STATUS)
        self.w.busy = False
        self.jobs = []
        self.orig = A.run_async
        A.run_async = lambda fn, cb=None: self.jobs.append(cb)

    def tearDown(self):
        A.run_async = self.orig
        self.w.quitting = True
        self.w.tray.hide()

    def checked(self):
        return self.w.mode_seg.group.checkedButton().property("key")

    def test_click_is_not_undone_by_stale_status(self):
        w = self.w
        w.render()
        self.assertEqual(self.checked(), 0)
        w.set_mode(1)
        w.render()                       # the stale status in flight (mode 0) arrived
        self.assertEqual(self.checked(), 1)
        self.jobs.pop(0)({})             # the service applied the mode, a fresh status is requested
        self.assertEqual(self.checked(), 1)
        self.jobs.pop(0)({**self.STATUS, "mode": 1})
        self.assertEqual(self.checked(), 1)
        self.assertEqual(w.hold, {})

    def test_failed_action_releases_the_choice_once_the_service_answers(self):
        w = self.w
        w.render()
        w.set_mode(1)
        self.jobs.pop(0)(A.DaemonError("down"))      # the action failed, a status is requested
        self.jobs.pop(0)(A.DaemonError("down"))      # and that status failed too
        w.render()
        self.assertEqual(self.checked(), 1)
        w.refresh()
        self.jobs.pop(0)(dict(self.STATUS))          # the service is back and still reports Balanced
        self.assertEqual(self.checked(), 0)
        self.assertEqual(w.hold, {})

    def test_tray_check_marks_follow_the_status_after_a_click(self):
        w = self.w
        w.render()
        act = next(a for a in w.tray_menu.actions() if a.isChecked())
        name = act.text()
        act.trigger()                                # the active mode again: Qt unchecks the item itself
        self.jobs.pop(0)({})
        self.jobs.pop(0)(dict(self.STATUS))
        self.assertEqual([a.text() for a in w.tray_menu.actions() if a.isCheckable() and a.isChecked()][:1],
                         [name])

    def test_cancelled_ultimate_before_the_first_status(self):
        w = self.w
        w.status = {}
        with patch.object(A.QMessageBox, "question", return_value=A.QMessageBox.No):
            w.set_gpu("ultimate")                    # used to raise KeyError('mode') in render()
        self.assertEqual(self.jobs, [])

    def test_click_leaves_only_one_selected(self):
        w = self.w
        w.render()                                   # Balanced selected
        silent = [b for b in w.mode_seg.buttons() if b.property("key") == 2][0]
        silent.click()                               # before the service replies
        self.assertEqual([b.property("key") for b in w.mode_seg.buttons() if b.isChecked()], [2])
        silent.click()                               # clicking the selected one again does not unselect it
        self.assertEqual([b.property("key") for b in w.mode_seg.buttons() if b.isChecked()], [2])

    def test_live_info_only_on_fan_page(self):
        w = self.w
        w.status = {**self.STATUS, "temps": {"cpu": 70}, "fans": {"cpu": 2000, "gpu": 2100}}
        w.render()
        self.assertTrue(w.live_info.isHidden())          # already on the card on the main page
        w.page = "fan"
        w.render()
        self.assertFalse(w.live_info.isHidden())
        self.assertEqual(w.live_info.text(), "CPU 70° · 2000 / 2100 rpm")

    def test_gpu_card_shows_its_temperature_and_fan(self):
        w = self.w
        gpu = {"mode": "standard", "has_mux": True, "has_eco": True, "pending_reboot": False,
               "dgpu_runtime": "active"}
        w.status = {**self.STATUS, "gpu": gpu, "temps": {"cpu": 70, "gpu": 49}, "fans": {"cpu": 2000, "gpu": 2100}}
        w.render()
        self.assertEqual(w.gpu_info.text(), "GPU 49° · 2100 rpm")
        self.assertEqual(w.perf_info.text(), "CPU 70° · 2000 rpm")   # the GPU fan is on its own card
        w.status = {**self.STATUS, "gpu": {**gpu, "dgpu_runtime": "suspended"}, "temps": {"cpu": 70},
                    "fans": {"cpu": 2000, "gpu": 2100}}
        w.render()                                       # asleep: no temperature is asked for, the state is shown
        self.assertEqual(w.gpu_info.text(), "suspended · 2100 rpm")
        w.status = {**self.STATUS, "temps": {"cpu": 70}, "fans": {"cpu": 2000, "gpu": 2100}}
        w.render()                                       # no GPU card: both fans stay on the first line
        self.assertEqual(w.perf_info.text(), "CPU 70° · 2000 / 2100 rpm")

    def test_main_card_shows_limited(self):
        w = self.w
        from boreas.gui.common import Hold
        with patch.object(Hold, "clock", staticmethod(lambda: 100.0)):
            w.status = {**self.STATUS, "cpu_temp": {"target": 82, "state": "limited"}}
            w.render()
        self.assertIn("sınırlı", w.mode_label.text())
        with patch.object(Hold, "clock", staticmethod(lambda: 102.0)):  # the state flips every second around the target: no blinking
            w.status = {**self.STATUS, "cpu_temp": {"target": 82, "state": "active"}}
            w.render()
        self.assertIn("sınırlı", w.mode_label.text())
        with patch.object(Hold, "clock", staticmethod(lambda: 200.0)):
            w.render()
        self.assertNotIn("sınırlı", w.mode_label.text())
        with patch.object(Hold, "clock", staticmethod(lambda: 201.0)):
            w.status = {**self.STATUS, "cpu_temp": {"target": 82, "state": "limited"}}
            w.render()
            w.status = {**self.STATUS, "cpu_temp": {"target": None, "state": "off"}}  # target off: gone at once
            w.render()
        self.assertNotIn("sınırlı", w.mode_label.text())

    def test_limited_is_not_held_over_a_change(self):
        from boreas.gui.common import Hold
        w = self.w
        lim = {"target": 82, "state": "limited", "floor_w": 30, "ceilings_w": {"ppt_pl1_spl": 40},
               "requested_w": {"ppt_pl1_spl": 30}}
        act = {**lim, "state": "active"}

        def word(status, at=102.0):
            with patch.object(Hold, "clock", staticmethod(lambda: 100.0)):
                w.status = {**self.STATUS, "cpu_temp": lim}
                w.render()
            self.assertIn("sınırlı", w.mode_label.text())
            with patch.object(Hold, "clock", staticmethod(lambda: at)):
                w.status = {**self.STATUS, **status}
                w.render()
            return "sınırlı" in w.mode_label.text()

        self.assertTrue(word({"cpu_temp": act}))
        self.assertTrue(word({"cpu_temp": act}, at=115.0))  # a spiky load leaves gaps of more than 10 s
        self.assertTrue(word({"cpu_temp": {**act, "requested_w": {"ppt_pl1_spl": 32}}}))
        self.assertFalse(word({"cpu_temp": act}, at=131.0))
        self.assertFalse(word({"mode": 1, "cpu_temp": {**act, "target": 88}}))  # another mode was never limited
        self.assertFalse(word({"cpu_temp": {**act, "target": 92}}))  # the target was raised
        self.assertFalse(word({"cpu_temp": {**act, "requested_w": {}}}))  # the mode was applied again: at the ceiling
        self.assertFalse(word({"cpu_temp": {**act, "requested_w": {"ppt_pl1_spl": 40}}}))
        self.assertFalse(word({"cpu_temp": {**lim, "state": "error", "error": "x"}}))  # the controller stopped
        same = {**lim, "ceilings_w": {"ppt_pl1_spl": 30}, "requested_w": {}}  # the user's own limit is the floor
        with patch.object(Hold, "clock", staticmethod(lambda: 100.0)):
            w.status = {**self.STATUS, "cpu_temp": same}
            w.render()
        with patch.object(Hold, "clock", staticmethod(lambda: 102.0)):
            w.status = {**self.STATUS, "cpu_temp": {**same, "state": "active"}}
            w.render()
        self.assertIn("sınırlı", w.mode_label.text())  # no blinking there either

    def test_eco_and_optimized_hidden_without_eco(self):
        # a Radeon dGPU (2022 Zephyrus G14): the service refuses them, so they are not shown at all
        w = self.w
        gpu = {"mode": "standard", "has_mux": True, "has_eco": False, "pending_reboot": False, "backend": "firmware"}
        w.status = {**self.STATUS, "gpu": gpu, "gpu_target": "standard"}
        w.render()
        w._build_tray_menu()
        shown = {b.property("key") for b in w.gpu_group.buttons() if not b.isHidden()}
        self.assertEqual(shown, {"standard", "ultimate"})
        tray = [a.text() for a in w.tray_menu.actions() if a.text().startswith("GPU: ")]
        self.assertEqual(len(tray), 2)
        self.assertFalse([t for t in tray if "Eco" in t])
        # an NVIDIA dGPU: all four, as before
        w.status = {**self.STATUS, "gpu": {**gpu, "has_eco": True}, "gpu_target": "standard"}
        w.render()
        w._build_tray_menu()
        self.assertEqual(len([b for b in w.gpu_group.buttons() if not b.isHidden()]), 4)
        self.assertEqual(len([a for a in w.tray_menu.actions() if a.text().startswith("GPU: ")]), 4)

    def test_gpu_users_are_summarized(self):
        w = self.w
        engine = {"policy": "standard", "power_state": "D3cold", "runtime_status": "suspended",
                  "users": ["systemd(1)", "systemd-logind(900)", "nvidia-powerd(1200)",
                            "kwin_wayland(1500)", "Xwayland(1600)", "steam(4000)"]}
        w.status = {**self.STATUS, "gpu": {"mode": "standard", "has_mux": True, "has_eco": True,
                                           "pending_reboot": False, "backend": "cardwire", "engine": engine}}
        w.render()
        hint = i18n._(A.GPU_HINTS["standard"])
        self.assertEqual(w.gpu_label.text(), hint)  # the engine's own words are in the tooltip
        self.assertEqual(w.gpu_label.toolTip(), "cardwire · standard · D3cold / suspended\n"
                         + ", ".join(engine["users"]))  # the PIDs stay reachable
        self.assertEqual(w.gpu_users_link.text(), "3 uygulama dGPU'yu kullanıyor")
        self.assertFalse(w.gpu_users_link.isHidden())
        self.assertTrue(w.gpu_users_button.isHidden())  # Standard waits on nothing
        engine["users"] = ["systemd(1)", "kwin_wayland(1500)"]
        w.render()
        self.assertEqual(w.gpu_users_link.text(), "1 uygulama dGPU'yu kullanıyor")
        engine["users"] = ["systemd(1)"]
        w.render()
        self.assertEqual(w.gpu_label.text(), hint + " · dGPU'yu yalnızca sistem servisleri tutuyor")
        self.assertTrue(w.gpu_users_link.isHidden())
        engine["users"] = []
        w.render()
        self.assertEqual(w.gpu_label.text(), hint)
        self.assertEqual(w.gpu_label.toolTip(), "cardwire · standard · D3cold / suspended")

    def test_failed_action_shows_real_state(self):
        w = self.w
        w.render()
        w.set_mode(1)
        self.jobs.pop(0)(A.DaemonError("x"))
        self.jobs.pop(0)(dict(self.STATUS))  # mode unchanged
        self.assertEqual(self.checked(), 0)
        self.assertEqual(w.hold, {})

    def test_second_click_wins(self):
        w = self.w
        w.render()
        w.set_mode(1)
        w.set_mode(2)
        self.jobs.pop(0)({})                 # first action done; queued: second action, status query
        self.jobs.pop(1)({**self.STATUS, "mode": 1})
        self.assertEqual(self.checked(), 2)  # the second click is still pending, it does not jump to 1
        self.assertIn("mode", w.hold)


class TestGpuBackendSelection(CardwireIsolation):
    """The GPU engine selector follows availability and keeps pending choices selected."""

    def setUp(self):
        super().setUp()
        unexpected = []
        def reject_question(*args, **kwargs):
            unexpected.append((args, kwargs))
            self.fail("Unexpected GPU confirmation dialog")
        # Qt may catch callback exceptions; cleanup still fails an unexpected dialog.
        self.addCleanup(self.assertEqual, unexpected, [])
        question = patch.object(A.QMessageBox, "question", side_effect=reject_question)
        self.question = question.start()
        self.addCleanup(question.stop)
        self.jobs = []
        runner = patch.object(A, "run_async", side_effect=lambda fn, cb=None: self.jobs.append((fn, cb)))
        runner.start()
        self.addCleanup(runner.stop)
        self.w = A.MainWindow()
        self.w.status = {**TestHeldSelection.STATUS, "gpu": {
            "mode": "standard", "has_mux": True, "has_eco": True, "pending_reboot": False,
            "backend": "firmware", "cardwire_available": False}}
        self.w.busy = False
        self.jobs.clear()
        self.buttons = {b.property("key"): b for b in self.w.gpu_backend_seg.buttons()}

    def tearDown(self):
        self.w.timer.stop()
        self.w.update_timer.stop()
        self.w.quitting = True
        self.w.tray.hide()
        self.w.close()

    def render_gpu(self, **changes):
        self.w.status["gpu"].update(changes)
        self.w.render()

    def shown(self):
        return {key for key, button in self.buttons.items() if not button.isHidden()}

    def checked(self):
        return {key for key, button in self.buttons.items() if button.isChecked()}

    def test_cardwire_install_hint_only_where_cardwire_would_help(self):
        hint = self.w.gpu_cardwire_hint
        cases = (({"cardwire_installed": False}, True, True),
                 ({"cardwire_installed": False}, False, False),          # X11: cardwire is Wayland only
                 ({"cardwire_installed": True}, True, False),
                 ({"cardwire_installed": False, "has_eco": False}, True, False),
                 ({"cardwire_installed": False, "backend": "cardwire"}, True, False),
                 ({}, True, False))                                      # an older service says nothing
        for changes, wayland, shown in cases:
            with self.subTest(changes=changes, wayland=wayland), \
                    patch.object(A, "wayland_session", return_value=wayland):
                self.w.status["gpu"] = {"mode": "standard", "has_mux": True, "has_eco": True,
                                        "pending_reboot": False, "backend": "firmware", **changes}
                self.w.render()
                self.assertEqual(not hint.isHidden(), shown)
        self.assertIn(A.CARDWIRE_HELP_URL, hint.text())
        self.assertIn(i18n._("How to install"), hint.text())
        self.assertTrue(hint.openExternalLinks())

    def test_smart_button_and_tray_hidden_without_capability(self):
        self.render_gpu(has_smart=False)
        button = next(b for b in self.w.gpu_group.buttons() if b.property("key") == "smart")
        self.assertTrue(button.isHidden())
        self.w._build_tray_menu()
        self.assertNotIn("GPU: " + i18n._("Smart"), [a.text() for a in self.w.tray_menu.actions()])

    def test_optimized_button_and_tray_follow_backend_capability(self):
        for backend, has_eco, has_optimized, expected in (
                ("cardwire", True, False, {"eco", "standard", "ultimate"}),
                ("firmware", True, True, {"eco", "standard", "optimized", "ultimate"}),
                ("firmware", False, False, {"standard", "ultimate"})):
            with self.subTest(backend=backend, has_eco=has_eco):
                self.render_gpu(backend=backend, has_eco=has_eco, has_optimized=has_optimized, has_smart=False)
                self.w._build_tray_menu()
                self.assertEqual({b.property("key") for b in self.w.gpu_group.buttons() if not b.isHidden()}, expected)
                self.assertEqual({a.text() for a in self.w.tray_menu.actions() if a.text().startswith("GPU: ")},
                                 {"GPU: " + i18n._(dict(A.GPU_LABELS)[key]) for key in expected})

    def test_missing_optimized_capability_uses_legacy_eco_rule_on_button_and_tray(self):
        for backend in ("firmware", "cardwire"):
            for has_eco in (False, True):
                with self.subTest(backend=backend, has_eco=has_eco):
                    self.w.status["gpu"].pop("has_optimized", None)
                    self.render_gpu(backend=backend, has_eco=has_eco, has_smart=False)
                    self.w._build_tray_menu()
                    expected = {"eco", "standard", "optimized", "ultimate"} if has_eco else {"standard", "ultimate"}
                    self.assertEqual({b.property("key") for b in self.w.gpu_group.buttons() if not b.isHidden()}, expected)
                    self.assertEqual({a.text() for a in self.w.tray_menu.actions() if a.text().startswith("GPU: ")},
                                     {"GPU: " + i18n._(dict(A.GPU_LABELS)[key]) for key in expected})

    def test_optimized_capability_alone_refreshes_button_and_tray(self):
        for has_optimized in (True, False, True):
            with self.subTest(has_optimized=has_optimized):
                self.render_gpu(has_optimized=has_optimized)
                self.w._build_tray_menu()
                button = next(b for b in self.w.gpu_group.buttons() if b.property("key") == "optimized")
                self.assertEqual(button.isHidden(), not has_optimized)
                self.assertEqual("GPU: " + i18n._("Optimized") in [a.text() for a in self.w.tray_menu.actions()],
                                 has_optimized)

    def test_smart_button_checked_and_cardwire_line_and_tooltip_named(self):
        self.w.status["gpu_target"] = "smart"
        self.render_gpu(backend="cardwire", has_optimized=False, mode="smart", has_smart=True,
                        engine={"policy": "smart", "power_state": "D3cold"})
        buttons = {b.property("key"): b for b in self.w.gpu_group.buttons()}
        self.assertEqual(len(buttons), 5)
        self.assertEqual({k for k, b in buttons.items() if not b.isHidden()}, {"eco", "standard", "smart", "ultimate"})
        self.assertFalse(buttons["smart"].isHidden())
        self.assertEqual(buttons["smart"].text(), i18n._("Smart"))
        self.assertEqual({k for k, b in buttons.items() if b.isChecked()}, {"smart"})
        self.assertEqual(buttons["smart"].toolTip(), i18n._(A.GPU_HINTS["smart"]))
        self.assertEqual(self.w.gpu_label.toolTip(), "cardwire · " + i18n._("Smart") + " · D3cold / ?")
        self.assertIn("GPU " + i18n._("Smart"), self.w.tray.toolTip())
        self.w._build_tray_menu()
        actions = [a for a in self.w.tray_menu.actions() if a.text().startswith("GPU: ")]
        self.assertEqual(len(actions), 4)
        self.assertEqual([a.text() for a in actions if a.isChecked()], ["GPU: " + i18n._("Smart")])

    def test_gpu_button_labels_fit_in_every_language_and_visible_combination(self):
        from boreas.gui import common
        from boreas.translations import ALL_LANGS
        original_style = qa.styleSheet()
        self.addCleanup(qa.setStyleSheet, original_style)
        self.addCleanup(i18n.set_language, "tr")
        common.apply_theme(qa, "dark")
        self.w.busy = True
        self.w.show()
        for lang in ("en", *ALL_LANGS):
            i18n.set_language(lang)
            for b in self.w.gpu_group.buttons():
                b.setText(i18n._(dict(A.GPU_LABELS)[b.property("key")]))
            combinations = (
                ("firmware", False, False, False, {"standard", "ultimate"}),
                ("firmware", True, True, False, {"eco", "standard", "optimized", "ultimate"}),
                ("cardwire", True, False, False, {"eco", "standard", "ultimate"}),
                ("cardwire", True, False, True, {"eco", "standard", "smart", "ultimate"}),
                # Older daemons can still report all five modes.
                ("cardwire", True, None, True, {"eco", "standard", "optimized", "smart", "ultimate"}),
            )
            for backend, has_eco, has_optimized, has_smart, expected in combinations:
                with self.subTest(lang=lang, backend=backend, expected=expected):
                    if has_optimized is None:
                        self.w.status["gpu"].pop("has_optimized", None)
                        self.render_gpu(backend=backend, has_eco=has_eco, has_smart=has_smart)
                    else:
                        self.render_gpu(backend=backend, has_eco=has_eco, has_optimized=has_optimized, has_smart=has_smart)
                    visible = [b for b in self.w.gpu_group.buttons() if not b.isHidden()]
                    self.assertEqual({b.property("key") for b in visible}, expected)
                    # Check the heavier selected font as well as the normal labels.
                    for selected in visible:
                        self.w.status["gpu_target"] = selected.property("key")
                        self.render_gpu(mode=selected.property("key"))
                        qa.processEvents()
                        for b in visible:
                            # the style sheet draws the checked button at weight 500, which
                            # b.fontMetrics() does not reflect: measure that weight explicitly
                            heavy = QFont(b.font())
                            heavy.setWeight(QFont.Medium)
                            widest = max(b.fontMetrics().horizontalAdvance(b.text()),
                                         QFontMetrics(heavy).horizontalAdvance(b.text()))
                            self.assertLessEqual(widest + 2 * A.u(6), b.width(), f"{lang}: {b.text()}")
                    neighbours = [self.w.mode_seg.parentWidget().parentWidget(),
                                  self.w.screen_seg.parentWidget().parentWidget()]
                    for card in neighbours:
                        self.assertEqual(self.w.gpu_card.width(), card.width())
                    row = self.w.gpu_seg.parentWidget()
                    self.assertGreaterEqual(self.w.gpu_seg.geometry().left(), 0)
                    self.assertLessEqual(self.w.gpu_seg.geometry().right(), row.width())

    def test_smart_labels_remain_smart_on_button_tray_and_info_in_every_language(self):
        from boreas.translations import ALL_LANGS
        self.addCleanup(i18n.set_language, "tr")
        for lang in ("en", *ALL_LANGS):
            with self.subTest(lang=lang):
                i18n.set_language(lang)
                self.w.status["gpu_target"] = "smart"
                button = next(b for b in self.w.gpu_group.buttons() if b.property("key") == "smart")
                button.setText(i18n._("Smart"))
                self.render_gpu(backend="cardwire", has_optimized=False, mode="smart", has_smart=True,
                                engine={"policy": "smart", "power_state": "D3cold"})
                self.w._build_tray_menu()
                self.assertEqual(button.text(), "Smart")
                self.assertEqual(self.w.gpu_label.toolTip(), "cardwire · Smart · D3cold / ?")
                self.assertIn("GPU Smart", self.w.tray.toolTip())
                self.assertIn("GPU: Smart", [a.text() for a in self.w.tray_menu.actions()])

    def test_smart_target_with_standard_mode_checks_only_standard(self):
        self.w.status["gpu_target"] = "smart"
        self.render_gpu(backend="cardwire", has_optimized=False, mode="standard", has_smart=True)
        self.assertEqual({b.property("key") for b in self.w.gpu_group.buttons() if b.isChecked()}, {"standard"})

    def test_eco_target_with_smart_mode_checks_only_smart(self):
        self.w.status["gpu_target"] = "eco"
        self.render_gpu(backend="cardwire", has_optimized=False, mode="smart", has_smart=True)
        self.assertEqual({b.property("key") for b in self.w.gpu_group.buttons() if b.isChecked()}, {"smart"})

    def test_stale_optimized_target_with_smart_mode_hides_optimized_and_checks_smart(self):
        self.w.status["gpu_target"] = "optimized"
        self.render_gpu(backend="cardwire", has_optimized=False, mode="smart", has_smart=True)
        self.assertEqual({b.property("key") for b in self.w.gpu_group.buttons() if b.isChecked()}, {"smart"})
        button = next(b for b in self.w.gpu_group.buttons() if b.property("key") == "optimized")
        self.assertTrue(button.isHidden())
        self.w._build_tray_menu()
        actions = [a for a in self.w.tray_menu.actions() if a.text().startswith("GPU: ")]
        self.assertNotIn("GPU: " + i18n._("Optimized"), [a.text() for a in actions])
        self.assertEqual([a.text() for a in actions if a.isChecked()], ["GPU: " + i18n._("Smart")])

    def test_held_smart_click_stays_checked_until_reply_and_fresh_status(self):
        self.w.status["gpu_target"] = "standard"
        self.render_gpu(backend="cardwire", has_optimized=False, mode="standard", has_smart=True)
        smart = next(b for b in self.w.gpu_group.buttons() if b.property("key") == "smart")
        smart.click()
        self.render_gpu(mode="standard")
        self.assertEqual({b.property("key") for b in self.w.gpu_group.buttons() if b.isChecked()}, {"smart"})
        self.jobs.pop(0)[1]({})
        self.assertEqual({b.property("key") for b in self.w.gpu_group.buttons() if b.isChecked()}, {"smart"})
        self.jobs.pop(0)[1]({**self.w.status, "gpu_target": "smart", "gpu": {**self.w.status["gpu"], "mode": "smart"}})
        self.assertEqual({b.property("key") for b in self.w.gpu_group.buttons() if b.isChecked()}, {"smart"})
        self.assertEqual(self.w.hold, {})

    def test_smart_capability_refreshes_tray_menu_and_button_visibility(self):
        self.render_gpu(backend="cardwire", has_optimized=False, has_smart=False)
        self.w._build_tray_menu()
        smart = "GPU: " + i18n._("Smart")
        self.assertNotIn(smart, [a.text() for a in self.w.tray_menu.actions()])
        self.render_gpu(has_smart=True)
        self.w._build_tray_menu()
        self.assertIn(smart, [a.text() for a in self.w.tray_menu.actions()])
        button = next(b for b in self.w.gpu_group.buttons() if b.property("key") == "smart")
        self.assertFalse(button.isHidden())
        self.render_gpu(has_smart=False)
        self.w._build_tray_menu()
        self.assertNotIn(smart, [a.text() for a in self.w.tray_menu.actions()])
        self.assertTrue(button.isHidden())

    def test_smart_button_and_tray_send_existing_set_gpu_command(self):
        self.render_gpu(backend="cardwire", has_optimized=False, has_smart=True)
        self.w._build_tray_menu()
        smart = next(a for a in self.w.tray_menu.actions() if a.text() == "GPU: " + i18n._("Smart"))
        with patch.object(A, "call", return_value={}) as call:
            smart.trigger()
            self.jobs.pop(0)[0]()
        call.assert_called_once_with("set_gpu", timeout=90, target="smart")

    def test_firmware_only_hides_the_row_and_divider(self):
        self.render_gpu()
        self.assertEqual(self.shown(), {"firmware"})
        self.assertEqual(self.checked(), {"firmware"})
        self.assertTrue(self.w.gpu_backend_row.isHidden())
        self.assertTrue(self.w.gpu_backend_div.isHidden())

    def test_cardwire_available_shows_firmware_and_cardwire(self):
        self.render_gpu(cardwire_available=True)
        self.assertEqual(self.shown(), {"firmware", "cardwire"})
        self.assertFalse(self.w.gpu_backend_row.isHidden())
        self.assertFalse(self.w.gpu_backend_div.isHidden())

    def test_current_engine_stays_visible_when_unavailable(self):
        for backend in ("cardwire",):
            with self.subTest(backend=backend):
                self.render_gpu(backend=backend)
                self.assertEqual(self.shown(), {"firmware", backend})
                self.assertEqual(self.checked(), {backend})
                self.assertFalse(self.w.gpu_backend_row.isHidden())
                self.assertFalse(self.w.gpu_backend_div.isHidden())

    def test_cardwire_selected_and_status_includes_engine_and_users(self):
        engine = {"policy": "eco", "power_state": "D3cold", "runtime_status": "suspended",
                  "cardwire_mode": 1, "users": ["systemd(1)", "steam(4000)"]}
        self.render_gpu(backend="cardwire", has_optimized=False, engine=engine)
        self.assertEqual(self.checked(), {"cardwire"})
        self.assertEqual(self.w.gpu_label.toolTip(), "cardwire · eco · D3cold / suspended\nsystemd(1), steam(4000)")
        self.assertEqual(self.w.gpu_users_link.text(), "1 uygulama dGPU'yu kullanıyor")
        engine["users"] = []
        self.w.render()
        self.assertEqual(self.w.gpu_label.toolTip(), "cardwire · eco · D3cold / suspended")
        self.assertTrue(self.w.gpu_users_link.isHidden())

    def test_smart_hides_the_process_count_but_standard_keeps_it(self):
        engine = {"policy": "smart", "power_state": "D3cold", "runtime_status": "suspended",
                  "cardwire_mode": 3, "users": ["kwin_wayland(1550)", "steam(6006)"]}
        self.render_gpu(backend="cardwire", has_optimized=False, has_smart=True, mode="smart", engine=engine)
        self.assertEqual(self.w.gpu_label.toolTip(), "cardwire · Smart · D3cold / suspended")
        self.assertTrue(self.w.gpu_users_link.isHidden())
        engine["policy"] = "standard"
        self.render_gpu(mode="standard")
        self.assertEqual(self.w.gpu_users_link.text(), "2 uygulama dGPU'yu kullanıyor")
        self.assertEqual(self.w.gpu_label.toolTip(),
                         "cardwire · standard · D3cold / suspended\nkwin_wayland(1550), steam(6006)")

    def test_gpu_buttons_keep_smart_next_to_standard_and_ultimate_last(self):
        def order():
            layout = self.w.gpu_seg.layout()
            keys = [layout.itemAt(i).widget().property("key") for i in range(layout.count()) if layout.itemAt(i).widget()]
            hidden = {b.property("key") for b in self.w.gpu_group.buttons() if b.isHidden()}
            return [k for k in keys if k and k not in hidden]
        self.render_gpu(backend="cardwire", has_eco=True, has_optimized=False, has_smart=True)
        self.assertEqual(order(), ["eco", "standard", "smart", "ultimate"])
        self.render_gpu(backend="firmware", has_eco=True, has_optimized=True, has_smart=False)
        self.assertEqual(order(), ["eco", "standard", "optimized", "ultimate"])

    def test_click_cardwire_sends_backend_command(self):
        self.render_gpu(cardwire_available=True)
        self.buttons["cardwire"].click()
        self.assertEqual(self.checked(), {"cardwire"})
        self.assertEqual(self.w.hold["gpu_backend"][0], "cardwire")
        self.assertEqual(len(self.jobs), 1)
        with patch.object(A, "call", return_value={}) as call:
            self.jobs[0][0]()
        call.assert_called_once_with("set_gpu_backend", timeout=90, backend="cardwire")

    def test_click_selected_backend_sends_no_request(self):
        for backend in ("firmware", "cardwire"):
            with self.subTest(backend=backend):
                self.render_gpu(backend=backend, cardwire_available=True)
                self.buttons[backend].click()
                self.assertEqual(self.checked(), {backend})
                self.assertEqual(self.jobs, [])
                self.assertEqual(self.w.hold, {})

    def test_pending_selection_survives_stale_status_and_ignores_repeat_click(self):
        self.render_gpu(cardwire_available=True)
        self.buttons["cardwire"].click()
        self.w.render()  # the service still reports firmware
        self.assertEqual(self.checked(), {"cardwire"})
        self.buttons["cardwire"].click()
        self.assertEqual(len(self.jobs), 1)
        self.jobs.pop(0)[1]({})  # the action completed; a fresh status is requested
        self.w.render()
        self.assertEqual(self.checked(), {"cardwire"})
        fresh = {**self.w.status, "gpu": {**self.w.status["gpu"], "backend": "cardwire"}}
        self.jobs.pop(0)[1](fresh)
        self.assertEqual(self.checked(), {"cardwire"})
        self.assertEqual(self.w.hold, {})

    def test_failed_backend_action_releases_selection_to_reported_state(self):
        self.render_gpu(cardwire_available=True)
        self.buttons["cardwire"].click()
        self.jobs.pop(0)[1](A.DaemonError("cardwire is not running: install it and enable cardwired.service"))
        self.jobs.pop(0)[1](dict(self.w.status))  # firmware is still active
        self.assertEqual(self.checked(), {"firmware"})
        self.assertEqual(self.w.hold, {})

    def test_firmware_click_sends_its_backend_key(self):
        for backend in ("firmware",):
            with self.subTest(backend=backend):
                self.w.hold.clear()
                self.jobs.clear()
                self.render_gpu(backend="cardwire", has_optimized=False, cardwire_available=True)
                self.buttons[backend].click()
                self.assertEqual(self.checked(), {backend})
                self.assertEqual(len(self.jobs), 1)
                with patch.object(A, "call", return_value={}) as call:
                    self.jobs[0][0]()
                call.assert_called_once_with("set_gpu_backend", timeout=90, backend=backend)

    def test_missing_cardwire_availability_is_treated_as_false(self):
        del self.w.status["gpu"]["cardwire_available"]
        self.render_gpu()
        self.assertEqual(self.shown(), {"firmware"})
        self.assertTrue(self.w.gpu_backend_row.isHidden())
        self.render_gpu(backend="cardwire")
        self.assertEqual(self.shown(), {"firmware", "cardwire"})
        self.assertEqual(self.checked(), {"cardwire"})

    def test_rtd3_status_is_shown_for_cardwire_when_disabled_or_unsupported(self):
        engine = {"policy": "standard", "power_state": "D0", "runtime_status": "active"}
        for rtd3 in ("Not supported", "Disabled by default"):
            with self.subTest(rtd3=rtd3):
                engine["rtd3_status"] = rtd3
                self.render_gpu(backend="cardwire", engine=engine)
                self.assertTrue(self.w.gpu_label.text().endswith(" · RTD3: " + rtd3))
        for rtd3 in (None, "Enabled (fine-grained)"):
            with self.subTest(rtd3=rtd3):
                engine["rtd3_status"] = rtd3
                self.render_gpu(backend="cardwire", engine=engine)
                self.assertNotIn("RTD3:", self.w.gpu_label.text())
        engine["rtd3_status"] = "Disabled"
        self.render_gpu(backend="firmware")
        self.assertNotIn("RTD3:", self.w.gpu_label.text())

    def test_cardwire_backend_error_is_translated(self):
        self.render_gpu(backend="cardwire", has_optimized=False,
                        backend_error="cardwire is not running: install it and enable cardwired.service")
        self.assertEqual(self.w.gpu_label.text(), "cardwire çalışmıyor: kurun ve cardwired.service'i etkinleştirin")

    def test_labels_and_tooltips_are_localized(self):
        self.assertEqual([b.text() for b in self.w.gpu_backend_seg.buttons()], ["Firmware", "cardwire"])
        self.assertEqual(self.w.gpu_backend_row.layout().itemAt(0).widget().text(), "GPU motoru")
        self.assertEqual(self.buttons["firmware"].toolTip(),
                         "Laptop firmware'i üzerinden Eco; yeniden başlatma gerekir")
        self.assertEqual(self.buttons["cardwire"].toolTip(),
                         "Kurulu cardwire servisini kullanır: yeniden başlatmadan Eco")

    def test_installed_stopped_cardwire_button_is_offered(self):
        self.render_gpu(cardwire_installed=True, cardwire_active=False, cardwire_available=False)
        self.assertEqual(self.shown(), {'firmware', 'cardwire'})
        self.assertFalse(self.w.gpu_backend_row.isHidden())
        self.assertFalse(self.w.gpu_backend_div.isHidden())

    def assert_confirmation(self, backend, answer):
        previous = 'firmware'
        self.render_gpu(backend=previous, cardwire_installed=True,
                        cardwire_active=False, cardwire_available=False)
        self.question.side_effect = None
        self.question.return_value = answer
        self.buttons[backend].click()
        text = 'cardwired is not running. Boreas will enable and start the cardwired service. Continue?'
        self.question.assert_called_once_with(self.w, i18n._('GPU engine'), i18n._(text))
        if answer == A.QMessageBox.Yes:
            self.assertEqual(len(self.jobs), 1)
            self.assertEqual(self.checked(), {backend})
            self.assertEqual(self.w.hold['gpu_backend'][0], backend)
            with patch.object(A, 'call', return_value={}) as call:
                self.jobs[0][0]()
            flags = {'start_cardwired': True}
            call.assert_called_once_with('set_gpu_backend', timeout=90, backend=backend, **flags)
        else:
            self.assertEqual(self.jobs, [])
            self.assertEqual(self.w.hold, {})
            self.assertEqual(self.checked(), {previous})

    def test_cardwire_confirmation_yes_sends_start_flag(self):
        self.assert_confirmation('cardwire', A.QMessageBox.Yes)

    def test_cardwire_confirmation_no_restores_previous_selection(self):
        self.assert_confirmation('cardwire', A.QMessageBox.No)

    def test_cardwire_confirmation_closed_sends_nothing(self):
        self.assert_confirmation('cardwire', A.QMessageBox.Cancel)

    def test_firmware_click_with_service_state_never_confirms_or_sends_flags(self):
        for previous in ('cardwire',):
            for active in (True, False):
                with self.subTest(previous=previous, active=active):
                    self.jobs.clear()
                    self.w.hold.clear()
                    self.render_gpu(backend=previous, cardwire_installed=True,
                                    cardwire_active=active, cardwire_available=active)
                    self.assertEqual(self.shown(), {'firmware', 'cardwire'})
                    self.buttons['firmware'].click()
                    with patch.object(A, 'call', return_value={}) as call:
                        self.jobs[0][0]()
                    call.assert_called_once_with('set_gpu_backend', timeout=90, backend='firmware')
        self.question.assert_not_called()

    def test_available_cardwire_clicks_have_no_flags(self):
        for backend in ('cardwire',):
            with self.subTest(backend=backend):
                self.jobs.clear()
                self.w.hold.clear()
                self.render_gpu(backend='firmware', cardwire_installed=True,
                                cardwire_active=backend == 'cardwire', cardwire_available=True)
                self.assertEqual(self.shown(), {'firmware', 'cardwire'})
                self.buttons[backend].click()
                with patch.object(A, 'call', return_value={}) as call:
                    self.jobs[0][0]()
                call.assert_called_once_with('set_gpu_backend', timeout=90, backend=backend)
        self.question.assert_not_called()


class TestAuraSecondColor(CardwireIsolation):
    """The second color button belongs to the effects that fade between two colors."""

    STATUS = {**TestHeldSelection.STATUS, "aura_device": True,
              "aura": {"mode": "static", "color": [255, 0, 0], "color2": None, "speed": "normal"}}

    def setUp(self):
        super().setUp()
        self.main = A.MainWindow()
        self.w = G.ProfileEditor(self.main)
        self.w.settings = FakeSettings()
        self.w.color2 = None             # whatever this machine has saved does not reach the test
        self.main.status = dict(self.STATUS)
        self.w.busy = False
        self.sent = []
        self.main.action = lambda cmd, **kw: self.sent.append((cmd, kw))

    def tearDown(self):
        self.main.quitting = True
        self.main.tray.hide()
        self.w.close()

    def choose(self, mode):
        self.w.aura_mode.setCurrentIndex(self.w.aura_mode.findData(mode))
        self.w.set_aura()

    def test_button_only_with_breathe(self):
        w = self.w
        w.render()
        self.assertTrue(w.aura_color2.isHidden())
        self.choose("breathe")
        self.assertFalse(w.aura_color2.isHidden())
        self.choose("rainbow")
        self.assertTrue(w.aura_color2.isHidden())

    def test_speed_only_for_effects_that_move(self):
        for w in (self.w, self.main):
            w.render()
            self.assertFalse(w.aura_speed.isEnabled())          # static
            for mode, moves in (("breathe", True), ("keys", False), ("rainbow", True),
                                ("heatmap", False), ("static", False)):
                with self.subTest(window=type(w).__name__, mode=mode):
                    w.aura_mode.addItem(mode, mode) if w.aura_mode.findData(mode) < 0 else None
                    w.aura_mode.setCurrentIndex(w.aura_mode.findData(mode))
                    w.set_aura()
                    self.assertEqual(w.aura_speed.isEnabled(), moves)

    def test_no_second_color_on_a_one_color_keyboard(self):
        w = self.w
        w.main.status["aura_one_color"] = True    # a TUF keyboard lit through the firmware
        w.color2 = A.QColor(0, 0, 255)
        w.render()
        self.choose("breathe")
        self.assertTrue(w.aura_color2.isHidden())
        self.assertIsNone(self.sent[-1][1]["color2"])

    def test_no_second_color_until_one_is_picked(self):
        self.choose("breathe")
        self.assertIsNone(self.sent[-1][1]["color2"])

    def test_picked_color_is_sent_with_breathe_only(self):
        w = self.w
        w.render()                       # color and speed come from the status, not from this machine
        w.aura_mode.setCurrentIndex(w.aura_mode.findData("breathe"))
        with patch.object(L.QColorDialog, "getColor", return_value=A.QColor(0, 0, 255)):
            w.pick_color2()
        self.assertEqual(self.sent[-1], ("set_aura", {"mode": "breathe", "color": [255, 0, 0],
                                                      "color2": [0, 0, 255], "zones": None,
                                                      "speed": "normal", "profile": None}))
        self.assertEqual(w.settings.values["aura_color2"], "#0000ff")
        self.choose("static")
        self.assertIsNone(self.sent[-1][1]["color2"])
        self.choose("breathe")           # the pick survives a detour through another effect
        self.assertEqual(self.sent[-1][1]["color2"], [0, 0, 255])

    def test_cancelled_dialog_changes_nothing(self):
        with patch.object(L.QColorDialog, "getColor", return_value=A.QColor()):
            self.w.pick_color2()
        self.assertEqual(self.sent, [])
        self.assertIsNone(self.w.color2)

    def test_status_restores_the_second_color(self):
        w = self.w
        w.main.status = {**self.STATUS, "aura": {"mode": "breathe", "color": [255, 0, 0], "color2": [0, 255, 0],
                                            "speed": "slow"}}
        w.render()
        self.assertFalse(w.aura_color2.isHidden())
        self.assertEqual(w.color2.name(), "#00ff00")
        self.assertIn("#00ff00", w.aura_color2.styleSheet())


class TestKeyboardProfiles(CardwireIsolation):
    STATUS = {**TestAuraSecondColor.STATUS,
              "kbd_profiles": [{"id": "1", "name": "Desk", "brightness": 2, "mode": "static"},
                               {"id": "7", "name": "Gaming", "brightness": 3, "mode": "breathe"}],
              "kbd_profile_active": None,
              "game_profiles": [{"match": "game.exe", "profile": "7"}], "game_active": None}

    def setUp(self):
        super().setUp()
        with patch.object(A, "QSettings", lambda *args: FakeSettings()), \
                patch.object(A, "run_async", lambda *args: None), \
                patch.object(A.QTimer, "singleShot", lambda *args: None):
            self.w = A.MainWindow()
        self.w.status = dict(self.STATUS)
        self.w.busy = False
        self.sent = []
        self.w.action = lambda cmd, after=None, **kw: self.sent.append((cmd, kw))
        self.w.render()
        self.editor = self.w._profile_editor()

    def tearDown(self):
        self.w.timer.stop()
        self.w.update_timer.stop()
        if self.w.profile_editor is not None:
            self.w.profile_editor.reject()
        self.w.quitting = True
        self.w.tray.hide()
        self.w.close()

    def select(self, profile_id):
        self.w.status["kbd_profile_active"] = profile_id
        self.w.render()

    def dialog(self):
        if self.w.status.get("kbd_profile_active") is None and self.w.status.get("kbd_profiles"):
            self.select("7")
        self.w.open_profile_editor()
        return self.w.profile_editor

    def test_combo_populated_from_status_with_no_profile(self):
        combo = self.w.kbd_profile
        self.assertEqual([combo.itemText(i) for i in range(combo.count())], [i18n._("Default"), "Desk", "Gaming"])
        self.assertEqual([combo.itemData(i) for i in range(combo.count())], [None, "1", "7"])
        self.assertEqual(combo.currentIndex(), 0)
        for action in self.editor.profile_menu.actions():
            self.assertFalse(action.isEnabled())

    def test_user_activation_applies_profile_id(self):
        combo = self.w.kbd_profile
        combo.setCurrentIndex(combo.findData("7"))
        self.assertEqual(self.sent, [])
        combo.activated.emit(combo.currentIndex())
        self.assertEqual(self.sent, [("kbd_profile_apply", {"id": "7", "hold": ("kbd_profile", "7")})])
        self.assertFalse(self.editor.delete_action.isEnabled())  # follows daemon status, not an unconfirmed combo

    def test_refresh_blocks_signals_and_follows_status_selection(self):
        combo = self.w.kbd_profile
        combo.setCurrentIndex(combo.findData("1"))
        changed = []
        combo.currentIndexChanged.connect(changed.append)
        self.w.status["kbd_profiles"] = [self.STATUS["kbd_profiles"][1],
                                         {"id": "9", "name": "Evening", "brightness": None, "mode": "cycle"}]
        self.w.status["kbd_profile_active"] = "7"
        self.w.render()
        self.assertEqual(combo.currentData(), "7")
        self.assertEqual([combo.itemText(i) for i in range(1, combo.count())], ["Evening", "Gaming"])
        self.w.status["kbd_profile_active"] = None
        self.w.render()
        self.assertEqual(combo.currentIndex(), 0)
        self.assertEqual(changed, [])
        self.assertEqual(self.sent, [])

    def test_refresh_leaves_open_popup_and_selection_unchanged(self):
        combo = self.w.kbd_profile
        self.w.status["kbd_profiles"] = []
        self.w.status["kbd_profile_active"] = "7"
        with patch.object(combo.view(), "isVisible", return_value=True):
            self.w.render()
        self.assertEqual(combo.count(), 3)
        self.assertIsNone(combo.currentData())
        self.w.render()
        self.assertEqual(combo.count(), 1)
        self.assertEqual(self.sent, [])

    def test_new_profile_button_prompts_and_saves_trimmed_name(self):
        self.assertEqual(self.w.kbd_profile_new.toolTip(), i18n._("New profile"))
        with patch.object(G.QInputDialog, "getText", return_value=("  Evening  ", True)) as prompt:
            self.w.kbd_profile_new.click()
        prompt.assert_called_once_with(self.w, i18n._("New profile"), i18n._("Profile name:"), text="")
        self.assertEqual(self.sent, [("kbd_profile_save", {"name": "Evening"})])

    def test_new_profile_opens_after_success_and_fresh_status(self):
        w = self.w
        w.action = A.MainWindow.action.__get__(w)
        w._fans_prebuild = True
        jobs = []
        with patch.object(A, "run_async", lambda fn, cb: jobs.append((fn, cb))), \
                patch.object(G.QInputDialog, "getText", return_value=("Evening", True)):
            w.kbd_profile_new.click()
            jobs.pop(0)[1](A.DaemonError("Too many keyboard profiles"))
            jobs.pop(0)[1](dict(self.STATUS))
            self.assertFalse(self.editor.isVisible())

            w.refresh()  # this query began before the save
            w.kbd_profile_new.click()
            _, old_status = jobs.pop(0)
            send, saved = jobs.pop(0)
            with patch.object(A, "call", return_value={"id": "9"}) as call:
                saved(send())
            call.assert_called_once_with("kbd_profile_save", timeout=90, name="Evening")
            self.assertFalse(self.editor.isVisible())
            old_status(dict(self.STATUS))
            self.assertFalse(self.editor.isVisible())
            profiles = [*self.STATUS["kbd_profiles"], {"id": "9", "name": "Evening"}]
            jobs.pop(0)[1]({**self.STATUS, "kbd_profiles": profiles, "kbd_profile_active": "9"})
        self.assertTrue(self.editor.isVisible())
        self.assertEqual(self.editor.profile_id, "9")
        self.assertEqual(self.editor.windowTitle(), i18n._("Profile: {name}").format(name="Evening"))
        self.assertEqual(w.kbd_profile.currentData(), "9")

    def test_new_profile_existing_name_sends_save_without_overwrite_id(self):
        with patch.object(G.QInputDialog, "getText", return_value=("Gaming", True)):
            self.w.save_kbd_profile()
        self.assertEqual(self.sent, [("kbd_profile_save", {"name": "Gaming"})])

    def test_new_profile_cancelled_or_blank_sends_nothing(self):
        with patch.object(G.QInputDialog, "getText", return_value=("Gaming", False)), \
                patch.object(A.QMessageBox, "warning") as warning:
            self.w.save_kbd_profile()
        warning.assert_not_called()
        with patch.object(G.QInputDialog, "getText", return_value=("   ", True)), \
                patch.object(A.QMessageBox, "warning") as warning:
            self.w.save_kbd_profile()
        warning.assert_called_once_with(self.w, i18n._("New profile"),
                                        i18n._("Profile name must be 1 to 40 characters."))
        self.assertEqual(self.sent, [])

    def test_new_profile_overlong_name_warns_and_sends_nothing(self):
        with patch.object(G.QInputDialog, "getText", return_value=("  " + "x" * 41 + "  ", True)), \
                patch.object(A.QMessageBox, "warning") as warning:
            self.w.save_kbd_profile()
        self.assertEqual(self.sent, [])
        warning.assert_called_once_with(self.w, i18n._("New profile"),
                                        i18n._("Profile name must be 1 to 40 characters."))

    def test_new_profile_accepts_40_characters_after_stripping(self):
        with patch.object(G.QInputDialog, "getText", return_value=("  " + "x" * 40 + "  ", True)), \
                patch.object(A.QMessageBox, "warning") as warning:
            self.w.save_kbd_profile()
        self.assertEqual(self.sent, [("kbd_profile_save", {"name": "x" * 40})])
        warning.assert_not_called()

    def test_delete_selected_profile_directly_without_picker(self):
        self.select("7")
        with patch.object(G.QInputDialog, "getItem") as choose, \
                patch.object(G, "confirm_plain", return_value=True) as confirm:
            self.editor.delete_action.trigger()
        choose.assert_not_called()
        confirm.assert_called_once_with(self.editor, i18n._("Delete"),
                                        i18n._("Delete keyboard profile {name}?").format(name="Gaming"))
        self.assertEqual(self.sent, [("kbd_profile_delete", {"id": "7"})])

    def test_mode_name_from_the_service_is_never_markup(self):
        name = "<img src=/tmp/f>"
        self.w.status["modes"] = [{**m, "builtin": False, "name": name} if m["id"] == self.w.status["mode"] else m
                                  for m in self.w.status["modes"]]
        self.w.render()
        self.assertEqual(self.w.mode_label.textFormat(), Qt.PlainText)
        self.assertIn(name, self.w.mode_label.text())
        tip = self.w.tray.toolTip()
        self.assertTrue(tip.startswith("<qt>"))
        self.assertIn("&lt;img src=/tmp/f&gt;", tip)
        self.assertNotIn(name, tip)
        self.assertEqual(A.plain_tip("R&B mode"), "R&B mode")       # nothing to escape: shown as written

    def test_delete_confirmation_shows_the_profile_name_as_plain_text(self):
        # the name comes from the service: markup in it must not be rendered (an <img> reads a local file)
        self.w.status["kbd_profiles"] = [{"id": "1", "name": "<img src=/tmp/f>", "brightness": 2, "mode": "static"}]
        self.w.render()
        self.select("1")
        shown = []

        def answer(box):
            shown.append((box.textFormat(), box.text()))
            return G.QMessageBox.Yes

        with patch.object(G.QMessageBox, "question") as rich, patch.object(G.QMessageBox, "exec", answer):
            self.editor.delete_profile()
        rich.assert_not_called()
        self.assertEqual(shown, [(Qt.PlainText,
                                  i18n._("Delete keyboard profile {name}?").format(name="<img src=/tmp/f>"))])
        self.assertEqual(self.sent, [("kbd_profile_delete", {"id": "1"})])

    def test_no_profile_activation_clears_active_and_does_not_delete(self):
        self.w.kbd_profile.activated.emit(0)
        with patch.object(G, "confirm_plain") as confirm:
            self.editor.delete_profile()
        self.assertEqual(self.sent, [("kbd_profile_apply", {"id": None, "hold": ("kbd_profile", None)})])
        confirm.assert_not_called()

    def test_no_profile_disables_menu_actions_and_opens_no_dialogs(self):
        self.assertIsNone(self.w.kbd_profile.currentData())
        for action in self.editor.profile_menu.actions():
            self.assertFalse(action.isEnabled())
        with patch.object(G.QInputDialog, "getText") as prompt, \
                patch.object(G, "confirm_plain") as confirm:
            self.editor.rename_profile()
            self.editor.duplicate_profile()
            self.editor.delete_profile()
        prompt.assert_not_called()
        confirm.assert_not_called()
        self.assertEqual(self.sent, [])

    def test_delete_confirmation_declined_sends_nothing(self):
        self.select("1")
        with patch.object(G, "confirm_plain", return_value=False) as confirm:
            self.editor.delete_profile()
        confirm.assert_called_once()
        self.assertEqual(self.sent, [])

    def test_delete_without_profiles_is_disabled_and_opens_no_dialog(self):
        self.w.status["kbd_profiles"] = []
        self.w.render()
        self.assertFalse(self.editor.delete_action.isEnabled())
        with patch.object(G.QInputDialog, "getItem") as choose, \
                patch.object(G, "confirm_plain") as confirm:
            self.editor.delete_profile()
        choose.assert_not_called()
        confirm.assert_not_called()
        self.assertEqual(self.sent, [])

    def test_profile_and_games_controls_follow_aura_device_availability(self):
        self.select("1")
        for available in (False, True):
            self.w.status["aura_device"] = available
            self.w.render()
            with self.subTest(available=available):
                for control in (self.w.kbd_profile, self.w.kbd_profile_new, self.w.kbd_profile_edit,
                                self.editor.more_button,
                                self.editor.aura_mode, self.editor.speed_row,
                                *self.editor.profile_menu.actions()):
                    self.assertEqual(control.isEnabled(), available)
        self.w.status["aura"] = None
        self.w.render()
        self.assertTrue(self.w.kbd_profile_new.isEnabled())
        self.assertTrue(self.editor.delete_action.isEnabled())

    def test_brightness_follows_backlight_independently_of_aura_in_both_windows(self):
        for available in (False, True):
            self.w.status["aura_device"] = available
            for maximum in (0, 2):
                with self.subTest(aura=available, maximum=maximum):
                    self.w.status["kbd"] = {"brightness": 1 if maximum else None, "max": maximum}
                    self.w.render()
                    for surface in (self.w, self.editor):
                        self.assertEqual(surface.kbd_level.isEnabled(), maximum > 0)
                        self.assertEqual(surface.aura_mode.isEnabled(), available)
        self.w.status["aura_device"] = False
        self.w.render()
        self.w.open_profile_editor()
        self.assertTrue(self.editor.isVisible())
        self.assertEqual(self.editor.kbd_level.maximum(), 2)
        self.editor.kbd_level.triggerAction(A.QSlider.SliderSingleStepAdd)
        qa.processEvents()
        self.assertEqual(self.sent, [("set_kbd", {"brightness": 2, "hold": ("kbd", 2), "profile": None})])

    def test_new_profile_sends_the_lighting_the_card_shows(self):
        self.w.status["aura"] = None
        self.w.render()
        self.w.color = A.QColor(170, 0, 255)
        self.w.aura_mode.setCurrentIndex(self.w.aura_mode.findData("static"))
        self.w.aura_speed.setCurrentIndex(self.w.aura_speed.findData("slow"))
        with patch.object(G.QInputDialog, "getText", return_value=("Purple", True)):
            self.w.save_kbd_profile()
        self.assertEqual(self.sent, [("kbd_profile_save", {
            "name": "Purple",
            "aura": {"mode": "static", "color": [170, 0, 255], "color2": None, "zones": None, "speed": "slow"}})])

    def test_first_profile_from_staged_keys_saves_drawing_or_uses_static_fallback(self):
        self.w.status.update(aura=None, aura_layout="strix17", aura_modes=["static", "keys"])
        self.w.render()
        self.w.open_profile_editor()
        editor = self.editor
        editor.color = A.QColor("#ff0080")
        editor.aura_mode.setCurrentIndex(editor.aura_mode.findData("keys"))
        editor.aura_mode.activated.emit(editor.aura_mode.currentIndex())
        keys = editor.key_editor
        for colors, edit in (({}, None), ({"esc": [1, 2, 3]}, None),
                             ({}, [9, 8, 7]), ({"esc": [1, 2, 3]}, [0, 0, 0])):
            with self.subTest(colors=colors, edit=edit):
                keys.load_colors(colors, force=True)
                if edit is not None:
                    keys.buttons["esc"].click()
                    keys.set_color(edit)
                with patch.object(G.QInputDialog, "getText", return_value=("First", True)):
                    self.w.kbd_profile_new.click()
                cmd, args = self.sent.pop()
                self.assertEqual((cmd, args["name"]), ("kbd_profile_save", "First"))
                if not colors and edit is None:
                    self.assertEqual(args["aura"], {"mode": "static", "color": [255, 0, 128], "color2": None,
                                                    "zones": None, "speed": "normal"})
                else:
                    self.assertEqual(args["aura"]["mode"], "keys")
                    self.assertEqual(args["aura"]["keys"], keys.colors)
                    self.assertIsNot(args["aura"]["keys"]["esc"], keys.colors["esc"])
        self.assertEqual(self.sent, [])

    def test_deleted_selection_returns_to_no_profile(self):
        self.w.status["kbd_profile_active"] = "7"
        self.w.render()
        self.w.status["kbd_profiles"] = self.STATUS["kbd_profiles"][:1]
        self.w.status["kbd_profile_active"] = None
        self.w.render()
        self.assertIsNone(self.w.kbd_profile.currentData())
        self.assertFalse(self.editor.delete_action.isEnabled())
        self.assertEqual(self.sent, [])

    def test_manual_lighting_change_keeps_selected_profile(self):
        self.w.status["kbd_profile_active"] = "1"
        self.w.render()
        self.editor.set_aura()
        self.assertEqual(self.w.kbd_profile.currentData(), "1")
        self.editor.set_kbd()
        self.assertEqual(self.w.kbd_profile.currentData(), "1")
        self.assertEqual([(cmd, args["profile"]) for cmd, args in self.sent], [("set_aura", "1"), ("set_kbd", "1")])

    def test_lighting_controls_sync_from_status_and_only_window_writes_are_guarded(self):
        w, editor = self.w, self.editor
        color = [21, 22, 23]
        zones = [[i, i, i] for i in range(1, 5)]
        w.status.update(aura_modes=["static", "breathe", "zones"],
                        aura={"mode": "breathe", "color": color, "color2": [34, 35, 36], "speed": "slow"},
                        kbd={"max": 3, "brightness": 2})
        self.select("1")
        for surface in (w, editor):
            self.assertEqual(surface.aura_mode.currentData(), "breathe")
            self.assertIn("#151617", surface.aura_color.styleSheet())
            self.assertIn("#222324", surface.aura_color2.styleSheet())
            self.assertFalse(surface.aura_color2.isHidden())
            self.assertEqual(surface.aura_speed.currentData(), "slow")
            self.assertEqual(surface.kbd_level.value(), 2)

        w.status.update(aura={"mode": "zones", "color": color, "zones": zones, "speed": "fast"},
                        kbd={"max": 3, "brightness": 3})
        w.render()
        for surface in (w, editor):
            self.assertEqual(surface.aura_mode.currentData(), "zones")
            self.assertTrue(surface.aura_color.isHidden())
            self.assertFalse(surface.aura_zone_row.isHidden())
            self.assertEqual([list(c.getRgb()[:3]) for c in surface.zone_colors], zones)
            self.assertEqual(surface.aura_speed.currentData(), "fast")
            self.assertEqual(surface.kbd_level.value(), 3)
            with patch.object(L.QColorDialog, "getColor", return_value=A.QColor(8, 9, 10)):
                surface.aura_zone_buttons[1].click()
            surface.aura_speed.setCurrentIndex(surface.aura_speed.findData("normal"))
            surface.aura_speed.activated.emit(surface.aura_speed.currentIndex())
            surface.kbd_level.triggerAction(A.QSlider.SliderSingleStepSub)
            qa.processEvents()

        self.assertEqual([cmd for cmd, _ in self.sent], ["set_aura", "set_aura", "set_kbd"] * 2)
        main_zone, main_speed, main_level, editor_zone, editor_speed, editor_level = [a for _, a in self.sent]
        for args in (main_zone, main_speed, main_level):
            self.assertNotIn("profile", args)
        for args in (editor_zone, editor_speed, editor_level):
            self.assertEqual(args["profile"], "1")
        for args in (main_zone, editor_zone):
            self.assertEqual(args["zones"], [zones[0], [8, 9, 10], *zones[2:]])
        for args in (main_speed, editor_speed):
            self.assertEqual(args["speed"], "normal")
        for args in (main_level, editor_level):
            self.assertEqual(args["brightness"], 2)

    def test_brightness_uses_profile_from_input_even_if_status_changes_before_write(self):
        self.w.status["kbd"] = {"brightness": 1, "max": 3}
        self.select("1")
        slider = self.editor.kbd_level
        slider.triggerAction(A.QSlider.SliderSingleStepAdd)
        self.select("7")
        qa.processEvents()
        self.assertEqual(self.sent.pop(), ("set_kbd", {"brightness": 2, "hold": None, "profile": "1"}))
        slider.setSliderDown(True)
        slider.setValue(3)
        self.select(None)
        slider.setSliderDown(False)
        self.assertEqual(self.sent, [("set_kbd", {"brightness": 3, "hold": None, "profile": "7"})])

    def test_menu_button_and_ordered_actions(self):
        self.assertIsInstance(self.editor.more_button, G.QPushButton)
        self.assertEqual(self.editor.more_button.objectName(), "btn")
        self.assertEqual(self.editor.more_button.text(), "⋯")
        self.assertIn("::menu-indicator { image:none; width:0; }", self.editor.more_button.styleSheet())
        for neighbor in (self.w.kbd_profile_new, self.w.kbd_profile_edit):
            self.assertEqual(self.editor.more_button.height(), neighbor.height())
        self.assertIs(self.editor.more_button.menu(), self.editor.profile_menu)
        self.assertEqual([a.text() for a in self.editor.profile_menu.actions()],
                         [i18n._("Rename"), i18n._("Duplicate"), i18n._("Delete")])
        self.select("1")
        self.assertTrue(self.editor.more_button.isEnabled())
        self.assertTrue(all(a.isEnabled() for a in self.editor.profile_menu.actions()))
        self.select(None)
        self.assertFalse(self.editor.more_button.isEnabled())
        self.assertTrue(all(not a.isEnabled() for a in self.editor.profile_menu.actions()))


    def test_rename_and_duplicate_prompt_with_selected_name_and_send_id(self):
        self.select("7")
        for action, title, initial, command in (
                (self.editor.rename_action, "Rename", "Gaming", "kbd_profile_rename"),
                (self.editor.duplicate_action, "Duplicate", i18n._("{name} copy").format(name="Gaming"),
                 "kbd_profile_duplicate")):
            with self.subTest(command=command), \
                    patch.object(G.QInputDialog, "getText", return_value=("  Play  ", True)) as prompt:
                action.trigger()
            prompt.assert_called_once_with(self.editor, i18n._(title), i18n._("Profile name:"), text=initial)
            self.assertEqual(self.sent[-1], (command, {"id": "7", "name": "Play"}))

    def test_rename_and_duplicate_cancel_or_invalid_names_send_nothing(self):
        self.select("1")
        for method, title in ((self.editor.rename_profile, "Rename"),
                              (self.editor.duplicate_profile, "Duplicate")):
            for name, accepted in (("Desk", False), ("  ", True), ("x" * 41, True)):
                with self.subTest(title=title, name=name, accepted=accepted), \
                        patch.object(G.QInputDialog, "getText", return_value=(name, accepted)), \
                        patch.object(A.QMessageBox, "warning") as warning:
                    method()
                    if accepted:
                        warning.assert_called_once_with(self.editor, i18n._(title),
                                                        i18n._("Profile name must be 1 to 40 characters."))
                    else:
                        warning.assert_not_called()
        self.assertEqual(self.sent, [])

    def test_keyboard_rows_and_controls_are_in_requested_order(self):
        w, editor = self.w, self.editor
        w.status.update(aura_layout="strix17", aura_modes=["static", "zones", "keys"], keys_listening=True)
        w.render()
        w.show()
        qa.processEvents()
        card = w.kbd_card.layout()
        rows = [card.itemAt(i).widget() for i in range(2, card.count())]
        # the key rows moved to the Settings window: the card ends with the brightness row;
        # the screen colors note sits under the effect row and is shown only with that effect
        self.assertEqual([r for r in rows if r.objectName() != "hline"],
                         [w.profile_row, w.effect_row, w.aura_ambient_hint, w.aura_zone_row, w.speed_row,
                          w.brightness_row])
        self.assertTrue(w.aura_ambient_hint.isHidden())
        self.assertFalse(hasattr(w, "kbd_more"))
        self.assertEqual([r.layout().itemAt(0).widget().text() for r in (w.profile_row, w.effect_row,
                          w.aura_zone_row, w.speed_row, w.brightness_row)],
                         [i18n._(label) for label in ("Profile", "Effect", "Zone colors", "Speed", "Brightness")])
        controls = w.profile_row.layout().itemAt(1).layout()
        self.assertEqual([controls.itemAt(i).widget() for i in range(controls.count())],
                         [w.kbd_profile, w.kbd_profile_new, w.kbd_profile_edit])
        for button, text, tooltip in ((w.kbd_profile_new, "+", "New profile"),
                                      (w.kbd_profile_edit, "✎", "Edit profile")):
            self.assertIsInstance(button, G.QPushButton)
            self.assertEqual(button.objectName(), "btn")
            self.assertEqual(button.text(), text)
            self.assertEqual(button.toolTip(), i18n._(tooltip))
            self.assertEqual(button.width(), button.height())
        self.assertEqual(w.aura_color.width(), A.u(60))
        self.assertEqual(w.aura_speed.width(), A.u(340))
        for control in (w.kbd_level, w.aura_mode.parentWidget()):
            with self.subTest(control=control):
                self.assertEqual(control.width(), w.aura_speed.width())
                if control.window() is not w:
                    continue
                self.assertEqual(control.mapTo(w.kbd_card, control.rect().topLeft()).x(),
                                 w.aura_speed.mapTo(w.kbd_card, w.aura_speed.rect().topLeft()).x())
        self.assertEqual(w.kbd_profile.x(), w.aura_speed.x())
        self.assertEqual(w.kbd_profile_edit.geometry().right(), w.aura_speed.geometry().right())

        lighting = editor.lighting_card.layout()
        self.assertEqual([lighting.itemAt(i).widget().layout().itemAt(0).widget().text() for i in (0, 2, 4, 6)],
                         [i18n._(label) for label in ("Effect", "Zone colors", "Speed", "Brightness")])
        self.assertEqual([editor.body.itemAt(i).widget() for i in range(4)],
                         [editor.more_button, editor.key_editor, editor.lighting_card, editor.games_note])
        self.assertEqual(editor.body.itemAt(0).alignment(), Qt.AlignRight | Qt.AlignAbsolute)
        self.assertFalse(w.kbd_card.isAncestorOf(editor.games_note))

    def test_effect_row_shows_inline_edit_only_for_per_key(self):
        w = self.w
        modes = ["static", "breathe", "zones", "keys"]
        w.status.update(aura_layout="strix17", aura_modes=modes)
        w.show()
        controls = w.aura_mode.parentWidget()
        self.assertIs(controls.parentWidget(), w.effect_row)
        self.assertIs(w.aura_keys_button.parentWidget(), controls)
        self.assertEqual(w.aura_keys_button.text(), i18n._("Edit..."))
        for mode, visible in (("static", (w.aura_color,)), ("breathe", (w.aura_color, w.aura_color2)),
                              ("zones", ()), ("keys", (w.aura_keys_button,))):
            with self.subTest(mode=mode):
                w.status["aura"] = {**self.STATUS["aura"], "mode": mode}
                w.render()
                qa.processEvents()
                self.assertEqual([b for b in (w.aura_color, w.aura_color2, w.aura_keys_button) if b.isVisible()],
                                 list(visible))
                if visible:
                    self.assertLess(w.aura_mode.geometry().right(), visible[0].geometry().left())
                    self.assertEqual(visible[-1].geometry().right(), controls.rect().right())
                else:
                    self.assertEqual(w.aura_mode.width(), controls.width())
        self.assertTrue(w.aura_keys_button.isEnabled())
        w.status["aura_layout"] = None
        w.render()
        self.assertTrue(w.aura_keys_button.isVisible())
        self.assertFalse(w.aura_keys_button.isEnabled())

    def test_keyboard_rows_use_scaled_46_pixel_height(self):
        w = self.w
        w.status.update(aura_layout="strix17", keys_listening=True, aura_modes=["static", "zones", "keys"],
                        aura={**self.STATUS["aura"], "mode": "zones"})
        w.render()
        w.show()
        w.open_settings()
        qa.processEvents()
        sw = w.settings_window
        sw.show_page("keyboard")
        qa.processEvents()
        for control_row in (w.profile_row, w.effect_row, w.aura_zone_row, w.speed_row, w.brightness_row,
                            sw.key_rows[0], sw.key_rows[2], sw.fan_led_row):
            self.assertTrue(control_row.isVisible())
            self.assertEqual(control_row.height(), A.uv(46))
        sw.close()

    def test_main_page_asks_again_when_the_compositor_keeps_the_first_size(self):
        """KWin can answer the second fit (when the status arrives) with the size it configured first: the
        window then kept a scroll bar for good, because the asked height counted as done."""
        w = self.w
        with patch.object(w, "screen") as screen:
            screen.return_value.availableGeometry.return_value = QRect(0, 0, 2560, 1440)
            w.show()
            w._main_height = None
            w._fit_main_page()
            asked = w._main_height
            w.resize(w.width(), asked - 60)  # the compositor's configure wins over the resize
            self.assertNotEqual(w.height(), asked)
            deadline = time.monotonic() + 2
            while w.height() != asked and time.monotonic() < deadline:
                qa.processEvents()
                time.sleep(0.02)
            self.assertEqual(w.height(), asked)
            self.assertEqual(w.main_scroll.verticalScrollBar().maximum(), 0)

    def test_main_page_fits_late_cards_and_scrolls_on_a_short_screen(self):
        w = self.w
        w.status.update(aura_layout="strix17", keys_listening=True, aura_modes=["static", "zones", "keys"],
                        aura={**self.STATUS["aura"], "mode": "keys"})
        with patch.object(w, "screen") as screen:
            screen.return_value.availableGeometry.return_value = QRect(0, 0, 2560, 1440)
            w.show()
            w._screen_tries = A.SCREEN_TRIES
            w._screen_read(None)
            w.render()
            qa.processEvents()
            initial = w.height()
            w._screen_read({"name": "eDP", "current": 240, "rates": [60, 240]})
            w.status.update(attrs={"panel_overdrive": {"current": 1}},
                            gpu={"mode": "standard", "has_eco": True, "has_mux": True, "has_smart": True,
                                 "pending_reboot": False, "backend": "firmware", "cardwire_installed": True})
            w.render()
            qa.processEvents()
            self.assertTrue(w.gpu_card.isVisible())
            self.assertTrue(w.screen_card.isVisible())
            self.assertGreater(w.height(), initial)
            bar = w.main_scroll.verticalScrollBar()
            self.assertEqual(bar.maximum(), 0)
            self.assertLessEqual(w.frameGeometry().height(), 1440)
            before_zones = w.height()
            w.aura_mode.setCurrentIndex(w.aura_mode.findData("zones"))
            w.aura_mode.activated.emit(w.aura_mode.currentIndex())
            qa.processEvents()
            self.assertTrue(w.aura_zone_row.isVisible())
            self.assertGreater(w.height(), before_zones)
            self.assertEqual(bar.maximum(), 0)
            frame_height = w.frameGeometry().height() - w.height()
            screen.return_value.availableGeometry.return_value = QRect(0, 0, 800, initial + frame_height)
            w.render()
            qa.processEvents()
            self.assertEqual(w.height(), initial)
            self.assertGreater(bar.maximum(), 0)

    def test_window_title_follows_profile_and_no_profile_continues_lighting(self):
        self.select("7")
        self.w.kbd_profile_edit.click()
        self.assertEqual(self.editor.windowTitle(), i18n._("Profile: {name}").format(name="Gaming"))
        self.select("1")
        self.assertEqual(self.editor.windowTitle(), i18n._("Profile: {name}").format(name="Desk"))
        self.w.status["aura"] = None
        self.w.render()
        self.assertEqual(self.editor.windowTitle(), i18n._("Profile: {name}").format(name="Desk"))
        self.select(None)
        self.assertEqual(self.editor.windowTitle(), i18n._("Profile: {name}").format(name=i18n._("Default")))
        self.assertTrue(self.editor.isVisible())
        self.assertFalse(self.editor.games_note.isHidden())   # the line to Settings stays, with or without a profile
        self.assertTrue(self.editor.more_button.isHidden())
        self.assertTrue(self.w.kbd_profile_edit.isEnabled())
        self.editor.set_aura()
        self.assertIsNone(self.sent[-1][1]["profile"])

    def test_pencil_and_per_key_button_open_the_same_independent_profile_editor(self):
        self.w.show()
        self.assertTrue(self.w.kbd_profile_edit.isEnabled())   # Default is a profile to edit too
        self.w.kbd_profile_edit.click()
        self.assertTrue(self.editor.isVisible())
        self.assertEqual(self.editor.windowTitle(), i18n._("Profile: {name}").format(name=i18n._("Default")))
        self.assertTrue(self.editor.more_button.isHidden())
        self.assertFalse(self.editor.games_note.isHidden())
        self.editor.reject()
        self.select("7")
        self.assertFalse(self.editor.more_button.isHidden())
        self.w.kbd_profile_edit.click()
        dialog = self.w.profile_editor
        self.assertIsInstance(dialog, G.ProfileEditor)
        self.assertTrue(dialog.isVisible())
        self.assertFalse(dialog.isModal())
        self.assertIsNone(dialog.parentWidget())
        self.assertIsNone(dialog.windowHandle().transientParent())
        self.assertEqual(dialog.windowType(), Qt.Window)
        self.assertEqual(dialog.windowTitle(), i18n._("Profile: {name}").format(name="Gaming"))
        self.w.close()  # close to tray
        self.assertFalse(self.w.isVisible())
        self.assertTrue(dialog.isVisible())
        dialog.reject()
        self.select(None)
        self.assertTrue(self.w.aura_keys_button.isHidden())
        self.w.status.update(aura_layout="strix17", aura_modes=["static", "keys"])
        self.w.render()
        mode = self.w.aura_mode
        mode.setCurrentIndex(mode.findData("keys"))
        mode.activated.emit(mode.currentIndex())
        self.assertEqual(self.sent, [("set_aura", {"mode": "keys", "color": [255, 0, 0], "color2": None,
                                                 "zones": None, "speed": "normal"})])
        self.w.status["aura"] = self.sent[0][1]
        self.w.render()
        self.w.show()
        self.assertTrue(self.w.aura_keys_button.isVisible())
        self.w.aura_keys_button.click()
        self.assertIs(self.w.profile_editor, dialog)
        self.assertTrue(dialog.isVisible())
        self.assertEqual(dialog.windowTitle(), i18n._("Profile: {name}").format(name=i18n._("Default")))

    def settings_window(self):
        self.w.open_settings()
        return self.w.settings_window

    def test_game_chips_follow_status_and_a_game_needs_no_profile(self):
        sw = self.settings_window()
        self.assertEqual([c.property("match") for c in sw._chips()], ["game.exe"])
        self.assertEqual(self.w.kbd_profile.currentText(), i18n._("Default"))   # no keyboard profile selected
        self.w.status["game_profiles"] = [{"match": "game.exe", "profile": "7"}, {"match": "free.exe", "profile": None}]
        self.w.render()
        self.assertEqual([c.property("match") for c in sw._chips()], ["game.exe", "free.exe"])
        self.assertEqual(self.sent, [])

    def test_add_running_game_sends_bind_without_profile_or_mode(self):
        sw = self.settings_window()
        with patch.object(self.w, "call", return_value={"ok": True, "processes": ["steam", "game.exe"]}) as call, \
                patch.object(S, "run_async", lambda fn, cb: cb(fn())), \
                patch.object(S.QInputDialog, "getItem", return_value=("steam", True)) as choose:
            sw.pick_running_action.trigger()
        call.assert_called_once_with("processes")
        choose.assert_called_once_with(sw, i18n._("Pick running game..."), i18n._("Executable"),
                                       ["steam", "game.exe"], 0, False)
        self.assertEqual(self.sent, [("game_bind", {"match": "steam", "profile": None, "mode": None})])
        self.assertTrue(sw.pick_running_action.isEnabled())

    def test_adding_a_game_already_listed_keeps_its_settings(self):
        sw = self.settings_window()
        self.w.status["game_profiles"] = [{"match": "game.exe", "profile": "7", "mode": 1}]
        with patch.object(S.QFileDialog, "getOpenFileName", return_value=("/opt/game.exe", "")):
            sw.add_executable_action.trigger()
        self.assertEqual(self.sent, [("game_bind", {"match": "game.exe", "profile": "7", "mode": 1})])

    def test_add_executable_sends_basename_including_windows_paths(self):
        self.w.status["game_profiles"] = []             # a listed game of that name would keep its own settings
        sw = self.settings_window()
        for path in ("/home/player/My Games/Game.EXE", r"C:\Games\Game.EXE"):
            with self.subTest(path=path), \
                    patch.object(S.QFileDialog, "getOpenFileName", return_value=(path, "")), \
                    patch.object(S.QInputDialog, "getItem") as choose:
                sw.add_executable_action.trigger()
            choose.assert_not_called()
            self.assertEqual(self.sent[-1], ("game_bind", {"match": "game.exe", "profile": None, "mode": None}))

    def test_add_executable_accepts_files_without_exe_extension(self):
        with patch.object(S.QFileDialog, "getOpenFileName", return_value=("/opt/game/start-game", "")), \
                patch.object(S.QInputDialog, "getItem") as choose:
            self.settings_window().add_executable()
        choose.assert_not_called()
        self.assertEqual(self.sent, [("game_bind", {"match": "start-game", "profile": None, "mode": None})])

    def test_remove_from_the_chip_menu_sends_match(self):
        sw = self.settings_window()
        menu = sw._chips()[0].menu()
        menu.actions()[-1].trigger()
        self.assertEqual(menu.actions()[-1].text(), i18n._("Remove"))
        self.assertEqual(self.sent, [("game_unbind", {"match": "game.exe"})])
        self.w.status["game_profiles"] = []
        self.w.render()
        self.assertEqual(sw._chips(), [])

    def test_games_work_without_a_keyboard_profile_or_device(self):
        self.w.status["game_mode"] = None               # a service that knows game modes
        self.w.status["kbd_profiles"] = []
        self.w.status["aura_device"] = False
        sw = self.settings_window()
        self.assertTrue(sw.add_game_button.isEnabled())
        self.assertTrue(sw.add_executable_action.isEnabled())
        with patch.object(S.QFileDialog, "getOpenFileName", return_value=("/opt/g.exe", "")):
            sw.add_executable()
        self.assertEqual(self.sent, [("game_bind", {"match": "g.exe", "profile": None, "mode": None})])

    def test_cancelled_running_game_sends_nothing(self):
        sw = self.settings_window()
        with patch.object(self.w, "call", return_value={"processes": ["game.exe"]}), \
                patch.object(S, "run_async", lambda fn, cb: cb(fn())), \
                patch.object(S.QInputDialog, "getItem", return_value=("", False)):
            sw.pick_running()
        self.assertEqual(self.sent, [])

    def test_cancelled_executable_sends_nothing(self):
        with patch.object(S.QFileDialog, "getOpenFileName", return_value=("", "")), \
                patch.object(S.QInputDialog, "getItem") as choose:
            self.settings_window().add_executable()
        choose.assert_not_called()
        self.assertEqual(self.sent, [])

    def test_no_running_candidates_shows_message(self):
        with patch.object(self.w, "call", return_value={"processes": []}), \
                patch.object(S, "run_async", lambda fn, cb: cb(fn())), \
                patch.object(S.QMessageBox, "information") as info, patch.object(S.QInputDialog, "getItem") as choose:
            self.settings_window().pick_running()
        self.assertEqual(info.call_args.args[2], i18n._("No running programs found."))
        choose.assert_not_called()
        self.assertEqual(self.sent, [])

    def test_process_error_shown_and_running_button_reenabled(self):
        sw = self.settings_window()
        error = A.DaemonError("Unknown keyboard profile")
        with patch.object(S, "run_async", lambda fn, cb: cb(error)), \
                patch.object(S.QMessageBox, "warning") as warning:
            sw.pick_running()
        self.assertEqual(warning.call_args.args[2], i18n.tr_msg(str(error)))
        self.assertTrue(sw.pick_running_action.isEnabled())
        self.assertEqual(self.sent, [])

    def test_closed_window_ignores_late_process_reply(self):
        sw = self.settings_window()
        callbacks = []
        with patch.object(S, "run_async", lambda fn, cb: callbacks.append(cb)):
            sw.pick_running()
        self.assertFalse(sw.pick_running_action.isEnabled())
        sw.reject()
        with patch.object(S.QInputDialog, "getItem") as choose:
            callbacks[0]({"processes": ["game.exe"]})
        choose.assert_not_called()
        self.assertTrue(sw.pick_running_action.isEnabled())
        self.assertEqual(self.sent, [])

    def test_editor_points_to_the_settings_window(self):
        editor = self.editor
        self.assertEqual(editor.games_link.text(), i18n._("Games are in Settings"))
        self.assertFalse(hasattr(editor, "games_card"))
        editor.games_link.click()
        self.assertIsNotNone(self.w.settings_window)
        self.assertTrue(self.w.settings_window.isVisible())
        self.w.settings_window.close()

    def key_state(self):
        self.w.status.update(aura_layout="strix17", aura_modes=["static", "keys", "breathe"],
                             aura={"mode": "keys", "color": [1, 2, 3], "keys": {"esc": [1, 2, 3]}})
        self.select("7")
        return self.editor.key_editor

    def test_unapplied_keys_survive_refresh_and_rename_then_are_discarded_on_close(self):
        keys = self.key_state()
        keys.buttons["esc"].click()
        keys.set_color([9, 8, 7])
        self.w.status["aura"] = {**self.w.status["aura"], "keys": {"esc": [4, 5, 6]}}
        self.w.status["kbd_profiles"] = [self.STATUS["kbd_profiles"][0],
                                         {**self.STATUS["kbd_profiles"][1], "name": "Renamed"}]
        self.w.render()
        self.w.open_profile_editor()
        self.assertEqual(keys.colors["esc"], [9, 8, 7])
        self.assertTrue(keys.buttons["esc"].isChecked())
        self.assertTrue(keys.dirty)
        self.assertEqual(self.editor.windowTitle(), i18n._("Profile: {name}").format(name="Renamed"))
        self.editor.close()
        self.w.open_profile_editor()
        self.assertEqual(keys.colors["esc"], [4, 5, 6])
        self.assertFalse(keys.buttons["esc"].isChecked())
        self.assertFalse(keys.dirty)
        self.assertEqual(self.sent, [])

    def test_real_profile_change_and_deletion_reload_keys_and_selection(self):
        keys = self.key_state()
        keys.buttons["esc"].click()
        keys.set_color([9, 8, 7])
        self.w.status["aura"] = {**self.w.status["aura"], "keys": {"space": [7, 8, 9]}}
        self.select("1")
        self.assertEqual(keys.colors["esc"], [0, 0, 0])
        self.assertEqual(keys.colors["space"], [7, 8, 9])
        self.assertFalse(keys.dirty)
        self.assertFalse(keys.buttons["esc"].isChecked())
        self.assertEqual(self.w.kbd_profile.currentText(), "Desk")
        keys.buttons["esc"].click()
        keys.set_color([8, 9, 10])
        self.w.status["kbd_profiles"] = []  # even a stale active ID follows deletion
        self.w.render()
        self.assertIsNone(self.editor.profile_id)
        self.assertFalse(keys.dirty)
        self.assertEqual(keys.colors["esc"], [0, 0, 0])
        self.assertEqual(self.w.kbd_profile.currentText(), i18n._("Default"))

    def test_staged_keys_mode_survives_status_without_writing_hardware(self):
        self.w.status.update(aura_layout="strix17", aura_modes=["static", "keys", "breathe"])
        self.w.render()
        self.editor.aura_mode.setCurrentIndex(self.editor.aura_mode.findData("keys"))
        self.editor.aura_mode.activated.emit(self.editor.aura_mode.currentIndex())
        for _ in range(3):
            self.w.render()
        self.assertFalse(self.editor.key_editor.isHidden())
        self.assertEqual(self.editor.aura_mode.currentData(), "keys")
        self.assertEqual(self.sent, [])
        self.editor.key_editor.apply_button.click()
        self.assertEqual(self.sent[0][0], "set_aura")
        self.assertEqual(self.sent[0][1]["mode"], "keys")

    def test_close_resets_unapplied_per_key_effect_with_or_without_stored_lighting(self):
        self.w.status.update(aura_layout="strix17", aura_modes=["static", "keys", "breathe"])
        editor = self.editor
        for aura, expected in (({"mode": "breathe", "color": [1, 2, 3]}, "breathe"), (None, "static")):
            with self.subTest(aura=aura):
                self.w.status["aura"] = aura
                self.w.open_profile_editor()
                editor.aura_mode.setCurrentIndex(editor.aura_mode.findData("keys"))
                editor.aura_mode.activated.emit(editor.aura_mode.currentIndex())
                self.assertFalse(editor.key_editor.isHidden())
                editor.close()
                self.w.open_profile_editor()
                self.assertEqual(editor.aura_mode.currentData(), expected)
                self.assertFalse(editor.key_editor.isHidden())
        self.assertEqual(self.sent, [])

    def test_speed_writes_live_effect_and_key_apply_uses_selected_speed(self):
        keys = self.key_state()
        editor = self.editor
        for stored_mode, expected_mode in (("breathe", "breathe"), ("keys", "keys"), (None, "static")):
            with self.subTest(stored_mode=stored_mode):
                editor.close()
                self.w.status["aura"] = ({"mode": stored_mode, "color": [1, 2, 3], "keys": {"esc": [4, 5, 6]}}
                                        if stored_mode else None)
                self.w.open_profile_editor()
                editor.aura_mode.setCurrentIndex(editor.aura_mode.findData("keys"))
                editor.aura_mode.activated.emit(editor.aura_mode.currentIndex())
                keys.buttons["esc"].click()
                keys.set_color([5, 6, 7])
                editor.aura_speed.setCurrentIndex(editor.aura_speed.findData("fast"))
                editor.aura_speed.activated.emit(editor.aura_speed.currentIndex())
                cmd, args = self.sent.pop()
                self.assertEqual((cmd, args["mode"], args["speed"], args["profile"]),
                                 ("set_aura", expected_mode, "fast", "7"))
                self.assertNotIn("keys", args)
                self.assertEqual(editor.aura_mode.currentData(), "keys")
                self.assertTrue(keys.dirty)
                keys.apply_button.click()
                cmd, args = self.sent.pop()
                self.assertEqual((cmd, args["mode"], args["speed"], args["profile"]), ("set_aura", "keys", "fast", "7"))
                self.assertEqual(args["keys"]["esc"], [5, 6, 7])

    def test_editor_content_fits_at_1080p(self):
        from PySide6.QtCore import QRect

        self.key_state()
        self.editor.deleteLater()
        self.w.profile_editor = None
        screen_type = type(qa.primaryScreen())
        with patch.object(screen_type, "availableGeometry", return_value=QRect(0, 0, 1920, 1040)):
            editor = self.dialog()
            qa.processEvents()
            self.assertEqual(editor.scroll.verticalScrollBar().maximum(), 0)
            link = editor.games_link
            self.assertTrue(link.isVisible())
            bottom = link.mapTo(editor.scroll.viewport(), link.rect().bottomLeft())
            self.assertTrue(editor.scroll.viewport().rect().contains(bottom))
            self.assertLessEqual(editor.frameGeometry().height(), 1040)
            margins = editor.layout().contentsMargins()
            self.assertEqual(editor.height(), editor.body.sizeHint().height() + margins.top() + margins.bottom())
            editor.resize(editor.width(), editor.minimumHeight())
            qa.processEvents()
            self.assertGreater(editor.scroll.verticalScrollBar().maximum(), 0)
            editor.scroll.verticalScrollBar().setValue(editor.scroll.verticalScrollBar().maximum())
            bottom = link.mapTo(editor.scroll.viewport(), link.rect().bottomLeft())
            self.assertTrue(editor.scroll.viewport().rect().contains(bottom))

    def test_window_height_is_clamped_and_lighting_scrolls_on_a_short_screen(self):
        from PySide6.QtCore import QRect

        self.key_state()
        self.editor.deleteLater()
        self.w.profile_editor = None
        screen_type = type(qa.primaryScreen())
        with patch.object(screen_type, "availableGeometry", return_value=QRect(0, 0, 1366, 460)):
            editor = self.dialog()
            qa.processEvents()
        self.assertLessEqual(editor.frameGeometry().height(), 460)
        scrollbar = editor.scroll.verticalScrollBar()
        self.assertGreater(scrollbar.maximum(), 0)
        scrollbar.setValue(scrollbar.maximum())
        button = editor.games_link
        bottom = button.mapTo(editor.scroll.viewport(), button.rect().bottomLeft())
        self.assertTrue(editor.scroll.viewport().rect().contains(bottom))

    def test_late_key_apply_result_does_not_touch_changed_profile(self):
        keys = self.key_state()
        callbacks = []
        self.w.action = lambda _cmd, completed=None, **_kw: callbacks.append(completed)
        keys.apply_button.click()
        self.select("1")
        keys.buttons["esc"].click()
        keys.set_color([9, 9, 9])
        callbacks[0](A.DaemonError("invalid key colors"))
        self.assertTrue(keys.error_label.isHidden())
        self.assertTrue(keys.dirty)
        self.assertEqual(keys.colors["esc"], [9, 9, 9])

    def test_edit_during_pending_apply_stays_dirty_after_success(self):
        keys = self.key_state()
        callbacks = []
        self.w.action = lambda _cmd, completed=None, **_kw: callbacks.append(completed)
        keys.buttons["esc"].click()
        keys.set_color([9, 8, 7])
        keys.apply_button.click()
        keys.set_color([8, 7, 6])
        callbacks[0]({})
        self.w.render()
        self.assertTrue(keys.dirty)
        self.assertEqual(keys.colors["esc"], [8, 7, 6])

    def test_close_ignores_pending_running_game_reply(self):
        sw = self.settings_window()
        callbacks = []
        with patch.object(S, "run_async", lambda fn, cb: callbacks.append(cb)):
            sw.pick_running()
        self.select("1")                  # another keyboard profile does not touch the list of games
        sw.close()
        with patch.object(S.QInputDialog, "getItem") as choose:
            callbacks[0]({"processes": ["game.exe"]})
        choose.assert_not_called()
        self.assertEqual(self.sent, [])

    def test_editor_keeps_open_effect_and_speed_popups(self):
        effect, speed = self.editor.aura_mode, self.editor.aura_speed
        effect.setCurrentIndex(effect.findData("breathe"))
        with patch.object(effect.view(), "isVisible", return_value=True):
            self.w.render()
        self.assertEqual(effect.currentData(), "breathe")
        speed.setCurrentIndex(speed.findData("fast"))
        with patch.object(speed.view(), "isVisible", return_value=True):
            self.w.render()
        self.assertEqual(speed.currentData(), "fast")
        self.assertEqual(self.sent, [])

    def test_profile_selection_hold_waits_for_fresh_status_and_editor_for_actual_change(self):
        keys = self.key_state()
        keys.buttons["esc"].click()
        keys.set_color([9, 8, 7])
        self.w.action = A.MainWindow.action.__get__(self.w)
        jobs, refresh = [], []
        self.w.refresh = lambda then=None: refresh.append(then)
        with patch.object(A, "run_async", lambda fn, cb: jobs.append((fn, cb))):
            combo = self.w.kbd_profile
            combo.setCurrentIndex(combo.findData("1"))
            combo.activated.emit(combo.currentIndex())
            self.w.render()  # an older status in flight
        self.assertEqual(combo.currentData(), "1")
        self.assertEqual(self.editor.profile_id, "7")
        self.assertTrue(keys.dirty)
        jobs[0][1]({})
        self.w.status["kbd_profile_active"] = "1"
        self.w.render()
        refresh[0]()
        self.assertEqual(combo.currentData(), "1")
        self.assertEqual(self.editor.profile_id, "1")
        self.assertFalse(keys.dirty)

    def test_brightness_slider_preserves_pending_user_value(self):
        self.w.hold["kbd"] = (1, 1)
        self.editor.kbd_level.setValue(1)
        self.w.status["kbd"] = {"brightness": 3, "max": 3}
        self.w.render()
        self.assertEqual(self.editor.kbd_level.value(), 1)
        self.w.hold.clear()
        self.w.render()
        self.assertEqual(self.editor.kbd_level.value(), 3)


    def test_missing_device_disables_inline_keyboard_and_profile_menu(self):
        keys = self.key_state()
        self.w.status["aura_device"] = False
        self.w.render()
        for control in (keys.apply_button, keys.color_button, keys.off_button, keys.keyboard,
                        self.editor.more_button, *self.editor.profile_menu.actions()):
            self.assertFalse(control.isEnabled())
        self.w.status["aura_device"] = True
        self.w.render()
        for control in (keys.apply_button, keys.keyboard):
            self.assertTrue(control.isEnabled())


class TestAuraZonesAndFollowModes(CardwireIsolation):
    """Zone colors on four-zone keyboards; heatmap, GPU mode and battery need no color button."""

    MODES = ["static", "zones", "breathe", "cycle", "rainbow", "strobe", "heatmap", "gpu", "battery"]
    STATUS = {**TestAuraSecondColor.STATUS, "aura_modes": MODES}

    def setUp(self):
        super().setUp()
        self.main = A.MainWindow()
        self.w = G.ProfileEditor(self.main)
        self.w.settings = FakeSettings()
        self.w.zone_colors = [A.QColor("#ff0000") for _ in range(4)]
        self.main.status = dict(self.STATUS)
        self.w.busy = False
        self.sent = []
        self.main.action = lambda cmd, **kw: self.sent.append((cmd, kw))

    def tearDown(self):
        self.main.quitting = True
        self.main.tray.hide()
        self.w.close()

    def modes(self):
        return [self.w.aura_mode.itemData(i) for i in range(self.w.aura_mode.count())]

    def choose(self, mode):
        self.w.aura_mode.setCurrentIndex(self.w.aura_mode.findData(mode))
        self.w.set_aura()

    def test_zones_offered_only_on_four_zone_keyboards(self):
        w = self.w
        self.assertNotIn("zones", self.modes())          # not before the service has said so
        w.render()
        self.assertEqual(self.modes(), self.MODES)
        self.choose("gpu")
        w.main.status = {**self.STATUS, "aura": {**self.STATUS["aura"], "mode": "gpu"},
                    "aura_modes": ["static", "breathe", "star", "bogus", "gpu"]}
        w.render()                                       # a per-key keyboard: its own list, the choice kept
        self.assertEqual(self.modes(), ["static", "breathe", "star", "gpu"])
        self.assertEqual(w.aura_mode.currentData(), "gpu")
        self.assertEqual(w.aura_mode.itemText(2), "Yıldız")
        w.main.status = {k: v for k, v in self.STATUS.items() if k != "aura_modes"}
        w.render()                                       # an older service says nothing: the list stays
        self.assertEqual(self.modes(), ["static", "breathe", "star", "gpu"])

    def test_zone_row_and_what_is_sent(self):
        w = self.w
        w.render()
        self.assertTrue(w.aura_zone_row.isHidden())
        self.choose("zones")
        self.assertFalse(w.aura_zone_row.isHidden())
        self.assertTrue(w.aura_color.isHidden())
        self.assertEqual(self.sent[-1][1]["zones"], [[255, 0, 0]] * 4)
        with patch.object(L.QColorDialog, "getColor", return_value=A.QColor(0, 0, 255)):
            w.pick_zone(2)
        self.assertEqual(self.sent[-1][1]["zones"], [[255, 0, 0], [255, 0, 0], [0, 0, 255], [255, 0, 0]])
        self.assertEqual(w.settings.values["aura_zones"], "#ff0000,#ff0000,#0000ff,#ff0000")
        self.assertIn("#0000ff", w.aura_zone_buttons[2].styleSheet())
        self.choose("static")
        self.assertTrue(w.aura_zone_row.isHidden())
        self.assertFalse(w.aura_color.isHidden())
        self.assertIsNone(self.sent[-1][1]["zones"])

    def test_follow_modes_have_no_color_button(self):
        w = self.w
        w.render()
        for mode in ("heatmap", "gpu", "battery"):
            self.choose(mode)
            self.assertTrue(w.aura_color.isHidden(), mode)
            self.assertTrue(w.aura_color2.isHidden(), mode)
            self.assertEqual(self.sent[-1][1]["mode"], mode)

    def test_status_restores_zone_colors(self):
        w = self.w
        zones = [[255, 0, 0], [0, 255, 0], [0, 0, 255], [10, 20, 30]]
        w.main.status = {**self.STATUS, "aura": {"mode": "zones", "color": [255, 0, 0], "color2": None,
                                            "speed": "normal", "zones": zones}}
        w.render()
        self.assertEqual(w.aura_mode.currentData(), "zones")
        self.assertFalse(w.aura_zone_row.isHidden())
        self.assertEqual([c.name() for c in w.zone_colors], ["#ff0000", "#00ff00", "#0000ff", "#0a141e"])


def screen_job_inline(fn, cb=None):
    """run_async stand-in: the display tool read runs at once, other jobs are dropped."""
    if fn is A.screen.internal:
        cb(fn())


class TestScreenRetry(CardwireIsolation):
    def setUp(self):
        super().setUp()
        patcher = patch.object(A, "run_async", screen_job_inline)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_screen_row_is_looked_for_again_when_kscreen_is_late(self):
        info = {"name": "eDP-1", "current": 240, "rates": {60: 1, 240: 2}}
        later = []
        with patch.object(A.screen, "internal", lambda: None), \
                patch.object(A.QTimer, "singleShot", lambda ms, fn: later.append((ms, fn))):
            w = A.MainWindow()
        try:
            retry = [fn for ms, fn in later if ms == A.SCREEN_RETRY_MS]
            self.assertEqual(len(retry), 1)
            self.assertFalse(w.screen_rates)
            with patch.object(A.screen, "internal", lambda: info), patch.object(A.QTimer, "singleShot", lambda ms, fn: None):
                retry[0]()
            self.assertEqual(w.screen_rates, [60, 240])
            with patch.object(A.screen, "internal", lambda: None), \
                    patch.object(A.QTimer, "singleShot", lambda ms, fn: later.append((ms, fn))):
                w._screen_tries = A.SCREEN_TRIES
                n = len(later)
                w._build_screen_buttons()
                self.assertEqual(len(later), n)  # it gives up after a few looks
        finally:
            w.quitting = True
            w.tray.hide()


class TestScreenOffTheUiThread(CardwireIsolation):
    def test_kscreen_is_read_in_the_background_and_the_row_built_on_the_ui_thread(self):
        import threading
        info = {"name": "eDP-1", "current": 240, "rates": {60: 1, 240: 2}}
        threads = []

        def internal():
            threads.append(threading.current_thread())
            return info
        with patch.object(A.screen, "internal", internal):
            w = A.MainWindow()
            try:
                self.assertFalse(w.screen_rates)  # the window is up before kscreen-doctor answers
                for _ in range(500):
                    if w.screen_rates:
                        break
                    QThreadPool.globalInstance().waitForDone(10)
                    qa.processEvents()
                self.assertEqual(w.screen_rates, [60, 240])
                # windows left by earlier tests may retry their own read meanwhile (a slow machine
                # stretches this loop), so every read is checked rather than counted
                self.assertTrue(threads)
                self.assertTrue(all(t is not threading.main_thread() for t in threads))
                self.assertFalse(w.screen_row.isHidden())
            finally:
                w.quitting = True
                w.tray.hide()


class TestScreenAfterStatus(CardwireIsolation):
    def test_auto_rate_is_applied_when_the_display_answers_after_the_first_status(self):
        info = {"name": "eDP-1", "current": 60, "rates": {60: 1, 240: 2}}
        jobs = []
        with patch.object(A, "run_async", lambda fn, cb=None: jobs.append((fn, cb))):
            w = A.MainWindow()
            try:
                w.settings = FakeSettings()
                w.settings.setValue("screen_auto", True)
                w.status = dict(TestHeldSelection.STATUS)
                w.render()                      # first status: on AC, no display rates yet
                applied = []
                w._apply_rate = applied.append
                screen_cb = [cb for fn, cb in jobs if fn is A.screen.internal]
                self.assertEqual(len(screen_cb), 1)
                screen_cb[0](info)
                self.assertEqual(applied, [240])
            finally:
                w.quitting = True
                w.tray.hide()


class TestScreenJson(CardwireIsolation):
    """kscreen-doctor output that does not look as expected means no display row, not a crash."""

    def internal_for(self, stdout):
        from boreas.gui import screen
        result = screen.subprocess.CompletedProcess([], 0, stdout, "")
        # Pin a KDE Wayland session: the backend order depends on the session, and this class
        # tests the kscreen-doctor parser whatever desktop the developer runs.
        clean = {k: v for k, v in os.environ.items() if k not in _SESSION_VARS}
        clean.update({"XDG_CURRENT_DESKTOP": "KDE", "XDG_SESSION_TYPE": "wayland",
                      "WAYLAND_DISPLAY": "wayland-0"})
        with patch.dict(os.environ, clean, clear=True), \
                patch.object(screen.shutil, "which", return_value="/usr/bin/kscreen-doctor"), \
                patch.object(screen.subprocess, "run", return_value=result):
            return screen.internal()

    def test_malformed_json_returns_none(self):
        for stdout in ("[]", "null", "42", '"x"', '{"outputs": 5}', '{"outputs": [5]}',
                       '{"outputs": [{"enabled": true}]}',
                       '{"outputs": [{"enabled": true, "name": 7}]}',
                       '{"outputs": [{"enabled": true, "name": "eDP-1", "currentModeId": "1",'
                       ' "modes": [{"id": "1"}]}]}',
                       '{"outputs": [{"enabled": true, "name": "eDP-1", "currentModeId": "1",'
                       ' "modes": [{"id": "1", "size": {"width": 1}, "refreshRate": "fast"}]}]}',
                       '{"outputs": [{"enabled": true, "name": "eDP-1", "currentModeId": "1",'
                       ' "modes": 3}]}',
                       "not json"):
            with self.subTest(stdout=stdout):
                self.assertIsNone(self.internal_for(stdout))

    def test_wellformed_json_still_reads(self):
        stdout = ('{"outputs": [{"enabled": true, "name": "eDP-1", "currentModeId": "2", "modes": ['
                  '{"id": "1", "size": {"width": 2560, "height": 1600}, "refreshRate": 60.0},'
                  '{"id": "2", "size": {"width": 2560, "height": 1600}, "refreshRate": 239.97}]}]}')
        self.assertEqual(self.internal_for(stdout),
                         {"name": "eDP-1", "current": 240, "rates": {60: "1", 240: "2"}, "backend": "kscreen"})


GDCTL_SHOW = """Monitors:
├──Monitor eDP-1 (Built-in display)
│  ├──Vendor: BOE
│  ├──Current mode
│  │  └──2560x1600@240.000
│  ├──Supported color modes: 1
│  └──Modes (3)
│     ├──2560x1600@240.000
│     │  ├──Dimension: 2560x1600
│     │  ├──Refresh rate: 240.000
│     │  └──Properties: (2)
│     │     ├──is-current ⇒  yes
│     │     └──is-preferred ⇒  yes
│     ├──2560x1600@165.003
│     │  └──Refresh rate: 165.003
│     └──1920x1200@60.000
│        └──Refresh rate: 60.000
└──Monitor HDMI-1 (DELL U2720Q)
   └──Modes (1)
      └──3840x2160@60.000
         └──Properties: (1)
            └──is-current ⇒  yes
Logical monitors:
├──Logical monitor #1
│  ├──Position: (0, 0)
│  ├──Scale: 1.6666666269302368
│  ├──Transform: normal
│  ├──Primary: yes
│  └──Monitors: (1)
│     └──Monitor eDP-1 (Built-in display)
└──Logical monitor #2
   ├──Position: (1536, 0)
   ├──Scale: 2
   ├──Transform: 90
   ├──Primary: no
   └──Monitors: (1)
      └──Monitor HDMI-1 (DELL U2720Q)
"""

WLR_JSON = """[{"name": "HDMI-A-1", "enabled": true, "modes": [{"width": 1920, "height": 1080, "refresh": 60.0,
  "preferred": true, "current": true}]},
 {"name": "eDP-1", "enabled": true, "scale": 1.25, "position": {"x": 0, "y": 0}, "transform": "normal",
  "modes": [{"width": 2560, "height": 1440, "refresh": 240.0, "preferred": true, "current": true},
            {"width": 2560, "height": 1440, "refresh": 165.003, "preferred": false, "current": false},
            {"width": 1920, "height": 1080, "refresh": 60.0, "preferred": false, "current": false}]}]"""

HYPR_JSON = """[{"id": 0, "name": "eDP-1", "width": 2560, "height": 1440, "refreshRate": 240.00000,
  "x": 0, "y": 0, "scale": 1.25, "transform": 0, "disabled": false, "vrr": false,
  "availableModes": ["2560x1440@240.00Hz", "2560x1440@165.00Hz", "1920x1080@60.00Hz"]}]"""

XRANDR_QUERY = """Screen 0: minimum 8 x 8, current 4480 x 1440, maximum 32767 x 32767
eDP-1 connected primary 2560x1440+0+0 (normal left inverted right x axis y axis) 345mm x 194mm
   2560x1440    239.88*+ 165.00  
   1920x1080     60.00  
HDMI-1 connected 1920x1080+2560+0 (normal left inverted right x axis y axis) 527mm x 296mm
   1920x1080     60.00*+
"""

XRANDR_LOWER = """Screen 0: minimum 8 x 8, current 2560 x 1440, maximum 32767 x 32767
eDP-1 connected primary 2560x1440+0+0 (normal left inverted right x axis y axis) 345mm x 194mm
   2560x1440    240.00 +  60.00*
   1920x1080     60.00  
"""

_SESSION_VARS = ("XDG_CURRENT_DESKTOP", "XDG_SESSION_TYPE", "WAYLAND_DISPLAY", "DISPLAY",
                 "HYPRLAND_INSTANCE_SIGNATURE", "SWAYSOCK")


class TestScreenBackends(CardwireIsolation):
    """Each display tool is read and written from fixed output: only KDE can be checked live here."""

    WAYLAND = {"XDG_SESSION_TYPE": "wayland", "WAYLAND_DISPLAY": "wayland-1"}
    X11 = {"XDG_SESSION_TYPE": "x11", "DISPLAY": ":0"}

    def run_for(self, env, outputs, call, *args):
        """outputs: {(tool, subcommand): stdout or (returncode, stdout)}; tools not in it are not installed."""
        from boreas.gui import screen
        self.calls = []
        tools = {key[0] for key in outputs}

        def run(argv, **kw):
            self.calls.append(list(argv))
            out = outputs.get(tuple(argv[:2]), "")
            rc, out = out if isinstance(out, tuple) else (0, out)
            return screen.subprocess.CompletedProcess(argv, rc, out, "")
        clean = {k: v for k, v in os.environ.items() if k not in _SESSION_VARS}
        clean.update(env)
        with patch.dict(os.environ, clean, clear=True), \
                patch.object(screen.shutil, "which", lambda n: "/usr/bin/" + n if n in tools else None), \
                patch.object(screen.subprocess, "run", side_effect=run):
            return getattr(screen, call)(*args)

    def tools_called(self):
        return [c[0] for c in self.calls]

    # ---- sway and other wlroots desktops
    def test_wlr_randr_reads_the_panel_rates_at_the_current_size(self):
        env = dict(self.WAYLAND, XDG_CURRENT_DESKTOP="sway")
        info = self.run_for(env, {("wlr-randr", "--json"): WLR_JSON}, "internal")
        self.assertEqual(info, {"name": "eDP-1", "current": 240, "backend": "wlr-randr",
                                "rates": {240: "2560x1440@240.000Hz", 165: "2560x1440@165.003Hz"}})

    def test_wlr_randr_sets_only_the_mode(self):
        env = dict(self.WAYLAND, XDG_CURRENT_DESKTOP="sway")
        out = {("wlr-randr", "--json"): WLR_JSON, ("wlr-randr", "--output"): ""}
        self.assertTrue(self.run_for(env, out, "set_rate", 165))
        self.assertEqual(self.calls[-1], ["wlr-randr", "--output", "eDP-1", "--mode", "2560x1440@165.003Hz"])
        out[("wlr-randr", "--output")] = (1, "")
        self.assertFalse(self.run_for(env, out, "set_rate", 165))

    def test_current_rate_is_not_written_again(self):
        env = dict(self.WAYLAND, XDG_CURRENT_DESKTOP="sway")
        self.assertTrue(self.run_for(env, {("wlr-randr", "--json"): WLR_JSON}, "set_rate", 240))
        self.assertEqual(self.calls, [["wlr-randr", "--json"]])

    def test_old_wlr_randr_without_json_gives_none(self):
        env = dict(self.WAYLAND, SWAYSOCK="/run/user/1000/sway-ipc.sock")
        self.assertIsNone(self.run_for(env, {("wlr-randr", "--json"): (1, "")}, "internal"))
        self.assertIsNone(self.run_for(env, {("wlr-randr", "--json"): "eDP-1 \"BOE\"\n  Enabled: yes"}, "internal"))

    def test_budgie_on_labwc_is_not_taken_for_gnome(self):
        env = dict(self.WAYLAND, XDG_CURRENT_DESKTOP="Budgie:GNOME")
        info = self.run_for(env, {("wlr-randr", "--json"): WLR_JSON, ("gdctl", "show"): ""}, "internal")
        self.assertEqual(info["backend"], "wlr-randr")

    # ---- Hyprland
    def test_hyprctl_reads_and_keeps_position_and_scale(self):
        env = dict(self.WAYLAND, XDG_CURRENT_DESKTOP="Hyprland", HYPRLAND_INSTANCE_SIGNATURE="abc")
        out = {("hyprctl", "monitors"): HYPR_JSON, ("hyprctl", "keyword"): "ok\n"}
        info = self.run_for(env, out, "internal")
        self.assertEqual(info, {"name": "eDP-1", "current": 240, "backend": "hyprctl",
                                "rates": {240: "2560x1440@240.00", 165: "2560x1440@165.00"}})
        self.assertTrue(self.run_for(env, out, "set_rate", 165))
        self.assertEqual(self.calls[-1], ["hyprctl", "keyword", "monitor", "eDP-1,2560x1440@165.00,0x0,1.25"])

    def test_hyprctl_error_text_is_a_failure(self):
        env = dict(self.WAYLAND, HYPRLAND_INSTANCE_SIGNATURE="abc")
        out = {("hyprctl", "monitors"): HYPR_JSON, ("hyprctl", "keyword"): "Invalid monitor rule\n"}
        self.assertFalse(self.run_for(env, out, "set_rate", 165))

    def test_hyprctl_keeps_a_rotated_panel_rotated(self):
        env = dict(self.WAYLAND, HYPRLAND_INSTANCE_SIGNATURE="abc")
        out = {("hyprctl", "monitors"): HYPR_JSON.replace('"transform": 0', '"transform": 1'),
               ("hyprctl", "keyword"): "ok"}
        self.assertTrue(self.run_for(env, out, "set_rate", 165))
        self.assertEqual(self.calls[-1][-1], "eDP-1,2560x1440@165.00,0x0,1.25,transform,1")

    def test_hyprland_falls_back_to_wlr_randr_and_then_to_nothing(self):
        env = dict(self.WAYLAND, XDG_CURRENT_DESKTOP="Hyprland")
        self.assertEqual(self.run_for(env, {("wlr-randr", "--json"): WLR_JSON}, "internal")["backend"], "wlr-randr")
        self.assertIsNone(self.run_for(env, {}, "internal"))
        self.assertEqual(self.calls, [])

    # ---- GNOME 48+
    def test_gdctl_reads_the_current_mode_and_rates(self):
        env = dict(self.WAYLAND, XDG_CURRENT_DESKTOP="GNOME")
        info = self.run_for(env, {("gdctl", "show"): GDCTL_SHOW}, "internal")
        self.assertEqual(info, {"name": "eDP-1", "current": 240, "backend": "gdctl",
                                "rates": {240: "2560x1600@240.000", 165: "2560x1600@165.003"}})

    def test_gdctl_set_gives_every_logical_monitor_again(self):
        env = dict(self.WAYLAND, XDG_CURRENT_DESKTOP="ubuntu:GNOME")
        out = {("gdctl", "show"): GDCTL_SHOW, ("gdctl", "set"): ""}
        self.assertTrue(self.run_for(env, out, "set_rate", 165))
        self.assertEqual(self.calls[-1], [
            "gdctl", "set",
            "--logical-monitor", "--primary", "--x", "0", "--y", "0", "--scale", "1.6666666269302368",
            "--monitor", "eDP-1", "--mode", "2560x1600@165.003",
            "--logical-monitor", "--x", "1536", "--y", "0", "--scale", "2", "--transform", "90",
            "--monitor", "HDMI-1", "--mode", "3840x2160@60.000"])
        self.assertNotIn("--persistent", self.calls[-1])

    def test_gdctl_layout_that_cannot_be_read_is_never_written(self):
        env = dict(self.WAYLAND, XDG_CURRENT_DESKTOP="GNOME")
        broken = (GDCTL_SHOW.replace("Position: (1536, 0)", "Position: somewhere"),
                  GDCTL_SHOW.replace("Monitor HDMI-1 (DELL U2720Q)\n   └──Modes", "Monitor HDMI-1\n   └──Nodes"),
                  GDCTL_SHOW.split("Logical monitors:")[0],
                  "", "Monitors:\nLogical monitors:\n")
        for text in broken:
            with self.subTest(text=text[-60:]):
                out = {("gdctl", "show"): text, ("gdctl", "set"): ""}
                self.assertFalse(self.run_for(env, out, "set_rate", 165))
                self.assertNotIn(["gdctl", "set"], [c[:2] for c in self.calls])

    def test_gnome_never_runs_kscreen_doctor(self):
        env = dict(self.WAYLAND, XDG_CURRENT_DESKTOP="GNOME")
        out = {("kscreen-doctor", "-j"): "{}", ("gdctl", "show"): GDCTL_SHOW}
        self.assertEqual(self.run_for(env, out, "internal")["backend"], "gdctl")
        self.assertNotIn("kscreen-doctor", self.tools_called())

    # ---- X11
    def test_xrandr_reads_the_panel_on_x11(self):
        env = dict(self.X11, XDG_CURRENT_DESKTOP="XFCE")
        out = {("xrandr", "--query"): XRANDR_QUERY, ("xrandr", "--output"): ""}
        info = self.run_for(env, out, "internal")
        self.assertEqual(info, {"name": "eDP-1", "current": 240, "backend": "xrandr",
                                "rates": {240: "239.88", 165: "165.00"}})
        self.assertTrue(self.run_for(env, out, "set_rate", 165))
        self.assertEqual(self.calls[-1], ["xrandr", "--output", "eDP-1", "--mode", "2560x1440", "--rate", "165.00"])

    def test_xrandr_lone_preferred_flag_is_not_a_rate(self):
        env = dict(self.X11)
        info = self.run_for(env, {("xrandr", "--query"): XRANDR_LOWER}, "internal")
        self.assertEqual(info, {"name": "eDP-1", "current": 60, "backend": "xrandr",
                                "rates": {60: "60.00", 240: "240.00"}})

    def test_kde_on_x11_falls_back_to_xrandr(self):
        env = dict(self.X11, XDG_CURRENT_DESKTOP="KDE")
        self.assertEqual(self.run_for(env, {("xrandr", "--query"): XRANDR_QUERY}, "internal")["backend"], "xrandr")

    def test_xrandr_is_never_run_under_wayland(self):
        for desktop in ("", "sway", "GNOME", "KDE", "Hyprland", "X-Cinnamon"):
            with self.subTest(desktop=desktop):
                env = dict(self.WAYLAND, XDG_CURRENT_DESKTOP=desktop)
                self.assertIsNone(self.run_for(env, {("xrandr", "--query"): XRANDR_QUERY}, "internal"))
                self.assertNotIn("xrandr", self.tools_called())

    # ---- every backend
    def test_poisoned_output_name_is_refused(self):
        cases = (
            (dict(self.WAYLAND, XDG_CURRENT_DESKTOP="sway"), ("wlr-randr", "--json"), WLR_JSON),
            (dict(self.WAYLAND, HYPRLAND_INSTANCE_SIGNATURE="abc"), ("hyprctl", "monitors"), HYPR_JSON),
            (dict(self.WAYLAND, XDG_CURRENT_DESKTOP="GNOME"), ("gdctl", "show"), GDCTL_SHOW),
            (dict(self.X11), ("xrandr", "--query"), XRANDR_QUERY),
        )
        for env, key, text in cases:
            with self.subTest(tool=key[0]):
                self.assertIsNone(self.run_for(env, {key: text.replace("eDP-1", "eDP-1;rm")}, "internal"))
                self.assertFalse(self.run_for(env, {key: text.replace("eDP-1", "eDP-1;rm")}, "set_rate", 165))
                self.assertEqual(len(self.calls), 1)  # read only, nothing written

    def test_poisoned_mode_handle_is_refused(self):
        env = dict(self.WAYLAND, HYPRLAND_INSTANCE_SIGNATURE="abc")
        text = HYPR_JSON.replace('"2560x1440@165.00Hz"', '"2560x1440@165.00Hz", "2560x1440@1.0Hz,;rm"')
        info = self.run_for(env, {("hyprctl", "monitors"): text}, "internal")
        self.assertEqual(sorted(info["rates"]), [165, 240])  # a mode that does not parse is left out
        kscreen = ('{"outputs": [{"enabled": true, "name": "eDP-1", "currentModeId": "2", "modes": ['
                   '{"id": "1;rm", "size": {"width": 2560, "height": 1600}, "refreshRate": 60.0},'
                   '{"id": "2", "size": {"width": 2560, "height": 1600}, "refreshRate": 239.97}]}]}')
        env = dict(self.WAYLAND, XDG_CURRENT_DESKTOP="KDE")
        self.assertIsNone(self.run_for(env, {("kscreen-doctor", "-j"): kscreen}, "internal"))
        self.assertFalse(self.run_for(env, {("kscreen-doctor", "-j"): kscreen}, "set_rate", 60))
        self.assertEqual(len(self.calls), 1)

    def test_broken_or_empty_output_gives_none_everywhere(self):
        cases = (
            (dict(self.WAYLAND, XDG_CURRENT_DESKTOP="sway"), ("wlr-randr", "--json")),
            (dict(self.WAYLAND, HYPRLAND_INSTANCE_SIGNATURE="abc"), ("hyprctl", "monitors")),
            (dict(self.WAYLAND, XDG_CURRENT_DESKTOP="GNOME"), ("gdctl", "show")),
            (dict(self.X11), ("xrandr", "--query")),
            (dict(self.WAYLAND, XDG_CURRENT_DESKTOP="KDE"), ("kscreen-doctor", "-j")),
        )
        junk = ("", "null", "{}", "[]", "[5]", "[{}]", '[{"name": "eDP-1", "enabled": true, "modes": 3}]',
                '[{"name": "eDP-1", "width": "wide", "availableModes": 1}]', "\x00\xff garbage", "Monitors:\n")
        for env, key in cases:
            for text in junk:
                with self.subTest(tool=key[0], text=text):
                    self.assertIsNone(self.run_for(env, {key: text}, "internal"))
                    self.assertFalse(self.run_for(env, {key: text}, "set_rate", 60))

    def test_one_broken_tool_does_not_hide_the_next(self):
        out = {("kscreen-doctor", "-j"): '{"outputs": [{"enabled": true}]}', ("wlr-randr", "--json"): WLR_JSON}
        info = self.run_for(dict(self.WAYLAND), out, "internal")
        self.assertEqual(info["backend"], "wlr-randr")
        self.assertEqual(self.tools_called(), ["kscreen-doctor", "wlr-randr"])

    def test_unknown_session_still_tries_kscreen_first(self):
        stdout = ('{"outputs": [{"enabled": true, "name": "eDP-1", "currentModeId": "2", "modes": ['
                  '{"id": "1", "size": {"width": 2560, "height": 1600}, "refreshRate": 60.0},'
                  '{"id": "2", "size": {"width": 2560, "height": 1600}, "refreshRate": 239.97}]}]}')
        for env in ({}, dict(self.WAYLAND), dict(self.WAYLAND, XDG_CURRENT_DESKTOP="KDE")):
            with self.subTest(env=env):
                out = {("kscreen-doctor", "-j"): stdout, ("kscreen-doctor", "output.eDP-1.mode.1"): "",
                       ("xrandr", "--query"): XRANDR_QUERY}
                self.assertEqual(self.run_for(env, out, "internal")["backend"], "kscreen")
                self.assertTrue(self.run_for(env, out, "set_rate", 60))
                self.assertEqual(self.calls[-1], ["kscreen-doctor", "output.eDP-1.mode.1"])

    def test_tools_get_the_c_locale_and_a_timeout(self):
        from boreas.gui import screen
        seen = []

        def run(argv, **kw):
            seen.append(kw)
            return screen.subprocess.CompletedProcess(argv, 0, WLR_JSON, "")
        with patch.dict(os.environ, {"XDG_SESSION_TYPE": "wayland", "XDG_CURRENT_DESKTOP": "sway"}), \
                patch.object(screen.shutil, "which", lambda n: "/usr/bin/" + n), \
                patch.object(screen.subprocess, "run", side_effect=run):
            screen.set_rate(165)
        self.assertEqual([k["timeout"] for k in seen], [screen.READ_TIMEOUT, screen.WRITE_TIMEOUT])
        self.assertTrue(all(k["env"]["LC_ALL"] == "C" for k in seen))
        self.assertTrue(all("shell" not in k for k in seen))


class TestScreenRate(CardwireIsolation):
    def test_current_rate_selected_on_first_start(self):
        info = {"name": "eDP-1", "current": 240, "rates": {60: 1, 240: 2}}
        with patch.object(A.screen, "internal", lambda: info), patch.object(A, "run_async", screen_job_inline):
            w = A.MainWindow()
        w.settings = FakeSettings()  # first start: no saved rate
        w.status = dict(TestHeldSelection.STATUS)
        w.render()                   # drawing the status must not clear the choice
        checked = [b.property("key") for b in w.screen_seg.buttons() if b.isChecked()]
        self.assertEqual(checked, [240])
        w.quitting = True
        w.tray.hide()


class TestRefreshAndErrors(CardwireIsolation):
    def setUp(self):
        super().setUp()
        self.w = A.MainWindow()
        self.w.busy = True
        self.jobs = []
        self.orig = A.run_async
        A.run_async = lambda fn, cb=None: self.jobs.append(cb)

    def tearDown(self):
        A.run_async = self.orig
        self.w.quitting = True
        self.w.tray.hide()

    def test_refresh_callback_not_lost_while_busy(self):
        w = self.w
        w.render = lambda: None
        w.busy = False
        w.refresh()                      # a 2 s status query is running
        done = []
        w.refresh(lambda: done.append(1))  # e.g. refreshing the list after "Add mode"
        self.jobs.pop(0)({"mode": 0})
        self.assertEqual(done, [])       # the old query's result is not enough, ask again
        self.assertEqual(len(self.jobs), 1)
        self.jobs.pop(0)({"mode": 3})
        self.assertEqual(done, [1])

    def test_action_error_stays_visible(self):
        w = self.w
        w.refresh = lambda then=None: w._render_notice("")
        w.action("set_mode", mode=1)
        self.jobs.pop(0)(A.DaemonError("Could not connect to boreasd (No such file). Is the service running?"))
        self.assertIn("bağlanılamadı", w.notice.text())
        self.assertFalse(w.notice.isHidden())
        w.action("set_mode", mode=1)
        self.jobs.pop(0)({})
        self.assertTrue(w.notice.isHidden())

    def test_slider_click_applies(self):
        w = self.w
        sent = []
        w.action = lambda cmd, after=None, **kw: sent.append((cmd, kw))
        editor = w._profile_editor()
        editor.kbd_level.setValue(0)
        editor.kbd_level.triggerAction(A.QSlider.SliderPageStepAdd)
        w.charge.setValue(80)
        w.charge.triggerAction(A.QSlider.SliderPageStepAdd)
        for _ in range(3):
            qa.processEvents()
        w.charge_row.value.open("93")
        w.charge_row.value.commit()
        self.assertEqual(sent[-1], ("set_charge_limit", {"hold": ("charge", 95), "value": 95}))  # steps of 5
        self.assertIn(("set_kbd", {"hold": ("kbd", 1), "brightness": 1, "profile": None}), sent)
        self.assertIn(("set_charge_limit", {"hold": ("charge", 85), "value": 85}), sent)


class TestAuraKeyEditor(CardwireIsolation):
    STATUS = {**TestAuraSecondColor.STATUS, "aura_layout": "strix17",
              "aura_modes": ["static", "keys", "breathe"],
              "aura": {"mode": "keys", "color": [255, 0, 0], "keys": {"esc": [1, 2, 3]}}}

    def setUp(self):
        super().setUp()
        self.w = A.MainWindow()
        self.w.busy = True
        self.w.status = dict(self.STATUS)
        self.sent = []

        def action(cmd, completed=None, **kw):
            self.sent.append((cmd, kw))
            if completed:
                completed({})
        self.w.action = action
        self.w.render()

    def tearDown(self):
        if self.w.profile_editor is not None:
            self.w.profile_editor.close()
        self.w.quitting = True
        self.w.tray.hide()

    def open_editor(self):
        self.w.open_profile_editor()
        qa.processEvents()
        return self.w.profile_editor.key_editor

    def test_inline_key_section_in_every_effect_on_supported_keyboards(self):
        w = self.w
        editor = w._profile_editor()
        self.assertFalse(editor.key_editor.isHidden())
        self.assertTrue(editor.aura_color.isHidden())
        for mode in ("static", "breathe", "keys"):
            editor.aura_mode.setCurrentIndex(editor.aura_mode.findData(mode))
            editor.set_aura()
            self.assertFalse(editor.key_editor.isHidden())
        before = len(self.sent)
        editor.set_aura()
        self.assertEqual(len(self.sent), before)  # keys are staged until Apply
        w.status = {**self.STATUS, "aura_layout": None}
        w.render()
        self.assertTrue(editor.key_editor.isHidden())
        self.assertFalse(editor.key_editor.isEnabled())

    def test_drawing_previews_static_zones_and_other_effects(self):
        self.w.status["aura_modes"] = ["static", "zones", "keys", "breathe"]
        dialog = self.open_editor()
        stored = {"esc": [9, 8, 7]}
        for mode, keys, esc, other in (
                ("static", stored, [1, 2, 3], [1, 2, 3]),
                ("zones", stored, [1, 2, 3], [1, 2, 3]),
                ("breathe", stored, [9, 8, 7], [0, 0, 0]),
                ("breathe", {}, [1, 2, 3], [1, 2, 3]),
                ("keys", {}, [1, 2, 3], [1, 2, 3])):
            with self.subTest(mode=mode, keys=keys):
                self.w.status["aura"] = {"mode": mode, "color": [1, 2, 3], "keys": keys,
                                         "zones": [[i, i, i] for i in range(4)] if mode == "zones" else None}
                self.w.render()
                for button in (dialog.color_button, dialog.off_button, dialog.all_button,
                               dialog.clear_button, dialog.apply_button):
                    self.assertTrue(button.isVisible())
                self.assertEqual(dialog.colors["esc"], esc)
                self.assertEqual(dialog.colors["w"], other)
        self.assertEqual(self.sent, [])

    def test_apply_from_static_preserves_the_drawing_and_switches_both_controls_to_keys(self):
        color = [15, 25, 35]
        self.w.status["aura"] = {"mode": "static", "color": color, "speed": "slow", "keys": {"w": [9, 8, 7]}}
        self.w.render()
        dialog = self.open_editor()
        dialog.buttons["esc"].click()
        dialog.set_color([4, 5, 6])
        self.w.status["aura"] = {"mode": "static", "color": [50, 60, 70], "speed": "fast"}
        self.w.render()
        self.assertTrue(dialog.dirty)
        self.assertEqual(dialog.colors["w"], color)
        dialog.apply_button.click()
        expected = dict.fromkeys(dialog.buttons, color)
        expected["esc"] = [4, 5, 6]
        self.assertEqual(self.sent, [("set_aura", {"mode": "keys", "keys": expected,
                                                 "speed": "fast", "profile": None})])
        self.w.status["aura"] = {**self.w.status["aura"], **self.sent[0][1]}
        self.w.render()
        self.assertEqual(self.w.aura_mode.currentData(), "keys")
        self.assertEqual(self.w.profile_editor.aura_mode.currentData(), "keys")
        self.assertEqual(dialog.colors, expected)


    def test_editor_has_one_button_per_merged_key_and_no_open_send(self):
        from boreas.keylayout import LAYOUTS
        dialog = self.open_editor()
        expected = {key for row in LAYOUTS["strix17"]["rows"] for key, _label, _width, _gap in row}
        self.assertEqual(set(dialog.buttons), expected)
        self.assertEqual(len(dialog.buttons), 104)
        self.assertEqual(dialog.colors["esc"], [1, 2, 3])
        self.assertEqual(dialog.colors["w"], [0, 0, 0])
        self.assertEqual([dialog.buttons[k].text() for k in ("left", "up", "down", "right")], list("←↑↓→"))
        self.assertEqual(self.sent, [])

    def test_select_color_and_apply_uses_aura_action_and_stays_open(self):
        dialog = self.open_editor()
        dialog.buttons["esc"].click()
        dialog.buttons["w"].click()
        self.assertIn("3px solid", dialog.buttons["esc"].styleSheet())
        with patch.object(L.QColorDialog, "getColor", return_value=A.QColor("#ff8040")):
            dialog.color_button.click()
        self.assertEqual(self.sent, [])
        expected = {key: [0, 0, 0] for key in dialog.buttons}
        expected.update(esc=[255, 128, 64], w=[255, 128, 64])
        self.assertEqual(self.STATUS["aura"]["keys"], {"esc": [1, 2, 3]})
        dialog.apply_button.click()
        self.assertEqual(self.sent, [("set_aura", {"mode": "keys", "keys": expected, "speed": "normal",
                                                 "profile": None})])
        self.assertTrue(dialog.isVisible())
        dialog.off_button.click()
        self.assertEqual(self.sent[0][1]["keys"]["esc"], [255, 128, 64])  # sent snapshot is independent
        dialog.apply_button.click()
        self.assertEqual(self.sent[-1][1]["keys"]["esc"], [0, 0, 0])

    def test_all_keys_off_deselect_and_clear_selection(self):
        dialog = self.open_editor()
        dialog.all_button.click()
        self.assertTrue(all(b.isChecked() for b in dialog.buttons.values()))
        with patch.object(L.QColorDialog, "getColor", return_value=A.QColor("#ffffff")):
            dialog.color_button.click()
        self.assertTrue(all(c == [255, 255, 255] for c in dialog.colors.values()))
        self.assertIn("color:#000000", dialog.buttons["a"].styleSheet())
        dialog.buttons["a"].click()  # deselect just A
        dialog.off_button.click()
        self.assertEqual(dialog.colors["a"], [255, 255, 255])
        self.assertEqual(dialog.colors["esc"], [0, 0, 0])
        self.assertIn("color:#ffffff", dialog.buttons["esc"].styleSheet())
        dialog.clear_button.click()
        self.assertFalse(any(b.isChecked() for b in dialog.buttons.values()))
        self.assertIn("1px solid", dialog.buttons["esc"].styleSheet())
        dialog.off_button.click()
        self.assertEqual(dialog.colors["a"], [255, 255, 255])
        self.assertEqual(self.sent, [])

    def test_cancel_color_and_close_never_send_unsent_changes(self):
        dialog = self.open_editor()
        with patch.object(L.QColorDialog, "getColor") as pick:
            dialog.color_button.click()
            pick.assert_not_called()
        dialog.buttons["esc"].click()
        with patch.object(L.QColorDialog, "getColor", return_value=A.QColor()):
            dialog.color_button.click()
        self.assertEqual(dialog.colors["esc"], [1, 2, 3])
        dialog.off_button.click()
        self.w.profile_editor.close()
        self.assertEqual(self.sent, [])
        self.assertEqual(self.STATUS["aura"]["keys"], {"esc": [1, 2, 3]})
        self.assertEqual(dialog.colors["esc"], [1, 2, 3])
        self.w.open_profile_editor()
        self.assertEqual(dialog.colors["esc"], [1, 2, 3])
        self.assertFalse(dialog.dirty)
        self.assertFalse(dialog.buttons["esc"].isChecked())

    def test_turn_off_and_color_without_selection_leave_key_editor_clean(self):
        dialog = self.open_editor()
        dialog.off_button.click()
        with patch.object(L.QColorDialog, "getColor") as pick:
            dialog.color_button.click()
            pick.assert_not_called()
        dialog.set_color([9, 8, 7])
        self.assertFalse(dialog.dirty)
        self.w.status["aura"] = {**self.STATUS["aura"], "keys": {"esc": [4, 5, 6]}}
        self.w.render()
        self.assertEqual(dialog.colors["esc"], [4, 5, 6])
        self.assertEqual(self.sent, [])


    def test_dialog_fits_1366_screen_and_keys_scale_without_overlap(self):
        from PySide6.QtCore import QRect
        screen_type = type(qa.primaryScreen())
        with patch.object(screen_type, "availableGeometry", return_value=QRect(0, 0, 1366, 768)):
            dialog = self.open_editor()
            editor = self.w.profile_editor
            self.assertLessEqual(editor.frameGeometry().width(), 1366)
            self.assertLessEqual(editor.frameGeometry().height(), 768)
            self.assertEqual(editor.width(), A.u(780))
            self.assertEqual(editor.minimumWidth(), editor.maximumWidth())
            self.assertLess(abs(dialog.keyboard.width() - A.u(760)), A.u(60))
            old = dialog.buttons["space"].width()
            editor.resize(1300, 700)
            qa.processEvents()
            self.assertEqual(dialog.buttons["space"].width(), old)
            for key, button in dialog.buttons.items():
                self.assertTrue(dialog.keyboard.rect().contains(button.geometry()), key)
            buttons = list(dialog.buttons.items())
            for i, (key, button) in enumerate(buttons):
                for other, b in buttons[i + 1:]:
                    self.assertFalse(button.geometry().intersects(b.geometry()), (key, other))
            self.assertGreater(dialog.buttons["space"].width(), dialog.buttons["a"].width() * 4)
            self.assertGreater(dialog.buttons["down"].y(), dialog.buttons["up"].y())
            editor.resize(5000, 5000)
            qa.processEvents()
            self.assertLessEqual(editor.frameGeometry().width(), 1366)
            self.assertLessEqual(editor.frameGeometry().height(), 768)


    def test_key_editor_texts_have_all_ten_translations(self):
        import ast
        from boreas.gui import keys
        from boreas.translations import ORDER, _T
        with open(keys.__file__, encoding="utf-8") as f:
            tree = ast.parse(f.read())
        texts = {n.args[0].value for n in ast.walk(tree) if isinstance(n, ast.Call)
                 and getattr(n.func, "id", None) == "_" and isinstance(n.args[0], ast.Constant)}
        texts.add("Per-key colors")
        for text in texts:
            self.assertIn(text, _T)
            self.assertEqual(len(_T[text]), len(ORDER))
            self.assertTrue(all(t.strip() for t in _T[text]))

    def test_toggle_repaints_one_key_and_bulk_selection_paints_once(self):
        from contextlib import ExitStack
        dialog = self.open_editor()
        with ExitStack() as stack:
            paints = {key: stack.enter_context(patch.object(button, "setStyleSheet", wraps=button.setStyleSheet))
                      for key, button in dialog.buttons.items()}
            toggles = stack.enter_context(patch.object(dialog.keyboard, "paint_colors",
                                                      wraps=dialog.keyboard.paint_colors))
            dialog.buttons["esc"].click()
            self.assertEqual(sum(p.call_count for p in paints.values()), 1)
            self.assertEqual(paints["esc"].call_count, 1)
            toggles.assert_not_called()
            for selected in (True, False):
                for paint in paints.values():
                    paint.reset_mock()
                toggles.reset_mock()
                dialog.select_all(selected)
                toggles.assert_called_once_with()
                self.assertEqual(sum(p.call_count for p in paints.values()), len(dialog.buttons))
                self.assertTrue(all(b.isChecked() == selected for b in dialog.buttons.values()))

    def test_turn_off_uses_action_translation(self):
        from boreas.translations import MESSAGES
        dialog = self.open_editor()
        self.assertEqual(dialog.off_button.text(), i18n._("Turn off"))
        self.assertEqual(MESSAGES["Turn off"]["tr"], "Söndür")

    def test_apply_failure_shown_in_dialog_and_success_clears_it(self):
        dialog = self.open_editor()
        self.w.action = A.MainWindow.action.__get__(self.w)
        results = iter((A.DaemonError("invalid key colors"), {}))

        def call(*args, **kw):
            result = next(results)
            if isinstance(result, Exception):
                raise result
            return result

        def run(fn, done):
            try:
                result = fn()
            except Exception as error:
                result = error
            done(result)
        with patch.object(A, "call", side_effect=call), patch.object(A, "run_async", side_effect=run), \
                patch.object(self.w, "refresh") as refresh:
            dialog.apply_button.click()
            self.assertFalse(dialog.error_label.isHidden())
            self.assertEqual(dialog.error_label.text(), i18n.tr_msg("invalid key colors"))
            self.assertEqual(self.w.error, "invalid key colors")
            self.assertTrue(dialog.isVisible())
            dialog.apply_button.click()
            self.assertEqual(dialog.error_label.text(), "")
            self.assertTrue(dialog.error_label.isHidden())
            self.assertEqual(self.w.error, "")
            self.assertEqual(refresh.call_count, 2)

    def test_apply_result_after_dialog_deleted_is_ignored(self):
        from PySide6.QtCore import QCoreApplication, QEvent
        dialog = self.open_editor()
        dialog.deleteLater()
        QCoreApplication.sendPostedEvents(dialog, QEvent.DeferredDelete)
        dialog.show_apply_result(A.DaemonError("invalid key colors"))

class TestKeyControls(CardwireIsolation):
    def setUp(self):
        super().setUp()
        self.jobs = []
        runner = patch.object(A, "run_async", side_effect=lambda fn, cb=None: self.jobs.append((fn, cb)))
        runner.start()
        self.addCleanup(runner.stop)
        with patch.object(A, "QSettings", return_value=FakeSettings()):
            self.w = A.MainWindow()
        self.w.timer.stop()
        self.w.status = {**TestHeldSelection.STATUS, "keys_listening": False,
                         "rog_key": "open", "fan_key": "next_mode", "aura_key": "none"}
        self.w.busy = False
        self.jobs.clear()

    def tearDown(self):
        self.close_window(self.w)

    def close_window(self, window):
        window.timer.stop()
        window.update_timer.stop()
        window.quitting = True
        window.tray.hide()
        window.close()

    def settings_window(self):
        self.w.open_settings()
        return self.w.settings_window

    def test_keys_card_is_in_the_settings_window_and_the_more_row_is_gone(self):
        w = self.w
        w.status.update(aura_layout="strix17", keys_listening=True)
        w.render()
        w.show()
        self.assertFalse(hasattr(w, "kbd_more_button"))
        self.assertFalse(hasattr(w, "more_window"))
        sw = self.settings_window()
        qa.processEvents()
        self.assertTrue(sw.isWindow())
        self.assertIsNone(sw.parent())                       # not hidden with the main window
        self.assertFalse(sw.isModal())
        self.assertEqual(sw.windowTitle(), i18n._("Settings"))
        sw.show_page("keyboard")
        self.assertTrue(all(combo.isVisible() for combo in (sw.rog_key, sw.fan_key, sw.fan_led)))
        self.assertIs(sw.keys_card.window(), sw)
        self.w.open_settings()
        self.assertIs(w.settings_window, sw)                 # reused
        sw.close()
        self.assertFalse(sw.isVisible())

    def test_keys_card_is_hidden_when_no_row_is_available(self):
        w = self.w
        w.show()
        sw = self.settings_window()
        self.assertTrue(sw.keys_card.isHidden())
        w.status["keys_listening"] = True
        w.render()
        self.assertFalse(sw.keys_card.isHidden())
        w.status["keys_listening"] = False
        w.render()
        self.assertTrue(sw.keys_card.isHidden())
        w.status["aura_layout"] = "strix17"
        w.render()
        self.assertFalse(sw.keys_card.isHidden())
        sw.show_page("keyboard")
        self.assertTrue(sw.fan_led.isVisible())
        self.assertFalse(sw.rog_key.isVisible())

    def test_settings_window_follows_status_and_fits_its_rows(self):
        w = self.w
        w.status.update(aura_layout="strix17", keys_listening=True, fan_led="mode", rog_key="open")
        w.show()
        sw = self.settings_window()
        qa.processEvents()
        tall = sw.height()
        w.status = {**w.status, "fan_led": "off", "rog_key": "none"}
        w.render()
        self.assertEqual((sw.fan_led.currentData(), sw.rog_key.currentData()), ("off", "none"))
        w.status = {**w.status, "keys_listening": False}     # only the Fan key color is left
        w.render()
        qa.processEvents()
        self.assertLessEqual(sw.height(), tall)
        self.assertTrue(sw.fan_led_line.isHidden())          # no line above a first row

    def test_key_combos_hidden_without_listener_and_shown_with_listener(self):
        self.w.show()
        sw = self.settings_window()
        self.assertTrue(all(widget.isHidden() for widget in sw.key_rows))
        self.w.status["keys_listening"] = True
        self.w.render()
        sw.show_page("keyboard")
        self.assertTrue(all(widget.isVisible() for widget in sw.key_rows))
        self.assertEqual(sw.rog_key.currentData(), "open")
        self.assertEqual(sw.fan_key.currentData(), "next_mode")
        self.w.status["keys_listening"] = False
        self.w.render()
        self.assertTrue(all(widget.isHidden() for widget in sw.key_rows))

    def test_key_combos_send_all_actions_with_hold(self):
        sent = []
        self.w.action = lambda cmd, **kw: sent.append((cmd, kw))
        # every action available: the service runs all of its own, audio tools and refresh rates are there
        self.w.status.update(keys_listening=True, key_actions=list(S.SERVICE_KEY_ACTIONS))
        self.w.screen_rates = [60, 240]
        everything = ("open", "next_mode", "mic_mute", "speaker_mute", "camera", "touchpad", "overdrive",
                      "refresh_rate", "kbd_brightness", "next_effect", "none")
        with patch.object(S.sessionactions, "audio_available", return_value=True):
            sw = self.settings_window()
        for key, choices in (("rog_key", everything), ("aura_key", everything),
                             ("fan_key", ("next_mode", "none")), ("fan_led", ("mode", "off"))):
            combo = getattr(sw, key)
            self.assertEqual(combo.count(), len(choices))
            for value in choices:
                index = combo.findData(value)
                combo.setCurrentIndex(index)
                combo.activated.emit(index)
                self.assertEqual(sent[-1], ("set_" + key, {"hold": (key, value), "value": value}))

    def test_fan_led_row_follows_layout_independently_of_key_listener(self):
        w = self.w
        w.show()
        w.status["keys_listening"] = True
        sw = self.settings_window()
        self.assertTrue(sw.fan_led_row.isHidden())
        self.assertTrue(sw.fan_led_line.isHidden())
        w.status.update(aura_layout="strix17", keys_listening=False)
        w.render()
        sw.show_page("keyboard")
        self.assertTrue(sw.fan_led_row.isVisible())
        self.assertTrue(sw.fan_led_line.isHidden())          # alone in the card: no line above it
        w.status["keys_listening"] = True
        w.render()
        self.assertTrue(sw.fan_led_line.isVisible())
        w.status["keys_listening"] = False
        w.render()
        self.assertEqual(sw.fan_led.currentData(), "mode")
        self.assertEqual([sw.fan_led.itemText(i) for i in range(sw.fan_led.count())],
                         [i18n._("Follows mode"), i18n._("Off")])
        w.status["aura_layout"] = None
        w.render()
        self.assertTrue(sw.fan_led_row.isHidden())
        self.assertTrue(sw.fan_led_line.isHidden())

    def test_fan_led_selection_is_held_until_fresh_status(self):
        w = self.w
        w.status.update(aura_layout="strix17", fan_led="mode")
        sw = self.settings_window()
        index = sw.fan_led.findData("off")
        sw.fan_led.setCurrentIndex(index)
        sw.fan_led.activated.emit(index)
        w.render()
        self.assertEqual(sw.fan_led.currentData(), "off")
        request, done = self.jobs.pop(0)
        with patch.object(A, "call", return_value={}) as call:
            done(request())
            call.assert_called_once_with("set_fan_led", value="off", timeout=90)
        _, fresh = self.jobs.pop(0)
        fresh({**w.status, "fan_led": "mode"})
        self.assertEqual(sw.fan_led.currentData(), "mode")
        self.assertNotIn("fan_led", w.hold)

    def test_key_combo_choice_is_held_until_fresh_status_after_action(self):
        self.w.status["keys_listening"] = True
        sw = self.settings_window()
        sw.rog_key.setCurrentIndex(sw.rog_key.findData("next_mode"))
        sw.rog_key.activated.emit(sw.rog_key.currentIndex())
        self.w.render()
        self.assertEqual(sw.rog_key.currentData(), "next_mode")
        _, done = self.jobs.pop(0)
        done({})
        _, fresh = self.jobs.pop(0)
        fresh({**self.w.status, "rog_key": "none"})
        self.assertEqual(sw.rog_key.currentData(), "none")
        self.assertNotIn("rog_key", self.w.hold)

    def test_render_updates_key_combos_without_sending_actions(self):
        sw = self.settings_window()
        self.w.status.update(keys_listening=True, rog_key="none", fan_key="none")
        with patch.object(self.w, "action") as action:
            self.w.render()
        action.assert_not_called()
        self.assertEqual(sw.rog_key.currentData(), "none")
        self.assertEqual(sw.fan_key.currentData(), "none")

    def test_waiter_ignores_old_counter_and_queues_show_on_gui_thread(self):
        initialized, waiting, grow = threading.Event(), threading.Event(), threading.Event()
        requests, shown = [], []
        gui_thread = threading.get_ident()

        def fake_call(cmd, **kw):
            requests.append((cmd, kw["since"], kw["timeout"]))
            if len(requests) == 1:
                initialized.set()
                return {"open": 8}  # an old press before the app started
            if len(requests) == 2:
                waiting.set()
                grow.wait(1)
                return {"open": 9}
            kw["_stop"].wait(1)
            return {"open": 9}

        self.w.show_near_tray = lambda: shown.append(threading.get_ident())
        with patch.object(A, "call", side_effect=fake_call):
            self.w.key_waiter.start()
            try:
                self.assertTrue(initialized.wait(1))
                self.assertTrue(waiting.wait(1))
                qa.processEvents()
                self.assertEqual(shown, [])
                grow.set()
                until = time.monotonic() + 1
                while not shown and time.monotonic() < until:
                    qa.processEvents()
                    time.sleep(0.005)
                self.assertEqual(shown, [gui_thread])
                self.assertEqual(requests[:2], [("wait_key", 0, 0), ("wait_key", 8, 25)])
            finally:
                grow.set()
                self.w.key_waiter.stop()
        self.assertFalse(self.w.key_waiter.thread.is_alive())

    def test_waiter_quietly_reconnects_and_resets_service_counter(self):
        waiter = A.KeyWaiter()
        shown, requests = [], []
        waiter.opened.connect(lambda: shown.append(True))
        replies = iter(({"open": 8}, A.DaemonError("service down"), {"open": 0}, {"open": 1}))

        def fake_call(cmd, **kw):
            if len(requests) == 4:
                waiter.stopped.set()
                return {"open": 1}
            requests.append((kw["since"], kw["timeout"]))
            reply = next(replies)
            if isinstance(reply, Exception):
                raise reply
            return reply

        with patch.object(A, "call", side_effect=fake_call), \
                patch.object(waiter.stopped, "wait") as retry:
            waiter.run()
        retry.assert_called_once_with(3)
        self.assertEqual(requests, [(0, 0), (8, 25), (0, 0), (0, 25)])
        self.assertEqual(shown, [True])

    def test_late_open_signal_during_quit_does_not_show_window(self):
        self.w.quitting = True
        with patch.object(self.w, "show_near_tray") as show:
            self.w._key_opened()
        show.assert_not_called()


class TestSettingsWindow(CardwireIsolation):
    """The Settings window: built from a fake status, every command recorded, nothing reaches the service."""

    GPU = {"mode": "standard", "has_eco": True, "has_optimized": True, "has_mux": True, "has_smart": False,
           "pending_reboot": False, "backend": "firmware"}
    FULL = {**TestHeldSelection.STATUS,
            "mode_ac": 1, "mode_battery": 2, "game_mode": None, "game_profile": None, "battery_kbd_profile": None,
            "aura_device": True, "game_rules": True,
            "kbd_profiles": [{"id": "1", "name": "Desk"}, {"id": "7", "name": "Gaming"}], "kbd_profile_active": "1",
            "game_profiles": [{"match": "game.exe", "profile": "7", "mode": 1},
                              {"match": "desk&co.exe", "profile": None, "mode": None}],
            "game_active": {"match": "game.exe", "profile": "7", "mode": 1},
            "gpu": GPU, "gpu_target": "standard",
            "battery": {"capacity": 70, "limit": 80, "status": "Discharging", "power_w": 9.5, "health": 79,
                        "energy_full_wh": 52.34, "energy_design_wh": 66.0, "cycles": 212, "minutes_left": 125,
                        "full_once": False},
            "keys_listening": True, "aura_layout": "strix17", "rog_key": "open", "fan_key": "next_mode",
            "fan_led": "mode"}
    # a service from before the window: none of the new fields
    OLD = {**TestHeldSelection.STATUS, "mode_ac": 0, "mode_battery": 2,
           "game_profiles": [{"match": "game.exe", "profile": "7"}], "game_active": None}

    def setUp(self):
        super().setUp()
        for target, name, value in ((A, "run_async", lambda *a, **k: None),):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        with patch.object(A, "QSettings", lambda *args: FakeSettings()), \
                patch.object(A.QTimer, "singleShot", lambda *args: None):
            self.w = A.MainWindow()
        self.w.timer.stop()
        self.w.update_timer.stop()
        self.w.busy = False
        self.w.status = dict(self.FULL)
        self.sent = []
        self.w.action = lambda cmd, after=None, **kw: self.sent.append((cmd, kw))
        self.w._apply_rate = lambda hz: self.sent.append(("apply_rate", hz))
        self.w.render()
        self.sw = None

    def tearDown(self):
        if self.w.settings_window is not None:
            self.w.settings_window.close()
        self.w.quitting = True
        self.w.tray.hide()
        self.w.close()

    def window(self, status=None):
        if status is not None:
            self.w.status = dict(status)
        self.w.open_settings()
        self.sw = self.w.settings_window
        return self.sw

    @staticmethod
    def pick(combo, data):
        index = next(i for i in range(combo.count()) if combo.itemData(i) == data)
        combo.setCurrentIndex(index)
        combo.activated.emit(index)

    @staticmethod
    def items(combo):
        return [(combo.itemText(i), combo.itemData(i)) for i in range(combo.count())]

    # ---- building ----

    def test_builds_from_a_full_status(self):
        sw = self.window()
        self.assertEqual(sw.windowTitle(), i18n._("Settings"))
        self.assertTrue(sw.isWindow() and not sw.isModal() and sw.objectName() == "root")
        self.assertEqual(sw.game_now.text(), i18n._("now: {game}").format(game="game.exe"))
        self.assertEqual((sw.mode_ac.currentData(), sw.mode_battery.currentData(), sw.mode_game.currentData()),
                         (1, 2, None))
        self.assertEqual(self.items(sw.mode_game)[0], (i18n._("Unchanged"), None))
        self.assertEqual([t for t, _d in self.items(sw.mode_ac)],
                         [i18n._("Sessiz") if False else i18n.mode_name(m) for m in self.FULL["modes"]])
        for combo in (sw.gpu_ac, sw.gpu_battery, sw.kbd_ac, sw.kbd_battery, sw.kbd_game):
            self.assertTrue(combo.isVisible(), combo)
        self.assertEqual(sw.kbd_ac.currentData(), "1")
        self.assertEqual(self.items(sw.kbd_ac)[0], (i18n._("Default"), None))
        self.assertEqual(self.items(sw.kbd_battery)[0], (i18n._("Unchanged"), None))
        self.assertTrue(on_page(sw, sw.charge_card) and on_page(sw, sw.keys_card))
        self.assertEqual(self.sent, [])

    def test_the_column_in_effect_is_marked_and_named_with_the_running_mode(self):
        """The matrix says which column applies right now and the mode it gives."""
        modes = {m["id"]: i18n.mode_name(m) for m in self.FULL["modes"]}
        mode_id = self.FULL["mode"]
        sw = self.window()  # a bound game runs: In game decides
        self.assertEqual([sw.matrix_heads[c].objectName() for c in (1, 2, 3)], ["dim", "dim", ""])
        self.assertEqual(sw.matrix_now.text(), i18n._("In effect now: {what}").format(
            what=f'{i18n._("In game")} (game.exe) · {i18n._("Mode")}: {modes[mode_id]}'))
        self.assertFalse(sw.matrix_now.isHidden())
        for ac, column, where in ((True, 1, "Plugged in"), (False, 2, "On battery")):
            self.w.status.update(game_active=None, ac=ac)
            self.w.render()
            self.assertEqual([sw.matrix_heads[c].objectName() == "" for c in (1, 2, 3)],
                             [c == column for c in (1, 2, 3)])
            self.assertEqual(sw.matrix_now.text(), i18n._("In effect now: {what}").format(
                what=f'{i18n._(where)} · {i18n._("Mode")}: {modes[mode_id]}'))
        del self.w.status["ac"]  # no power source in the status: nothing is claimed
        sw.render()
        self.assertTrue(sw.matrix_now.isHidden())
        self.assertEqual({sw.matrix_heads[c].objectName() for c in (1, 2, 3)}, {"dim"})

    def test_builds_from_an_old_status_and_hides_what_it_cannot_show(self):
        sw = self.window(self.OLD)
        self.assertTrue(sw.game_now.isHidden())
        # no game_mode: the service has no set_source_mode either, so the whole Mode row is hidden
        self.assertTrue(sw.mode_ac.isHidden() and sw.mode_battery.isHidden() and sw.mode_game.isHidden())
        for row in ("mode", "gpu", "screen", "kbd"):
            self.assertTrue(sw.matrix_labels[row].isHidden(), row)
        self.assertTrue(sw.charge_card.isHidden())
        self.assertTrue(sw.keys_card.isHidden())
        self.assertEqual([c.property("match") for c in sw._chips()], ["game.exe"])
        self.assertEqual(self.sent, [])

    def test_without_any_status_no_hardware_card_shows(self):
        sw = self.window({})                                  # the service is not reachable yet
        qa.processEvents()
        for card in (sw.system_card, sw.kbd_light_card, sw.charge_card, sw.keys_card, sw.devices_card):
            self.assertTrue(card.isHidden(), card)
        self.assertTrue(sw.tray_gpu_row.isHidden())
        sw.set_light_states()                                 # no zones known: nothing to send
        self.assertEqual(self.sent, [])
        self.w.status = dict(self.FULL)
        self.w.render()
        self.assertFalse(sw.charge_card.isHidden())           # the first status brings them back
        self.assertFalse(sw.keys_card.isHidden())

    def test_old_status_disables_game_binding_with_modes_and_hides_the_charge_button(self):
        old = {**self.OLD, "battery": {"capacity": 50, "limit": 80}}
        sw = self.window(old)
        self.assertFalse(sw.add_game_button.isEnabled())
        mode_menu, kbd_menu, _remove = sw._chips()[0].menu().actions()
        self.assertFalse(mode_menu.menu().isEnabled())
        self.assertTrue(kbd_menu.menu().isEnabled())
        self.assertFalse(on_page(sw, sw.charge_card))  # nothing to show: no empty card
        self.assertTrue(sw.charge_once.isHidden())               # no full_once in battery: no such command
        self.w.status = dict(self.FULL)
        self.w.render()
        self.assertTrue(sw.add_game_button.isEnabled())
        self.assertTrue(on_page(sw, sw.charge_once))
        self.assertTrue(sw._chips()[0].menu().actions()[0].menu().isEnabled())
        self.assertEqual(self.sent, [])

    def test_old_service_with_a_keyboard_and_a_limit_shows_only_what_it_knows(self):
        old = {**self.OLD, "aura_device": True, "kbd_profiles": self.FULL["kbd_profiles"],
               "kbd_profile_active": None, "battery": {"capacity": 50, "limit": 80}}
        sw = self.window(old)
        self.assertTrue(sw.kbd_ac.isVisible())
        self.assertTrue(sw.kbd_battery.isHidden() and sw.kbd_game.isHidden())
        self.assertFalse(on_page(sw, sw.charge_card))  # nothing to show: no empty card
        self.assertEqual(sw.health.text(), "")
        self.assertTrue(sw.charge_detail.isHidden() and sw.charge_note.isHidden())
        self.assertEqual(sw.charge_once.text(), i18n._("Charge to 100% once"))

    def test_window_fits_the_screen_and_scrolls_the_rest(self):
        class Screen:
            def __init__(self, height):
                self.height = height

            def availableGeometry(self):
                return QRect(0, 0, 2560, self.height)

        sw = self.window()
        qa.processEvents()
        from PySide6.QtWidgets import QScrollArea
        # each page scrolls on its own; nothing else in the window does
        self.assertEqual(set(sw.findChildren(QScrollArea)), {scroll for scroll, _content in sw.pages.values()})
        tall = Screen(4000)                                   # plenty of room: the tallest tab shows whole
        with patch.object(sw, "screen", lambda: tall):
            sw.fit()
            self.assertGreaterEqual(sw.width(), A.u(550))
            before = sw.size()
            self.w.status["game_profiles"] = [{"match": f"game-number-{i}.exe", "profile": None, "mode": None}
                                              for i in range(40)]
            self.w.render()
            qa.processEvents()
            sw.fit()
            self.assertEqual(sw.width(), before.width())      # more chips do not widen the window
            self.assertGreater(sw.height(), before.height())  # the window grows toward the tallest tab
            sw.show_page("automation")
            qa.processEvents()
            scroll, content = sw.pages["automation"]
            self.assertEqual(scroll.verticalScrollBar().maximum(), 0)     # and the tab shows without scrolling
            bottom = sw.games_card.mapTo(scroll.viewport(), sw.games_card.rect().bottomLeft())
            self.assertLessEqual(bottom.y(), scroll.viewport().height())
        low = Screen(500)                                     # a short screen
        with patch.object(sw, "screen", lambda: low):
            sw.fit()
            qa.processEvents()
            self.assertLessEqual(sw.height(), 450)            # never taller than 90 % of the screen
            for key, (scroll, content) in sw.pages.items():
                if key not in sw.visible_pages():
                    continue
                sw.show_page(key)
                qa.processEvents()
                # nothing is cut off at the side: every page's content fits the width of its scroll area
                self.assertGreaterEqual(scroll.viewport().width(), content.layout().minimumSize().width(), key)
            scroll, content = sw.pages["automation"]
            sw.show_page("automation")
            qa.processEvents()
            bar = scroll.verticalScrollBar()
            self.assertGreater(bar.maximum(), 0)              # the lower cards are reachable by scrolling
            bar.setValue(bar.maximum())
            qa.processEvents()
            bottom = sw.games_card.mapTo(scroll.viewport(), sw.games_card.rect().bottomLeft())
            self.assertLessEqual(bottom.y(), scroll.viewport().height())

    # ---- the grid ----

    def test_mode_cells_send_the_right_commands(self):
        sw = self.window()
        self.pick(sw.mode_ac, 2)
        self.pick(sw.mode_battery, 0)
        self.pick(sw.mode_game, 1)
        self.pick(sw.mode_game, None)
        self.assertEqual(self.sent, [
            ("set_source_mode", {"hold": ("mode_ac", 2), "source": "ac", "mode": 2}),
            ("set_source_mode", {"hold": ("mode_battery", 0), "source": "battery", "mode": 0}),
            ("set_game_defaults", {"hold": ("game_mode", 1), "mode": 1, "profile": None}),
            ("set_game_defaults", {"hold": ("game_mode", None), "mode": None, "profile": None})])

    def test_keyboard_cells_send_the_right_commands(self):
        self.w.status.update(game_mode=2, game_profile="7", battery_kbd_profile="1")
        sw = self.window()
        self.assertEqual((sw.kbd_battery.currentData(), sw.kbd_game.currentData()), ("1", "7"))
        self.pick(sw.kbd_ac, "7")
        self.pick(sw.kbd_battery, None)
        self.pick(sw.kbd_game, "1")
        self.assertEqual(self.sent, [
            ("kbd_profile_apply", {"id": "7", "hold": ("kbd_profile", "7")}),
            ("set_battery_kbd_profile", {"hold": ("battery_kbd_profile", None), "profile": None}),
            ("set_game_defaults", {"hold": ("game_profile", "1"), "mode": 2, "profile": "1"})])

    def test_rendering_from_status_sends_nothing_and_follows_it(self):
        sw = self.window()
        with patch.object(self.w, "action") as action, patch.object(self.w, "set_gpu") as set_gpu:
            for change in ({"mode_ac": 0}, {"mode_battery": 1, "game_mode": 2}, {"battery_kbd_profile": "7"},
                           {"game_profile": "1"}, {"modes": self.FULL["modes"][:2], "mode_ac": 2, "mode_battery": 0}):
                self.w.status = {**self.w.status, **change}
                self.w.render()
        action.assert_not_called()
        set_gpu.assert_not_called()
        self.assertEqual(self.sent, [])
        self.assertEqual(sw.mode_ac.currentData(), 2)
        self.assertEqual(sw.mode_battery.currentData(), 0)
        self.assertEqual(sw.kbd_battery.currentData(), "7")
        self.assertEqual(sw.kbd_game.currentData(), "1")
        self.assertEqual(sw.mode_ac.count(), 2)

    def test_a_choice_in_flight_is_not_overwritten_by_a_stale_status(self):
        w = self.w
        w.action = A.MainWindow.action.__get__(w)
        jobs = []
        with patch.object(A, "run_async", lambda fn, cb=None: jobs.append((fn, cb))):
            sw = self.window()
            self.pick(sw.mode_ac, 2)
            w.render()                                          # a status from before the click
            self.assertEqual(sw.mode_ac.currentData(), 2)
            with patch.object(A, "call", return_value={}) as call:
                jobs.pop(0)[1](jobs[0][0]() if False else {})
            _, fresh = jobs.pop(0)
            fresh({**self.FULL, "mode_ac": 0})
        self.assertEqual(sw.mode_ac.currentData(), 0)
        self.assertNotIn("mode_ac", w.hold)

    # ---- graphics card ----

    def gpu_status(self, mode, **extra):
        return {**self.FULL, "gpu": {**self.GPU, "mode": mode, **extra}, "gpu_target": mode}

    def test_graphics_cells_show_the_mode_as_two_choices(self):
        for mode, pair in (("standard", ("standard", "standard")), ("optimized", ("standard", "eco")),
                           ("eco", ("eco", "eco"))):
            with self.subTest(mode=mode):
                sw = self.window(self.gpu_status(mode))
                self.w.render()
                self.assertEqual((sw.gpu_ac.currentData(), sw.gpu_battery.currentData()), pair)
                self.assertEqual(self.items(sw.gpu_ac), [(i18n._("Standard"), "standard"), (i18n._("Eco"), "eco")])
                self.assertTrue(sw.gpu_ac.isEnabled() and sw.gpu_battery.isEnabled())
        self.assertEqual(self.sent, [])

    def test_graphics_choices_map_back_onto_the_modes_and_pair_up(self):
        sw = self.window()
        cases = (("standard", "ac", "eco", "eco", ("eco", "eco")),            # Eco plugged in drags battery along
                 ("standard", "battery", "eco", "optimized", ("standard", "eco")),
                 ("optimized", "ac", "eco", "eco", ("eco", "eco")),
                 ("optimized", "battery", "standard", "standard", ("standard", "standard")),
                 ("eco", "battery", "standard", "standard", ("standard", "standard")),  # drags plugged in along
                 ("eco", "ac", "standard", "optimized", ("standard", "eco")))
        for start, source, value, expected, pair in cases:
            with self.subTest(start=start, source=source, value=value):
                self.w.status = self.gpu_status(start)
                self.w.hold.clear()
                self.w.render()
                self.sent.clear()
                self.pick(sw.gpu_ac if source == "ac" else sw.gpu_battery, value)
                self.assertEqual(self.sent, [("set_gpu", {"hold": ("gpu", expected), "target": expected})])
                self.assertEqual((sw.gpu_ac.currentData(), sw.gpu_battery.currentData()), pair)
                self.w.hold.clear()

    def test_without_optimized_the_two_graphics_cells_move_together(self):
        sw = self.window(self.gpu_status("standard", has_optimized=False))
        self.pick(sw.gpu_battery, "eco")
        self.assertEqual(self.sent[-1], ("set_gpu", {"hold": ("gpu", "eco"), "target": "eco"}))
        self.assertEqual((sw.gpu_ac.currentData(), sw.gpu_battery.currentData()), ("eco", "eco"))
        self.w.hold.clear()
        self.w.status = self.gpu_status("eco", has_optimized=False)
        self.w.render()
        self.pick(sw.gpu_ac, "standard")
        self.assertEqual(self.sent[-1], ("set_gpu", {"hold": ("gpu", "standard"), "target": "standard"}))
        self.assertEqual((sw.gpu_ac.currentData(), sw.gpu_battery.currentData()), ("standard", "standard"))

    def test_graphics_choice_goes_through_the_main_window_method_with_its_confirmations(self):
        sw = self.window()
        with patch.object(self.w, "set_gpu") as set_gpu:
            self.pick(sw.gpu_battery, "eco")
        set_gpu.assert_called_once_with("optimized")

    def test_ultimate_disables_both_graphics_cells(self):
        sw = self.window(self.gpu_status("ultimate"))
        for combo in (sw.gpu_ac, sw.gpu_battery):
            self.assertFalse(combo.isEnabled())
            self.assertEqual(self.items(combo), [(i18n._("Ultimate"), "ultimate")])
        self.assertEqual(self.sent, [])
        self.w.status = self.gpu_status("standard")
        self.w.render()
        self.assertTrue(sw.gpu_ac.isEnabled())

    def test_graphics_row_needs_a_gpu_with_an_eco_mode(self):
        sw = self.window({**self.FULL, "gpu": None})
        self.assertTrue(sw.matrix_labels["gpu"].isHidden())
        self.w.status = self.gpu_status("standard", has_eco=False)
        self.w.render()
        self.assertTrue(sw.matrix_labels["gpu"].isHidden())

    # ---- refresh rate ----

    def screen(self, **stored):
        self.w.settings = FakeSettings(**stored)
        self.w.screen_rates = [60, 165]
        self.w.screen_current = 165

    def test_refresh_rate_migrates_once_from_the_old_keys(self):
        # only the old automatic setting is a choice; screen_rate was just the last rate read from the display
        for old, expected in (({"screen_auto": True}, (165, 60)), ({"screen_rate": 120}, (None, None)),
                              ({"screen_auto": False, "screen_rate": 60}, (None, None)), ({}, (None, None))):
            with self.subTest(old=old):
                self.screen(**old)
                self.assertEqual(self.w.stored_screen_rates(), expected)
                if expected[0] is not None:
                    self.assertEqual((self.w.settings.values["screen_rate_ac"],
                                      self.w.settings.values["screen_rate_battery"]), expected)
                else:
                    self.assertNotIn("screen_rate_ac", self.w.settings.values)
        self.screen(screen_auto=True, screen_rate_ac=120, screen_rate_battery=60)   # new keys win
        self.assertEqual(self.w.stored_screen_rates(), (120, 60))

    def test_an_old_screen_rate_alone_never_causes_an_apply(self):
        self.screen(screen_rate=120)
        self.w.last_ac = None
        self.w.status = {**self.FULL, "ac": True}
        self.w.render()                                        # first status, also the start
        self.w._auto_screen(True)
        self.w.status = {**self.FULL, "ac": False}
        self.w.render()                                        # the charger changed
        self.w.status = {**self.FULL, "ac": True}
        self.w.render()
        self.assertEqual([x for x in self.sent if x[0] == "apply_rate"], [])
        self.assertNotIn("screen_rate_ac", self.w.settings.values)
        self.assertNotIn("screen_rate_battery", self.w.settings.values)
        self.w.set_screen_rate("ac", 60)                       # a choice in Settings applies as before
        self.assertEqual(self.sent[-1], ("apply_rate", 60))

    def test_the_window_is_drawn_once_per_status(self):
        sw = self.window()
        for rates in ([], [60, 165]):
            self.w.screen_rates = rates
            with patch.object(sw, "render", wraps=sw.render) as render:
                self.w.render()
            self.assertEqual(render.call_count, 1, rates)

    def test_refresh_rate_cells_store_one_source_each(self):
        self.screen(screen_rate_ac=165, screen_rate_battery=60)
        sw = self.window()
        self.assertEqual(self.items(sw.screen_ac), [("60 Hz", 60), ("165 Hz", 165)])
        self.assertEqual((sw.screen_ac.currentData(), sw.screen_battery.currentData()), (165, 60))
        self.assertTrue(sw.cells[("screen", 3)][0].isHidden())
        self.pick(sw.screen_battery, 165)
        self.assertEqual(self.w.settings.values["screen_rate_battery"], 165)
        self.assertEqual(self.w.settings.values["screen_rate_ac"], 165)
        self.assertEqual(self.sent, [])                      # on AC: the battery rate is not applied now
        self.pick(sw.screen_ac, 60)
        self.assertEqual(self.w.settings.values["screen_rate_ac"], 60)
        self.assertEqual(self.sent, [("apply_rate", 60)])    # the source in use is applied at once

    def test_refresh_rate_row_needs_the_display_rates(self):
        sw = self.window()
        self.assertTrue(sw.matrix_labels["screen"].isHidden())
        self.screen()
        self.w.render()
        self.assertFalse(sw.matrix_labels["screen"].isHidden())
        self.assertEqual(sw.screen_ac.currentData(), 165)     # nothing stored yet: the rate in use

    def test_main_window_applies_the_matching_rate_when_the_source_changes(self):
        self.screen(screen_rate_ac=165, screen_rate_battery=60)
        self.w.last_ac = None
        self.w.status = {**self.FULL, "ac": True}
        self.w.render()                                        # first status, also the start
        self.w.status = {**self.FULL, "ac": False}
        self.w.render()
        self.w.status = {**self.FULL, "ac": False}
        self.w.render()                                        # same source: nothing new
        self.w.status = {**self.FULL, "ac": True}
        self.w.render()
        self.assertEqual([x for x in self.sent if x[0] == "apply_rate"],
                         [("apply_rate", 165), ("apply_rate", 60), ("apply_rate", 165)])

    def test_main_page_refresh_control_sits_on_the_same_two_keys(self):
        self.screen()
        self.w._screen_read({"name": "eDP-1", "current": 165, "rates": {60: 1, 165: 2}})
        checked = lambda: [b.property("key") for b in self.w.screen_group.buttons() if b.isChecked()]  # noqa: E731
        self.assertEqual(checked(), [165])                    # nothing stored: the rate in use
        self.w.set_screen("auto")
        self.assertEqual((self.w.settings.values["screen_rate_ac"], self.w.settings.values["screen_rate_battery"]),
                         (165, 60))
        self.assertEqual(checked(), ["auto"])
        self.w.set_screen(60)
        self.assertEqual((self.w.settings.values["screen_rate_ac"], self.w.settings.values["screen_rate_battery"]),
                         (60, 60))
        self.assertNotIn("auto", checked())
        self.w.settings.setValue("screen_rate_ac", 165)       # chosen in the Settings window: differs, so Auto
        self.w._render_screen()
        self.assertEqual(checked(), ["auto"])

    def test_overdrive_follows_the_source_only_for_different_rates(self):
        self.screen(screen_rate_ac=165, screen_rate_battery=60)
        self.w.status = {**self.FULL, "attrs": {"panel_overdrive": {"current": 1}}}
        self.w._auto_screen(False)
        self.assertIn(("set_overdrive", {"value": 0}), self.sent)
        self.sent.clear()
        self.screen(screen_rate_ac=60, screen_rate_battery=60)
        self.w._auto_screen(False)
        self.assertEqual(self.sent, [("apply_rate", 60)])

    # ---- games ----

    def test_one_chip_per_game_and_the_running_one_is_marked(self):
        sw = self.window()
        chips = sw._chips()
        self.assertEqual([c.property("match") for c in chips], ["game.exe", "desk&co.exe"])
        self.assertEqual([c.isChecked() for c in chips], [True, False])
        self.assertEqual(chips[1].text(), "desk&&co.exe")      # an & is shown, not read as a shortcut
        self.assertTrue(all(c.objectName() == "btn" for c in chips))
        self.assertEqual(sw.add_game_button.text(), i18n._("Add game..."))
        self.assertIs(sw.chip_flow.itemAt(sw.chip_flow.count() - 1).widget(), sw.add_game_button)
        chips[1].click()                                       # opens the menu, never toggles the mark
        self.assertEqual([c.isChecked() for c in sw._chips()], [True, False])
        self.w.status["game_active"] = {"match": "desk&co.exe", "profile": None, "mode": None}
        self.w.render()
        self.assertEqual([c.isChecked() for c in sw._chips()], [False, True])
        self.assertEqual(sw.game_now.text(), i18n._("now: {game}").format(game="desk&co.exe"))
        self.w.status["game_active"] = None
        self.w.render()
        self.assertEqual([c.isChecked() for c in sw._chips()], [False, False])
        self.assertEqual(self.sent, [])

    def test_chip_menu_has_both_submenus_and_remove(self):
        sw = self.window()
        menu = sw._chips()[0].menu()
        mode_menu, kbd_menu, remove = menu.actions()
        self.assertEqual((mode_menu.text(), kbd_menu.text(), remove.text()),
                         (i18n._("Mode while playing"), i18n._("Keyboard lighting"), i18n._("Remove")))
        self.assertEqual([(a.text(), a.isChecked()) for a in mode_menu.menu().actions()],
                         [(i18n._("Default"), False)] + [(i18n.mode_name(m), m["id"] == 1) for m in self.FULL["modes"]])
        self.assertEqual([(a.text(), a.isChecked()) for a in kbd_menu.menu().actions()],
                         [(i18n._("Default"), False), ("Desk", False), ("Gaming", True)])

    def test_chip_menu_actions_send_bind_with_both_fields_and_unbind(self):
        sw = self.window()
        menu = sw._chips()[0].menu()                          # game.exe: profile 7, mode 1
        mode_menu, kbd_menu, remove = menu.actions()
        mode_menu.menu().actions()[1].trigger()               # Silent (id 2)
        kbd_menu.menu().actions()[0].trigger()                # Default
        mode_menu.menu().actions()[0].trigger()               # Default
        remove.trigger()
        self.assertEqual(self.sent, [
            ("game_bind", {"match": "game.exe", "profile": "7", "mode": 2}),
            ("game_bind", {"match": "game.exe", "profile": None, "mode": 1}),
            ("game_bind", {"match": "game.exe", "profile": "7", "mode": None}),
            ("game_unbind", {"match": "game.exe"})])

    def test_adding_a_game_with_another_spelling_keeps_the_existing_binding(self):
        sw = self.window()
        self.assertEqual(self.w.status["game_profiles"][0], {"match": "game.exe", "profile": "7", "mode": 1})
        for path in ("/opt/Game.EXE", r"C:\Games\GAME.exe"):
            with self.subTest(path=path), patch.object(S.QFileDialog, "getOpenFileName", return_value=(path, "")):
                sw.add_executable_action.trigger()
            self.assertEqual(self.sent[-1], ("game_bind", {"match": "game.exe", "profile": "7", "mode": 1}))

    # ---- game rules: any game, Steam game, program path ----

    def test_game_rule_actions_in_the_add_menu(self):
        sw = self.window()
        actions = sw.add_game_menu.actions()
        self.assertEqual([a.text() for a in actions],
                         [i18n._("Pick running game..."), i18n._("Any game"), i18n._("Steam game..."),
                          i18n._("Program path..."), i18n._("Add executable...")])
        self.assertEqual(sw.add_any_action.toolTip(), i18n._("Any game started by Steam, Heroic or Lutris"))
        self.assertTrue(sw.add_any_action.isEnabled())

    def test_add_any_sends_the_reserved_match_and_is_off_once_listed(self):
        sw = self.window()
        sw.add_any_action.trigger()
        self.assertEqual(self.sent, [("game_bind", {"match": "@any", "profile": None, "mode": None})])
        self.w.status["game_profiles"] = [{"match": "@any", "profile": None, "mode": 2}]
        self.w.render()
        self.assertFalse(sw.add_any_action.isEnabled())
        chip = sw._chips()[0]
        self.assertEqual(chip.property("match"), "@any")
        self.assertEqual(chip.text(), i18n._("Any game"))
        self.assertEqual(chip.toolTip(), i18n._("Any game started by Steam, Heroic or Lutris"))
        self.w.status["game_active"] = {"match": "@any", "profile": None, "mode": 2}
        self.w.render()
        self.assertEqual(sw.game_now.text(), i18n._("now: {game}").format(game=i18n._("Any game")))
        self.w.status["game_profiles"] = []
        self.w.render()
        self.assertTrue(sw.add_any_action.isEnabled())

    def test_add_steam_lists_installed_games_and_sends_the_app_id(self):
        sw = self.window()
        found = [("Counter-Strike 2", "730"), ("Dota 2", "570")]
        with patch.object(S.steam, "installed", return_value=[(a, n) for n, a in found]), \
                patch.object(S, "run_async", lambda fn, cb: cb(fn())), \
                patch.object(S.QInputDialog, "getItem", return_value=("Dota 2 (570)", True)) as choose:
            sw.add_steam_action.trigger()
        choose.assert_called_once_with(sw, i18n._("Steam game..."), i18n._("Games"),
                                       ["Counter-Strike 2 (730)", "Dota 2 (570)"], 0, False)
        self.assertEqual(self.sent, [("game_bind", {"match": "@steam:570", "profile": None, "mode": None})])
        self.assertTrue(sw.add_steam_action.isEnabled())
        self.w.status["game_profiles"] = [{"match": "@steam:570", "profile": None, "mode": None}]
        self.w.render()
        self.assertEqual(sw._chips()[0].text(), "Steam: Dota 2")

    def test_add_steam_with_no_games_shows_a_message_and_cancel_sends_nothing(self):
        sw = self.window()
        with patch.object(S.steam, "installed", return_value=[]), \
                patch.object(S, "run_async", lambda fn, cb: cb(fn())), \
                patch.object(S.QMessageBox, "information") as info, \
                patch.object(S.QInputDialog, "getItem") as choose:
            sw.add_steam()
        self.assertEqual(info.call_args.args[2], i18n._("No Steam games found."))
        choose.assert_not_called()
        with patch.object(S.steam, "installed", return_value=[("730", "CS2")]), \
                patch.object(S, "run_async", lambda fn, cb: cb(fn())), \
                patch.object(S.QInputDialog, "getItem", return_value=("", False)):
            sw.add_steam()
        self.assertEqual(self.sent, [])

    def test_steam_chip_without_a_known_name_and_names_load_later(self):
        callbacks = []
        status = dict(self.FULL, game_profiles=[{"match": "@steam:730", "profile": None, "mode": None}],
                      game_active=None)
        with patch.object(S, "run_async", lambda fn, cb: callbacks.append((fn, cb))):
            sw = self.window(status)
            self.assertEqual(sw._chips()[0].text(), i18n._("Steam game {id}").format(id="730"))
            self.w.render()
        self.assertEqual(len(callbacks), 1)                  # the library is read once
        self.assertIs(callbacks[0][0], S.steam.names)
        callbacks[0][1]({"730": "Counter-Strike 2"})
        self.assertEqual(sw._chips()[0].text(), "Steam: Counter-Strike 2")
        self.assertEqual(sw._chips()[0].property("match"), "@steam:730")

    def test_add_path_sends_the_real_path_of_a_program(self):
        sw = self.window()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        program = os.path.join(tmp.name, "Game")
        with open(program, "wb") as f:
            f.write(b"\x7fELF\x02\x01")
        link = os.path.join(tmp.name, "link")
        os.symlink(program, link)
        with patch.object(S.QFileDialog, "getOpenFileName", return_value=(link, "")):
            sw.add_path_action.trigger()
        real = os.path.realpath(program)
        self.assertEqual(self.sent, [("game_bind", {"match": "@path:" + real, "profile": None, "mode": None})])
        self.w.status["game_profiles"] = [{"match": "@path:" + real, "profile": None, "mode": None}]
        self.w.render()
        self.assertEqual((sw._chips()[0].text(), sw._chips()[0].toolTip()), ("Game", real))

    def test_add_path_refuses_a_script_and_binds_a_windows_exe_by_name(self):
        sw = self.window()
        self.w.status["game_profiles"] = []
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        script = os.path.join(tmp.name, "start.sh")
        with open(script, "w") as f:
            f.write("#!/bin/sh\nexec game\n")
        with patch.object(S.QFileDialog, "getOpenFileName", return_value=(script, "")), \
                patch.object(S.QMessageBox, "warning") as warning:
            sw.add_path()
        self.assertEqual(warning.call_args.args[2], i18n._("Pick a program file, not a script."))
        self.assertEqual(self.sent, [])
        with patch.object(S.QFileDialog, "getOpenFileName", return_value=(os.path.join(tmp.name, "X.EXE"), "")):
            sw.add_path()
        self.assertEqual(self.sent, [("game_bind", {"match": "x.exe", "profile": None, "mode": None})])
        with patch.object(S.QFileDialog, "getOpenFileName", return_value=("", "")):
            sw.add_path()
        self.assertEqual(len(self.sent), 1)

    def test_add_path_sends_an_appimage_to_pick_running_game(self):
        sw = self.window()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name, data in (("Game", b"\x7fELF\x02\x01\x01\x00AI\x02"), ("Other.AppImage", b"\x7fELF\x02\x01")):
            program = os.path.join(tmp.name, name)
            with open(program, "wb") as f:
                f.write(data)
            with self.subTest(name=name), patch.object(S.QFileDialog, "getOpenFileName", return_value=(program, "")), \
                    patch.object(S.QMessageBox, "information") as info:
                sw.add_path()
            self.assertEqual(info.call_args.args[2], i18n._("Start the AppImage, then pick it with {action}")
                             .format(action=i18n._("Pick running game...")))
        self.assertEqual(self.sent, [])

    def test_rule_actions_are_off_with_a_service_from_before_the_rules(self):
        status = {key: value for key, value in self.FULL.items() if key != "game_rules"}
        sw = self.window(status)
        self.assertTrue(sw.add_game_button.isEnabled())
        self.assertTrue(sw.add_executable_action.isEnabled())
        self.assertTrue(sw.pick_running_action.isEnabled())
        for action in (sw.add_any_action, sw.add_steam_action, sw.add_path_action):
            self.assertFalse(action.isEnabled())
        self.w.status["game_rules"] = True
        self.w.render()
        for action in (sw.add_any_action, sw.add_steam_action, sw.add_path_action):
            self.assertTrue(action.isEnabled())

    # ---- charge ----

    def test_charge_card_texts(self):
        sw = self.window()
        self.assertEqual(sw.health.text(), i18n._("Health {n}%").format(n=79))
        self.assertEqual(sw.charge_detail.text(), i18n._("{full} of {design} Wh").format(full="52.3", design="66.0")
                         + " · " + i18n._("{n} cycles").format(n=212))
        self.assertEqual(sw.charge_once.text(), i18n._("Charge to 100% once"))
        self.assertTrue(sw.charge_note.isHidden())
        battery = {**self.FULL["battery"], "health": None, "cycles": None}
        self.w.status = {**self.FULL, "battery": battery}
        self.w.render()
        self.assertEqual(sw.health.text(), "")
        self.assertEqual(sw.charge_detail.text(), i18n._("{full} of {design} Wh").format(full="52.3", design="66.0"))
        self.w.status = {**self.FULL, "battery": {**battery, "energy_full_wh": None}}
        self.w.render()
        self.assertTrue(sw.charge_detail.isHidden())
        self.w.status = {**self.FULL, "battery": {**battery, "cycles": 3, "energy_design_wh": None}}
        self.w.render()
        self.assertEqual(sw.charge_detail.text(), i18n._("{n} cycles").format(n=3))

    def test_charge_button_toggles_between_the_two_commands(self):
        sw = self.window()
        sw.charge_once.click()
        self.assertEqual(self.sent[-1], ("charge_full_once", {"hold": ("full_once", True), "on": True}))
        self.w.hold.clear()
        self.w.status = {**self.FULL, "battery": {**self.FULL["battery"], "full_once": True}}
        self.w.render()
        self.assertEqual(sw.charge_once.text(), i18n._("Cancel"))
        self.assertFalse(sw.charge_note.isHidden())
        self.assertEqual(sw.charge_note.text(), i18n._("Charging to 100% once"))
        sw.charge_once.click()
        self.assertEqual(self.sent[-1], ("charge_full_once", {"hold": ("full_once", False), "on": False}))
        self.assertEqual(len(self.sent), 2)

    def test_charge_button_is_off_on_battery_unless_it_is_already_running(self):
        sw = self.window()
        self.assertTrue(sw.charge_once.isEnabled())              # plugged in
        self.w.status = {**self.FULL, "ac": False}
        self.w.render()
        self.assertFalse(sw.charge_once.isEnabled())
        self.assertEqual(sw.charge_once.text(), i18n._("Charge to 100% once"))
        self.w.status = {**self.FULL, "ac": False, "battery": {**self.FULL["battery"], "full_once": True}}
        self.w.render()
        self.assertTrue(sw.charge_once.isEnabled())              # Cancel stays available
        self.assertEqual(sw.charge_once.text(), i18n._("Cancel"))
        self.w.status = {**self.FULL, "ac": True}
        self.w.render()
        self.assertTrue(sw.charge_once.isEnabled())

    def test_charge_card_is_hidden_without_a_charge_limit(self):
        sw = self.window()
        self.w.status = {**self.FULL, "battery": {"capacity": 70}}
        self.w.render()
        self.assertTrue(sw.charge_card.isHidden())
        self.w.status = {**self.FULL, "battery": {}}
        self.w.render()
        self.assertTrue(sw.charge_card.isHidden())

    def test_main_window_battery_line(self):
        battery = {"capacity": 70, "status": "Discharging", "power_w": 9.5}
        for extra, expected in (({}, "70% · " + i18n._("discharging") + " · 9.5 W"),
                                ({"minutes_left": 125}, "70% · " + i18n._("discharging") + " · 9.5 W · "
                                 + i18n._("{h} h {m} min left").format(h=2, m=5)),
                                ({"minutes_left": 40}, "70% · " + i18n._("discharging") + " · 9.5 W · "
                                 + i18n._("{m} min left").format(m=40)),
                                ({"minutes_left": None, "full_once": True},
                                 "70% · " + i18n._("Charging to 100% once") + " · 9.5 W")):
            with self.subTest(extra=extra):
                self.w.status = {**self.FULL, "battery": {**battery, **extra}}
                self.w.render()
                self.assertEqual(self.w.bat_info.text(), expected)

    # ---- general ----

    def test_start_at_login_moved_here_and_behaves_as_before(self):
        path = os.path.join(tempfile.mkdtemp(prefix="boreas-autostart-"), "autostart", "boreas.desktop")
        with patch.object(S, "AUTOSTART", path):
            sw = self.window()
            self.assertFalse(hasattr(self.w, "autostart"))
            self.assertFalse(sw.autostart.isChecked())
            sw.autostart.click()
            self.assertTrue(sw.autostart.isChecked())
            with open(path) as f:
                self.assertEqual(f.read(), S.AUTOSTART_ENTRY)
            sw.autostart.click()
            self.assertFalse(os.path.exists(path))
            sw.autostart.click()
            self.w.render()
            self.assertTrue(sw.autostart.isChecked())            # drawing again keeps what the file says

    def test_language_combo_saves_the_setting_and_asks_for_a_restart(self):
        sw = self.window()
        self.assertEqual(sw.language.currentData(), "tr")
        self.assertEqual([sw.language.itemData(i) for i in range(sw.language.count())], list(i18n.LANGUAGES))
        self.assertTrue(sw.language_hint.isHidden())
        with patch.object(A, "restart_app") as restart:
            self.pick(sw.language, "de")
        restart.assert_not_called()
        self.assertEqual(self.w.settings.values["language"], "de")
        self.assertFalse(sw.language_hint.isHidden())
        self.assertEqual(sw.language_hint.text(), i18n._("Applies after a restart"))
        self.pick(sw.language, "tr")
        self.assertTrue(sw.language_hint.isHidden())

    def test_language_combo_is_disabled_when_the_environment_sets_the_language(self):
        with patch.dict(os.environ, {"BOREAS_LANG": "de"}):
            sw = S.SettingsWindow(self.w)
        self.assertFalse(sw.language.isEnabled())
        sw.close()
        self.assertTrue(S.SettingsWindow(self.w).language.isEnabled())

    def test_language_combo_shows_the_saved_choice(self):
        self.w.settings.setValue("language", "fr")
        self.assertEqual(S.SettingsWindow(self.w).language.currentData(), "fr")

    def test_theme_button_opens_the_theme_picker(self):
        sw = self.window()
        self.assertEqual(sw.theme_button.text(), i18n._("Theme"))
        self.assertIsNone(self.w.theme_picker)
        sw.theme_button.click()
        self.assertTrue(self.w.theme_picker.isVisible())
        self.w.theme_picker.close()

    # ---- the main window ----

    def test_settings_button_and_tray_entry_open_the_window(self):
        self.assertIsNone(self.w.settings_window)
        self.assertEqual(self.w.settings_button.text(), i18n._("Settings"))
        self.assertFalse(hasattr(self.w, "autostart"))
        self.w.settings_button.click()
        sw = self.w.settings_window
        self.assertTrue(sw.isVisible())
        sw.close()
        self.w._menu_sig = None
        self.w._build_tray_menu()
        texts = [a.text() for a in self.w.tray_menu.actions()]
        self.assertEqual(texts[-2:], [i18n._("Settings"), i18n._("Quit")])
        next(a for a in self.w.tray_menu.actions() if a.text() == i18n._("Settings")).trigger()
        self.assertIs(self.w.settings_window, sw)
        self.assertTrue(sw.isVisible())

    def test_window_is_drawn_again_on_every_status_while_visible_only(self):
        sw = self.window()
        self.w.status = {**self.FULL, "mode_ac": 2}
        self.w.render()
        self.assertEqual(sw.mode_ac.currentData(), 2)
        sw.close()
        self.w.status = {**self.FULL, "mode_ac": 0}
        self.w.render()
        self.assertEqual(sw.mode_ac.currentData(), 2)          # hidden: left alone until shown again
        self.w.open_settings()
        self.assertEqual(sw.mode_ac.currentData(), 0)


class TestSteamLibrary(unittest.TestCase):
    """The installed Steam games the window offers, read from a temp Steam tree."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = self.tmp.name
        patcher = patch.dict(os.environ, {"HOME": self.home})
        patcher.start()
        self.addCleanup(patcher.stop)

    def manifest(self, lib, appid, name):
        path = os.path.join(lib, "steamapps")
        os.makedirs(path, exist_ok=True)
        with open(os.path.join(path, f"appmanifest_{appid}.acf"), "w") as f:
            f.write(f'"AppState"\n{{\n\t"appid"\t\t"{appid}"\n\t"name"\t\t"{name}"\n}}\n')

    def test_two_libraries_runtimes_filtered_and_duplicates_dropped(self):
        from boreas.gui import steam
        root = os.path.join(self.home, ".local/share/Steam")
        other = os.path.join(self.tmp.name, "games2")
        self.manifest(root, 730, "Counter-Strike 2")
        self.manifest(root, 1161040, "Proton BattlEye Runtime")
        self.manifest(root, 1628350, "Steam Linux Runtime 3.0 (sniper)")
        self.manifest(root, 228980, "Steamworks Common Redistributables")
        self.manifest(other, 570, "dota 2")
        self.manifest(other, 730, "Counter-Strike 2")
        with open(os.path.join(root, "steamapps", "libraryfolders.vdf"), "w") as f:
            f.write(f'"libraryfolders"\n{{\n\t"0"\n\t{{\n\t\t"path"\t\t"{root}"\n\t}}\n'
                    f'\t"1"\n\t{{\n\t\t"path"\t\t"{other}"\n\t}}\n}}\n')
        self.assertEqual(steam.installed(), [("730", "Counter-Strike 2"), ("570", "dota 2")])
        self.assertEqual(steam.names(), {"730": "Counter-Strike 2", "570": "dota 2"})

    def test_missing_root_or_broken_files_give_nothing(self):
        from boreas.gui import steam
        self.assertEqual(steam.installed(), [])
        root = os.path.join(self.home, ".steam/steam")
        os.makedirs(os.path.join(root, "steamapps", "appmanifest_1.acf"))   # a directory, not a file
        self.manifest(root, 99, "")
        self.assertEqual(steam.installed(), [])


class TestInterfacePrefs(CardwireIsolation):
    """The Settings window's interface rows: Fahrenheit, on top, notifications, start in the tray, tray icons."""

    def setUp(self):
        super().setUp()
        from boreas import prefs
        from boreas.gui import ontop, tray
        self.prefs, self.ontop, self.trayM = prefs, ontop, tray
        self.addCleanup(prefs.set_temp_unit, "c")
        for target, name, value in ((A, "run_async", lambda *a, **k: None),):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        with patch.object(A, "QSettings", lambda *args: FakeSettings()), \
                patch.object(A.QTimer, "singleShot", lambda *args: None):
            self.w = A.MainWindow()
        self.w.timer.stop()
        self.w.update_timer.stop()
        self.w.busy = False
        self.w.status = dict(TestSettingsWindow.FULL)
        self.w.action = lambda cmd, after=None, **kw: None
        self.w._apply_rate = lambda hz: None
        self.w.render()

    def _tmp(self, prefix):
        path = tempfile.mkdtemp(prefix=prefix)
        self.addCleanup(shutil.rmtree, path, True)
        return path

    def tearDown(self):
        if self.w.settings_window is not None:
            self.w.settings_window.close()
        self.w.temp_tray.hide()
        self.w.quitting = True
        self.w.tray.hide()
        self.w.close()

    def window(self):
        self.w.open_settings()
        return self.w.settings_window

    # ---- Fahrenheit ----

    def test_header_and_gpu_card_in_fahrenheit(self):
        w = self.w
        gpu = {**TestSettingsWindow.GPU, "dgpu_runtime": "active"}
        w.status = {**TestSettingsWindow.FULL, "gpu": gpu, "temps": {"cpu": 70, "gpu": 49},
                    "fans": {"cpu": 2000, "gpu": 2100}}
        w.page = "fan"
        w.render()
        self.assertEqual(w.live_info.text(), "CPU 70° · 2000 / 2100 rpm")   # Celsius: as before
        self.assertEqual(w.gpu_info.text(), "GPU 49° · 2100 rpm")
        w.set_temp_unit("f")
        self.assertEqual(w.settings.values["temp_unit"], "f")
        self.assertEqual(w.live_info.text(), "CPU 158°F · 2000 / 2100 rpm")
        self.assertEqual(w.gpu_info.text(), "GPU 120°F · 2100 rpm")
        self.assertEqual(w.perf_info.text(), "CPU 158°F · 2000 rpm")
        w.set_temp_unit("c")
        self.assertEqual(w.live_info.text(), "CPU 70° · 2000 / 2100 rpm")

    def test_service_notice_follows_the_unit(self):
        w = self.w
        w.status = {**TestSettingsWindow.FULL,
                    "notice": "CPU at 91 °C: this mode's 90 °C limit is not being held"}
        w.render()
        self.assertIn("91 °C", w.notice.text())
        w.set_temp_unit("f")
        self.assertIn("196 °F", w.notice.text())
        self.assertIn("194 °F", w.notice.text())
        self.assertNotIn("°C", w.notice.text())

    def test_settings_switch_changes_the_unit_without_a_restart(self):
        w = self.w
        w.status = {**TestSettingsWindow.FULL, "temps": {"cpu": 55}, "fans": {"cpu": 2000}}
        w.page = "fan"
        w.render()
        sw = self.window()
        self.assertFalse(sw.fahrenheit.isChecked())
        self.assertEqual(sw.fahrenheit.parentWidget().findChild(A.QLabel).text(),
                         i18n._("Show temperatures in Fahrenheit"))
        sw.fahrenheit.click()
        self.assertEqual(w.settings.values["temp_unit"], "f")
        self.assertEqual(self.prefs.TEMP_UNIT, "f")
        self.assertEqual(w.live_info.text(), "CPU 131°F · 2000 rpm")
        sw.fahrenheit.click()
        self.assertEqual(w.settings.values["temp_unit"], "c")
        self.assertEqual(w.live_info.text(), "CPU 55° · 2000 rpm")

    def test_temperature_slider_shows_the_unit_and_keeps_celsius(self):
        from boreas.gui.widgets import ValueSlider
        s = ValueSlider("x", 75, 96, 95, "°C", temperature=True)
        self.assertEqual(s.value.text(), "95°C")
        width = s.value.width()
        self.prefs.set_temp_unit("f")
        s.refresh()
        self.assertEqual(s.value.text(), "203°F")
        self.assertEqual(s.slider.value(), 95)
        self.assertEqual(s.value.width(), width)        # sized for both units: never resized under a drag
        self.assertGreaterEqual(width, s.value.fontMetrics().horizontalAdvance("205°F"))
        plain = ValueSlider("w", 10, 25, 20, "W")
        self.assertEqual(plain.value.text(), "20W")      # other sliders are not touched

    def test_curve_editor_draws_in_fahrenheit_and_keeps_the_curve(self):
        from boreas.gui.fans import CurveEditor
        ed = CurveEditor("CPU", "cpu")
        ed.resize(500, 260)
        before = list(ed.curve)
        self.prefs.set_temp_unit("f")
        ed.drag = 7
        self.assertFalse(ed.grab().isNull())
        self.assertEqual(ed.curve, before)

    def test_fans_page_sends_celsius_in_fahrenheit(self):
        w = self.w
        w.status = {"mode": 0, "fan_curves": [], "ac": True, "battery": {},
                    "attrs": {"ppt_pl1_spl": SPL,
                              "nv_temp_target": {"current": 87, "min": 75, "max": 87, "default": 87}},
                    "modes": [{"id": 0, "name": "Dengeli", "base": 0, "builtin": True}],
                    "cpu_temp": {"min": 75, "max": 96, "applied": 96, "cpu": "Dragon Range"}}
        with patch("boreas.gui.fans.run_async"):
            f = A.FansWindow(w)
        f._show_entry({"mode": {"fans_apply": False, "power_apply": False, "ppt": {}, "nv": {}, "cpu_temp": 85}})
        w.fans_window = f
        self.assertEqual(f.cpu_temp.value.text(), "85°C")
        w.set_temp_unit("f")
        self.assertEqual(f.cpu_temp.value.text(), "185°F")
        self.assertEqual(f.sliders["nv_temp_target"].value.text(), "189°F")
        self.assertTrue(f.sliders["ppt_pl1_spl"].value.text().endswith("W"))
        f.render_cpu_temp({"target": 85, "state": "active"}, 0)
        self.assertIn("185 °F", f.power_info.text())
        sent = []
        w.call = lambda cmd, **kw: sent.append(kw.get("data")) or {}
        with patch("boreas.gui.fans.run_async", lambda fn, done: done(fn())), \
                patch.object(w, "refresh", lambda *a: None):
            f._apply()
        self.assertEqual([d["cpu_temp"] for d in sent if d], [85])
        w.fans_window = None
        f.close()

    # ---- on top ----

    def test_on_top_flag_on_every_window(self):
        w = self.w
        sw = self.window()
        self.assertFalse(sw.on_top.isChecked())
        self.assertTrue(sw.on_top.isEnabled())
        sw.on_top.click()
        self.assertIs(w.settings.values["always_on_top"], True)
        for window in (w, sw):
            self.assertTrue(window.windowFlags() & Qt.WindowStaysOnTopHint)
        self.assertTrue(sw.isVisible())                  # a changed flag hides a window: it is shown again
        w.open_theme_picker()
        self.assertTrue(w.theme_picker.windowFlags() & Qt.WindowStaysOnTopHint)   # a window made later too
        w.theme_picker.close()
        sw.on_top.click()
        for window in (w, sw, w.theme_picker):
            self.assertFalse(window.windowFlags() & Qt.WindowStaysOnTopHint)

    def test_on_top_switch_disabled_where_not_supported(self):
        with patch.object(self.ontop, "on_top_supported", lambda: False):
            sw = S.SettingsWindow(self.w)
        self.assertFalse(sw.on_top.isEnabled())
        self.assertEqual(sw.on_top.toolTip(), i18n._("Not available on this desktop"))
        sw.close()

    def test_on_top_support_detection(self):
        def no_bus(*a):
            raise AssertionError("D-Bus asked")
        with patch.object(self.ontop, "is_wayland", lambda: False), patch.object(self.ontop, "_kwin_call", no_bus):
            self.assertTrue(self.ontop.on_top_supported())
        with patch.object(self.ontop, "is_wayland", lambda: True), patch.object(self.ontop, "_kwin_call", no_bus), \
                patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "GNOME"}):
            self.assertFalse(self.ontop.on_top_supported())
        runtime = self._tmp("boreas-run-")
        with patch.object(self.ontop, "is_wayland", lambda: True), \
                patch.object(self.ontop, "_kwin_call", lambda *a: False), \
                patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "KDE", "XDG_RUNTIME_DIR": runtime}):
            self.assertTrue(self.ontop.on_top_supported())
        with patch.object(self.ontop, "is_wayland", lambda: True), \
                patch.object(self.ontop, "_kwin_call", lambda *a: None), \
                patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "KDE", "XDG_RUNTIME_DIR": runtime}):
            self.assertFalse(self.ontop.on_top_supported())          # KWin does not answer
        with patch.object(self.ontop, "is_wayland", lambda: True), \
                patch.object(self.ontop, "_kwin_call", lambda *a: False), \
                patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "KDE"}):
            os.environ.pop("XDG_RUNTIME_DIR", None)
            self.assertFalse(self.ontop.on_top_supported())          # no private folder for the script

    def test_kwin_script_on_wayland(self):
        self.assertIn("keepAbove = true", self.ontop.build_script(True))
        self.assertIn("keepAbove = false", self.ontop.build_script(False))
        self.assertIn("desktopFileName === 'boreas'", self.ontop.build_script(True))
        runtime = self._tmp("boreas-run-")
        calls = []
        w = self.w
        with patch.object(self.ontop, "is_wayland", lambda: True), \
                patch.object(self.ontop, "_kwin_call", lambda *a: calls.append(a) or 1), \
                patch.dict(os.environ, {"XDG_RUNTIME_DIR": runtime, "XDG_CURRENT_DESKTOP": "KDE"}):
            path = os.path.join(runtime, "boreas-on-top.js")
            w.apply_on_top()
            self.assertEqual(calls, [("isScriptLoaded", "boreas-on-top")])   # off at start: only asked once
            calls.clear()
            w.apply_on_top()
            self.assertEqual(calls, [])                  # the answer is kept
            w.set_on_top(True)
            self.assertEqual(calls, [("unloadScript", "boreas-on-top"), ("loadScript", path, "boreas-on-top"),
                                     ("start",)])
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            with open(path) as f:
                self.assertEqual(f.read(), self.ontop.build_script(True))
            self.assertFalse(w.windowFlags() & Qt.WindowStaysOnTopHint)   # the Qt flag is not used on Wayland
            calls.clear()
            w.apply_on_top()
            self.assertEqual(calls, [])                  # already applied
            w.set_on_top(False)
            self.assertIn(("loadScript", path, "boreas-on-top"), calls)
            with open(path) as f:
                self.assertEqual(f.read(), self.ontop.build_script(False))
            calls.clear()
            self.ontop.kwin_unload()
            self.assertEqual(calls, [("unloadScript", "boreas-on-top")])
            self.assertFalse(os.path.exists(path))

    def test_on_top_on_wayland_without_kwin(self):
        """GNOME, Hyprland: a switch saved on stays usable to turn it off; KWin is never asked to load
        anything and no script file is written."""
        runtime = self._tmp("boreas-run-")
        calls = []
        w = self.w
        w.settings.setValue("always_on_top", True)
        with patch.object(self.ontop, "is_wayland", lambda: True), \
                patch.object(self.ontop, "_kwin_call", lambda *a: calls.append(a) or 1), \
                patch.dict(os.environ, {"XDG_RUNTIME_DIR": runtime, "XDG_CURRENT_DESKTOP": "GNOME"}):
            w.apply_on_top()
            w.show_near_tray()
            w.hide()
            sw = self.window()
            self.assertTrue(sw.on_top.isChecked())
            self.assertTrue(sw.on_top.isEnabled())       # can still be turned off
            self.assertEqual(sw.on_top.toolTip(), i18n._("Not available on this desktop"))
            sw.on_top.click()
            self.assertIs(w.settings.values["always_on_top"], False)
        self.assertIsNone(w._kwin_on_top)                # nothing loaded: nothing to unload at Quit
        self.assertEqual(calls, [])
        self.assertEqual(os.listdir(runtime), [])
        self.assertFalse(w.windowFlags() & Qt.WindowStaysOnTopHint)

    def test_script_never_follows_a_link(self):
        runtime = self._tmp("boreas-run-")
        target = os.path.join(runtime, "elsewhere")
        with open(target, "w") as f:
            f.write("keep")
        os.symlink(target, os.path.join(runtime, "boreas-on-top.js"))
        with patch.dict(os.environ, {"XDG_RUNTIME_DIR": runtime}):
            path = self.ontop.write_script(True)
        self.assertFalse(os.path.islink(path))
        with open(target) as f:
            self.assertEqual(f.read(), "keep")

    # ---- notifications ----

    def _mode_change(self, new, **hold):
        w = self.w
        w.hold = dict(hold)
        w.status = {**TestSettingsWindow.FULL, "mode": new}
        w.render()

    def test_mode_change_from_elsewhere_is_announced_once(self):
        w = self.w
        with patch.object(A.QSystemTrayIcon, "supportsMessages", lambda: True), \
                patch.object(A.QApplication, "activeWindow", lambda: None), \
                patch.object(w.tray, "showMessage") as show:
            self._mode_change(0)                          # unchanged: nothing
            self.assertEqual(show.call_count, 0)
            self._mode_change(1)
            self.assertEqual(show.call_count, 1)
            self.assertEqual(show.call_args[0][:2], ("Boreas", i18n._("Mode: {name}").format(name="Turbo")))
            self._mode_change(0, mode=(0, 1))             # chosen in Boreas: held, not announced
            self._mode_change(1, mode_ac=(1, 2))          # the Settings window's Plugged in cell
            self.assertEqual(show.call_count, 1)
            self.assertTrue(w.notify("x"))
            self.assertFalse(w.notify("x"))               # the same text within 2 s
            w.settings.setValue("notifications", False)
            self._mode_change(2)
            self.assertFalse(w.notify("y"))
            self.assertEqual(show.call_count, 2)

    def test_no_announcement_when_a_boreas_window_has_the_focus_or_on_the_first_status(self):
        with patch.object(A, "QSettings", lambda *args: FakeSettings()), \
                patch.object(A.QTimer, "singleShot", lambda *args: None):
            fresh = A.MainWindow()
        fresh.timer.stop()
        fresh.update_timer.stop()
        self.addCleanup(lambda: (setattr(fresh, "quitting", True), fresh.tray.hide()))
        with patch.object(A.QSystemTrayIcon, "supportsMessages", lambda: True), \
                patch.object(A.QApplication, "activeWindow", lambda: None), \
                patch.object(fresh.tray, "showMessage") as show:
            fresh.status = {**TestSettingsWindow.FULL, "mode": 1}
            fresh.render()                                # the first status: nothing was seen before it
            self.assertEqual(show.call_count, 0)
        with patch.object(A.QSystemTrayIcon, "supportsMessages", lambda: True), \
                patch.object(A.QApplication, "activeWindow", lambda: self.w), \
                patch.object(self.w.tray, "showMessage") as show:
            self._mode_change(1)
            self.assertEqual(show.call_count, 0)

    def test_notifications_switch(self):
        sw = self.window()
        self.assertTrue(sw.notifications.isChecked())
        sw.notifications.click()
        self.assertIs(self.w.settings.values["notifications"], False)
        with patch.object(A.QSystemTrayIcon, "supportsMessages", lambda: True), \
                patch.object(self.w.tray, "showMessage") as show:
            self.assertFalse(self.w.notify("z"))
        show.assert_not_called()

    # ---- start in the tray ----

    def test_start_in_tray_sets_the_login_entry(self):
        path = os.path.join(self._tmp("boreas-autostart-"), "autostart", "boreas.desktop")
        with patch.object(S, "AUTOSTART", path):
            sw = self.window()
            self.assertTrue(sw.start_in_tray.isChecked())
            self.assertFalse(sw.start_in_tray.isEnabled())   # without Start at login it does nothing
            sw.start_in_tray.setEnabled(True)
            sw.start_in_tray.click()                     # no login entry: only the setting is kept
            self.assertIs(self.w.settings.values["start_in_tray"], False)
            self.assertFalse(os.path.exists(path))
            sw.autostart.click()
            self.assertTrue(sw.start_in_tray.isEnabled())
            with open(path) as f:
                self.assertEqual(f.read(), S.autostart_entry(False))
            self.assertIn("Exec=boreas\n", S.autostart_entry(False))
            sw.start_in_tray.click()
            with open(path) as f:
                self.assertEqual(f.read(), S.AUTOSTART_ENTRY)
            sw.start_in_tray.click()
            with open(path) as f:
                self.assertEqual(f.read(), S.autostart_entry(False))
            with open(path, "w") as f:
                f.write("[Desktop Entry]\nExec=boreas --hidden --my-flag\n")
            sw.start_in_tray.click()                     # edited by hand: left alone
            with open(path) as f:
                self.assertEqual(f.read(), "[Desktop Entry]\nExec=boreas --hidden --my-flag\n")
            self.assertIs(self.w.settings.values["start_in_tray"], True)

    # ---- tray icons ----

    def test_plain_tray_icon_has_no_disc(self):
        colored = A._icon_pixmap(A.ACCENT, 64).toImage()
        plain = A._icon_pixmap(A.ACCENT, 64, mono="#ffffff").toImage()
        self.assertEqual(colored.pixelColor(32, 8).alpha(), 255)     # inside the disc, off the lines
        self.assertEqual(plain.pixelColor(32, 8).alpha(), 0)
        line = plain.pixelColor(30, 35)                               # on the middle wind line
        self.assertEqual((line.red(), line.green(), line.blue(), line.alpha()), (255, 255, 255, 255))
        dark = A._icon_pixmap(A.ACCENT, 64, mono="#1c1c1c").toImage().pixelColor(30, 35)
        self.assertEqual(dark.name(), "#1c1c1c")
        self.assertEqual(min(s.width() for s in A.tray_icon(A.ACCENT, mono="#ffffff").availableSizes()), 16)

    def test_tray_style_combo_redraws_the_icon(self):
        sw = self.window()
        self.assertEqual(sw.tray_style.currentData(), "color")
        drawn = []
        with patch.object(A, "tray_icon", lambda color, mono=None: drawn.append(mono) or A.QIcon()):
            index = sw.tray_style.findData("dark")
            sw.tray_style.setCurrentIndex(index)
            sw.tray_style.activated.emit(index)
        self.assertEqual(self.w.settings.values["tray_style"], "dark")
        self.assertEqual(drawn, ["#1c1c1c"])
        self.w.settings.setValue("tray_style", "purple")
        self.assertEqual(self.prefs.tray_style(self.w.settings), "color")

    def test_temperature_icon_fits(self):
        for size in (16, 22):
            for text in ("67", "153", "--"):
                with self.subTest(size=size, text=text):
                    img = self.trayM.temp_pixmap(text, "light", 0, size).toImage()
                    self.assertTrue(any(img.pixelColor(x, y).alpha() for x in range(size) for y in range(size)))
                    edge = [(x, y) for x in range(size) for y in (0, size - 1)] + \
                           [(x, y) for x in (0, size - 1) for y in range(size)]
                    self.assertFalse(any(img.pixelColor(x, y).alpha() for x, y in edge))
        img = self.trayM.temp_pixmap("67", "color", 2, 22).toImage()
        self.assertEqual(img.pixelColor(1, 11).alpha(), 255)           # the dark plate
        self.assertFalse(self.trayM.tempicon("67", "color", 1).isNull())

    def test_every_tray_menu_refreshes_its_own_keyboard_entry(self):
        w = self.w
        osk_text = i18n._("On-screen keyboard")
        entry = lambda m: next(a for a in m.actions() if a.text() == osk_text)
        with patch.object(self.trayM, "tray_available", lambda: True), \
                patch.object(A.inject, "probe", lambda: "missing"):
            w.settings.setValue("tray_cpu_temp", True)
            w.status = {**TestSettingsWindow.FULL, "temps": {"cpu": 67}}
            w._menu_sig = None
            w.render()
            menu = w.temp_tray.menus["cpu"]
            self.assertFalse(entry(w.tray_menu).isEnabled())
            self.assertFalse(entry(menu).isEnabled())
        with patch.object(A.inject, "probe", lambda: None):    # /dev/uinput became usable later
            w.tray_menu.aboutToShow.emit()
            self.assertTrue(entry(w.tray_menu).isEnabled())    # the menu that opens is the one refreshed
            menu.aboutToShow.emit()
            self.assertTrue(entry(menu).isEnabled())
        with patch.object(A.inject, "probe", lambda: "missing"):
            menu.aboutToShow.emit()
            self.assertFalse(entry(menu).isEnabled())

    def test_temperature_icons(self):
        w = self.w
        with patch.object(self.trayM, "tray_available", lambda: True):
            w.status = {**TestSettingsWindow.FULL, "temps": {"cpu": 67},
                        "gpu": {**TestSettingsWindow.GPU, "dgpu_runtime": "suspended"}}
            w.render()
            self.assertEqual(w.temp_tray.icons, {})          # off by default
            sw = self.window()
            self.assertFalse(sw.tray_gpu_row.isHidden())
            sw.tray_cpu.click()
            self.assertIs(w.settings.values["tray_cpu_temp"], True)
            cpu = w.temp_tray.icons["cpu"]
            self.assertTrue(cpu.isVisible())
            self.assertEqual(cpu.toolTip(), "Boreas CPU · 67°C")
            self.assertEqual(w.temp_tray._drawn["cpu"], ("67", "color", 0))
            texts = lambda m: [a.text() for a in m.actions()]
            self.assertEqual(texts(w.temp_tray.menus["cpu"]), texts(w.tray_menu))   # the same entries
            self.assertIn(i18n._("Quit"), texts(w.temp_tray.menus["cpu"]))
            w.status = {**w.status, "modes": w.status["modes"][:2]}
            w.render()                                        # a changed list reaches its menu too
            self.assertEqual(texts(w.temp_tray.menus["cpu"]), texts(w.tray_menu))
            self.assertEqual(w.timer.interval(), 2000)        # hidden window: read as often as with it open
            sw.tray_gpu.click()
            gpu = w.temp_tray.icons["gpu"]
            self.assertEqual(w.temp_tray._drawn["gpu"][0], "--")    # asleep: never asked for its temperature
            self.assertIn("suspended", gpu.toolTip())
            with patch.object(cpu, "setIcon") as set_icon:
                w.render()
                w.render()
                set_icon.assert_not_called()                  # the same picture is not sent again
                w.status = {**w.status, "temps": {"cpu": 91}}
                w.render()
                self.assertEqual(set_icon.call_count, 1)
            self.assertEqual(w.temp_tray._drawn["cpu"], ("91", "color", 2))
            w.set_temp_unit("f")
            self.assertEqual(w.temp_tray._drawn["cpu"][0], "196")
            w.status = {**w.status, "gpu": None}
            w.render()
            self.assertFalse(gpu.isVisible())                 # no dGPU: no GPU icon
            self.assertTrue(sw.tray_gpu_row.isHidden())
            sw.tray_cpu.click()
            self.assertFalse(cpu.isVisible())
        with patch.object(self.trayM, "tray_available", lambda: False):
            w.temp_tray.icons.clear()
            w.settings.setValue("tray_cpu_temp", True)
            w.render()
            self.assertEqual(w.temp_tray.icons, {})          # no tray: nothing made

    def test_main_tray_icon_is_set_again_only_when_it_changes(self):
        w = self.w
        with patch.object(w.tray, "setIcon") as set_icon:
            w.render()
            w.render()
            set_icon.assert_not_called()                  # the same mode and style: nothing sent
            w.status = {**w.status, "mode": 1}
            w.render()
            self.assertEqual(set_icon.call_count, 1)
            w.set_tray_style("light")
            self.assertEqual(set_icon.call_count, 2)
            w.render()
            self.assertEqual(set_icon.call_count, 2)

    def test_update_check_mark_reaches_every_tray_menu(self):
        w = self.w
        env = {k: v for k, v in os.environ.items() if k != "BOREAS_NO_UPDATE_CHECK"}
        with patch.object(A.update, "packaged", lambda: False), patch.dict(os.environ, env, clear=True), \
                patch.object(self.trayM, "tray_available", lambda: True), patch.object(w, "check_updates"):
            sw = self.window()
            sw.tray_cpu.click()
            w.render()                                    # the check is on now: every menu is drawn again
            find = lambda m: next(a for a in m.actions() if a.text() == i18n._("Check for updates automatically"))
            cpu_menu = w.temp_tray.menus["cpu"]
            self.assertTrue(find(cpu_menu).isChecked())
            find(w.tray_menu).toggle()                    # switched off in the main icon's menu
            self.assertIs(w.settings.values["update_check"], False)
            w.render()
            self.assertFalse(find(w.temp_tray.menus["cpu"]).isChecked())   # the CPU icon's menu follows
            self.assertFalse(find(w.tray_menu).isChecked())

    def test_start_in_tray_warns_without_a_tray(self):
        with patch.object(self.trayM, "tray_available", lambda: False):
            sw = S.SettingsWindow(self.w)
        self.assertEqual(sw.start_in_tray.toolTip(), i18n._("Not available on this desktop"))
        self.assertEqual(sw.start_in_tray_row.toolTip(), i18n._("Not available on this desktop"))
        sw.close()
        with patch.object(self.trayM, "tray_available", lambda: True):
            sw = S.SettingsWindow(self.w)
        self.assertEqual(sw.start_in_tray.toolTip(), i18n._("Used with Start at login"))
        sw.close()

    def test_mode_picked_on_the_fans_page_is_not_announced(self):
        w = self.w
        with patch("boreas.gui.fans.run_async"):
            f = A.FansWindow(w)
        self.addCleanup(f.close)
        jobs, sent, then = [], [], []
        w.call = lambda cmd, **kw: sent.append(cmd) or {}
        with patch("boreas.gui.fans.run_async", lambda fn, done: jobs.append((fn, done))), \
                patch.object(w, "refresh", lambda then_=None, **kw: then.append(then_ or kw.get("then"))), \
                patch.object(f, "_show_entry", lambda r: None), \
                patch.object(A.QSystemTrayIcon, "supportsMessages", lambda: True), \
                patch.object(A.QApplication, "activeWindow", lambda: None), \
                patch.object(w.tray, "showMessage") as show:
            f._select_mode(1, activate=True)
            self.assertEqual(w.hold["mode"][0], 1)        # held from the click on
            fn, done = jobs.pop()
            done(fn())
            self.assertEqual(sent, ["set_mode", "get_mode"])
            w.status = {**TestSettingsWindow.FULL, "mode": 1}
            w.render()                                    # its status arrives while another app has the focus
            show.assert_not_called()
            then.pop()()                                  # the first fresh status lets it go
            self.assertNotIn("mode", w.hold)
            sent.clear()
            f._select_mode(1, activate=True)              # already the mode: nothing sent, nothing held
            self.assertNotIn("mode", w.hold)
            fn, done = jobs.pop()
            done(fn())
            self.assertEqual(sent, ["get_mode"])
            f.mode_id = f.loaded_mode = 2
            with patch.object(f, "_set_status", lambda *a: None):
                f._apply()                                # Apply on another mode switches to it: held too
            self.assertEqual(w.hold["mode"][0], 2)
            fn, done = jobs.pop()
            done(fn())
            self.assertEqual(sent[-2:][0], "set_mode")
            then.pop()()
            self.assertNotIn("mode", w.hold)
            show.assert_not_called()


class FakeScreenBackend:
    """Stands in for the portal capture: the test hands frames to on_frame itself."""

    made = []

    def __init__(self, on_frame, on_error):
        self.on_frame, self.on_error = on_frame, on_error
        self.active = False
        FakeScreenBackend.made.append(self)

    def start(self):
        self.active = True

    def stop(self):
        self.active = False


class FakeFrame:
    def __init__(self, image):
        self.image = image
        self.converted = 0

    def toImage(self):
        self.converted += 1
        return self.image


def screen_image(left, right, bottom=None):
    """A 1920x1080 screen: two halves, and an optional color on its bottom quarter."""
    from PySide6.QtGui import QColor, QImage, QPainter
    image = QImage(1920, 1080, QImage.Format_RGB32)
    p = QPainter(image)
    p.fillRect(0, 0, 960, 1080, QColor(*left))
    p.fillRect(960, 0, 960, 1080, QColor(*right))
    if bottom is not None:
        p.fillRect(0, 810, 1920, 270, QColor(*bottom))
    p.end()
    return image


class TestAmbientCapture(CardwireIsolation):
    """Screen colors in the window: frames are reduced to a few colors and sent at most 10 times a second."""

    def setUp(self):
        super().setUp()
        from boreas.gui import ambient as M
        self.M = M
        self.now = [0.0]
        self.sent = []
        FakeScreenBackend.made = []
        self.capture = M.AmbientCapture(lambda cols, done: self.sent.append((cols, done)),
                                        backend_factory=FakeScreenBackend, clock=lambda: self.now[0])

    def offer(self, frame, later=0.1):
        self.now[0] += later
        self.capture.offer(frame)

    def test_columns_of_the_upper_screen_left_to_right(self):
        cols = self.M.screen_columns(screen_image((200, 40, 40), (30, 30, 200), bottom=(0, 255, 0)))
        self.assertEqual(len(cols), self.M.COLUMNS)
        self.assertEqual(cols[0], cols[7])
        self.assertEqual(cols[8], cols[-1])
        self.assertGreater(cols[0][0], 200 - 1)
        self.assertLess(cols[0][1], 40)                     # saturation boosted: the red is stronger
        self.assertGreater(cols[-1][2], cols[-1][0])
        self.assertTrue(all(c[1] < 60 for c in cols))       # the green bottom quarter is left out
        self.assertEqual(self.M.boost((50, 50, 50)), (50, 50, 50))   # gray stays gray

    def test_sends_changed_columns_at_most_ten_times_a_second(self):
        c = self.capture
        c.start()
        self.assertTrue(c.running)
        self.assertTrue(FakeScreenBackend.made[0].active)
        red = FakeFrame(screen_image((255, 0, 0), (255, 0, 0)))
        self.offer(red)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][0][0], [255, 0, 0])
        self.sent[0][1]({"active": True})
        self.offer(red, later=0.05)                          # too soon: not even converted
        self.assertEqual(red.converted, 1)
        self.offer(red)                                      # the same colors: nothing sent
        self.assertEqual(red.converted, 2)
        self.assertEqual(len(self.sent), 1)
        blue = FakeFrame(screen_image((0, 0, 255), (255, 0, 0)))
        self.offer(blue)
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.sent[1][0][0], [0, 0, 255])
        self.offer(red)                                      # the answer has not come yet: wait for it
        self.assertEqual(len(self.sent), 2)
        self.sent[1][1]({"active": True})
        self.offer(red)
        self.assertEqual(len(self.sent), 3)

    def test_stops_when_the_service_says_another_lighting_is_in_use(self):
        c = self.capture
        c.start()
        self.offer(FakeFrame(screen_image((255, 0, 0), (0, 0, 255))))
        self.sent[0][1]({"active": False})
        self.assertFalse(c.running)
        self.assertFalse(FakeScreenBackend.made[0].active)
        self.offer(FakeFrame(screen_image((0, 255, 0), (0, 0, 255))))
        self.assertEqual(len(self.sent), 1)                  # nothing after the stop
        c.start()
        self.assertFalse(c.released)                         # started again: not released any more
        self.offer(FakeFrame(screen_image((255, 0, 0), (0, 0, 255))))
        self.sent[-1][1]({"active": False})
        self.assertTrue(c.released)

    def test_a_frame_the_service_did_not_write_is_sent_again(self):
        c = self.capture
        c.start()
        light = FakeFrame(screen_image((200, 200, 200), (200, 200, 200)))
        dark = FakeFrame(screen_image((0, 0, 0), (0, 0, 0)))
        self.offer(light)
        self.sent[0][1]({"active": True, "written": True})
        self.offer(dark)
        self.assertEqual(len(self.sent), 2)
        self.sent[1][1]({"active": True, "written": False, "retry": 0.15})   # too soon for the keyboard
        self.now[0] += 0.1
        c.tick()
        self.assertEqual(len(self.sent), 2)                  # not before "retry"
        self.now[0] += 0.06
        c.tick()                                             # a still screen sends no frame: the timer does
        self.assertEqual(len(self.sent), 3)
        self.assertEqual(self.sent[2][0][0], [0, 0, 0])
        self.sent[2][1]({"active": True, "written": True})
        self.now[0] += 0.1
        c.tick()
        self.assertEqual(len(self.sent), 3)                  # written: nothing more until the keepalive

    def test_a_still_screen_is_sent_again_as_a_keepalive(self):
        c = self.capture
        c.start()
        red = FakeFrame(screen_image((255, 0, 0), (255, 0, 0)))
        self.offer(red)
        self.sent[0][1]({"active": True, "written": True})
        self.now[0] += self.M.KEEPALIVE - 0.2
        c.tick()
        self.assertEqual(len(self.sent), 1)
        self.now[0] += 0.3
        c.tick()                                             # the service may have put the saved color back
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.sent[1][0][0], [255, 0, 0])
        self.assertTrue(c.timer.isActive())
        c.stop()
        self.assertFalse(c.timer.isActive())

    def test_a_failed_call_is_tried_again_and_reported(self):
        c = self.capture
        changes = []
        c.changed.connect(lambda: changes.append(c.send_error))
        c.start()
        self.offer(FakeFrame(screen_image((255, 0, 0), (0, 0, 255))))
        self.sent[0][1](A.DaemonError("Could not connect to boreasd"))
        self.assertTrue(c.running)                           # a restart or a busy service is not the end
        self.assertEqual(c.send_error, "Could not connect to boreasd")
        self.assertIn("Could not connect to boreasd", changes)
        self.now[0] += self.M.ERROR_RETRY - 0.5
        c.tick()
        self.assertEqual(len(self.sent), 1)                  # not hammered
        self.now[0] += 0.6
        c.tick()
        self.assertEqual(len(self.sent), 2)
        self.sent[1][1]({"active": True, "written": True})
        self.assertEqual(c.send_error, "")
        self.assertEqual(c.error, "")

    def test_a_backend_that_cannot_start_is_reported(self):
        def broken(on_frame, on_error):
            raise ImportError("No module named 'PySide6.QtMultimedia'")
        c = self.M.AmbientCapture(lambda cols, done: None, backend_factory=broken)
        c.start()
        self.assertFalse(c.running)
        self.assertIn("QtMultimedia", c.error)
        c = self.capture
        c.start()
        FakeScreenBackend.made[0].on_error("The user refused")   # the portal said no
        self.assertFalse(c.running)
        self.assertEqual(c.error, "The user refused")


class TestAmbientWindow(CardwireIsolation):
    """The keyboard card runs the capture only while the service says screen colors are in use."""

    MODES = ["static", "breathe", "cycle", "strobe", "ambient", "heatmap", "gpu", "battery"]
    STATUS = {**TestAuraSecondColor.STATUS, "aura_modes": MODES,
              "aura": {"mode": "ambient", "color": [255, 0, 0], "color2": None, "speed": "normal"}}

    def setUp(self):
        super().setUp()
        self.w = A.MainWindow()
        self.w.settings = FakeSettings()
        FakeScreenBackend.made = []
        self.w.ambient._factory = FakeScreenBackend
        self.w.busy = False
        self.jobs = []
        self.orig = A.run_async
        A.run_async = lambda fn, cb=None: self.jobs.append((fn, cb))

    def tearDown(self):
        A.run_async = self.orig
        self.w.ambient.stop()
        self.w.quitting = True
        self.w.tray.hide()

    def show(self, **status):
        self.w.status = {**self.STATUS, **status}
        self.w.render()

    def test_effect_offered_with_its_color_and_no_speed(self):
        w = self.w
        self.show(ambient_active=True)
        self.assertEqual(w.aura_mode.currentData(), "ambient")
        self.assertEqual(w.aura_mode.currentText(), "Ekran renkleri")
        self.assertFalse(w.aura_color.isHidden())            # the color shown until the first frame
        self.assertFalse(w.aura_speed.isEnabled())
        self.assertFalse(w.aura_ambient_hint.isHidden())
        self.assertEqual(w.aura_ambient_hint.text(), "Ekran renkleri Boreas tepside çalışırken geçerlidir\n"
                         "Masaüstü sorunca ekran paylaşımına izin verin")
        w.ambient.got_frame = True
        w._render_ambient_hint()
        self.assertEqual(w.aura_ambient_hint.text(), "Ekran renkleri Boreas tepside çalışırken geçerlidir")
        self.assertTrue(w.settings.values["ambient_seen"])
        w.aura_mode.setCurrentIndex(w.aura_mode.findData("static"))
        w._show_color2()
        self.assertTrue(w.aura_ambient_hint.isHidden())

    def test_capture_follows_the_status(self):
        w = self.w
        self.show(ambient_active=False)
        self.assertFalse(w.ambient.running)
        self.show(ambient_active=True)
        self.assertTrue(w.ambient.running)
        self.assertEqual(len(FakeScreenBackend.made), 1)
        self.show(ambient_active=True)
        self.assertEqual(len(FakeScreenBackend.made), 1)     # not started twice
        self.show(ambient_active=True, screen_awake=False)
        self.assertFalse(w.ambient.running)                  # the screen is off
        self.show(ambient_active=True)
        self.assertTrue(w.ambient.running)
        self.show(ambient_active=False)                      # a game profile took over
        self.assertFalse(w.ambient.running)
        w.ambient.start()
        w.quit_app()
        self.assertFalse(w.ambient.running)

    def test_frames_go_to_the_service(self):
        w = self.w
        self.show(ambient_active=True)
        FakeScreenBackend.made[0].on_frame(FakeFrame(screen_image((255, 0, 0), (0, 0, 255))))
        fn, done = self.jobs[-1]
        with patch.object(A, "call", return_value={"active": True}) as call:
            done(fn())
        cmd, kw = call.call_args.args[0], call.call_args.kwargs
        self.assertEqual(cmd, "aura_frame")
        self.assertEqual(kw["cols"][0], [255, 0, 0])
        self.assertEqual(kw["cols"][-1], [0, 0, 255])
        self.assertTrue(w.ambient.running)

    def test_a_refused_capture_is_not_asked_again_until_chosen_again(self):
        w = self.w
        self.show(ambient_active=True)
        FakeScreenBackend.made[0].on_error("refused")
        self.assertEqual(w.aura_ambient_hint.text(), "Ekran görüntüsü alınamıyor")
        self.show(ambient_active=True)
        self.assertEqual(len(FakeScreenBackend.made), 1)     # no new share dialog every two seconds
        sent = []
        w.action = lambda cmd, **kw: sent.append((cmd, kw))
        w.set_aura()
        self.assertEqual(sent[-1][0], "set_aura")
        self.assertEqual(sent[-1][1]["mode"], "ambient")
        self.show(ambient_active=True)
        self.assertEqual(len(FakeScreenBackend.made), 2)
        self.assertTrue(w.ambient.running)
        self.assertEqual(w.aura_ambient_hint.text(), "Ekran renkleri Boreas tepside çalışırken geçerlidir\n"
                         "Masaüstü sorunca ekran paylaşımına izin verin")

    def test_a_service_error_is_shown_and_capture_goes_on(self):
        w = self.w
        self.show(ambient_active=True)
        FakeScreenBackend.made[0].on_frame(FakeFrame(screen_image((255, 0, 0), (0, 0, 255))))
        _fn, done = self.jobs[-1]
        done(A.DaemonError("Could not connect to boreasd"))
        self.assertTrue(w.ambient.running)
        self.assertNotEqual(w.aura_ambient_hint.text(), "Ekran renkleri Boreas tepside çalışırken geçerlidir\n"
                            "Masaüstü sorunca ekran paylaşımına izin verin")
        self.assertFalse(w.aura_ambient_hint.isHidden())
        self.show(ambient_active=True)
        self.assertEqual(len(FakeScreenBackend.made), 1)     # still the same capture, no new share dialog

    def test_capture_starts_again_after_a_short_takeover(self):
        w = self.w
        self.show(ambient_active=True)
        FakeScreenBackend.made[0].on_frame(FakeFrame(screen_image((255, 0, 0), (0, 0, 255))))
        _fn, done = self.jobs[-1]
        done({"active": False})                              # a frame raced a game profile
        self.assertFalse(w.ambient.running)
        self.show(ambient_active=True)                       # the service says screen colors again
        self.assertTrue(w.ambient.running)
        self.assertEqual(len(FakeScreenBackend.made), 2)

    def test_hint_hidden_while_another_profile_is_in_charge(self):
        w = self.w
        self.show(ambient_active=False)
        self.assertEqual(w.aura_mode.currentData(), "ambient")
        self.assertTrue(w.aura_ambient_hint.isHidden())
        self.show(ambient_active=True)
        self.assertFalse(w.aura_ambient_hint.isHidden())


class TestFnLockRow(CardwireIsolation):
    """The Fn lock switch in the Keys card of the Settings window."""

    def setUp(self):
        super().setUp()
        runner = patch.object(A, "run_async", side_effect=lambda fn, cb=None: None)
        runner.start()
        self.addCleanup(runner.stop)
        with patch.object(A, "QSettings", return_value=FakeSettings()):
            self.w = A.MainWindow()
        self.w.timer.stop()
        self.w.status = {**TestHeldSelection.STATUS, "keys_listening": False,
                         "rog_key": "open", "fan_key": "next_mode"}
        self.w.busy = False

    def tearDown(self):
        self.close_window(self.w)
    close_window = TestKeyControls.close_window
    settings_window = TestKeyControls.settings_window

    def test_row_visible_only_when_the_service_found_a_keyboard(self):
        w = self.w
        w.show()
        sw = self.settings_window()
        self.assertTrue(sw.fn_lock_row.isHidden())
        w.status["fn_lock"] = {"available": False, "value": None}
        w.render()
        self.assertTrue(sw.fn_lock_row.isHidden())
        self.assertTrue(sw.keys_card.isHidden())
        w.status["fn_lock"] = {"available": True, "value": None}
        w.render()
        # the Keys card is shown for the Fn lock alone, with no line above the first row
        self.assertFalse(sw.keys_card.isHidden())
        sw.show_page("keyboard")
        self.assertTrue(sw.fn_lock.isVisible())
        self.assertTrue(sw.fn_lock_hint.isVisible())
        self.assertTrue(sw.fn_lock_line.isHidden())
        self.assertTrue(all(widget.isHidden() for widget in sw.key_rows))
        w.status["keys_listening"] = True
        w.render()
        self.assertTrue(sw.fn_lock_line.isVisible())

    def test_value_none_shows_off_and_true_shows_on(self):
        w = self.w
        sw = self.settings_window()
        for value, checked in ((None, False), (True, True), (False, False)):
            w.status["fn_lock"] = {"available": True, "value": value}
            w.render()
            self.assertEqual(sw.fn_lock.isChecked(), checked)

    def test_the_hint_says_what_on_and_off_do_whatever_the_switch_shows(self):
        """The hint once named only the on state and was hidden under an off switch, so an off switch did not
        say what turning it on does. It now names both states and stays the same."""
        w = self.w
        w.action = lambda cmd, **kw: None
        sw = self.settings_window()
        text = i18n._("On: media keys work without Fn. Off: F1-F12 work without Fn. Fn+Esc changes it too.")
        for value in (None, True, False):
            w.status["fn_lock"] = {"available": True, "value": value}
            w.render()
            self.assertEqual(sw.fn_lock_hint.text(), text)
            self.assertFalse(sw.fn_lock_hint.isHidden())
        sw.fn_lock.click()  # off --> on by hand
        self.assertEqual(sw.fn_lock_hint.text(), text)

    def test_switch_click_sends_the_new_value_with_hold(self):
        sent = []
        self.w.action = lambda cmd, **kw: sent.append((cmd, kw))
        self.w.status["fn_lock"] = {"available": True, "value": None}
        self.w.show()
        sw = self.settings_window()
        sw.fn_lock.click()
        self.assertEqual(sent, [("set_fn_lock", {"hold": ("fn_lock", True), "value": True})])
        sw.fn_lock.click()
        self.assertEqual(sent[-1], ("set_fn_lock", {"hold": ("fn_lock", False), "value": False}))

    def test_held_value_wins_until_the_service_answers(self):
        w = self.w
        w.status["fn_lock"] = {"available": True, "value": False}
        sw = self.settings_window()
        w.hold["fn_lock"] = (True, 1)
        w.render()
        self.assertTrue(sw.fn_lock.isChecked())


class SettingsBase(CardwireIsolation):
    """A main window with a fake status; every action is recorded, nothing reaches the service."""

    def setUp(self):
        super().setUp()
        patcher = patch.object(A, "run_async", lambda *a, **k: None)
        patcher.start()
        self.addCleanup(patcher.stop)
        with patch.object(A, "QSettings", lambda *args: FakeSettings()), \
                patch.object(A.QTimer, "singleShot", lambda *args: None):
            self.w = A.MainWindow()
        self.w.timer.stop()
        self.w.update_timer.stop()
        self.w.busy = False
        self.w.status = dict(TestSettingsWindow.FULL)
        self.sent = []
        self.w.action = lambda cmd, after=None, **kw: self.sent.append((cmd, kw))
        self.w.render()

    def tearDown(self):
        if self.w.settings_window is not None:
            self.w.settings_window.close()
        self.w.quitting = True
        self.w.tray.hide()
        self.w.close()

    def window(self, **status):
        self.w.status = {**TestSettingsWindow.FULL, **status}
        self.w.open_settings()
        return self.w.settings_window


class TestHardwareSwitchesCard(SettingsBase):
    BOOT = {"current": 0, "min": None, "max": None, "default": None, "choices": [0, 1]}

    def test_card_hidden_without_any_switch(self):
        sw = self.window()
        self.assertTrue(sw.devices_card.isHidden())
        sw = self.window(devices={"camera": None, "touchpad": None, "touchscreen": None}, status_led=None)
        sw.render()
        self.assertTrue(sw.devices_card.isHidden())

    def test_rows_follow_the_status_with_lines_only_between_rows(self):
        sw = self.window(attrs={"boot_sound": self.BOOT},
                         devices={"camera": True, "touchpad": False, "touchscreen": None}, status_led=None)
        self.assertFalse(sw.devices_card.isHidden())
        shown = {key: not sw.device_rows[key].isHidden() for key in sw.device_rows}
        self.assertEqual(shown, {"boot_sound": True, "camera": True, "touchpad": True, "touchscreen": False,
                                 "status_led": False})
        self.assertTrue(sw.device_lines["boot_sound"].isHidden())
        self.assertFalse(sw.device_lines["camera"].isHidden())
        self.assertFalse(sw.device_switches["boot_sound"].isChecked())
        self.assertTrue(sw.device_switches["camera"].isChecked())
        self.assertFalse(sw.device_switches["touchpad"].isChecked())
        self.assertFalse(sw.device_hint.isHidden())        # the touchpad is off: it comes back after a restart
        self.w.status = {**self.w.status, "devices": {"camera": True, "touchpad": True, "touchscreen": None}}
        sw.render()
        self.assertTrue(sw.device_hint.isHidden())
        self.assertEqual(sw.device_rows["camera"].findChild(A.QLabel).text(), "Kamera")

    def test_switches_send_their_commands_with_hold(self):
        sw = self.window(attrs={"boot_sound": self.BOOT}, status_led=True,
                         devices={"camera": True, "touchpad": True, "touchscreen": True})
        for key in ("boot_sound", "camera", "touchpad", "touchscreen", "status_led"):
            sw.device_switches[key].click()
        self.assertEqual(self.sent, [
            ("set_boot_sound", {"hold": ("dev_boot_sound", True), "value": 1}),
            ("set_device", {"hold": ("dev_camera", False), "name": "camera", "enabled": False}),
            ("set_device", {"hold": ("dev_touchpad", False), "name": "touchpad", "enabled": False}),
            ("set_device", {"hold": ("dev_touchscreen", False), "name": "touchscreen", "enabled": False}),
            ("set_status_led", {"hold": ("dev_status_led", False), "value": False})])
        self.w.hold["dev_camera"] = (False, 1)
        sw.render()
        self.assertFalse(sw.device_switches["camera"].isChecked())   # held until a fresh status

    def test_aura_key_row_and_available_actions(self):
        with patch.object(S.sessionactions, "audio_available", return_value=False):
            sw = self.window(aura_key="none", key_actions=["open", "next_mode", "none", "camera"])
            self.w.screen_rates = []
            sw.render()
            items = [sw.aura_key.itemData(i) for i in range(sw.aura_key.count())]
            self.assertEqual(items, ["open", "next_mode", "camera", "none"])
            self.assertFalse(sw.aura_key_row.isHidden())
            # a stored action this laptop cannot run now stays visible, so nothing changes silently
            self.w.status = {**self.w.status, "rog_key": "overdrive"}
            sw.render()
            self.assertEqual(sw.rog_key.currentData(), "overdrive")
            self.assertIn("overdrive", [sw.rog_key.itemData(i) for i in range(sw.rog_key.count())])
        self.assertEqual(sw.aura_key.itemText(0), "Boreas'ı aç")
        self.assertNotIn("next_effect", [sw.rog_key.itemData(i) for i in range(sw.rog_key.count())])
        self.w.status = {**self.w.status, "key_actions": ["open", "next_mode", "none", "next_effect"]}
        sw.render()
        self.assertIn("Sonraki ışık efekti", [sw.aura_key.itemText(i) for i in range(sw.aura_key.count())])
        status = dict(self.w.status)
        del status["aura_key"]                                       # a service from before the Aura key
        self.w.status = status
        sw.render()
        self.assertTrue(sw.aura_key_row.isHidden())
        self.assertFalse(sw.rog_key.isHidden())


class TestKeyEvents(SettingsBase):
    def test_waiter_emits_new_events_only(self):
        waiter = A.KeyWaiter()
        got, requests = [], []
        waiter.actions.connect(lambda events: got.append(events))
        replies = iter((
            {"open": 0, "seq": 3, "events": [{"seq": 3, "action": "mic_mute"}]},   # before the app: ignored
            {"open": 0, "seq": 5, "events": [{"seq": 4, "action": "mic_mute"}, {"seq": 5, "action": "overdrive",
                                                                               "value": 1}]},
            A.DaemonError("restart"),
            {"open": 0, "seq": 0, "events": []},
            {"open": 0, "seq": 1, "events": [{"seq": 1, "action": "camera", "value": False}, "junk"]}))

        def fake_call(cmd, **kw):
            requests.append(kw.get("since_seq", "absent"))
            try:
                reply = next(replies)
            except StopIteration:
                waiter.stopped.set()
                return {"open": 0, "seq": 1, "events": []}
            if isinstance(reply, Exception):
                raise reply
            return reply
        with patch.object(A, "call", side_effect=fake_call), patch.object(waiter.stopped, "wait"):
            waiter.run()
        self.assertEqual(got, [[{"seq": 4, "action": "mic_mute"}, {"seq": 5, "action": "overdrive", "value": 1}],
                               [{"seq": 1, "action": "camera", "value": False}]])
        self.assertEqual(requests[:5], [0, 3, 5, 0, 0])

    def test_waiter_with_an_old_service_sends_no_since_seq_after_the_first(self):
        waiter = A.KeyWaiter()
        requests = []

        def fake_call(cmd, **kw):
            requests.append(kw.get("since_seq", "absent"))
            if len(requests) == 3:
                waiter.stopped.set()
            return {"open": 0}
        with patch.object(A, "call", side_effect=fake_call):
            waiter.run()
        self.assertEqual(requests, [0, "absent", "absent"])

    def run_events(self, events, **patches):
        shown = []
        with patch.object(self.w.tray, "showMessage", side_effect=lambda *a: shown.append(a[1])), \
                patch.object(A, "run_async", lambda fn, cb=None: cb(fn())), \
                patch.object(self.w, "refresh"):
            self.w._key_events(events)
        return shown

    def test_session_actions_and_notifications(self):
        with patch.object(SA, "toggle_mic", return_value=True), patch.object(SA, "toggle_speaker", return_value=False):
            shown = self.run_events([{"seq": 1, "action": "mic_mute"}, {"seq": 2, "action": "speaker_mute"}])
        self.assertEqual(shown, ["Mikrofon sessiz", "Hoparlörler açık"])
        with patch.object(SA, "toggle_mic", return_value=None):
            self.assertEqual(self.run_events([{"seq": 3, "action": "mic_mute"}]), [])
        shown = self.run_events([{"action": "overdrive", "value": 0}, {"action": "camera", "value": True},
                                 {"action": "touchpad", "value": False},
                                 {"action": "kbd_brightness", "value": 2, "max": 3},
                                 {"action": "next_effect", "value": "rainbow"}, {"action": "unknown"}])
        self.assertEqual(shown, ["Overdrive kapalı", "Kamera açık", "Dokunmatik yüzey kapalı",
                                 "Klavye parlaklığı: 2/3", "Işık: Gökkuşağı"])

    def test_notifications_can_be_turned_off(self):
        self.w.settings = FakeSettings(notifications=False)
        self.assertEqual(self.run_events([{"action": "camera", "value": True}]), [])

    def test_refresh_rate_steps_up_and_wraps(self):
        self.w.screen_rates, self.w.screen_current = [60, 240], 60
        rates = []
        with patch.object(self.w, "set_screen", side_effect=rates.append):
            shown = self.run_events([{"action": "refresh_rate"}])
            shown += self.run_events([{"action": "refresh_rate"}])
        self.assertEqual(rates, [240, 60])
        self.assertEqual(shown, ["Yenileme hızı: 240 Hz", "Yenileme hızı: 60 Hz"])
        self.w.screen_rates = []
        with patch.object(self.w, "set_screen") as set_screen:
            self.assertEqual(self.run_events([{"action": "refresh_rate"}]), [])
        set_screen.assert_not_called()


class Done:
    def __init__(self, stdout="", returncode=0):
        self.stdout, self.returncode = stdout, returncode


class TestSessionActions(unittest.TestCase):
    def test_wpctl_toggle_and_state(self):
        calls = []

        def run(args, **kw):
            calls.append(args)
            return Done("Volume: 0.32 [MUTED]\n" if args[1] == "get-volume" else "")
        with patch.object(SA.shutil, "which", side_effect=lambda name: "/usr/bin/" + name), \
                patch.object(SA.subprocess, "run", side_effect=run):
            self.assertIs(SA.toggle_mic(), True)
        self.assertEqual(calls, [["wpctl", "set-mute", "@DEFAULT_AUDIO_SOURCE@", "toggle"],
                                 ["wpctl", "get-volume", "@DEFAULT_AUDIO_SOURCE@"]])
        with patch.object(SA.shutil, "which", side_effect=lambda name: "/usr/bin/" + name), \
                patch.object(SA.subprocess, "run", return_value=Done("Volume: 0.40\n")):
            self.assertIs(SA.toggle_speaker(), False)

    def test_pactl_fallback_and_missing_tools(self):
        calls = []

        def run(args, **kw):
            calls.append(args)
            self.assertEqual(kw["env"]["LC_ALL"], "C")
            return Done("Mute: yes\n" if args[1].startswith("get") else "")
        with patch.object(SA.shutil, "which", side_effect=lambda name: "/usr/bin/pactl" if name == "pactl" else None), \
                patch.object(SA.subprocess, "run", side_effect=run):
            self.assertIs(SA.toggle_speaker(), True)
        self.assertEqual(calls[0], ["pactl", "set-sink-mute", "@DEFAULT_SINK@", "toggle"])
        with patch.object(SA.shutil, "which", return_value=None):
            self.assertIsNone(SA.toggle_mic())
            self.assertFalse(SA.audio_available())
        with patch.object(SA.shutil, "which", side_effect=lambda name: "/usr/bin/" + name), \
                patch.object(SA.subprocess, "run", return_value=Done("", 1)):
            self.assertIsNone(SA.toggle_mic())
        with patch.object(SA.shutil, "which", side_effect=lambda name: "/usr/bin/" + name), \
                patch.object(SA.subprocess, "run", side_effect=OSError):
            self.assertIsNone(SA.toggle_mic())

    def test_wpctl_toggle_with_unreadable_state_does_not_toggle_again(self):
        calls = []

        def run(args, **kw):
            calls.append(args)
            return Done("", 1 if args[1] == "get-volume" else 0)
        with patch.object(SA.shutil, "which", side_effect=lambda name: "/usr/bin/" + name), \
                patch.object(SA.subprocess, "run", side_effect=run):
            self.assertIsNone(SA.toggle_mic())
        self.assertEqual(calls, [["wpctl", "set-mute", "@DEFAULT_AUDIO_SOURCE@", "toggle"],
                                 ["wpctl", "get-volume", "@DEFAULT_AUDIO_SOURCE@"]])

    def test_next_rate(self):
        self.assertEqual(SA.next_rate([240, 60], 60), 240)
        self.assertEqual(SA.next_rate([60, 240], 240), 60)
        self.assertEqual(SA.next_rate([60, 120, 240], 90), 120)
        self.assertEqual(SA.next_rate([60, 240], None), 60)
        self.assertIsNone(SA.next_rate([], 60))


class TestScreenBrightness(SettingsBase):
    def test_powerdevil_parsing(self):
        answers = {"brightness": Done("i 5000\n"), "brightnessMax": Done("i 10000\n"),
                   "knownSafeBrightnessMin": Done("i 0\n"), "setBrightnessSilent": Done("")}
        calls = []

        def run(args, **kw):
            calls.append(args)
            return answers[args[6]]
        with patch.object(BR, "_busctl", REAL_BUSCTL), patch.object(BR.subprocess, "run", side_effect=run):
            self.assertEqual(BR.read(), (5000, 1, 10000))
            self.assertTrue(BR.write(2500))
        self.assertEqual(calls[-1][-3:], ["setBrightnessSilent", "i", "2500"])
        self.assertEqual(calls[0][:3], ["busctl", "--user", "call"])
        with patch.object(BR, "_busctl", REAL_BUSCTL), patch.object(BR.subprocess, "run", side_effect=OSError):
            self.assertIsNone(BR.read())
            self.assertFalse(BR.write(1))
        with patch.object(BR, "_busctl", REAL_BUSCTL), \
                patch.object(BR.subprocess, "run", return_value=Done("", 1)):
            self.assertFalse(BR.write(1))
        self.assertEqual((BR.to_value(5, 1, 10000), BR.to_value(0, 1, 10000), BR.to_value(100, 1, 10000)),
                         (500, 500, 10000))
        self.assertEqual(BR.to_value(5, 1, 3), 1)
        self.assertEqual(BR.to_percent(10000, 10000), 100)

    def test_one_write_at_a_time_newest_value_last_and_fallback(self):
        control = self.w.screen_brightness_control
        control.range = (1, 10000)
        jobs, fallback = [], []
        control.fallback = lambda pct, done: (fallback.append(pct), done())
        slider = self.w.screen_brightness
        with patch.object(BR, "run_async", lambda fn, cb: jobs.append((fn, cb))), \
                patch.object(BR, "write", return_value=True) as write:
            slider.setValue(40)
            slider.setValue(50)
            self.assertEqual(jobs, [])                 # the timer has not fired yet
            control.flush()
            slider.setValue(60)
            slider.setValue(70)
            control.flush()                            # a write is running: the newest waits
            self.assertEqual(len(jobs), 1)
            fn, cb = jobs.pop()
            cb(fn())
            fn, cb = jobs.pop()                        # the waiting value goes next
            cb(fn())
            self.assertEqual([c.args[0] for c in write.call_args_list], [5000, 7000])
            self.assertEqual(self.w.screen_brightness_value.text(), "70%")
        with patch.object(BR, "run_async", lambda fn, cb: cb(fn())), patch.object(BR, "write", return_value=False):
            slider.setValue(30)
            control.flush()
        self.assertEqual(fallback, [30])

    def test_debounce_timer_sends_one_write(self):
        control = self.w.screen_brightness_control
        control.range = (1, 100)
        with patch.object(BR, "run_async", lambda fn, cb: cb(fn())), patch.object(BR, "write", return_value=True) as write:
            for value in (20, 30, 40):
                self.w.screen_brightness.setValue(value)
            deadline = time.monotonic() + 2
            while not write.called and time.monotonic() < deadline:
                qa.processEvents()
                time.sleep(0.01)
        write.assert_called_once_with(40)

    def test_without_powerdevil_the_service_writes(self):
        self.w.action = lambda cmd, after=None, completed=None, **kw: self.sent.append((cmd, kw))
        control = self.w.screen_brightness_control
        control.range = None
        with patch.object(BR, "run_async", lambda fn, cb: cb(fn())):
            self.w.screen_brightness.setValue(55)
            control.flush()
        self.assertEqual(self.sent[-1], ("set_backlight", {"percent": 55}))

    def test_service_writes_run_one_at_a_time_in_order(self):
        answers = []
        self.w.action = lambda cmd, after=None, completed=None, **kw: (self.sent.append((cmd, kw)),
                                                                        answers.append(completed))
        control = self.w.screen_brightness_control
        control.range = None
        with patch.object(BR, "run_async", lambda fn, cb: cb(fn())):
            self.w.screen_brightness.setValue(40)
            control.flush()
            self.w.screen_brightness.setValue(50)
            self.w.screen_brightness.setValue(60)
            control.flush()                            # the service has not answered: the newest waits
            self.assertEqual([kw for cmd, kw in self.sent if cmd == "set_backlight"], [{"percent": 40}])
            answers.pop(0)({"ok": True})
            self.assertEqual([kw for cmd, kw in self.sent if cmd == "set_backlight"],
                             [{"percent": 40}, {"percent": 60}])
            answers.pop(0)(RuntimeError("no service"))  # an error releases the writer too
        self.assertFalse(control.writing)

    def test_row_visibility_and_dividers(self):
        w = self.w
        od = {"current": 1, "min": None, "max": None, "default": None, "choices": [0, 1]}
        w.status = {**TestHeldSelection.STATUS, "attrs": {}}
        with patch.object(A, "run_async", screen_job_inline), patch.object(A.screen, "internal", lambda: None), \
                patch.object(A.QTimer, "singleShot", lambda ms, fn: None):
            w._build_screen_buttons()
        w.render()
        self.assertTrue(w.screen_brightness_row.isHidden())
        self.assertTrue(w.screen_card.isHidden())
        w.status["backlight"] = {"name": "nvidia_wmi_ec_backlight", "brightness": 40, "max": 100, "percent": 40}
        w.render()
        self.assertFalse(w.screen_card.isHidden())
        self.assertFalse(w.screen_brightness_row.isHidden())
        self.assertTrue(w.screen_div.isHidden())
        self.assertTrue(w.screen_brightness_div.isHidden())  # alone in the card
        self.assertEqual(w.screen_brightness.value(), 40)
        w.status["attrs"]["panel_overdrive"] = od
        w.render()
        self.assertFalse(w.screen_brightness_div.isHidden())
        self.assertTrue(w.screen_div.isHidden())
        info = {"name": "eDP-1", "current": 240, "rates": {60: 1, 240: 2}}
        with patch.object(A, "run_async", screen_job_inline), patch.object(A.screen, "internal", lambda: info):
            w._build_screen_buttons()
        self.assertFalse(w.screen_div.isHidden())
        self.assertFalse(w.screen_brightness_div.isHidden())
        del w.status["attrs"]["panel_overdrive"]
        w.render()
        self.assertFalse(w.screen_div.isHidden())              # rate, then brightness: one line
        self.assertTrue(w.screen_brightness_div.isHidden())
        self.assertIsNot(w.screen_brightness_row, w.brightness_row)   # the keyboard row keeps its name

    def test_powerdevil_answer_shows_the_row(self):
        w = self.w
        w.status = {**TestHeldSelection.STATUS, "attrs": {}}
        control = w.screen_brightness_control
        deadline = time.monotonic() + 2
        while control.reading and time.monotonic() < deadline:   # the read started with the window
            qa.processEvents()
            time.sleep(0.01)
        self.assertFalse(control.available)
        with patch.object(BR, "run_async", lambda fn, cb: cb(fn())), \
                patch.object(BR, "read", return_value=(2500, 1, 10000)):
            control.refresh(force=True, done=w._screen_brightness_read)
        self.assertTrue(control.available)
        self.assertFalse(w.screen_brightness_row.isHidden())
        self.assertEqual(w.screen_brightness.value(), 25)


class _MouseEv:
    """A mouse event with a position and, optionally, the keyboard modifiers."""

    def __init__(self, p, shift=False):
        self.p, self.shift = p, shift

    def position(self):
        return self.p

    def modifiers(self):
        return Qt.ShiftModifier if self.shift else Qt.NoModifier


class TestCurveGroupDrag(CardwireIsolation):
    """Item 17: Shift drags the whole curve; the spacing stays and the group stops at the edges."""

    def setUp(self):
        super().setUp()
        self.F = sys.modules[A.FansWindow.__module__]
        self.ed = self.F.CurveEditor("CPU", "cpu")
        self.ed.resize(600, 300)
        self.curve = [30, 40, 50, 60, 70, 80, 90, 100, 10, 20, 30, 40, 50, 60, 70, 80]
        self.ed.set_curve(list(self.curve))

    def drag(self, dx, dy, shift=True, point=3, release=True):
        from PySide6.QtCore import QPointF
        at = self.ed._pt(point)
        self.ed.mousePressEvent(_MouseEv(at, shift))
        self.ed.mouseMoveEvent(_MouseEv(QPointF(at.x() + dx, at.y() + dy), shift))
        if release:
            self.ed.mouseReleaseEvent(None)

    def px(self, deg=0, pct=0):
        a = self.ed._area()
        return deg / (self.F.T_MAX - self.F.T_MIN) * a.width(), -pct / 100 * a.height()

    def test_shift_moves_every_point_by_the_same_amount(self):
        dx, dy = self.px(5, 10)
        self.drag(dx, dy)
        temps, speeds = self.ed.curve[:8], self.ed.curve[8:]
        self.assertEqual(temps, [t + 5 for t in self.curve[:8]])
        self.assertEqual(speeds, [s + 10 for s in self.curve[8:]])
        self.assertEqual(self.ed.curve, self.F.fix_curve(self.ed.curve))
        for j in range(8):
            self.assertGreaterEqual(speeds[j], self.F.point_floor(j, temps[j]))

    def test_speeds_are_capped_at_100(self):
        dx, dy = self.px(0, 40)
        self.drag(dx, dy)
        self.assertEqual(self.ed.curve[8:], [50, 60, 70, 80, 90, 100, 100, 100])

    def test_the_group_stops_at_both_edges_with_its_spacing(self):
        self.drag(*self.px(-200, 0))
        self.assertEqual(self.ed.curve[:8], [20, 30, 40, 50, 60, 70, 80, 90])
        self.ed.set_curve(list(self.curve))
        self.drag(*self.px(200, 0))
        self.assertEqual(self.ed.curve[:8], [40, 50, 60, 70, 80, 90, 100, 110])

    def test_lowering_speeds_stops_at_the_safety_floor(self):
        self.drag(*self.px(0, -100))
        for j, (t, s) in enumerate(zip(self.ed.curve[:8], self.ed.curve[8:])):
            self.assertEqual(s, max(0, self.F.point_floor(j, t)), j)
        self.assertGreaterEqual(self.ed.curve[15], self.F.point_floor(7, 100))

    def test_a_curve_already_outside_the_chart_does_not_jump(self):
        low = [10, 20, 30, 40, 50, 60, 70, 110, 10, 20, 30, 40, 50, 60, 70, 100]
        self.ed.set_curve(list(low))
        self.drag(0, 0, point=1, release=False)
        self.assertEqual(self.ed.curve, low)
        self.ed.mouseReleaseEvent(None)

    def test_without_shift_only_one_point_moves(self):
        dx, dy = self.px(3, 0)
        self.drag(dx, dy, shift=False)
        self.assertEqual(self.ed.curve[:8], [30, 40, 50, 63, 70, 80, 90, 100])

    def test_shift_pressed_mid_drag_does_not_jump(self):
        from PySide6.QtCore import QPointF
        at = self.ed._pt(3)
        self.ed.mousePressEvent(_MouseEv(at))
        dx, _dy = self.px(4, 0)
        self.ed.mouseMoveEvent(_MouseEv(QPointF(at.x() + dx, at.y())))         # one point, no Shift
        before = list(self.ed.curve)
        self.ed.mouseMoveEvent(_MouseEv(QPointF(at.x() + dx, at.y()), True))   # Shift now: nothing moves yet
        self.assertEqual(self.ed.curve, before)
        dx2, _dy = self.px(6, 0)
        self.ed.mouseMoveEvent(_MouseEv(QPointF(at.x() + dx2, at.y()), True))
        self.assertEqual(self.ed.curve[:8], [t + 2 for t in before[:8]])
        self.ed.mouseMoveEvent(_MouseEv(QPointF(at.x() + dx2, at.y())))        # released: still no jump
        self.assertEqual(self.ed.curve[:8], [t + 2 for t in before[:8]])
        self.ed.mouseReleaseEvent(None)

    def test_release_emits_changed_once(self):
        seen = []
        self.ed.changed.connect(lambda: seen.append(1))
        self.drag(*self.px(5, 5))
        self.assertEqual(seen, [1])
        self.assertEqual(self.ed.curve, self.F.fix_curve(self.ed.curve))

    def test_the_hint_is_shown_under_the_curves(self):
        w = A.MainWindow()
        w.busy = True
        w.status = {"mode": 0, "fan_curves": ["cpu"], "attrs": {},
                    "modes": [{"id": 0, "name": "Dengeli", "base": 0, "builtin": True}]}
        with patch.object(self.F, "run_async"):
            f = A.FansWindow(w)
        texts = [lb.text() for lb in f.findChildren(A.QLabel)]
        self.assertIn("Tüm noktaları birlikte sürüklemek için Shift tuşunu basılı tutun", texts)
        w.status["fan_curves"] = []
        with patch.object(self.F, "run_async"):
            f = A.FansWindow(w)
        self.assertNotIn("Tüm noktaları birlikte sürüklemek için Shift tuşunu basılı tutun",
                         [lb.text() for lb in f.findChildren(A.QLabel)])
        w.quitting = True
        w.tray.hide()


class TestFanResponsePanel(CardwireIsolation):
    """Item 18: the opt-in switch and the two levels under the fan curves."""

    def setUp(self):
        super().setUp()
        self.F = sys.modules[A.FansWindow.__module__]
        self.w = A.MainWindow()
        self.w.busy = True
        self.w.status = {"mode": 0, "fan_curves": ["cpu"], "attrs": {},
                         "modes": [{"id": 0, "name": "Dengeli", "base": 0, "builtin": True}],
                         "fan_response": {"enabled": True, "supported": True, "default_up": 2,
                                          "default_down": 3, "up": None, "down": None}}

    def tearDown(self):
        self.w.quitting = True
        self.w.tray.hide()

    def page(self, entry=None):
        with patch.object(self.F, "run_async"):
            f = A.FansWindow(self.w)
            f._show_entry({"mode": {"fans_apply": False, "power_apply": False, "ppt": {}, "nv": {},
                                    **(entry or {})}})
        return f

    def apply_data(self, f):
        sent = []
        with patch.object(self.w, "call", lambda cmd, **kw: sent.append((cmd, kw)) or {}), \
                patch.object(self.w, "refresh"), \
                patch.object(self.F, "run_async", lambda fn, cb: cb(fn())):
            f._apply()
        return next(kw["data"] for cmd, kw in sent if cmd == "update_mode")

    def test_levels_shown_only_when_supported(self):
        f = self.page()
        self.assertTrue(f.fan_resp_switch.isChecked())
        self.assertFalse(f.hyst_up.isHidden())
        self.assertFalse(f.hyst_down.isHidden())
        self.assertEqual(f.hyst_up.value.text(), "Düşük")
        self.assertEqual(f.hyst_down.value.text(), "Orta")
        self.w.status["fan_response"] = {"enabled": False, "supported": False}
        f = self.page()
        self.assertFalse(f.fan_resp_switch.isChecked())
        self.assertTrue(f.hyst_up.isHidden())
        self.assertNotIn("hyst_up", self.apply_data(f))
        del self.w.status["fan_response"]
        f = self.page()
        self.assertIsNone(f.fan_resp_switch)
        self.assertIsNone(f.hyst_up)
        self.assertNotIn("hyst_up", self.apply_data(f))

    def test_mode_info_sits_on_the_levels_and_the_switch_says_it_is_global(self):
        """The levels belong to the mode; the switch itself is one setting for every mode, and its own info says
        so (with what On and Off do), so it does not borrow the levels' "whole mode" text."""
        f = self.page()
        self.assertIsNotNone(f.hyst_up.info)
        self.assertIsNotNone(f.hyst_down.info)
        switch_row = f.fan_resp_switch.parentWidget()
        infos = [w for w in switch_row.findChildren(QWidget) if w.objectName() == "info"]
        self.assertEqual(len(infos), 1)
        self.assertIn(i18n._(
            "On: you set how fast the fans speed up and slow down with the sliders below. Off: the laptop's own "
            "setting is used. Takes effect at once, in every mode."), infos[0].toolTip())

    def test_moving_a_level_marks_unsaved_without_sending(self):
        f = self.page()
        sent = []
        with patch.object(self.w, "call", lambda cmd, **kw: sent.append(cmd) or {}):
            f.hyst_up.slider.setValue(5)
        self.assertEqual(sent, [])
        self.assertTrue(f.unsaved)
        self.assertEqual(f.hyst_up.value.text(), "Çok yüksek")

    def test_apply_sends_levels_and_none_for_the_firmware_value(self):
        f = self.page()
        f.hyst_up.slider.setValue(5)
        data = self.apply_data(f)
        self.assertEqual((data["hyst_up"], data["hyst_down"]), (5, None))

    def test_saved_levels_are_loaded(self):
        f = self.page({"hyst_up": 4, "hyst_down": 1})
        self.assertEqual((f.hyst_up.slider.value(), f.hyst_down.slider.value()), (4, 1))
        self.assertFalse(f.unsaved)

    def test_switch_asks_the_service_and_reverts_on_refusal(self):
        self.w.status["fan_response"] = {"enabled": False, "supported": False}
        f = self.page()
        calls = []

        def refuse(cmd, **kw):
            calls.append((cmd, kw))
            raise A.DaemonError("Fan response is not available on this device")
        with patch.object(self.w, "call", refuse), \
                patch.object(self.F, "run_async", lambda fn, cb: cb(self._run(fn))):
            f.fan_resp_switch.setChecked(True)
        self.assertEqual(calls, [("set_fan_response", {"on": True})])
        self.assertFalse(f.fan_resp_switch.isChecked())
        self.assertIn("Fan tepkisi", f.result.text())
        on = {"enabled": True, "supported": True, "default_up": 2, "default_down": 3, "up": None, "down": None}
        with patch.object(self.w, "call", lambda cmd, **kw: {"fan_response": on}), \
                patch.object(self.F, "run_async", lambda fn, cb: cb(fn())):
            f.fan_resp_switch.setChecked(True)
        self.assertTrue(f.fan_resp_switch.isChecked())
        self.assertFalse(f.hyst_up.isHidden())
        self.assertEqual(f.hyst_down.slider.value(), 3)

    @staticmethod
    def _run(fn):
        try:
            return fn()
        except Exception as e:  # what run_async hands to the callback
            return e


if __name__ == "__main__":
    unittest.main()


# ---- System information, Diagnostics, Updates and files ----------------------------------------

import json  # noqa: E402

from boreas.gui import diagnostics as GD  # noqa: E402
from boreas.gui import sysinfo as GS  # noqa: E402
from boreas.gui import updates as GU  # noqa: E402

SECTIONS = [{"id": "system", "title": "System", "rows": [("Model", "ROG Strix G713PV_G713PV"),
                                                         ("Kernel", "6.18.67-1-cachyos-lts")]},
            {"id": "cpu", "title": "Processor", "rows": [("Cores", "12")]},
            {"id": "memory", "title": "Memory", "rows": []},
            {"id": "boreas", "title": "Boreas", "rows": [("Boreas version", A.__version__)]}]


def sync(fn, cb=None):
    """run_async without a thread: the tests see the result at once."""
    try:
        result = fn()
    except Exception as e:  # noqa: BLE001  (run_async hands exceptions to the callback too)
        result = e
    if cb:
        cb(result)


class InfoWindowBase(CardwireIsolation):
    def setUp(self):
        super().setUp()
        for target in (A, GS, GD, GU):
            p = patch.object(target, "run_async", sync)
            p.start()
            self.addCleanup(p.stop)
        with patch.object(A, "QSettings", lambda *args: FakeSettings()), \
                patch.object(A.QTimer, "singleShot", lambda *args: None), \
                patch.object(A, "run_async", lambda *a, **k: None):
            self.w = A.MainWindow()
        self.w.timer.stop()
        self.w.update_timer.stop()
        self.w.busy = False
        self.w.status = {**TestHeldSelection.STATUS, "version": A.__version__}
        self.w.status_error = ""

    def tearDown(self):
        for name in ("system_info_window", "updates_window", "diagnostics_window", "settings_window"):
            window = getattr(self.w, name)
            if window is not None:
                window.close()
        self.w.quitting = True
        self.w.tray.hide()
        self.w.close()


class TestSystemInfoWindow(InfoWindowBase):
    def test_cards_copy_and_diagnostics(self):
        # patched before the window is built: the button keeps the slot it was wired to
        diag_patch = patch.object(self.w, "open_diagnostics")
        diag = diag_patch.start()
        self.addCleanup(diag_patch.stop)
        with patch.object(GS.sysinfo, "collect", return_value=SECTIONS) as collect:
            self.w.open_system_info()
        si = self.w.system_info_window
        collect.assert_called_once()
        self.assertEqual(collect.call_args.args[0]["version"], A.__version__)
        self.assertEqual(set(si.cards), {"system", "cpu", "boreas"})   # an empty section has no card
        self.assertEqual(si.windowTitle(), "Sistem bilgisi")
        texts = [label.text() for label in si.cards["system"].findChildren(A.QLabel)]
        self.assertIn("Sistem", texts)
        self.assertIn("Çekirdek", texts)
        self.assertIn("6.18.67-1-cachyos-lts", texts)
        si.copy()
        self.assertEqual(qa.clipboard().text(), GS.sysinfo.to_text(SECTIONS))
        self.assertIn("Kernel: 6.18.67-1-cachyos-lts", qa.clipboard().text())   # English in every language
        self.assertEqual(si.copy_button.text(), "Kopyalandı")
        diag.assert_not_called()
        si.diagnostics_button.click()
        diag.assert_called_once()

    def test_row_values_are_translated_but_the_copy_stays_english(self):
        sections = [{"id": "boreas", "title": "Boreas", "rows": [
            ("Installed as", "package (pacman)"), ("Keyboard lighting", "not found"),
            ("asus-armoury", "12 attributes"), ("CPU temperature module", "loaded")]},
            {"id": "battery", "title": "Battery", "rows": [
                ("Charge", "80% (Charging)"), ("Health", "91% (60.1 / 66.0 Wh, 312 cycles)")]},
            {"id": "network", "title": "Network", "rows": [("wlan0", "Wi-Fi · iwlwifi · up")]},
            {"id": "graphics", "title": "Graphics", "rows": [("Power", "suspended")]},
            {"id": "storage", "title": "Storage", "rows": [("sda", "Kingston · 64 GB · SSD, removable")]}]
        with patch.object(GS.sysinfo, "collect", return_value=sections):
            self.w.open_system_info()
        si = self.w.system_info_window
        texts = [label.text() for card in si.cards.values() for label in card.findChildren(A.QLabel)]
        for want in ("paket (pacman)", "bulunamadı", "12 öznitelik", "yüklü", "80% (şarj oluyor)",
                     "91% (60.1 / 66.0 Wh, 312 döngü)", "Wi-Fi · iwlwifi · up", "uykuda",
                     "Kingston · 64 GB · SSD, çıkarılabilir"):
            self.assertIn(want, texts)
        si.copy()
        self.assertIn("Keyboard lighting: not found", qa.clipboard().text())
        self.assertIn("Installed as: package (pacman)", qa.clipboard().text())

    def test_a_stale_status_is_not_used_when_the_service_is_gone(self):
        self.w.status_error = "Could not connect to boreasd"
        with patch.object(GS.sysinfo, "collect", return_value=SECTIONS) as collect:
            self.w.open_system_info()
        self.assertIsNone(collect.call_args.args[0])

    def test_refresh_keeps_the_window_as_tall_as_its_cards(self):
        """Refresh rebuilt the cards inside the shown window and measured them before Qt showed them, so the
        window shrank to its minimum height with one card left in view."""
        sections = SECTIONS + [{"id": f"extra{i}", "title": "Network", "rows": [("wlan0", "Wi-Fi · up")] * 3}
                               for i in range(4)]
        with patch.object(GS.sysinfo, "collect", return_value=sections):
            self.w.open_system_info()
            si = self.w.system_info_window
            qa.processEvents()
            first = si.height()
            si.refresh_button.click()
        self.assertGreater(first, A.uv(320))
        self.assertEqual(si.height(), first)

    def test_a_newer_read_wins(self):
        jobs = []
        with patch.object(GS, "run_async", lambda fn, cb: jobs.append(cb)):
            self.w.open_system_info()
            self.w.system_info_window.refresh()
        jobs[0](SECTIONS[:1])                 # the older answer comes late: dropped
        self.assertEqual(self.w.system_info_window.cards, {})
        jobs[1](SECTIONS)
        self.assertIn("cpu", self.w.system_info_window.cards)


class TestSettingsAboutRow(InfoWindowBase):
    def test_buttons_open_the_windows_and_the_window_fits(self):
        self.w.open_settings()
        sw = self.w.settings_window
        self.assertEqual(sw.system_info_button.text(), "Sistem bilgisi…")
        self.assertEqual(sw.updates_button.text(), "Güncellemeler ve dosyalar…")
        self.assertFalse(sw.about_card.isHidden())
        # the About row is the last card of the Appearance tab
        self.assertIn("appearance", sw.visible_pages())
        scroll, content = sw.pages["appearance"]
        self.assertTrue(scroll.isAncestorOf(sw.about_card))
        self.assertEqual(content.layout().indexOf(sw.about_card), content.layout().indexOf(sw.interface_card) + 1)
        screen = sw.screen().availableGeometry()
        # as tall as the tallest tab, never more than 90 % of the screen's height (the rest scrolls)
        self.assertLessEqual(sw.height(), max(A.uv(320), int(screen.height() * 0.9)))
        self.assertLessEqual(sw.height(), screen.height())
        self.assertLessEqual(sw.width(), screen.width())
        sw.show_page("appearance")
        qa.processEvents()
        self.assertTrue(sw.about_card.isVisible())
        with patch.object(GS.sysinfo, "collect", return_value=SECTIONS):
            sw.system_info_button.click()
        self.assertTrue(self.w.system_info_window.isVisible())
        with patch.object(GU.firmware, "fetch_bios", return_value=[]), \
                patch.object(GU.sysfiles, "check", return_value=[]):
            sw.updates_button.click()
        self.assertTrue(self.w.updates_window.isVisible())


class TestDiagnosticsDialog(InfoWindowBase):
    def open(self, reply):
        def call(cmd, **kw):
            self.calls.append((cmd, kw))
            if isinstance(reply, Exception):
                raise reply
            return {"text": reply}
        self.calls = []
        with patch.object(self.w, "call", call):
            self.w.open_diagnostics()
        return self.w.diagnostics_window

    def test_shows_scrubbed_text_and_copies(self):
        home = os.path.expanduser("~")
        dlg = self.open(f"== Boreas ==\nconfig {home}/.config/boreas\n")
        self.assertEqual(self.calls, [("diagnostics", {"timeout": 40})])
        shown = dlg.view.toPlainText()
        self.assertIn("config ~/.config/boreas", shown)
        self.assertNotIn(home, shown)
        dlg.copy()
        self.assertEqual(qa.clipboard().text(), shown)
        self.assertTrue(dlg.message.isHidden())

    def test_report_opens_a_short_prefilled_form(self):
        import getpass
        dlg = self.open("== Boreas ==\n" + "z" * 100_000)
        with patch.object(GD.QDesktopServices, "openUrl") as open_url:
            dlg.report()
        url = open_url.call_args.args[0].toString()
        self.assertTrue(url.startswith("https://github.com/Yusuf-Yonturk/boreas/issues/new?template=bug_report.yml"))
        self.assertLess(len(url), 2000)
        self.assertIn("&version=", url)
        user = getpass.getuser()
        if len(user) > 3:
            self.assertNotIn(user, url)
        self.assertLessEqual(len(qa.clipboard().text()), GD.diagnostics.ISSUE_LIMIT)
        self.assertIn("Tanılama kutusuna", dlg.message.text())

    def test_service_down_shows_the_local_part(self):
        dlg = self.open(A.DaemonError("down"))
        self.assertIn("(service not running", dlg.view.toPlainText())
        self.assertEqual(dlg.message.text(), "Servis çalışmıyor: yalnızca sistem bölümü gösteriliyor.")

    def test_an_older_running_service_is_not_called_down(self):
        dlg = self.open(A.DaemonError("Unknown command: diagnostics"))
        self.assertIn("(the running service is older", dlg.view.toPlainText())
        self.assertNotIn("(service not running", dlg.view.toPlainText())
        self.assertEqual(dlg.message.text(), "Yeni sürümü kullanmak için servisi yeniden başlatın")
        self.assertTrue(dlg.copy_button.isEnabled())

    def test_local_part_ignores_a_stale_status(self):
        self.w.status_error = "Could not connect to boreasd"
        with patch.object(GD.diagnostics, "build_local", return_value="local\n") as local:
            self.open(A.DaemonError("down"))
        self.assertIsNone(local.call_args.args[0])

    def test_save_writes_a_private_file(self):
        dlg = self.open("secret text\n")
        folder = tempfile.mkdtemp(prefix="boreas-diag-")
        path = os.path.join(folder, "out.txt")
        with open(path, "w") as f:
            f.write("old")
        os.chmod(path, 0o644)
        with patch.object(GD.QFileDialog, "getSaveFileName", return_value=(path, "")):
            dlg.save()
        with open(path) as f:
            self.assertEqual(f.read(), "secret text\n")
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        self.assertIn(path, dlg.message.text())
        with patch.object(GD.QFileDialog, "getSaveFileName", return_value=(folder + "/no/such/x", "")):
            dlg.save()
        self.assertIn("Dosya kaydedilemedi", dlg.message.text())


BIOS_ENTRIES = [
    {"group": "BIOS", "firmware": False, "windows": False, "title": "BIOS for ASUS EZ Flash Utility",
     "version": "337", "build": 337, "date": "2026/01/01", "size": "12 MB",
     "url": "https://dlcdnets.asus.com/x/G713PVAS337.zip", "sha256": "b" * 64, "notes": "<b>bold</b>", "latest": True},
    {"group": "BIOS", "firmware": False, "windows": False, "title": "BIOS for ASUS EZ Flash Utility",
     "version": "336", "build": 336, "date": "2025/10/07", "size": "12 MB",
     "url": "https://dlcdnets.asus.com/x/G713PVAS336.zip", "sha256": "", "notes": "", "latest": False},
    {"group": "BIOS Update(Windows)", "firmware": False, "windows": True, "title": "BIOS Update for Windows",
     "version": "337", "build": 337, "date": "2026/01/01", "size": "12 MB",
     "url": "https://dlcdnets.asus.com/x/u.exe", "sha256": "", "notes": "", "latest": True}]


class TestUpdatesWindow(InfoWindowBase):
    def setUp(self):
        super().setUp()
        for obj, name, value in ((GU.firmware, "identity", lambda: ("G713PV", 336)),
                                 (GU.firmware, "is_rog", lambda product=None: True),
                                 (GU.update, "packaged", lambda: None)):
            p = patch.object(obj, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.files = [{"id": "program", "label": "Program files", "path": "/usr/lib/boreas/boreas", "state": "ok",
                       "detail": A.__version__}]
        p = patch.object(GU.sysfiles, "check", side_effect=lambda status: self.files)
        self.check = p.start()
        self.addCleanup(p.stop)

    def test_nothing_is_fetched_before_the_window_opens(self):
        with patch.object(GU.firmware, "fetch_bios") as fetch:
            uw = GU.UpdatesWindow(self.w)
            fetch.assert_not_called()
            self.check.assert_not_called()
            uw.close()

    def test_bios_rows_states_and_download(self):
        with patch.object(GU.firmware, "fetch_bios", return_value=BIOS_ENTRIES) as fetch:
            self.w.open_updates()
        fetch.assert_called_once_with("G713PV", True)
        uw = self.w.updates_window
        rows = uw.findChildren(A.QWidget, "biosrow")
        self.assertEqual([r.property("state") for r in rows], ["update", "ok"])  # no Windows installer
        dots = [d.property("state") for d in uw.findChildren(A.QLabel, "dot")]
        self.assertIn("update", dots)
        self.assertEqual(uw.bios_identity.text(), "G713PV · Kurulu sürüm 336")
        self.assertIn("Denetlendi", uw.bios_checked.text())
        self.assertEqual(rows[0].toolTip(), "<p>&lt;b&gt;bold&lt;/b&gt;</p>")
        download = [b for b in rows[0].findChildren(A.QPushButton) if b.text() == "İndir"][0]
        with patch.object(GU.QDesktopServices, "openUrl") as open_url:
            download.click()
        self.assertEqual(open_url.call_args.args[0].toString(), "https://dlcdnets.asus.com/x/G713PVAS337.zip")
        checksum = [b for b in rows[0].findChildren(A.QPushButton) if b.text() == "Sağlama toplamını kopyala"][0]
        checksum.click()
        self.assertEqual(qa.clipboard().text(), "b" * 64)
        self.assertTrue(self.w.settings.value(GU.CACHE_KEY))
        # the newest build of the group is marked, the older one is not
        self.assertEqual([r.property("latest") for r in rows], [True, False])
        first = [label.text() for label in rows[0].findChildren(A.QLabel)]
        second = [label.text() for label in rows[1].findChildren(A.QLabel)]
        self.assertTrue(any(t.startswith("En yeni · ") for t in first))
        self.assertFalse(any("En yeni" in t for t in second))
        # the legend names the three dot colors
        legend = [label.text() for label in uw.bios_legend.findChildren(A.QLabel)]
        for want in ("Güncel", "Güncelleme var", "Denetlenemiyor"):
            self.assertIn(want, legend)
        self.assertEqual(len(uw.bios_legend.findChildren(A.QLabel, "dot")), 3)

    def test_cache_and_offline(self):
        self.w.settings.setValue(GU.CACHE_KEY, json.dumps({"model": "G713PV", "fetched_at": time.time() - 60,
                                                             "entries": BIOS_ENTRIES[:1]}))
        with patch.object(GU.firmware, "fetch_bios") as fetch:
            self.w.open_updates()
        fetch.assert_not_called()
        uw = self.w.updates_window
        self.assertEqual(len(uw.findChildren(A.QWidget, "biosrow")), 1)
        with patch.object(GU.firmware, "fetch_bios", side_effect=OSError("offline")):
            uw.fetch_bios()
        self.assertEqual(uw.bios_state.text(), "ASUS'a ulaşılamadı: offline")
        self.assertTrue(uw.bios_refresh.isEnabled())
        self.w.settings.setValue(GU.CACHE_KEY, json.dumps({"model": "G713PV", "fetched_at": time.time() - 90000,
                                                             "entries": []}))
        with patch.object(GU.firmware, "fetch_bios", return_value=[]) as fetch:
            uw.open_bios()
        fetch.assert_called_once()
        self.assertEqual(uw.bios_state.text(), "Bu model için BIOS listesi bulunamadı.")

    def test_system_files_card(self):
        with patch.object(GU.firmware, "fetch_bios", return_value=[]):
            self.w.open_updates()
        uw = self.w.updates_window
        self.assertFalse(uw.files_toggle.isChecked())
        self.assertTrue(uw.files_body.isHidden())
        self.assertEqual(uw.files_summary.text(), "Tüm dosyalar yerinde.")
        self.files = [{"id": "commands", "label": "Commands", "path": "/usr/bin", "state": "missing",
                       "detail": "boreasd"},
                      {"id": "handover", "label": "Hand-over of the laptop controls", "path": "", "state": "warning",
                       "detail": "Enable Boreas"},
                      {"id": "kind", "label": "Installed by a package: {owner}", "path": "pacman", "state": "info",
                       "detail": ""}]
        with patch.object(self.w, "offer_setup") as offer:  # the rows are built by this recheck
            uw.recheck.click()
        self.assertEqual(self.check.call_count, 2)
        self.assertTrue(uw.files_toggle.isChecked())
        self.assertFalse(uw.files_body.isHidden())
        self.assertTrue(uw.files_toggle.property("problem"))
        self.assertIn(GU.RED, uw.files_toggle.styleSheet())
        texts = [label.text() for label in uw.files_body.findChildren(A.QLabel)]
        self.assertIn("Paketle kurulmuş: pacman", texts)
        enable = [b for b in uw.files_body.findChildren(A.QPushButton) if b.text() == "Boreas'ı etkinleştir"]
        self.assertEqual(len(enable), 1)
        offer.assert_not_called()
        enable[0].click()
        offer.assert_called_once()

    def test_beta_switch(self):
        with patch.object(GU.firmware, "fetch_bios", return_value=[]):
            self.w.open_updates()
        uw = self.w.updates_window
        self.assertFalse(uw.beta_line.isHidden())
        self.assertFalse(uw.beta.isChecked())
        with patch.object(self.w, "check_updates") as check:
            uw.beta.click()
        check.assert_called_once()
        self.assertEqual(self.w.settings.value("update_channel"), "beta")
        self.assertEqual(self.w._update_channel(), "beta")
        with patch.object(GU.update, "packaged", lambda: "pacman"), patch.object(A.update, "packaged", lambda: "pacman"):
            uw.render_channel()
            self.assertTrue(uw.beta_line.isHidden())
            self.assertEqual(uw.packaged_text.text(), "Paket yöneticiniz (pacman) tarafından güncellenir.")
            self.assertEqual(self.w._update_channel(), "stable")


class TestUpdateChannel(InfoWindowBase):
    def setUp(self):
        super().setUp()
        os.environ.pop("BOREAS_NO_UPDATE_CHECK", None)
        self.addCleanup(os.environ.__setitem__, "BOREAS_NO_UPDATE_CHECK", "1")
        p = patch.object(A.update, "packaged", lambda: None)
        p.start()
        self.addCleanup(p.stop)

    def test_stored_values_are_sanitized(self):
        for stored, want in (("beta", "beta"), ("nightly", "stable"), (None, "stable"), (1, "stable")):
            self.w.settings.values["update_channel"] = stored
            self.assertEqual(self.w._update_channel(), want)

    def test_beta_offer_and_dismiss(self):
        seen = []

        def fetch(timeout=5.0, beta=False):
            seen.append(beta)
            return "9.9.9-beta.2" if beta else None
        with patch.object(A.update, "fetch_latest", fetch):
            self.w.check_updates()
            self.assertEqual((seen, self.w.update_version), ([False], ""))
            self.w.set_update_channel("beta")
            self.assertEqual(seen[-1], True)
            self.assertEqual(self.w.update_version, "9.9.9-beta.2")
            self.assertIn("Boreas 9.9.9-beta.2 (beta) çıktı.", self.w.update_info.text())
            with patch.object(A.QDesktopServices, "openUrl") as open_url:
                self.w._notice_link("notes")
            self.assertEqual(open_url.call_args.args[0].toString(),
                             "https://github.com/Yusuf-Yonturk/boreas/releases/tag/v9.9.9-beta.2")
            self.w._notice_link("hide")
            self.assertEqual(self.w.settings.values["update_dismissed"], "9.9.9-beta.2")
            self.w.check_updates()
            self.assertEqual(self.w.update_version, "")
            self.w.update_version = "9.9.9-beta.2"
            self.w.set_update_channel("stable")
            self.assertEqual(self.w.update_version, "")

    def test_a_late_beta_answer_after_beta_was_turned_off_is_dropped(self):
        jobs = []

        def fetch(timeout=5.0, beta=False):
            return "9.9.9-beta.2" if beta else None
        with patch.object(A.update, "fetch_latest", fetch), \
                patch.object(A, "run_async", lambda fn, cb: jobs.append((fn, cb))):
            self.w.set_update_channel("beta")
            self.w.set_update_channel("stable")
            # the jobs run inside the patch: outside it they would ask GitHub itself
            beta_fn, beta_cb = jobs[0]
            stable_fn, stable_cb = jobs[1]
            stable_cb(stable_fn())
            beta_cb(beta_fn())               # the beta answer comes last
        self.assertEqual(self.w._update_channel(), "stable")
        self.assertEqual(self.w.update_version, "")

    def test_an_older_check_does_not_overwrite_a_newer_one(self):
        jobs = []
        with patch.object(A, "run_async", lambda fn, cb: jobs.append(cb)):
            self.w.check_updates()
            self.w.check_updates()
        jobs[1]("9.9.9")
        jobs[0]("9.9.10")                    # the older check answers late: dropped
        self.assertEqual(self.w.update_version, "9.9.9")
