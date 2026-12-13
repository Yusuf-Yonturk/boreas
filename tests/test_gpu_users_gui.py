"""Offscreen UI tests for the dGPU processes window, the PCI engine segment and `boreas --dgpu`."""

import os
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("BOREAS_SOCKET", os.path.join(tempfile.mkdtemp(prefix="boreas-nosock-"), "sock"))
os.environ["BOREAS_NO_UPDATE_CHECK"] = "1"
os.environ.setdefault("XDG_CONFIG_HOME", tempfile.mkdtemp(prefix="boreas-config-"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from boreas import dgpu, i18n  # noqa: E402
try:
    from .test_gpu_engine import CardwireIsolation
except ImportError:
    from test_gpu_engine import CardwireIsolation
from boreas.gui import app as A  # noqa: E402
from boreas.gui import gpu_users as U  # noqa: E402

qa = QApplication.instance() or QApplication(sys.argv)
qa.setQuitOnLastWindowClosed(False)

REPLY = {"holders": [
    {"pid": 7248, "start": 77, "comm": "steam", "user": "yusuf", "uid": 1000, "unit": "app-steam.scope",
     "protected": None, "closable": True, "foreign": False},
    {"pid": 1855, "start": 9, "comm": "kwin_wayland", "user": "yusuf", "uid": 1000, "unit": None,
     "protected": "session", "closable": False, "foreign": False},
    {"pid": 885, "start": 8, "comm": "nvidia-powerd", "user": "root", "uid": 0,
     "unit": "nvidia-powerd.service", "protected": "service", "closable": False, "foreign": False},
    {"pid": 9000, "start": 5, "comm": "game", "user": "other", "uid": 1001, "unit": None,
     "protected": None, "closable": False, "foreign": True},
], "complete": True, "backend": "firmware", "can_switch_now": False, "blockers": ["kwin_wayland(1855)"]}


class TestGpuUsersDialog(unittest.TestCase):
    def setUp(self):
        self.addCleanup(i18n.set_language, i18n.current)
        i18n.set_language("tr")
        self.jobs = []
        runner = patch.object(U, "run_async", side_effect=lambda fn, cb=None: self.jobs.append((fn, cb)))
        runner.start()
        self.addCleanup(runner.stop)

    def dialog(self, **kw):
        d = U.GpuUsersDialog(None, **kw)
        d.call = Mock(return_value={})
        self.addCleanup(d.deleteLater)
        return d

    def test_rows_follow_the_reply(self):
        d = self.dialog()
        d.show_reply(REPLY)
        self.assertEqual([r["holder"]["pid"] for r in d.rows], [7248, 1855, 885, 9000])
        steam, kwin, service, foreign = d.rows
        self.assertEqual([b.text() for b in steam["buttons"]], ["Uygulamayı kapat", "Zorla kapat"])
        self.assertEqual(kwin["buttons"], [])
        self.assertEqual(kwin["reason"].text(), "Masaüstü oturumu için gerekli")
        self.assertEqual(service["reason"].text(), "Sistem hizmeti")
        self.assertEqual(foreign["buttons"], [])
        self.assertEqual(foreign["reason"].text(), "Başka bir kullanıcıya ait")
        self.assertTrue(d.empty.isHidden())
        self.assertTrue(d.switch_button.isHidden())
        d.show_reply({"holders": [], "can_switch_now": True})
        self.assertFalse(d.empty.isHidden())
        self.assertEqual(d.empty.text(), "dGPU'yu kullanan işlem yok.")

    def test_switch_now_only_from_a_postponed_eco_and_when_allowed(self):
        allowed = {**REPLY, "holders": REPLY["holders"][:1], "can_switch_now": True}
        d = self.dialog()
        d.show_reply(allowed)
        self.assertTrue(d.switch_button.isHidden())       # opened from the button, not from a postponed Eco
        d = self.dialog(switch_now=True)
        d.show_reply(REPLY)
        self.assertTrue(d.switch_button.isHidden())       # the service says no
        d.show_reply(allowed)
        self.assertFalse(d.switch_button.isHidden())
        self.assertEqual(d.switch_button.text(), "Şimdi geç")

    def test_declined_confirmations_send_nothing(self):
        d = self.dialog(switch_now=True)
        d.show_reply({**REPLY, "can_switch_now": True})
        with patch.object(U.QMessageBox, "question", return_value=QMessageBox.No) as ask:
            d.rows[0]["buttons"][0].click()
            d.rows[0]["buttons"][1].click()
            d.switch_button.click()
        self.assertEqual(ask.call_count, 3)
        self.assertIn("steam (PID 7248) kapatılsın mı?", ask.call_args_list[0].args[2])
        self.assertIn("zorla", ask.call_args_list[1].args[2])
        self.assertEqual(self.jobs, [])
        d.call.assert_not_called()

    def test_accepted_close_sends_pid_start_and_force(self):
        d = self.dialog()
        d.show_reply(REPLY)
        with patch.object(U.QMessageBox, "question", return_value=QMessageBox.Yes):
            d.rows[0]["buttons"][1].click()
        fn, done = self.jobs.pop()
        fn()
        d.call.assert_called_once_with("gpu_kill", pid=7248, start=77, force=True, timeout=30)
        done({"gone": True, "remaining": []})
        self.assertEqual(self.jobs[-1][1], d.show_reply)  # the list is asked again

    def test_late_replies_after_the_window_is_deleted_do_nothing(self):
        from shiboken6 import delete
        d = U.GpuUsersDialog(None, switch_now=True)
        d.call = Mock(return_value={})
        d.show_reply({**REPLY, "can_switch_now": True})
        d.refresh()
        _fn, show = self.jobs.pop()
        with patch.object(U.QMessageBox, "question", return_value=QMessageBox.Yes):
            d.rows[0]["buttons"][0].click()
            _fn, kill_done = self.jobs.pop()
            d.switch_button.click()
            _fn, switch_done = self.jobs.pop()
        delete(d)                         # what deleteLater does once the window was replaced
        show(REPLY)                       # no RuntimeError from a deleted widget
        kill_done({"gone": True, "remaining": []})
        switch_done({})
        self.assertEqual(self.jobs, [])

    def test_service_error_is_shown_translated(self):
        d = self.dialog()
        d.show_reply(Exception("That process is not using the dGPU any more"))
        self.assertFalse(d.error.isHidden())
        self.assertEqual(d.error.text(), "Bu işlem artık dGPU'yu kullanmıyor")


class TestMainWindowEntry(CardwireIsolation):
    STATUS = {"mode": 0, "ac": True, "attrs": {}, "temps": {}, "fans": {}, "battery": {}, "kbd": {},
              "modes": [{"id": 0, "name": "Balanced", "base": 0, "builtin": True}]}

    def setUp(self):
        super().setUp()
        self.jobs = []
        runner = patch.object(A, "run_async", side_effect=lambda fn, cb=None: self.jobs.append((fn, cb)))
        runner.start()
        self.addCleanup(runner.stop)
        self.w = A.MainWindow()
        self.w.busy = False

    def tearDown(self):
        self.w.timer.stop()
        self.w.update_timer.stop()
        self.w.quitting = True
        self.w.tray.hide()
        self.w.close()

    def render_gpu(self, **gpu):
        self.w.status = {**self.STATUS, "gpu_target": gpu.pop("target", None), "gpu": {
            "mode": "standard", "has_mux": False, "has_eco": True, "pending_reboot": False,
            "backend": "firmware", **gpu}}
        self.w.render()

    def segments(self):
        return {b.property("key"): b for b in self.w.gpu_backend_seg.buttons()}

    def test_pci_segment_only_where_offered(self):
        self.render_gpu()
        self.assertNotIn("pci", self.segments())
        self.render_gpu(pci_available=True, has_eco=False)
        self.assertFalse(self.segments()["pci"].isHidden())
        self.assertEqual(self.segments()["pci"].text(), "PCI")
        self.assertFalse(self.w.gpu_backend_row.isHidden())
        self.render_gpu(backend="pci")
        self.assertFalse(self.segments()["pci"].isHidden())

    def test_processes_button_follows_users_and_postponed_eco(self):
        self.render_gpu()
        self.assertTrue(self.w.gpu_users_button.isHidden())
        self.assertTrue(self.w.gpu_users_link.isHidden())
        self.render_gpu(target="eco")                       # Eco wanted, still Standard: postponed
        self.assertFalse(self.w.gpu_users_button.isHidden())
        self.assertEqual(self.w.gpu_users_button.text(), "Eco'yu engelleyenleri göster")
        # Standard with apps on the dGPU: only the count, as a link; nothing is waiting on them
        self.render_gpu(backend="cardwire", engine={"policy": "standard", "users": ["steam(7248)"]})
        self.assertTrue(self.w.gpu_users_button.isHidden())
        self.assertFalse(self.w.gpu_users_link.isHidden())
        with patch.object(A.MainWindow, "open_gpu_users") as opened:
            self.w.gpu_users_link.click()
        self.assertEqual(opened.call_args.kwargs, {})
        # postponed with a known count: the button carries it and opens the window with Switch now
        self.render_gpu(target="eco", backend="cardwire",
                        engine={"policy": "standard", "users": ["systemd(1)", "steam(7248)", "game(9)"]})
        self.assertTrue(self.w.gpu_users_link.isHidden())
        self.assertEqual(self.w.gpu_users_button.text(), "Eco'yu engelleyenleri göster (2)")
        with patch.object(A.MainWindow, "open_gpu_users") as opened:
            self.w.gpu_users_button.click()
        self.assertEqual(opened.call_args.kwargs, {"switch_now": True, "target": "eco"})

    def test_processes_button_for_a_postponed_optimized_only_on_battery(self):
        self.render_gpu(target="optimized")                 # on AC Optimized keeps the dGPU on
        self.assertTrue(self.w.gpu_users_button.isHidden())
        self.STATUS = {**self.STATUS, "ac": False}
        self.render_gpu(target="optimized")                 # on battery it waits for the apps
        self.assertFalse(self.w.gpu_users_button.isHidden())
        self.assertEqual(self.w.gpu_users_button.text(), "Optimized'ı engelleyenleri göster")
        with patch.object(A.MainWindow, "open_gpu_users") as opened:
            self.w.gpu_users_button.click()
        self.assertEqual(opened.call_args.kwargs, {"switch_now": True, "target": "optimized"})
        self.render_gpu(target="optimized", mode="eco")     # applied: nothing to show
        self.assertTrue(self.w.gpu_users_button.isHidden())

    def test_postponed_eco_opens_the_window_with_switch_now(self):
        self.render_gpu()
        self.jobs.clear()
        with patch.object(A.MainWindow, "open_gpu_users") as opened:
            self.w.set_gpu("eco")
            _fn, done = self.jobs.pop(0)
            done({"busy": ["steam(7248)"], "deferred": True})
        self.assertTrue(opened.call_args.kwargs["switch_now"])
        self.assertEqual(opened.call_args.kwargs["target"], "eco")

    def test_open_gpu_users_asks_the_service(self):
        with patch.object(U, "run_async") as runner:
            window = self.w.open_gpu_users(switch_now=True, hint_text="x")
        self.addCleanup(window.close)
        self.assertIs(self.w.gpu_users_window, window)
        self.assertEqual(runner.call_args.args[1], window.show_reply)


class TestDgpuEntry(unittest.TestCase):
    def test_boreas_dgpu_never_builds_qt(self):
        with patch.object(sys, "argv", ["boreas", "--dgpu", "true"]), \
                patch.object(dgpu, "run", return_value=0) as run, \
                patch.object(A, "QApplication", side_effect=AssertionError("Qt started")), \
                patch.dict(os.environ, {"WAYLAND_DISPLAY": "wayland-0"}):
            before = os.environ.get("QT_QPA_PLATFORM")
            self.assertEqual(A.main(), 0)
            self.assertEqual(os.environ.get("QT_QPA_PLATFORM"), before)
        run.assert_called_once_with(["true"])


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

