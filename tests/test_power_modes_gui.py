"""UI tests (headless) for the mode command, the limit rewrite interval, the firmware profile, the
energy preference and the CPU threads: python3 -m unittest discover -s tests"""

import json
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.dirname(__file__))

try:
    from . import test_gui as TG
except ImportError:
    import test_gui as TG

from boreas import i18n  # noqa: E402
from boreas.translations import MESSAGES  # noqa: E402
from boreas.gui import mode_hook as H  # noqa: E402

A, FakeSettings, SPL = TG.A, TG.FakeSettings, TG.SPL
F = sys.modules[A.FansWindow.__module__]
S = TG.S


def entry(**fields):
    return {"fans_apply": False, "power_apply": False, "ppt": {}, "nv": {}, "battery": None, **fields}


class FansBase(TG.CardwireIsolation):
    def setUp(self):
        super().setUp()
        self.w = A.MainWindow()
        self.w.busy = True
        self.w.settings = FakeSettings()
        self.w.status = {"mode": 0, "fan_curves": [], "attrs": {"ppt_pl1_spl": SPL},
                         "modes": [{"id": 0, "name": "Dengeli", "base": 0, "builtin": True},
                                   {"id": 1, "name": "Turbo", "base": 1, "builtin": True},
                                   {"id": 3, "name": "Custom 1", "base": 0, "builtin": False}]}

    def tearDown(self):
        self.w.quitting = True
        self.w.tray.hide()

    def page(self, **status):
        self.w.status.update(status)
        with patch.object(F, "run_async"):
            return A.FansWindow(self.w)

    def apply(self, f, fail=None):
        """f._apply with the service answering at once; the update_mode data sent."""
        sent = []

        def call(cmd, **kw):
            sent.append((cmd, kw))
            if fail and cmd == "update_mode":
                raise A.DaemonError(fail)
            return {}
        with patch.object(self.w, "call", call), patch.object(self.w, "refresh"), \
                patch.object(F, "run_async", lambda fn, cb: cb(self._run(fn))):
            f._apply()
        return next((kw["data"] for cmd, kw in sent if cmd == "update_mode"), None)

    @staticmethod
    def _run(fn):
        try:
            return fn()
        except Exception as e:  # what run_async hands the callback
            return e


# ---- item 1 ---------------------------------------------------------------------------------

