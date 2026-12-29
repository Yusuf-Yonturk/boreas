"""Live monitor window (headless): python3 -m unittest tests.test_monitor_gui"""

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

from PySide6.QtCore import QByteArray, QPoint, QPointF, Qt  # noqa: E402
from PySide6.QtGui import QFont, QFontMetrics, QMouseEvent, QWheelEvent  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from boreas import i18n, prefs  # noqa: E402
try:
    from .test_gpu_engine import CardwireIsolation
except ImportError:
    from test_gpu_engine import CardwireIsolation
from boreas.gui import app as A  # noqa: E402
from boreas.gui import monitor as M  # noqa: E402

qa = QApplication.instance() or QApplication(sys.argv)
qa.setQuitOnLastWindowClosed(False)


class FakeSettings:
    def __init__(self, **values):
        self.values = values

    def value(self, key, default=None, type=None):
        return self.values.get(key, default)

    def setValue(self, key, value):
        self.values[key] = value

    def sync(self):
        pass


def sample(**over):
    s = {"t": 1.0, "cpu_temp": 61, "igpu_temp": 47, "gpu_temp": 44.0, "fans": {"cpu": 2300, "gpu": 0},
         "cpu_w": 35.2, "cpu_w_src": "rapl", "battery_w": None, "ram_used_kb": 8 * 1048576,
         "ram_total_kb": 32 * 1048576, "cpu_load": 12.5, "cpu_mhz": 2590, "igpu_mhz": 600, "gpu_w": 2.5,
         "gpu": {"state": "ok", "load": 3, "mem_used_mb": 512, "mem_total_mb": 8188, "clock_mhz": 210,
                 "pstate": "P8"}}
    s.update(over)
    return s


ASLEEP = {"state": "asleep", "load": None, "mem_used_mb": None, "mem_total_mb": None, "clock_mhz": None,
          "pstate": None}


