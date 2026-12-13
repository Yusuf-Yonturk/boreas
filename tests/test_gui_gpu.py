"""UI tests (headless) for the dGPU state, the recovery window, the TGP rows and the GPU tuning cards."""

import os
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("BOREAS_SOCKET", os.path.join(tempfile.mkdtemp(prefix="boreas-nosock-"), "sock"))
os.environ["BOREAS_NO_UPDATE_CHECK"] = "1"
os.environ.setdefault("XDG_CONFIG_HOME", tempfile.mkdtemp(prefix="boreas-config-"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from PySide6.QtCore import QEvent, QThreadPool  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from boreas import i18n  # noqa: E402
try:
    from .test_gpu_engine import CardwireIsolation
except ImportError:
    from test_gpu_engine import CardwireIsolation
from boreas.gui import app as A  # noqa: E402
from boreas.gui import fans as F  # noqa: E402
from boreas.gui import gpu_panel as P  # noqa: E402

qa = QApplication.instance() or QApplication(sys.argv)
qa.setQuitOnLastWindowClosed(False)


def tearDownModule():
    """Let the status requests the windows started finish before the process exits."""
    QThreadPool.globalInstance().waitForDone(5000)
    qa.processEvents()
    for window in qa.topLevelWidgets():
        window.close()
        window.deleteLater()
    qa.sendPostedEvents(None, QEvent.DeferredDelete)
    qa.processEvents()

MODES = [{"id": 2, "name": "Silent", "base": 2, "builtin": True},
         {"id": 0, "name": "Balanced", "base": 0, "builtin": True},
         {"id": 1, "name": "Turbo", "base": 1, "builtin": True}]
GPU = {"mode": "standard", "has_mux": True, "has_eco": True, "pending_reboot": False, "backend": "firmware",
       "dgpu_runtime": "active"}
TUNE = {"supported": True, "awake": True, "name": "RTX 4060", "driver": "620", "error": "", "blocked": False,
        "core_offset": {"min": -250, "max": 250, "current": 0}, "mem_offset": {"min": -500, "max": 500, "current": 0},
        "core_lock": {"min": 210, "max": 3105}, "mem_lock": {"min": 405, "max": 8001},
        "power_limit": {"supported": False, "min": 5, "max": 140, "default": 100, "enforced": 115, "current": None},
        "caps": {"core": 250, "mem": 500}}
ENTRY = {"fans_apply": False, "power_apply": False, "ppt": {}, "nv": {}, "battery": None,
         "gpu_apply": False, "gpu_tune": {}}


class FakeSettings:
    def __init__(self):
        self.values = {}

    def value(self, key, default=None, type=None):
        return self.values.get(key, default)

    def setValue(self, key, value):
        self.values[key] = value

    def sync(self):
        pass


class GuiBase(CardwireIsolation):
    def setUp(self):
        super().setUp()
        self.addCleanup(i18n.set_language, i18n.current)  # other GUI modules expect their language back
        i18n.set_language("tr")
        self.w = A.MainWindow()
        self.w.busy = True
        self.w.settings = FakeSettings()
        self.w.status = {"mode": 0, "ac": True, "attrs": {}, "temps": {}, "fans": {}, "battery": {}, "kbd": {},
                         "fan_curves": [], "modes": MODES}

    def tearDown(self):
        self.w.quitting = True
        self.w.tray.hide()
        super().tearDown()

    def fans(self, entry=None, gpu_tune=None):
        self.w.status["gpu_tune"] = gpu_tune
        with patch.object(F, "run_async"):
            f = A.FansWindow(self.w)
        f._show_entry({"mode": {**ENTRY, **(entry or {})}})
        return f

    def applied(self, f):
        sent = []
        with patch.object(self.w, "call", lambda cmd, **kw: sent.append((cmd, kw)) or {}), \
                patch.object(self.w, "refresh"), patch.object(F, "run_async", lambda fn, cb: cb(fn())):
            f._apply()
        return next(kw["data"] for cmd, kw in sent if cmd == "update_mode")


class TestTgpRows(GuiBase):
    def test_tgp_slider_only_where_the_firmware_has_it(self):
        f = self.fans()
        self.assertNotIn("nv_tgp", f.sliders)
        self.w.status["attrs"] = {"nv_tgp": {"current": 100, "min": 80, "max": 140, "default": 120, "choices": None},
                                  "nv_base_tgp": {"current": 115, "min": None, "max": None, "default": None,
                                                  "choices": None}}
        f = self.fans(entry={"power_apply": True, "nv": {"nv_tgp": 125}})
        self.assertEqual(f.sliders["nv_tgp"].name.text(), "GPU TGP sınırı")
        self.assertEqual(f.sliders["nv_tgp"].slider.value(), 125)
        self.assertIn("Temel TGP: 115 W", [lb.text() for lb in f.findChildren(A.QLabel)])
        self.assertEqual(self.applied(f)["nv"], {"nv_tgp": 125})


class TestTuneCards(GuiBase):
    def test_hidden_until_the_driver_was_asked(self):
        f = self.fans()
        self.assertTrue(f.gpu_panel.isHidden())
        self.assertIsNone(f.gpu_panel.tune_card)
        data = self.applied(f)
        self.assertNotIn("gpu_tune", data)  # the stored tuning is left alone
        self.assertNotIn("gpu_apply", data)
        f.render_gpu_tune(TUNE)  # the dGPU woke up later: the cards appear
        self.assertFalse(f.gpu_panel.isHidden())
        self.assertIn("core_offset", f.gpu_panel.sliders)

    def test_sliders_follow_the_status_and_power_row_hides_when_unsupported(self):
        f = self.fans(gpu_tune=TUNE)
        s = f.gpu_panel.sliders
        self.assertEqual((s["core_offset"].slider.minimum(), s["core_offset"].slider.maximum()), (-250, 250))
        self.assertEqual((s["mem_lock"].slider.minimum(), s["mem_lock"].slider.maximum()), (405, 8001))
        self.assertNotIn("power_limit_w", s)
        self.assertEqual(f.gpu_panel.firmware_hint.text(), "Sınırı donanım yazılımı belirliyor: 115 W")
        self.assertEqual(s["core_lock"].value.text(), "Kapalı")
        tune = dict(TUNE, power_limit={"supported": True, "min": 5, "max": 140, "default": 100, "enforced": 115,
                                       "current": 115})
        f = self.fans(gpu_tune=tune, entry={"gpu_tune": {"power_limit_w": 90}})
        self.assertEqual(f.gpu_panel.sliders["power_limit_w"].slider.value(), 90)
        self.assertIsNone(f.gpu_panel.firmware_hint)

    def test_apply_sends_the_tuning(self):
        f = self.fans(gpu_tune=TUNE, entry={"gpu_apply": True, "gpu_tune": {"core_offset": -50, "mem_lock": 6001}})
        s = f.gpu_panel.sliders
        self.assertEqual((s["core_offset"].slider.value(), s["mem_lock"].slider.value()), (-50, 6001))
        self.assertTrue(s["core_offset"].isEnabled())
        s["mem_offset"].slider.setValue(100)
        self.assertTrue(f.unsaved)
        s["mem_lock"].slider.setValue(405)  # the lowest position is "Off"
        data = self.applied(f)
        self.assertEqual(data["gpu_apply"], True)
        self.assertEqual(data["gpu_tune"], {"core_offset": -50, "mem_offset": 100, "core_lock": None, "mem_lock": None})

    def test_warning_once_before_the_first_switch_on(self):
        f = self.fans(gpu_tune=TUNE)
        with patch.object(P.QMessageBox, "question", return_value=P.QMessageBox.No) as ask:
            f.gpu_panel.switch.setChecked(True)
        self.assertFalse(f.gpu_panel.switch.isChecked())
        self.assertIn("250 MHz", ask.call_args.args[2])
        self.assertIn("500 MHz", ask.call_args.args[2])
        with patch.object(P.QMessageBox, "question", return_value=P.QMessageBox.Yes) as ask:
            f.gpu_panel.switch.setChecked(True)
            self.assertTrue(f.gpu_panel.switch.isChecked())
            f.gpu_panel.switch.setChecked(False)
            f.gpu_panel.switch.setChecked(True)
        self.assertEqual(ask.call_count, 1)
        self.assertTrue(self.applied(f)["gpu_apply"])

    def test_an_apply_for_the_fans_alone_sends_no_tuning(self):
        # after a crash the service waits for the user to apply the tuning: a fan Apply is not that
        f = self.fans(gpu_tune=TUNE, entry={"gpu_apply": True, "gpu_tune": {"core_offset": 50}})
        f.fans_apply.setChecked(True)
        data = self.applied(f)
        self.assertNotIn("gpu_apply", data)
        self.assertNotIn("gpu_tune", data)
        f.gpu_panel.sliders["core_offset"].slider.setValue(60)
        self.assertEqual(self.applied(f)["gpu_tune"]["core_offset"], 60)
        f._show_entry({"mode": {**ENTRY, "gpu_apply": True, "gpu_tune": {"core_offset": 60}}})
        self.assertNotIn("gpu_tune", self.applied(f))  # a newly shown mode starts untouched

    def test_a_saved_power_limit_is_dropped_where_the_driver_takes_none(self):
        f = self.fans(gpu_tune=TUNE, entry={"gpu_apply": True, "gpu_tune": {"core_offset": 50, "power_limit_w": 100}})
        f.gpu_panel.sliders["core_offset"].slider.setValue(40)
        self.assertEqual(self.applied(f)["gpu_tune"], {"core_offset": 40, "mem_offset": None, "core_lock": None,
                                                       "mem_lock": None, "power_limit_w": None})

    def test_a_driver_reset_reloads_the_mode(self):
        f = self.fans(gpu_tune=dict(TUNE, resets=0), entry={"gpu_apply": True, "gpu_tune": {"core_offset": 50}})
        with patch.object(f, "_select_mode") as select:
            f.render_gpu_tune(dict(TUNE, resets=0))
            select.assert_not_called()
            f.render_gpu_tune(dict(TUNE, resets=1))
            select.assert_called_once_with(f.mode_id)
        # with unsaved edits the page stays, only the switch goes off
        f.gpu_panel.sliders["core_offset"].slider.setValue(70)
        self.assertTrue(f.unsaved)
        with patch.object(f, "_select_mode") as select:
            f.render_gpu_tune(dict(TUNE, resets=2))
            select.assert_not_called()
        self.assertFalse(f.gpu_panel.switch.isChecked())
        self.assertFalse(self.applied(f)["gpu_apply"])

    def test_live_status_runs_only_while_visible(self):
        f = self.fans(gpu_tune=TUNE)
        jobs = []
        with patch.object(P, "run_async", lambda fn, cb: jobs.append((fn, cb))):
            self.assertFalse(f.gpu_panel.timer.isActive())
            f.show()
            qa.processEvents()
            self.assertFalse(f.gpu_panel.timer.isActive())  # on another tab: not on screen, no polling
            self.assertEqual(jobs, [])
            f.tab_buttons["gpu"].click()
            qa.processEvents()
            self.assertTrue(f.gpu_panel.timer.isActive())
            self.assertEqual(len(jobs), 1)
            f.gpu_panel.poll()
            self.assertEqual(len(jobs), 1)  # one request at a time
            jobs[0][1]({"awake": False})
            self.assertEqual(f.gpu_panel.live_hint.text(), "dGPU uyuyor. Uyandığında durum görünür.")
            self.assertTrue(f.gpu_panel.live_grid.isHidden())
            f.gpu_panel.poll()
            jobs[1][1]({"awake": True, "core_mhz": 210, "core_max": 3105, "mem_mhz": 405, "mem_max": 8001,
                        "power_w": 2.4, "enforced_w": 115, "temp": 45, "util": 0, "vram_used_mib": 242,
                        "vram_total_mib": 8188, "pstate": 8, "throttle": ["idle"], "pcie_gen": 1, "pcie_width": 8})
            labels = f.gpu_panel.live_labels
            self.assertEqual(labels["Core clock"].text(), "210 / 3105 MHz")
            self.assertEqual(labels["Power draw"].text(), "2.4 W / 115 W")
            self.assertEqual(labels["Throttle reason"].text(), "Boşta")
            self.assertEqual(labels["PCIe link"].text(), "Gen 1 x8")
            self.assertFalse(f.gpu_panel.live_grid.isHidden())
            f.hide()
            qa.processEvents()
            self.assertFalse(f.gpu_panel.timer.isActive())

    def test_live_values_follow_the_temperature_unit(self):
        from boreas import prefs
        self.addCleanup(prefs.set_temp_unit, prefs.TEMP_UNIT)
        prefs.set_temp_unit("c")
        self.assertEqual(P.live_values({"temp": 67})["Temperature"], "67 °C")
        prefs.set_temp_unit("f")
        self.assertEqual(P.live_values({"temp": 67})["Temperature"], "153 °F")

    def test_live_values_wording(self):
        v = P.live_values({"throttle": [], "temp": None})
        self.assertEqual(v["Throttle reason"], "Yok")
        self.assertEqual(v["Temperature"], "-")
        v = P.live_values({"throttle": ["sw_thermal", "hw_thermal", "power_brake"]})
        self.assertEqual(v["Throttle reason"], "Isıl kısma, Güç freni")


class TestDgpuIndicator(GuiBase):
    def setUp(self):
        super().setUp()
        self.jobs = []
        patcher = patch.object(A, "run_async", lambda fn, cb=None: self.jobs.append((fn, cb)))
        patcher.start()
        self.addCleanup(patcher.stop)

    def render(self, dgpu, **gpu):
        self.w.status = {**self.w.status, "gpu": {**GPU, "dgpu": dgpu, **gpu}, "temps": {"gpu": 49}, "fans": {"gpu": 2100}}
        self.w.render()

    def test_state_with_dot_and_tooltip(self):
        self.render({"state": "active", "pci_power": "D0", "missing": False, "recoverable": False})
        self.assertIn("dGPU açık · GPU 49° · 2100 rpm", self.w.gpu_info.text())
        self.assertIn("#3fb950", self.w.gpu_info.text())
        self.assertEqual(self.w.gpu_info.toolTip(), "PCI güç durumu: D0")
        self.assertTrue(self.w.gpu_recover_btn.isHidden())
        tray = [a for a in self.w.tray_menu.actions() if a.text() == "dGPU açık"]
        self.assertEqual(len(tray), 1)
        self.assertFalse(tray[0].isEnabled())
        self.render({"state": "asleep", "pci_power": "D3cold", "missing": False, "recoverable": False})
        self.assertIn("dGPU uyuyor", [a.text() for a in self.w.tray_menu.actions()])

    def test_state_colors_follow_the_theme(self):
        from boreas.gui import common as C
        from boreas.gui.themes import DARK, LIGHT, palette_for
        self.assertEqual(C.state_color("good", DARK), "#3fb950")
        self.assertEqual(C.state_color("good", LIGHT), "#1a7f37")
        self.assertEqual(C.state_color("bad", LIGHT), "#cf222e")
        self.assertEqual(C.state_color("bad", palette_for("nord")), "#ff5c5c")
        with patch.dict(C.T, LIGHT):
            self.assertEqual(A.dgpu_color("missing"), "#cf222e")

    def test_missing_offers_recovery_once(self):
        with patch.object(self.w, "_ask_dgpu_missing", return_value=None) as ask:
            self.render({"state": "missing", "pci_power": None, "missing": True, "recoverable": True})
            qa.processEvents()
            self.render({"state": "missing", "pci_power": None, "missing": True, "recoverable": True})
            qa.processEvents()
        self.assertEqual(ask.call_count, 1)
        self.assertIn("dGPU bulunamadı", self.w.gpu_info.text())
        self.assertFalse(self.w.gpu_recover_btn.isHidden())
        self.assertEqual(self.w.gpu_recover_btn.text(), "Kurtarmayı dene")

    def test_recover_choice_calls_the_service(self):
        with patch.object(self.w, "_ask_dgpu_missing", return_value="recover"):
            self.render({"state": "missing", "pci_power": None, "missing": True, "recoverable": True})
            qa.processEvents()
        sent = []
        with patch.object(self.w, "call", lambda cmd, **kw: sent.append(cmd) or {"recovered": True}), \
                patch.object(A.QMessageBox, "information") as info, patch.object(self.w, "refresh"):
            fn, cb = self.jobs[-1]
            cb(fn())
        self.assertEqual(sent, ["gpu_recover"])
        self.assertEqual(info.call_args.args[2], "dGPU geri geldi.")

    def test_no_recovery_button_with_cardwire(self):
        self.render({"state": "missing", "pci_power": None, "missing": True, "recoverable": True},
                    backend="cardwire", engine={"policy": "standard"})
        self.assertTrue(self.w.gpu_recover_btn.isHidden())

    def test_without_the_state_the_old_line_stays(self):
        self.w.status = {**self.w.status, "gpu": {**GPU, "dgpu_runtime": "suspended"}, "temps": {}, "fans": {"gpu": 2100}}
        self.w.render()
        self.assertEqual(self.w.gpu_info.text(), "suspended · 2100 rpm")


if __name__ == "__main__":
    unittest.main()