class TestModeCommandPage(FansBase):
    def test_round_trip_for_two_modes(self):
        f = self.page()
        f.mode_id = 0
        f._show_entry({"mode": entry()})
        self.assertEqual(f.mode_command.text(), "")
        self.assertEqual(f.mode_command.maxLength(), 500)
        self.assertEqual(f.mode_command.placeholderText(), i18n._("Shell command, optional"))
        f.mode_command.setText("  notify-send quiet  ")
        self.assertTrue(f.unsaved)
        self.apply(f)
        f.mode_id = 1
        f._show_entry({"mode": entry()})
        self.assertEqual(f.mode_command.text(), "")
        f.mode_command.setText("echo turbo")
        self.apply(f)
        self.assertEqual(json.loads(self.w.settings.values[H.KEY]), {"0": "notify-send quiet", "1": "echo turbo"})
        f.mode_id = 0
        f._show_entry({"mode": entry()})
        self.assertEqual(f.mode_command.text(), "notify-send quiet")
        self.assertFalse(f.unsaved)
        f.mode_command.setText("")
        self.apply(f)
        self.assertEqual(json.loads(self.w.settings.values[H.KEY]), {"1": "echo turbo"})

    def test_not_saved_when_the_service_refuses_the_mode(self):
        f = self.page()
        f.mode_id = 0
        f._show_entry({"mode": entry()})
        f.mode_command.setText("echo x")
        self.apply(f, fail="No such mode: 0")
        self.assertNotIn(H.KEY, self.w.settings.values)

    def test_entries_of_deleted_modes_are_pruned_and_forgotten(self):
        self.w.settings.values[H.KEY] = json.dumps({"3": "echo old", "9": "echo gone"})
        f = self.page()
        f.mode_id = 0
        f._show_entry({"mode": entry()})
        f.mode_command.setText("echo zero")
        self.apply(f)
        self.assertEqual(json.loads(self.w.settings.values[H.KEY]), {"0": "echo zero", "3": "echo old"})
        f.mode_id = 3
        with patch.object(self.w, "call", lambda cmd, **kw: {}), patch.object(self.w, "refresh"), \
                patch.object(F, "run_async", lambda fn, cb: cb(fn())):
            f._remove_mode()
        # a new mode may get id 3 later: it must not inherit the command
        self.assertEqual(json.loads(self.w.settings.values[H.KEY]), {"0": "echo zero"})

    def test_factory_curve_keeps_it(self):
        self.w.settings.values[H.KEY] = json.dumps({"0": "echo zero"})
        f = self.page()
        f.mode_id = 0
        f._show_entry({"mode": entry()})
        with patch.object(F, "run_async"):
            f._factory()
        self.assertEqual(f.mode_command.text(), "echo zero")

    def test_garbage_is_ignored(self):
        for raw in ("[1, 2]", "not json", json.dumps({"0": 5, "1": ["x"], "2": "  "}), 17, None):
            with self.subTest(raw=raw):
                settings = FakeSettings(**{H.KEY: raw})
                self.assertEqual(H.load(settings), {})
                self.assertEqual(H.command_for(settings, 0), "")
        self.assertEqual(H.load(FakeSettings(**{H.KEY: json.dumps({"0": 5, "1": "ok"})})), {"1": "ok"})