class TestMonitorWindow(CardwireIsolation):
    def setUp(self):
        super().setUp()
        self.addCleanup(i18n.set_language, i18n.current)
        i18n.set_language("tr")
        self.jobs = []
        for target in (A, M):
            p = patch.object(target, "run_async", lambda fn, cb=None: self.jobs.append((fn, cb)))
            p.start()
            self.addCleanup(p.stop)
        with patch.object(A, "QSettings", lambda *args: FakeSettings()), \
                patch.object(A.QTimer, "singleShot", lambda *args: None):
            self.w = A.MainWindow()
        self.w.timer.stop()
        self.w.update_timer.stop()
        self.w.busy = True
        self.calls = []
        self.w.call = lambda cmd, **kw: self.calls.append((cmd, kw)) or sample()

    def tearDown(self):
        if self.w.monitor_window is not None:
            self.w.monitor_window.close()
        self.w.quitting = True
        self.w.tray.hide()
        self.w.close()

    def open(self):
        self.jobs.clear()
        self.w.open_monitor()
        return self.w.monitor_window

    def answer(self, result=None):
        fn, cb = self.jobs.pop(0)
        cb(fn() if result is None else result)

    def test_header_button_and_tray_entry_open_one_window(self):
        self.assertEqual(self.w.monitor_btn.toolTip(), "Canlı izlemeyi aç")
        self.w.monitor_btn.click()
        mw = self.w.monitor_window
        self.assertIsInstance(mw, M.MonitorWindow)
        self.assertTrue(mw.isVisible())
        self.assertEqual(mw.windowTitle(), "Canlı izleme")
        self.assertFalse(mw.isModal())
        mw.hide()
        self.w._menu_sig = None
        self.w.status = {"mode": 0, "modes": []}
        self.w._build_tray_menu()
        texts = [a.text() for a in self.w.tray_menu.actions()]
        self.assertEqual(texts[-3:], ["Canlı izleme", i18n._("Settings"), i18n._("Quit")])
        self.w.tray_menu.actions()[-3].trigger()
        self.assertTrue(mw.isVisible())
        self.w.open_monitor()
        self.assertIs(self.w.monitor_window, mw)  # built once, shown again

    def test_polls_only_while_shown(self):
        mw = self.open()
        self.assertTrue(mw.timer.isActive())
        self.assertEqual(len(self.jobs), 1)  # the first sample right away
        self.answer()
        self.assertEqual(self.calls, [("monitor", {"timeout": 5})])
        mw.hide()
        self.assertFalse(mw.timer.isActive())

    def test_a_slow_reply_never_stacks_requests(self):
        mw = self.open()
        mw.tick()
        mw.tick()
        self.assertEqual(len(self.jobs), 1)
        self.answer()
        mw.tick()
        self.assertEqual(len(self.jobs), 1)

    def test_samples_fill_the_history_and_legend(self):
        mw = self.open()
        self.answer()
        self.assertEqual(mw.history["cpu_temp"][-1][1], 61)
        self.assertEqual(mw.history["ram"][-1][1], 25.0)
        self.assertIn("61°C", mw.legend["cpu_temp"].text())
        self.assertIn("35.2 W", mw.legend["cpu_w"].text())
        self.assertIn("İşlemci paket gücü", mw.legend["cpu_w"].text())
        self.assertIn("2590 MHz", mw.legend["cpu_load"].text())
        self.assertIn("8.0 / 32.0 GB", mw.legend["ram"].text())
        self.assertIn("512 / 8188 MB", mw.legend["vram"].text())
        self.assertTrue(mw.note.isHidden())
        # no mid fan and no battery drain on this laptop: their entries stay out
        self.assertTrue(mw.legend["fan_mid"].isHidden())
        self.assertTrue(mw.legend["battery_w"].isHidden())
        self.assertFalse(mw.legend["fan_cpu"].isHidden())
        self.assertEqual(len(mw.history["cpu_temp"]), 1)

    def test_the_peak_is_the_highest_core_of_the_last_five_minutes(self):
        mw = self.open()
        t = 1000.0
        for at, cores in ((0, [[0, 5300], [1, 1400]]), (100, [[0, 2000], [1, 4900]]), (200, [[0, 1500]])):
            mw.add_sample(sample(core_mhz=cores), t + at)
        self.assertTrue(mw.core_info.text().endswith("Tepe 5300 MHz"), mw.core_info.text())
        mw.toggle("core_0")  # hidden in the graph, still counted
        self.assertTrue(mw.core_info.text().endswith("Tepe 5300 MHz"))
        mw.add_sample(sample(core_mhz=[[0, 1500], [1, 1400]]), t + 350)  # the 5300 is older than 5 minutes
        self.assertTrue(mw.core_info.text().endswith("Tepe 4900 MHz"))

    def test_ccd_temperatures_in_the_header_of_the_temperature_card(self):
        mw = self.open()
        self.answer()  # a service or a CPU without them
        self.assertEqual(mw.temp_info.text(), "")
        mw.add_sample(sample(ccd_temps=[[1, 88], [2, 89]]), mw.last_t + 1)
        self.assertEqual(mw.temp_info.text(), "CCD1 88°C · CCD2 89°C")
        with patch.object(prefs, "TEMP_UNIT", "f"):
            mw.render()
            self.assertEqual(mw.temp_info.text(), "CCD1 190°F · CCD2 192°F")
        for junk in (None, 5, [None, [1], ["1", 2]]):
            mw.add_sample(sample(ccd_temps=junk), mw.last_t + 1)
            self.assertEqual(mw.temp_info.text(), "")

    def test_core_clocks_get_one_line_per_core(self):
        mw = self.open()
        self.answer()  # a service from before core_mhz
        self.assertTrue(mw.core_card.isHidden())
        mw.add_sample(sample(core_mhz=[[0, 5120], [1, 1400], [10, 1480]]), mw.last_t + 1)
        self.assertFalse(mw.core_card.isHidden())
        self.assertEqual([k for k, _c in mw.core_graph.shown()], ["core_0", "core_1", "core_10"])
        self.assertIn("CPU0", mw.legend["core_0"].text())
        self.assertIn("5120", mw.legend["core_0"].text())
        self.assertEqual(mw.core_info.text(), "En yüksek 5120 MHz, ortalama 2590 MHz · Tepe 5120 MHz")
        self.assertEqual(mw.core_graph.top(), 6000)
        mw.grab()
        # a click hides one core, and a new window remembers it
        mw.toggle("core_1")
        self.assertEqual([k for k, _c in mw.core_graph.shown()], ["core_0", "core_10"])
        self.assertEqual(M.MonitorWindow(self.w).hidden, {"core_1"})

    def test_a_core_switched_off_and_a_core_switched_on(self):
        mw = self.open()
        mw.add_sample(sample(core_mhz=[[0, 3000], [4, 3000]]), 1.0)
        mw.add_sample(sample(core_mhz=[[0, 3000], [2, 2000]]), 2.0)
        self.assertEqual([k for k, _c in mw.core_graph.series], ["core_0", "core_2", "core_4"])
        self.assertEqual(list(mw.history["core_4"]), [(1.0, 3000), (2.0, None)])
        self.assertIn(">-<", mw.legend["core_4"].text())
        self.assertEqual(list(mw.history["core_2"]), [(2.0, 2000)])

    def test_core_clocks_survive_junk(self):
        self.assertEqual(M.extract_cores({"core_mhz": "x"}), {})
        self.assertEqual(M.extract_cores({"core_mhz": [1, [1], ["a", 2], [-1, 5], [2, None], [3, 900]]}),
                         {"core_3": 900})

    def test_history_keeps_five_minutes(self):
        mw = self.open()
        for i in range(M.HISTORY + 50):
            mw.add_sample(sample(cpu_temp=i % 90), float(i))
        self.assertEqual(len(mw.history["cpu_temp"]), M.HISTORY)
        mw.resize(800, 900)
        mw.grab()  # paints every graph with a full history

    def test_ppt_fallback_is_named_by_its_source(self):
        mw = self.open()
        self.answer(sample(cpu_w_src="amdgpu"))
        self.assertIn("PPT", mw.legend["cpu_w"].text())
        self.assertNotIn("paket", mw.legend["cpu_w"].text())

    def test_sleeping_gpu_shows_the_reason_not_a_number(self):
        mw = self.open()
        self.answer(sample(gpu_temp=None, gpu_w=None, gpu=ASLEEP))
        self.assertFalse(mw.note.isHidden())
        self.assertEqual(mw.note.text(), "Ekran kartı uykuda; uyanmasın diye okunmuyor")
        self.assertFalse(mw.legend["gpu_temp"].isHidden())
        self.assertIn(">-<", mw.legend["gpu_temp"].text())
        mw.add_sample(sample(gpu_temp=None, gpu_w=None, gpu=dict(ASLEEP, state="off")), 5.0)
        self.assertEqual(mw.note.text(), "Ekran kartı kapalı")

    def test_no_dgpu_hides_its_entries(self):
        mw = self.open()
        self.answer(sample(gpu_temp=None, gpu_w=None, gpu=dict(ASLEEP, state="missing")))
        self.assertTrue(mw.legend["gpu_temp"].isHidden())
        self.assertTrue(mw.legend["gpu_load"].isHidden())
        self.assertTrue(mw.note.isHidden())

    def test_card_without_any_sensor_is_hidden(self):
        mw = self.open()
        self.answer(sample(fans={}))
        self.assertTrue(mw.cards["fans"].isHidden())
        self.assertFalse(mw.cards["temp"].isHidden())

    def test_error_keeps_history_and_retries(self):
        mw = self.open()
        self.answer()
        mw.tick()
        self.answer(RuntimeError("Could not connect to boreasd (x). Is the service running?"))
        self.assertFalse(mw.note.isHidden())
        self.assertEqual(len(mw.history["cpu_temp"]), 1)
        self.assertFalse(mw.busy)
        mw.tick()
        self.answer()
        self.assertTrue(mw.note.isHidden())
        self.assertEqual(len(mw.history["cpu_temp"]), 2)

    def test_pause_and_resume(self):
        mw = self.open()
        self.answer()
        mw.pause_btn.click()
        self.assertTrue(mw.paused)
        self.assertFalse(mw.timer.isActive())
        self.assertEqual(mw.pause_btn.text(), "Sürdür")
        mw.hide()
        mw.show()
        self.assertFalse(mw.timer.isActive())  # a paused window stays paused when shown again
        mw.pause_btn.click()
        self.assertTrue(mw.timer.isActive())
        self.assertEqual(mw.pause_btn.text(), "Durdur")

    def test_legend_click_hides_a_series_and_is_remembered(self):
        mw = self.open()
        self.answer()
        item = mw.legend["cpu_temp"]
        press = QMouseEvent(QMouseEvent.MouseButtonPress, QPointF(2, 2), QPointF(2, 2), Qt.LeftButton,
                            Qt.LeftButton, Qt.NoModifier)
        item.mousePressEvent(press)
        self.assertIn("cpu_temp", mw.hidden)
        self.assertEqual(self.w.settings.value("monitor_hidden"), ["cpu_temp"])
        self.assertNotIn("cpu_temp", [k for k, _c in mw.graphs[0].shown()])
        item.mousePressEvent(press)
        self.assertNotIn("cpu_temp", mw.hidden)
        # a new window reads the saved choice (one item can come back as a plain string)
        self.w.settings.setValue("monitor_hidden", "gpu_temp")
        self.assertEqual(M.MonitorWindow(self.w).hidden, {"gpu_temp"})
        self.w.settings.setValue("monitor_hidden", ["junk", "ram"])
        self.assertEqual(M.MonitorWindow(self.w).hidden, {"ram"})

    def test_geometry_is_saved_on_hide(self):
        mw = self.open()
        mw.hide()
        self.assertIsInstance(self.w.settings.value("monitor_geometry"), QByteArray)

    def test_gaps_break_the_line(self):
        mw = self.open()
        for t in (0.0, 1.0, 2.0, 30.0, 31.0):
            mw.add_sample(sample(), t)
        g = mw.graphs[0]
        g.resize(400, 200)
        g.grab()
        # the time axis follows arrival times, not the number of points
        self.assertEqual(mw.last_t, 31.0)
        # review B4: the 28 s step breaks the line into two pieces
        runs = M.line_runs(mw.history["cpu_temp"], mw.last_t)
        self.assertEqual([[t for t, _v in r] for r in runs], [[0.0, 1.0, 2.0], [30.0, 31.0]])

    def wheel(self, graph, y=0, x=0, at=0.5, modifiers=Qt.NoModifier):
        a = graph._area()
        pos = QPointF(a.right() - at * a.width(), a.center().y())
        qa.sendEvent(graph, QWheelEvent(pos, graph.mapToGlobal(pos), QPoint(), QPoint(x, y), Qt.NoButton,
                                        modifiers, Qt.NoScrollPhase, False))

    def filled(self):
        mw = self.open()
        for i in range(300):
            mw.add_sample(sample(core_mhz=[[0, 3000]]), 1000.0 + i)
        return mw

    def test_a_live_zoom_shows_now_and_moves_on(self):
        mw = self.filled()
        self.assertEqual(mw.span_text.text(), "Son 5 dakika")
        self.wheel(mw.graphs[0], y=360, at=0.6)  # wherever the pointer is
        self.assertEqual((round(mw.span), mw.behind), (154, 0))
        mw.add_sample(sample(), 1310.0)
        self.assertEqual(mw.behind, 0)
        self.assertEqual(mw.span_text.text(), "-2:34 / 0:00")

    def test_a_paused_zoom_keeps_the_moment_under_the_pointer(self):
        mw = self.filled()
        mw.pause_btn.click()
        under = 0.4 * mw.span
        self.wheel(mw.graphs[0], y=120, at=0.4)
        self.assertAlmostEqual(mw.span, 240)
        self.assertAlmostEqual(mw.behind + 0.4 * mw.span, under)
        self.assertEqual(mw.span_text.text(), "-4:24 / -0:24")
        for _i in range(40):
            self.wheel(mw.core_graph, y=120, at=0.4)
        self.assertEqual(mw.span, M.MIN_SPAN_S)
        self.assertAlmostEqual(mw.behind + 0.4 * mw.span, under)
        mw.grab()
        mw.pause_btn.click()  # goes on: now again, still zoomed
        self.assertEqual((mw.span, mw.behind), (M.MIN_SPAN_S, 0))
        mw.pause_btn.click()
        for _i in range(40):
            self.wheel(mw.graphs[0], y=-120, at=0.9)
        self.assertEqual((mw.span, mw.behind), (M.SPAN_S, 0))
        self.assertEqual(mw.span_text.text(), "Son 5 dakika")

    def test_sideways_and_shift_move_the_zoomed_part_and_a_double_click_shows_all(self):
        mw = self.filled()
        g = mw.graphs[0]
        self.wheel(g, x=120)
        self.assertEqual(mw.behind, 0)  # everything is shown: nowhere to go
        for _i in range(20):
            self.wheel(g, y=120)
        self.wheel(g, x=120)
        self.assertAlmostEqual(mw.behind, 1.5)
        self.wheel(g, y=120, modifiers=Qt.ShiftModifier)
        self.assertAlmostEqual(mw.behind, 3)
        mw.add_sample(sample(), mw.last_t + 20)
        self.assertAlmostEqual(mw.behind, 3)  # moves on with the samples
        self.wheel(g, x=99999)
        self.assertEqual(mw.behind, M.SPAN_S - mw.span)
        self.wheel(g, x=-99999)
        self.assertEqual(mw.behind, 0)
        g.mouseDoubleClickEvent(None)
        self.assertEqual(mw.span, M.SPAN_S)

    def test_zoom_without_a_sample(self):
        mw = self.open()
        self.wheel(mw.graphs[0], y=120)
        self.assertEqual((mw.span, mw.behind), (240, 0))
        mw.grab()

    def test_the_axis_labels_have_room(self):
        font = QFont(self.w.font())
        font.setPixelSize(M.fs(12, 11))
        for text in ("22.5 W", "112.5 W", "100%", "212°"):
            self.assertLessEqual(QFontMetrics(font).horizontalAdvance(text), M.u(M.LEFT - 4), text)

    def test_line_runs(self):
        g = M.GAP_S
        # a step of exactly GAP_S still joins, a longer one and a missing value break the line
        pts = [(0.0, 1), (1.0, 2), (1.0 + g, 3), (1.0 + 2 * g + 0.1, 4), (9.0, None), (9.5, 5), (10.0, 6)]
        self.assertEqual(M.line_runs(pts, 10.0), [[(0.0, 1), (1.0, 2), (1.0 + g, 3)],
                                                 [(1.0 + 2 * g + 0.1, 4)], [(9.5, 5), (10.0, 6)]])
        # points older than the span are left out, the rest still joins up
        self.assertEqual(M.line_runs([(0.0, 1), (M.SPAN_S + 1, 2), (M.SPAN_S + 2, 3)], M.SPAN_S + 2),
                         [[(M.SPAN_S + 1, 2), (M.SPAN_S + 2, 3)]])
        self.assertEqual(M.line_runs([], 5.0), [])

    def test_scales(self):
        self.assertEqual(M.scale_top("rpm", 2300), 6000)
        self.assertEqual(M.scale_top("rpm", 6100), 7000)
        self.assertEqual(M.scale_top("watts", 12), 30)
        self.assertEqual(M.scale_top("watts", 81), 90)
        self.assertEqual(M.scale_top("percent", 3), 100)
        self.assertEqual((M.scale_top("mhz", 1400), M.scale_top("mhz", 5120)), (4000, 6000))
        self.assertEqual((M.scale_bottom("temp"), M.scale_top("temp", 50)), (20, 100))
        self.assertEqual(M.scale_top("temp", 103), 120)

    def test_fahrenheit_reaches_the_values_and_the_axis(self):
        from boreas import prefs
        self.addCleanup(prefs.set_temp_unit, prefs.TEMP_UNIT)
        mw = self.open()
        self.answer()
        self.assertEqual(M.axis_label("temp", 20), "20°")
        self.assertEqual(M.axis_label("rpm", 3000), "3k")
        self.w.set_temp_unit("f")
        self.assertIn("142°F", mw.legend["cpu_temp"].text())     # 61 °C, drawn again at once
        self.assertNotIn("°C", mw.legend["cpu_temp"].text())
        self.assertEqual(M.axis_label("temp", 20), "68°")          # the scale stays in Celsius
        self.assertEqual(M.axis_label("temp", 100), "212°")
        self.w.set_temp_unit("c")
        self.assertIn("61°C", mw.legend["cpu_temp"].text())

    def test_extract_survives_junk(self):
        v = M.extract({"cpu_temp": "hot", "fans": [1], "gpu": "x", "ram_used_kb": 5, "ram_total_kb": 0,
                       "cpu_w": float("nan"), "cpu_load": True})
        self.assertTrue(all(x is None for x in v.values()))

    def test_header_fits_with_the_new_button(self):
        self.w.resize(self.w.width(), self.w.height())
        self.w._fit_header()
        self.assertFalse(self.w.monitor_btn.isHidden())
        label = A._("Fans and power")
        # review B4: a narrow window shows only the icon of "Fans and power", a wide one its text
        with patch.object(self.w, "width", return_value=200):
            self.w._fit_header()
        self.assertEqual(self.w.fans_btn.text(), "")
        self.assertEqual(self.w.fans_btn.toolTip(), label)
        with patch.object(self.w, "width", return_value=3000):
            self.w._fit_header()
        self.assertEqual(self.w.fans_btn.text(), label)
        self.assertEqual(self.w.fans_btn.toolTip(), "")
        # at the real width, the title, the monitor button and the rest of the header fit
        self.w._fit_header()
        title_w = max(self.w.title.fontMetrics().horizontalAdvance(self.w.title.text()),
                      self.w.subtitle.fontMetrics().horizontalAdvance(self.w.subtitle.text()))
        fans_w = self.w.fans_btn.sizeHint().width() if self.w.fans_btn.text() else self.w.fans_btn.width()
        used = (title_w + self.w.monitor_btn.width() + self.w.lang_btn.width() + self.w.theme_btn.width()
                + fans_w)
        self.assertLessEqual(used, self.w.width())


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

