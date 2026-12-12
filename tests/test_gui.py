"""UI tests (headless): python3 -m unittest discover -s tests"""

import os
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

    def test_factory_clears_battery_limits(self):
        f = self._battery_power_panel(ac=False)
        f.same_as_ac.setChecked(False)
        f.sliders["ppt_pl1_spl"].slider.setValue(35)
        f._factory()
        self.assertTrue(f.same_as_ac.isChecked())
        self.assertFalse(f.sliders["ppt_pl1_spl"].isEnabled())
        self.assertEqual(f.sliders["ppt_pl1_spl"].slider.value(), 120)
        self.assertTrue(f.unsaved)
        data = self._power_apply_data(f)
        self.assertIsNone(data["battery"])
        self.assertFalse(data["power_apply"])
        self.assertEqual(data["ppt"], {"ppt_pl1_spl": 120})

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

    def test_factory_resets_power_too(self):
        f = A.FansWindow(self.w)
        f.mode_id = 1
        f._show_entry({"mode": {"fans_apply": True, "power_apply": True,
                                "ppt": {"ppt_pl1_spl": 90}, "nv": {}}})
        f._factory()
        self.assertFalse(f.fans_apply.isChecked())
        self.assertFalse(f.power_apply.isChecked())
        self.assertEqual(f.sliders["ppt_pl1_spl"].slider.value(), 120)

    def test_power_card_layout(self):
        self.w.status.update(cpu_governors=["default", "powersave"], cpu_temp={"min": 75, "max": 96})
        self.w.status["attrs"]["nv_temp_target"] = {"current": 87, "min": 75, "max": 87, "default": 87, "choices": None}
        f = A.FansWindow(self.w)
        f.mode_id = 0
        f.resize(600, 1200)
        f.show()
        qa.processEvents()
        spl, target = f.sliders["ppt_pl1_spl"], f.cpu_temp
        left = lambda w: w.mapTo(f, w.rect().topLeft()).x()  # noqa: E731
        for cb in (f.cpu_boost_cb, f.cpu_governor_cb):
            self.assertEqual(left(cb), left(spl.slider))  # the combo boxes start where the grooves start
        top = lambda w: w.mapTo(f, w.rect().topLeft()).y()  # noqa: E731
        self.assertLess(top(f.cpu_governor_cb), top(target))  # selectors, temperature targets, then power
        self.assertLess(top(target), top(f.sliders["nv_temp_target"]))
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
            self.assertEqual(f.cpu_temp.slider.value(), 96)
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
            self.assertEqual(f.cpu_governor_cb.currentData(), "default")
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
        f._factory()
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
            self.assertEqual(f.cpu_floor.slider.value(), 30)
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
        # GNOME has no kscreen-doctor and many TUF panels have no overdrive: no empty card.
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
        return "Güncellemeleri denetle" in [a.text() for a in w.tray.contextMenu().actions()]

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
        self.assertEqual(w.gpu_label.text(), "cardwire · standard · D3cold / suspended · 3 süreç dGPU'yu kullanıyor")
        self.assertEqual(w.gpu_label.toolTip(), ", ".join(engine["users"]))  # the PIDs stay reachable
        engine["users"] = ["systemd(1)", "kwin_wayland(1500)"]
        w.render()
        self.assertTrue(w.gpu_label.text().endswith(" · 1 süreç dGPU'yu kullanıyor"))
        engine["users"] = ["systemd(1)"]
        w.render()
        self.assertTrue(w.gpu_label.text().endswith(" · dGPU'yu yalnızca sistem servisleri tutuyor"))
        engine["users"] = []
        w.render()
        self.assertEqual(w.gpu_label.text(), "cardwire · standard · D3cold / suspended")
        self.assertEqual(w.gpu_label.toolTip(), "")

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
        self.assertEqual(self.w.gpu_label.text(), "cardwire · " + i18n._("Smart") + " · D3cold / ?")
        self.assertIn("GPU " + i18n._("Smart"), self.w.tray.toolTip())
        self.w._build_tray_menu()
        actions = [a for a in self.w.tray_menu.actions() if a.text().startswith("GPU: ")]
        self.assertEqual(len(actions), 4)
        self.assertEqual([a.text() for a in actions if a.isChecked()], ["GPU: " + i18n._("Smart")])

    def test_gpu_button_labels_fit_in_every_language_and_visible_combination(self):
        from boreas.gui import common
        from boreas.translations import ORDER
        original_style = qa.styleSheet()
        self.addCleanup(qa.setStyleSheet, original_style)
        self.addCleanup(i18n.set_language, "tr")
        common.apply_theme(qa, "dark")
        self.w.busy = True
        self.w.show()
        for lang in ("en", *ORDER):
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
        from boreas.translations import ORDER
        self.addCleanup(i18n.set_language, "tr")
        for lang in ("en", *ORDER):
            with self.subTest(lang=lang):
                i18n.set_language(lang)
                self.w.status["gpu_target"] = "smart"
                button = next(b for b in self.w.gpu_group.buttons() if b.property("key") == "smart")
                button.setText(i18n._("Smart"))
                self.render_gpu(backend="cardwire", has_optimized=False, mode="smart", has_smart=True,
                                engine={"policy": "smart", "power_state": "D3cold"})
                self.w._build_tray_menu()
                self.assertEqual(button.text(), "Smart")
                self.assertEqual(self.w.gpu_label.text(), "cardwire · Smart · D3cold / ?")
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
        self.assertEqual(self.w.gpu_label.text(), "cardwire · eco · D3cold / suspended · 1 süreç dGPU'yu kullanıyor")
        self.assertEqual(self.w.gpu_label.toolTip(), "systemd(1), steam(4000)")
        engine["users"] = []
        self.w.render()
        self.assertEqual(self.w.gpu_label.text(), "cardwire · eco · D3cold / suspended")
        self.assertEqual(self.w.gpu_label.toolTip(), "")

    def test_smart_hides_the_process_count_but_standard_keeps_it(self):
        engine = {"policy": "smart", "power_state": "D3cold", "runtime_status": "suspended",
                  "cardwire_mode": 3, "users": ["kwin_wayland(1550)", "steam(6006)"]}
        self.render_gpu(backend="cardwire", has_optimized=False, has_smart=True, mode="smart", engine=engine)
        self.assertEqual(self.w.gpu_label.text(), "cardwire · Smart · D3cold / suspended")
        self.assertEqual(self.w.gpu_label.toolTip(), "")
        engine["policy"] = "standard"
        self.render_gpu(mode="standard")
        self.assertEqual(self.w.gpu_label.text(),
                         "cardwire · standard · D3cold / suspended · 2 süreç dGPU'yu kullanıyor")
        self.assertEqual(self.w.gpu_label.toolTip(), "kwin_wayland(1550), steam(6006)")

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
                self.assertEqual(self.w.gpu_label.text(),
                                 "cardwire · standard · D0 / active · RTD3: " + rtd3)
        for rtd3 in (None, "Enabled (fine-grained)"):
            with self.subTest(rtd3=rtd3):
                engine["rtd3_status"] = rtd3
                self.render_gpu(backend="cardwire", engine=engine)
                self.assertEqual(self.w.gpu_label.text(), "cardwire · standard · D0 / active")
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
                                self.editor.aura_mode, self.editor.speed_row, self.editor.add_game_button,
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
        w.kbd_more_button.click()
        qa.processEvents()
        card = w.kbd_card.layout()
        rows = [card.itemAt(i).widget() for i in range(2, card.count())]
        self.assertEqual([r for r in rows if r.objectName() != "hline"],
                         [w.profile_row, w.effect_row, w.aura_zone_row, w.speed_row, w.brightness_row, w.kbd_more])
        more = w.kbd_more.layout()
        self.assertEqual(more.count(), 2)                    # the rows themselves are in their own window
        self.assertEqual(more.itemAt(0).widget().objectName(), "hline")
        self.assertIs(more.itemAt(1).widget(), w.kbd_more_button)
        self.assertIs(w.kbd_more_rows.window(), w.more_window)
        more_rows = w.kbd_more_rows.layout()
        self.assertEqual([more_rows.itemAt(i).widget() for i in range(more_rows.count())],
                         [*w.key_rows, w.fan_led_line, w.fan_led_row])
        self.assertEqual([r.layout().itemAt(0).widget().text() for r in (w.profile_row, w.effect_row,
                          w.aura_zone_row, w.speed_row, w.brightness_row, w.key_rows[0], w.key_rows[2], w.fan_led_row)],
                         [i18n._(label) for label in ("Profile", "Effect", "Zone colors", "Speed", "Brightness",
                                                      "ROG key", "Fan key", "Fan key color")])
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
        for control in (w.kbd_level, w.rog_key, w.fan_key, w.fan_led, w.aura_mode.parentWidget()):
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
                         [editor.more_button, editor.key_editor, editor.lighting_card, editor.games_card])
        self.assertEqual(editor.body.itemAt(0).alignment(), Qt.AlignRight | Qt.AlignAbsolute)
        self.assertFalse(w.kbd_card.isAncestorOf(editor.games_card))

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
        w.kbd_more_button.click()
        qa.processEvents()
        for control_row in (w.profile_row, w.effect_row, w.aura_zone_row, w.speed_row, w.brightness_row,
                            w.kbd_more_button, w.key_rows[0], w.key_rows[2], w.fan_led_row):
            self.assertTrue(control_row.isVisible())
            self.assertEqual(control_row.height(), A.uv(46))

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
        self.assertTrue(self.editor.games_card.isHidden())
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
        self.assertTrue(self.editor.games_card.isHidden())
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

    def test_game_bindings_show_profile_name_and_refresh_selection(self):
        dialog = self.dialog()
        self.assertEqual(dialog.bindings.item(0).text(), "game.exe")
        self.assertEqual(self.w.kbd_profile.currentText(), "Gaming")
        dialog.bindings.setCurrentRow(0)
        self.w.status["kbd_profiles"] = [self.STATUS["kbd_profiles"][0],
                                         {**self.STATUS["kbd_profiles"][1], "name": "Play"}]
        self.w.render()
        self.assertEqual(dialog.bindings.currentItem().text(), "game.exe")
        self.assertEqual(dialog.windowTitle(), i18n._("Profile: {name}").format(name="Play"))
        self.assertTrue(dialog.remove_btn.isEnabled())
        self.assertEqual(self.sent, [])


    def test_add_running_game_uses_processes_reply_and_profile_id(self):
        dialog = self.dialog()
        with patch.object(self.w, "call", return_value={"ok": True, "processes": ["game.exe", "steam"]}) as call, \
                patch.object(G, "run_async", lambda fn, cb: cb(fn())), \
                patch.object(G.QInputDialog, "getItem", return_value=("game.exe", True)) as choose:
            dialog.pick_running_action.trigger()
        call.assert_called_once_with("processes")
        choose.assert_called_once_with(dialog, i18n._("Pick running game..."), i18n._("Executable"),
                                       ["game.exe", "steam"], 0, False)
        self.assertEqual(self.sent, [("game_bind", {"match": "game.exe", "profile": "7"})])
        self.assertTrue(dialog.pick_running_action.isEnabled())


    def test_add_executable_sends_basename_including_windows_paths(self):
        self.select("1")
        dialog = self.dialog()
        for path in ("/home/player/My Games/Game.EXE", r"C:\Games\Game.EXE"):
            with self.subTest(path=path), \
                    patch.object(G.QFileDialog, "getOpenFileName", return_value=(path, "")), \
                    patch.object(G.QInputDialog, "getItem") as choose:
                dialog.add_executable_action.trigger()
            choose.assert_not_called()
            self.assertEqual(self.sent[-1], ("game_bind", {"match": "Game.EXE", "profile": "1"}))


    def test_add_executable_accepts_files_without_exe_extension(self):
        self.select("1")
        with patch.object(G.QFileDialog, "getOpenFileName", return_value=("/opt/game/start-game", "")), \
                patch.object(G.QInputDialog, "getItem") as choose:
            self.dialog().add_executable()
        choose.assert_not_called()
        self.assertEqual(self.sent, [("game_bind", {"match": "start-game", "profile": "1"})])


    def test_remove_binding_sends_match(self):
        dialog = self.dialog()
        dialog.bindings.setCurrentRow(0)
        dialog.remove_btn.click()
        self.assertEqual(self.sent, [("game_unbind", {"match": "game.exe"})])
        self.w.status["game_profiles"] = []
        self.w.render()
        self.assertEqual(dialog.bindings.count(), 0)
        self.assertFalse(dialog.remove_btn.isEnabled())

    def test_remove_without_selection_sends_nothing(self):
        self.dialog().remove_binding()
        self.assertEqual(self.sent, [])

    def test_no_profile_hides_games_and_does_not_bind(self):
        self.w.status["kbd_profiles"] = []
        dialog = self.dialog()
        self.assertTrue(dialog.games_card.isHidden())
        self.assertEqual(self.w.kbd_profile.currentText(), i18n._("Default"))
        with patch.object(G.QFileDialog, "getOpenFileName") as file, \
                patch.object(G.QInputDialog, "getItem") as choose, patch.object(self.w, "call") as call:
            dialog.add_executable()
            dialog.pick_running()
        file.assert_not_called()
        choose.assert_not_called()
        call.assert_not_called()
        self.assertEqual(self.sent, [])


    def test_cancelled_running_game_sends_nothing(self):
        dialog = self.dialog()
        with patch.object(self.w, "call", return_value={"processes": ["game.exe"]}), \
                patch.object(G, "run_async", lambda fn, cb: cb(fn())), \
                patch.object(G.QInputDialog, "getItem", return_value=("", False)):
            dialog.pick_running()
        self.assertEqual(self.sent, [])


    def test_cancelled_executable_sends_nothing(self):
        with patch.object(G.QFileDialog, "getOpenFileName", return_value=("", "")), \
                patch.object(G.QInputDialog, "getItem") as choose:
            self.dialog().add_executable()
        choose.assert_not_called()
        self.assertEqual(self.sent, [])

    def test_no_running_candidates_shows_message(self):
        with patch.object(self.w, "call", return_value={"processes": []}), \
                patch.object(G, "run_async", lambda fn, cb: cb(fn())), \
                patch.object(G.QMessageBox, "information") as info, patch.object(G.QInputDialog, "getItem") as choose:
            self.dialog().pick_running()
        self.assertEqual(info.call_args.args[2], i18n._("No running programs found."))
        choose.assert_not_called()
        self.assertEqual(self.sent, [])

    def test_process_error_shown_and_running_button_reenabled(self):
        dialog = self.dialog()
        error = A.DaemonError("Unknown keyboard profile")
        with patch.object(G, "run_async", lambda fn, cb: cb(error)), \
                patch.object(G.QMessageBox, "warning") as warning:
            dialog.pick_running()
        self.assertEqual(warning.call_args.args[2], i18n.tr_msg(str(error)))
        self.assertTrue(dialog.pick_running_action.isEnabled())
        self.assertEqual(self.sent, [])

    def test_closed_dialog_ignores_late_process_reply(self):
        dialog = self.dialog()
        callbacks = []
        with patch.object(G, "run_async", lambda fn, cb: callbacks.append(cb)):
            dialog.pick_running()
        self.assertFalse(dialog.pick_running_action.isEnabled())
        dialog.reject()
        with patch.object(G.QInputDialog, "getItem") as choose:
            callbacks[0]({"processes": ["game.exe"]})
        choose.assert_not_called()
        self.assertTrue(dialog.pick_running_action.isEnabled())
        self.assertEqual(self.sent, [])

    def test_games_list_and_active_label_are_scoped_to_current_profile(self):
        dialog = self.dialog()
        self.w.status["game_profiles"] += [{"match": "desk.exe", "profile": "1"}]
        for active in (None, {"match": "<game>&.exe", "profile": "7"}, {"match": "desk.exe", "profile": "1"}):
            with self.subTest(active=active):
                self.w.status["game_active"] = active
                self.w.render()
                self.assertEqual([dialog.bindings.item(i).text() for i in range(dialog.bindings.count())], ["game.exe"])
                expected = i18n._("now: {game}").format(game=active["match"]) if active and active["profile"] == "7" else ""
                self.assertEqual(dialog.game_now.text(), expected)
                self.assertEqual(dialog.game_now.isHidden(), not bool(expected))
                self.assertEqual(dialog.game_now.textFormat(), Qt.PlainText)
        self.select("1")
        self.assertEqual(dialog.bindings.item(0).text(), "desk.exe")
        self.select(None)
        self.assertTrue(dialog.games_card.isHidden())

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
        self.assertTrue(self.editor.games_card.isHidden())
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

    def test_games_list_scrolls_inside_editor_and_content_fits_at_1080p(self):
        from PySide6.QtCore import QRect

        self.key_state()
        self.w.status["game_profiles"] = [{"match": f"game{i}.exe", "profile": "7"} for i in range(8)]
        self.editor.deleteLater()
        self.w.profile_editor = None
        screen_type = type(qa.primaryScreen())
        with patch.object(screen_type, "availableGeometry", return_value=QRect(0, 0, 1920, 1040)):
            editor = self.dialog()
            qa.processEvents()
            games = editor.bindings
            self.assertGreater(games.verticalScrollBar().maximum(), 0)
            row_height = games.sizeHintForRow(0)
            self.assertLessEqual(2 * row_height, games.viewport().height())
            self.assertLessEqual(games.viewport().height(), 4 * row_height)
            self.assertEqual(editor.scroll.verticalScrollBar().maximum(), 0)
            button = editor.add_game_button
            self.assertTrue(button.isVisible())
            bottom = button.mapTo(editor.scroll.viewport(), button.rect().bottomLeft())
            self.assertTrue(editor.scroll.viewport().rect().contains(bottom))
            self.assertLessEqual(editor.frameGeometry().height(), 1040)
            margins = editor.layout().contentsMargins()
            self.assertEqual(editor.height(), editor.body.sizeHint().height() + margins.top() + margins.bottom())
            editor.resize(editor.width(), editor.minimumHeight())
            qa.processEvents()
            self.assertGreater(editor.scroll.verticalScrollBar().maximum(), 0)
            editor.scroll.verticalScrollBar().setValue(editor.scroll.verticalScrollBar().maximum())
            bottom = button.mapTo(editor.scroll.viewport(), button.rect().bottomLeft())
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
        button = editor.add_game_button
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

    def test_profile_change_or_close_ignores_pending_running_game_reply(self):
        dialog = self.dialog()
        for change in (lambda: self.select("1"), dialog.close):
            self.select("7")
            callbacks = []
            with patch.object(G, "run_async", lambda fn, cb: callbacks.append(cb)):
                dialog.pick_running()
            change()
            with patch.object(G.QInputDialog, "getItem") as choose:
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


    def test_missing_device_disables_inline_keyboard_and_game_menu(self):
        keys = self.key_state()
        self.w.status["aura_device"] = False
        self.w.render()
        for control in (keys.apply_button, keys.color_button, keys.off_button, keys.keyboard,
                        self.editor.more_button, self.editor.add_game_button,
                        self.editor.add_executable_action, self.editor.pick_running_action,
                        *self.editor.profile_menu.actions()):
            self.assertFalse(control.isEnabled())
        self.w.status["aura_device"] = True
        self.w.render()
        for control in (keys.apply_button, keys.keyboard, self.editor.add_executable_action,
                        self.editor.pick_running_action):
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
    """run_async stand-in: the kscreen-doctor read runs at once, other jobs are dropped."""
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
                self.assertEqual(len(threads), 1)
                self.assertIsNot(threads[0], threading.main_thread())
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
        with patch.object(screen.shutil, "which", return_value="/usr/bin/kscreen-doctor"), \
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
                         {"name": "eDP-1", "current": 240, "rates": {60: "1", 240: "2"}})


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
                         "rog_key": "open", "fan_key": "next_mode"}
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

    def test_more_row_opens_a_window_of_its_own_and_reuses_it(self):
        w = self.w
        w.status.update(aura_layout="strix17", keys_listening=True)
        w.render()
        w.show()
        self.assertTrue(w.kbd_more_button.isVisible())
        self.assertEqual(w.kbd_more_button.accessibleName(), i18n._("More"))
        self.assertFalse(w.kbd_more_button.isCheckable())
        self.assertEqual(w.kbd_more_chevron.text(), "›")
        window = w.more_window
        self.assertFalse(window.isVisible())
        self.assertTrue(all(not combo.isVisible() for combo in (w.rog_key, w.fan_key, w.fan_led)))
        card_height = w.kbd_card.sizeHint().height()
        QTest.mouseClick(w.kbd_more_button, Qt.LeftButton, pos=w.kbd_more_button.rect().center())
        qa.processEvents()
        self.assertTrue(window.isVisible())
        self.assertTrue(window.isWindow())
        self.assertIsNone(window.parent())                   # not hidden with the main window
        self.assertFalse(window.isModal())
        self.assertEqual(window.windowTitle(), i18n._("More"))
        self.assertTrue(all(combo.isVisible() for combo in (w.rog_key, w.fan_key, w.fan_led)))
        self.assertEqual(w.kbd_card.sizeHint().height(), card_height)    # the card never grows
        w.kbd_more_button.click()
        self.assertIs(w.more_window, window)
        self.assertTrue(window.isVisible())
        window.close()
        self.assertFalse(window.isVisible())

    def test_more_is_hidden_and_its_window_closed_when_no_row_is_available(self):
        w = self.w
        w.show()
        w.render()
        self.assertTrue(w.kbd_more.isHidden())
        w.status["keys_listening"] = True
        w.render()
        w.kbd_more_button.click()
        self.assertTrue(w.more_window.isVisible())
        w.status["keys_listening"] = False
        w.render()
        self.assertTrue(w.kbd_more.isHidden())
        self.assertFalse(w.more_window.isVisible())
        w.status["aura_layout"] = "strix17"
        w.render()
        self.assertFalse(w.kbd_more.isHidden())
        w.kbd_more_button.click()
        self.assertTrue(w.fan_led.isVisible())
        self.assertFalse(w.rog_key.isVisible())

    def test_more_window_follows_status_and_fits_its_rows(self):
        w = self.w
        w.status.update(aura_layout="strix17", keys_listening=True, fan_led="mode", rog_key="open")
        w.render()
        w.show()
        w.kbd_more_button.click()
        qa.processEvents()
        tall = w.more_window.height()
        self.assertEqual(w.more_window.width(), A.u(560))
        w.status = {**w.status, "fan_led": "off", "rog_key": "none"}
        w.render()
        self.assertEqual((w.fan_led.currentData(), w.rog_key.currentData()), ("off", "none"))
        w.status = {**w.status, "keys_listening": False}     # only the Fan key color is left
        w.render()
        qa.processEvents()
        self.assertLess(w.more_window.height(), tall)
        self.assertTrue(w.fan_led_line.isHidden())           # no line above a first row

    def test_key_combos_hidden_without_listener_and_shown_with_listener(self):
        self.w.show()
        self.w.render()
        self.assertTrue(all(widget.isHidden() for widget in self.w.key_rows))
        self.w.status["keys_listening"] = True
        self.w.render()
        self.w.kbd_more_button.click()
        self.assertTrue(all(widget.isVisible() for widget in self.w.key_rows))
        self.assertEqual(self.w.rog_key.currentData(), "open")
        self.assertEqual(self.w.fan_key.currentData(), "next_mode")
        self.w.status["keys_listening"] = False
        self.w.render()
        self.assertTrue(all(widget.isHidden() for widget in self.w.key_rows))

    def test_key_combos_send_all_actions_with_hold(self):
        sent = []
        self.w.action = lambda cmd, **kw: sent.append((cmd, kw))
        for key, choices in (("rog_key", ("open", "next_mode", "none")),
                             ("fan_key", ("next_mode", "none")), ("fan_led", ("mode", "off"))):
            combo = getattr(self.w, key)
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
        w.render()
        w.kbd_more_button.click()
        self.assertTrue(w.fan_led_row.isHidden())
        self.assertTrue(w.fan_led_line.isHidden())
        w.status.update(aura_layout="strix17", keys_listening=False)
        w.render()
        self.assertTrue(w.fan_led_row.isVisible())
        self.assertTrue(w.fan_led_line.isHidden())           # alone in the window: no line above it
        w.status["keys_listening"] = True
        w.render()
        self.assertTrue(w.fan_led_line.isVisible())
        w.status["keys_listening"] = False
        w.render()
        self.assertEqual(w.fan_led.currentData(), "mode")
        self.assertEqual([w.fan_led.itemText(i) for i in range(w.fan_led.count())],
                         [i18n._("Follows mode"), i18n._("Off")])
        w.status["aura_layout"] = None
        w.render()
        self.assertTrue(w.fan_led_row.isHidden())
        self.assertTrue(w.fan_led_line.isHidden())

    def test_fan_led_selection_is_held_until_fresh_status(self):
        w = self.w
        w.status.update(aura_layout="strix17", fan_led="mode")
        w.render()
        index = w.fan_led.findData("off")
        w.fan_led.setCurrentIndex(index)
        w.fan_led.activated.emit(index)
        w.render()
        self.assertEqual(w.fan_led.currentData(), "off")
        request, done = self.jobs.pop(0)
        with patch.object(A, "call", return_value={}) as call:
            done(request())
            call.assert_called_once_with("set_fan_led", value="off", timeout=90)
        _, fresh = self.jobs.pop(0)
        fresh({**w.status, "fan_led": "mode"})
        self.assertEqual(w.fan_led.currentData(), "mode")
        self.assertNotIn("fan_led", w.hold)

    def test_key_combo_choice_is_held_until_fresh_status_after_action(self):
        self.w.status["keys_listening"] = True
        self.w.render()
        self.w.rog_key.setCurrentIndex(self.w.rog_key.findData("next_mode"))
        self.w.rog_key.activated.emit(self.w.rog_key.currentIndex())
        self.w.render()
        self.assertEqual(self.w.rog_key.currentData(), "next_mode")
        _, done = self.jobs.pop(0)
        done({})
        _, fresh = self.jobs.pop(0)
        fresh({**self.w.status, "rog_key": "none"})
        self.assertEqual(self.w.rog_key.currentData(), "none")
        self.assertNotIn("rog_key", self.w.hold)

    def test_render_updates_key_combos_without_sending_actions(self):
        self.w.status.update(keys_listening=True, rog_key="none", fan_key="none")
        with patch.object(self.w, "action") as action:
            self.w.render()
        action.assert_not_called()
        self.assertEqual(self.w.rog_key.currentData(), "none")
        self.assertEqual(self.w.fan_key.currentData(), "none")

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


if __name__ == "__main__":
    unittest.main()