class TestModeCommandRuns(TG.CardwireIsolation):
    STATUS = {**TG.TestHeldSelection.STATUS}

    def setUp(self):
        super().setUp()
        self.w = A.MainWindow()
        self.w.busy = False
        self.w.settings = FakeSettings(**{H.KEY: json.dumps({"2": "echo silent", "1": "echo turbo"})})
        self.jobs = []
        patcher = patch.object(A, "run_async", lambda fn, cb=None: self.jobs.append(cb))
        patcher.start()
        self.addCleanup(patcher.stop)
        # only the hook's own module sees the fakes (the window runs kscreen-doctor through subprocess too)
        self.popen = Mock()
        fake = SimpleNamespace(Popen=self.popen, DEVNULL=H.subprocess.DEVNULL)
        for name, value in (("subprocess", fake), ("threading", SimpleNamespace(Thread=Mock()))):
            patcher = patch.object(H, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        self.w.quitting = True
        self.w.tray.hide()

    def status(self, mode):
        self.w.status = {**self.STATUS, "mode": mode}
        self.w.render()

    def test_runs_once_on_a_switch_with_the_mode_in_the_environment(self):
        self.status(0)
        self.popen.assert_not_called()                 # the first status is only the baseline
        self.status(2)
        self.status(2)                                 # the same mode again
        self.assertEqual(self.popen.call_count, 1)
        args, kwargs = self.popen.call_args
        self.assertEqual(args[0], ["/bin/sh", "-c", "echo silent"])
        self.assertEqual(kwargs["env"]["BOREAS_MODE"], "2")
        self.assertEqual(kwargs["env"]["BOREAS_MODE_NAME"], "Silent")
        self.assertEqual(kwargs["env"]["BOREAS_MODE_BASE"], "2")
        self.assertTrue(kwargs["start_new_session"])
        self.status(0)                                 # no command for mode 0
        self.assertEqual(self.popen.call_count, 1)

    def test_first_status_after_an_error_is_a_new_baseline(self):
        self.w.render = lambda: self.w.mode_hook.observe(self.w.status)
        self.w.refresh()
        self.jobs.pop(0)({**self.STATUS, "mode": 0})
        self.w.refresh()
        self.jobs.pop(0)(A.DaemonError("Could not connect to boreasd"))   # the service restarted
        self.w.refresh()
        self.jobs.pop(0)({**self.STATUS, "mode": 2})
        self.popen.assert_not_called()
        self.w.refresh()
        self.jobs.pop(0)({**self.STATUS, "mode": 1})
        self.assertEqual(self.popen.call_args[0][0], ["/bin/sh", "-c", "echo turbo"])

    def test_start_failure_does_not_reach_the_window(self):
        self.popen.side_effect = OSError("No such file")
        self.status(0)
        with patch("sys.stderr"):
            self.status(2)
        self.assertEqual(self.popen.call_count, 1)

    def test_a_command_that_switches_back_is_stopped(self):
        self.status(0)
        clock = [1000.0]
        with patch.object(H.time, "monotonic", side_effect=lambda: clock[0]), patch("sys.stderr"):
            for _ in range(5):                           # silent <--> turbo, two seconds apart
                for mode in (2, 1):
                    clock[0] += 2
                    self.status(mode)
            # the first two switches go to new modes, then LOOP_RUNS switches back run before the pause
            self.assertEqual(self.popen.call_count, 2 + H.LOOP_RUNS)
            clock[0] += H.LOOP_WINDOW + 1                # quiet for a while: runs again
            self.status(2)
        self.assertEqual(self.popen.call_count, 3 + H.LOOP_RUNS)

    def test_quick_switching_through_different_modes_is_not_held_back(self):
        self.status(0)
        clock = [1000.0]
        with patch.object(H.time, "monotonic", side_effect=lambda: clock[0]), patch("sys.stderr"):
            for mode in (2, 1, 0) * 4:                   # the user going round four times, a second apart
                clock[0] += 1
                self.status(mode)
        self.assertEqual(self.popen.call_count, 8)     # every switch to 2 and 1 ran (0 has no command)
        self.assertEqual(self.popen.call_args[0][0], ["/bin/sh", "-c", "echo turbo"])

    def test_a_loop_through_three_modes_is_stopped_too(self):
        self.w.settings = FakeSettings(**{H.KEY: json.dumps({"0": "a", "1": "b", "2": "c"})})
        self.status(0)
        clock = [1000.0]
        with patch.object(H.time, "monotonic", side_effect=lambda: clock[0]), patch("sys.stderr"):
            for mode in (2, 1, 0) * 10:
                clock[0] += 0.5
                self.status(mode)
        self.assertEqual(self.popen.call_count, H.LOOP_ANY)


class TestModeCommandProcess(unittest.TestCase):
    def test_real_run_and_reap(self):
        with patch("sys.stderr") as err:
            proc = H.run('test "$BOREAS_MODE" = 4 && exit 3', 4, "X", 0)
            self.assertIsNotNone(proc)
            self.assertEqual(proc.wait(timeout=10), 3)


# ---- item 2 ---------------------------------------------------------------------------------

class TestReapplySetting(TG.CardwireIsolation):
    FULL = TG.TestSettingsWindow.FULL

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
        self.sent = []
        self.w.action = lambda cmd, after=None, **kw: self.sent.append((cmd, kw))

    def tearDown(self):
        if self.w.settings_window is not None:
            self.w.settings_window.close()
        self.w.quitting = True
        self.w.tray.hide()
        self.w.close()

    def window(self, **status):
        self.w.status = {**self.FULL, **status}
        self.w.render()
        self.w.open_settings()
        return self.w.settings_window

    def test_hidden_for_an_older_service_or_nothing_to_check(self):
        sw = self.window(attrs={"ppt_pl1_spl": SPL}, fan_curves=[])
        self.assertTrue(sw.reapply_row.isHidden())
        sw.close()
        self.w.settings_window = None
        sw = self.window(reapply_seconds=0, attrs={"panel_overdrive": {}}, fan_curves=[])
        self.assertTrue(sw.reapply_row.isHidden())

    def test_choices_held_value_and_command(self):
        sw = self.window(reapply_seconds=30, attrs={}, fan_curves=["cpu"])
        self.assertFalse(sw.reapply_row.isHidden())
        self.assertEqual([sw.reapply.itemData(i) for i in range(sw.reapply.count())], [0, 10, 30, 60, 300])
        self.assertEqual(sw.reapply.itemText(1), i18n._("Every 10 seconds"))
        self.assertEqual(sw.reapply.currentData(), 30)
        self.assertIn(i18n._("Checks the saved power limits and fan curves at this interval and writes them again only if the firmware has changed them. Use it if the BIOS overrides your limits."),
                      sw.reapply_row.info.toolTip())
        sw.reapply.setCurrentIndex(4)
        sw.reapply.activated.emit(4)
        self.assertEqual(self.sent, [("set_reapply", {"hold": ("reapply_seconds", 300), "value": 300})])
        self.w.hold["reapply_seconds"] = (60, 1)
        sw.render()
        self.assertEqual(sw.reapply.currentData(), 60)

    def test_value_set_from_the_command_line_is_shown(self):
        sw = self.window(reapply_seconds=45, attrs={"ppt_pl1_spl": SPL}, fan_curves=[])
        self.assertEqual(sw.reapply.currentData(), 45)
        self.assertEqual(sw.reapply.currentText(), i18n._("Every {n} seconds").format(n=45))
        self.assertIn("Every {n} seconds", MESSAGES)


# ---- items 3, 4, 5 ----------------------------------------------------------------------------

class TestPowerCardSelectors(FansBase):
    def test_absent_without_the_status_fields(self):
        f = self.page()
        self.assertIsNone(f.fw_profile_cb)
        self.assertIsNone(f.cpu_epp_cb)
        self.assertIsNone(f.cpu_cores)
        f = self.page(profile_choices=["balanced"], cpu_epp_choices=[], cpu_threads=None)
        self.assertIsNone(f.fw_profile_cb)
        self.assertIsNone(f.cpu_epp_cb)
        self.assertIsNone(f.cpu_cores)
        f.mode_id = 0
        f._show_entry({"mode": entry()})
        data = self.apply(f)
        self.assertFalse({"fw_profile", "cpu_epp", "cpu_cores"} & set(data))

    def test_firmware_profile(self):
        f = self.page(profile_choices=["quiet", "balanced", "performance"])
        cb = f.fw_profile_cb
        self.assertEqual([cb.itemData(i) for i in range(cb.count())], [None, "quiet", "balanced", "performance"])
        self.assertEqual([cb.itemText(i) for i in range(cb.count())],
                         [i18n._(t) for t in ("Auto", "Silent", "Balanced", "Performance")])
        f.mode_id = 0
        f._show_entry({"mode": entry(fw_profile="performance")})
        self.assertEqual(cb.currentData(), "performance")
        self.assertEqual(self.apply(f)["fw_profile"], "performance")
        f._show_entry({"mode": entry(fw_profile=None)})
        self.assertIsNone(self.apply(f)["fw_profile"])
        f._show_entry({"mode": entry(fw_profile="balanced")})
        with patch.object(F, "run_async"):
            f._factory()
        self.assertEqual(self.apply(f)["fw_profile"], "balanced")  # the fan button leaves it alone
        # the automatic choice names the profile the mode's base gives
        self.assertEqual(cb.itemText(0), i18n._("Automatic ({profile})").format(profile=i18n._("Balanced")))
        f.mode_id = 1
        f._show_entry({"mode": entry(fw_profile=None)})
        self.assertEqual(cb.itemText(0), i18n._("Automatic ({profile})").format(profile=i18n._("Performance")))

    def test_energy_preference(self):
        f = self.page(cpu_epp_choices=["default", "performance", "balance_power", "power"],
                      cpu_governors=["default", "powersave", "performance"])
        cb = f.cpu_epp_cb
        self.assertEqual([cb.itemData(i) for i in range(cb.count())],
                         ["auto", "default", "performance", "balance_power", "power"])
        self.assertEqual(cb.itemText(0), i18n._("Follow CPU Boost"))
        self.assertEqual(cb.itemText(3), i18n._("Leaning to battery"))
        f.mode_id = 0
        f._show_entry({"mode": entry(cpu_epp="balance_power")})
        self.assertEqual(cb.currentData(), "balance_power")
        self.assertTrue(cb.isEnabled())
        self.assertEqual(self.apply(f)["cpu_epp"], "balance_power")
        f.cpu_governor_cb.setCurrentIndex(f.cpu_governor_cb.findData("performance"))
        self.assertFalse(cb.isEnabled())               # the kernel fixes the EPP under this governor
        f._show_entry({"mode": entry(cpu_epp="custom")})
        self.assertEqual(cb.currentData(), "auto")
        f._show_entry({"mode": entry(cpu_governor="performance")})
        self.assertFalse(cb.isEnabled())
        f._show_entry({"mode": entry(cpu_epp="power")})
        with patch.object(F, "run_async"):
            f._factory()
        self.assertEqual(cb.currentData(), "power")  # the fan button leaves it alone

    def test_cpu_threads(self):
        f = self.page(cpu_threads={"total": 24, "online": 24, "min": 2})
        s = f.cpu_cores
        self.assertEqual((s.slider.minimum(), s.slider.maximum()), (2, 24))
        f.mode_id = 0
        f._show_entry({"mode": entry()})
        self.assertEqual(s.slider.value(), 24)
        self.assertEqual(s.value.text(), i18n._("All"))
        self.assertIsNone(self.apply(f)["cpu_cores"])
        f._show_entry({"mode": entry(cpu_cores=4)})
        self.assertEqual(s.slider.value(), 4)
        self.assertEqual(self.apply(f)["cpu_cores"], 4)
        with patch.object(F, "run_async"):
            f._factory()
        self.assertEqual(self.apply(f)["cpu_cores"], 4)  # the fan button leaves it alone

    def test_row_order(self):
        f = self.page(profile_choices=["quiet", "balanced", "performance"], cpu_epp_choices=["power"],
                      cpu_governors=["default", "powersave"], cpu_threads={"total": 8, "online": 8, "min": 2},
                      cpu_temp={"min": 75, "max": 96}, cpu_boost_supported=True)
        f.resize(600, 1400)
        f.show()
        TG.qa.processEvents()
        top = lambda w: w.mapTo(f, w.rect().topLeft()).y()  # noqa: E731
        # the mode's command sits above the tabs, with the mode
        self.assertLess(top(f.mode_command), top(f.tab_seg))
        # the Processor tab: what the mode asks of the CPU, in this order
        rows = [f.fw_profile_cb, f.cpu_boost_cb, f.cpu_epp_cb, f.cpu_governor_cb, f.cpu_cores]
        self.assertTrue(all(f.tab_pages["processor"].isAncestorOf(w) for w in rows))
        f.tab_buttons["processor"].click()
        TG.qa.processEvents()
        self.assertEqual(sorted(rows, key=top), rows)
        # the Power tab: the temperature target above the power limits switch
        f.tab_buttons["power"].click()
        TG.qa.processEvents()
        self.assertTrue(all(f.tab_pages["power"].isAncestorOf(w) for w in (f.cpu_temp, f.power_apply)))
        self.assertLess(top(f.cpu_temp), top(f.power_apply))
        f.close()

    def test_option_labels_are_translated(self):
        for table in (F.FW_PROFILE_LABELS, F.EPP_LABELS, S.REAPPLY_CHOICES):
            for a, b in table:
                label = b if isinstance(b, str) else a
                self.assertIn(label, MESSAGES, label)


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

