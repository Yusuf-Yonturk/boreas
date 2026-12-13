"""On-screen keyboard and gamepad navigation: python3 -m unittest discover -s tests

Nothing here touches the real /dev/uinput, /dev/input or ~/.config: a plain file stands in for the uinput
device, a temporary tree for /sys, and the config folder is private."""

import ast
import errno
import os
import shutil
import struct
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("BOREAS_SOCKET", os.path.join(tempfile.mkdtemp(prefix="boreas-nosock-"), "sock"))
os.environ["BOREAS_NO_UPDATE_CHECK"] = "1"
os.environ["XDG_CONFIG_HOME"] = tempfile.mkdtemp(prefix="boreas-config-")
os.environ["BOREAS_UINPUT"] = os.path.join(tempfile.mkdtemp(prefix="boreas-uinput-"), "missing")
ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)

from PySide6.QtCore import QEvent, Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import (QApplication, QListWidget, QPushButton, QScrollArea, QSlider, QStackedWidget,  # noqa: E402
                               QVBoxLayout, QWidget)

from boreas import hw, i18n, inject, osk_layouts  # noqa: E402
from boreas.translations import MESSAGES  # noqa: E402
from boreas.gui import common, desktop, gamepad, osk  # noqa: E402

qa = QApplication.instance() or QApplication(sys.argv)
qa.setQuitOnLastWindowClosed(False)

EVENT = inject.INPUT_EVENT


class FakeSettings:
    def __init__(self, **values):
        self.values = values

    def value(self, key, default=None, type=None):
        return self.values.get(key, default)

    def setValue(self, key, value):
        self.values[key] = value

    def sync(self):
        pass


class FakeInjector:
    def __init__(self):
        self.taps, self.closed = [], False

    def tap(self, code, mods=()):
        self.taps.append((code, list(mods)))

    def close(self):
        self.closed = True


class KeepTheme(unittest.TestCase):
    """gamepad.ensure() applies the theme again (focus ring): give later test modules the style they had."""

    def setUp(self):
        super().setUp()
        style, palette = qa.styleSheet(), dict(common.T)

        def restore():
            gamepad.ensure(False)
            common.FOCUS_RING = False
            common.T.clear()
            common.T.update(palette)
            qa.setStyleSheet(style)
        self.addCleanup(restore)


def events(data: bytes) -> list:
    return [(t, c, v) for _s, _u, t, c, v in EVENT.iter_unpack(data)]


class TestUinput(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.dev = os.path.join(self.dir, "uinput")
        open(self.dev, "wb").close()
        env = patch.dict(os.environ, {"BOREAS_UINPUT": self.dev})
        env.start()
        self.addCleanup(env.stop)
        self.ioctls = []
        ioctl = patch.object(inject.fcntl, "ioctl", lambda fd, req, arg=0: self.ioctls.append((req, arg)))
        ioctl.start()
        self.addCleanup(ioctl.stop)

    def written(self):
        with open(self.dev, "rb") as f:
            return f.read()

    def test_device_setup(self):
        dev = inject.Uinput()
        self.addCleanup(dev.close)
        requests = [r for r, _a in self.ioctls]
        self.assertEqual(requests[:2], [inject.UI_SET_EVBIT, inject.UI_SET_EVBIT])
        self.assertEqual({a for r, a in self.ioctls if r == inject.UI_SET_KEYBIT}, set(range(1, 256)))
        setup = next(a for r, a in self.ioctls if r == inject.UI_DEV_SETUP)
        self.assertEqual(inject.UI_DEV_SETUP, 0x405C5503)
        bus, vendor, product, version, name, _ff = inject.UINPUT_SETUP.unpack(setup)
        self.assertEqual((bus, vendor, product), (0x06, 0x1209, 0xB0EA))
        self.assertEqual(name.rstrip(b"\0"), b"Boreas virtual keyboard")
        self.assertEqual(requests[-1], inject.UI_DEV_CREATE)

    def test_tap_with_shift_writes_press_sync_release_sync(self):
        dev = inject.Uinput()
        dev.ready_at = 0
        dev.tap(30, [42])
        self.assertEqual(events(self.written()), [(1, 42, 1), (1, 30, 1), (0, 0, 0), (1, 30, 0), (1, 42, 0),
                                                  (0, 0, 0)])
        self.assertEqual(EVENT.size, 24)
        dev.close()
        self.assertEqual(self.ioctls[-1][0], inject.UI_DEV_DESTROY)
        dev.close()  # twice is harmless

    def test_first_key_waits_for_the_compositor(self):
        slept = []
        with patch.object(inject.Uinput, "clock", staticmethod(lambda: 10.0)), \
                patch.object(inject.Uinput, "sleep", staticmethod(slept.append)):
            dev = inject.Uinput()
            dev.tap(30)
            self.assertAlmostEqual(slept[0], inject.SETTLE_SECONDS)
        dev.close()

    def test_tap_rejects_codes_out_of_range(self):
        dev = inject.Uinput()
        dev.ready_at = 0
        for code in (0, 256, -1):
            with self.assertRaises(ValueError):
                dev.tap(code)
        self.assertEqual(self.written(), b"")
        dev.close()

    def test_probe(self):
        self.assertIsNone(inject.probe())
        with patch.dict(os.environ, {"BOREAS_UINPUT": os.path.join(self.dir, "nothing")}):
            self.assertEqual(inject.probe(), "missing")
        if os.geteuid() != 0:
            os.chmod(self.dev, 0)
            self.assertEqual(inject.probe(), "denied")
        self.assertEqual(inject.reason_for(errno.ENOENT), "missing")
        self.assertEqual(inject.reason_for(errno.EACCES), "denied")


class TestLayouts(unittest.TestCase):
    def test_pages_codes_and_uniqueness(self):
        for name, layout in osk_layouts.LAYOUTS.items():
            self.assertEqual(set(layout), set(osk_layouts.PAGES))
            for page, rows in layout.items():
                seen = set()
                for row in rows:
                    for label, shift_label, code, kind in row:
                        if kind in ("page", "close"):
                            self.assertEqual(code, 0)
                            continue
                        self.assertTrue(1 <= code <= 255, (name, page, label))
                        self.assertIn(kind, ("key", "shift", "altgr", "mod"))
                        self.assertNotIn((code, kind), seen, (name, page, label))
                        seen.add((code, kind))

    def test_turkish_letters_sit_on_turkish_q_keys(self):
        keys = {k[0]: k for row in osk_layouts.LAYOUTS["tr"]["letters"] for k in row}
        for letter, code in (("ğ", 26), ("ü", 27), ("ş", 39), ("i", 40), ("ı", 23), ("ö", 51), ("ç", 52)):
            self.assertEqual(keys[letter][2], code, letter)
        self.assertEqual(keys["i"][1], "İ")
        self.assertEqual(keys["ı"][1], "I")
        us = {k[0]: k for row in osk_layouts.LAYOUTS["us"]["letters"] for k in row}
        self.assertEqual(us["i"][2], 23)
        self.assertNotIn("ş", us)

    def test_symbols_follow_the_layout(self):
        def sym(name, ch):
            return next(k for row in osk_layouts.LAYOUTS[name]["symbols"] for k in row if k[0] == ch)
        self.assertEqual(sym("tr", "@")[2:], (16, "altgr"))
        self.assertEqual(sym("us", "@")[2:], (3, "shift"))
        self.assertEqual(sym("tr", ",")[2:], (43, "key"))

    def test_ampersand_is_shown(self):
        w = osk.OskWindow(injector_factory=FakeInjector, layout="us")
        self.addCleanup(w.deleteLater)
        w.page = "symbols"
        w.build()
        self.assertEqual(w.button("&").text(), "&&")

    def test_no_unicode_arrows_or_long_dashes_in_new_files(self):
        for path in ("boreas/inject.py", "boreas/osk_layouts.py", "boreas/gui/osk.py", "boreas/gui/gamepad.py",
                     "boreas/gui/desktop.py", "tests/test_desktop_extras.py"):
            with open(os.path.join(ROOT, path), encoding="utf-8") as f:
                text = f.read()
            self.assertFalse([c for c in text if 0x2190 <= ord(c) <= 0x21FF or ord(c) in (0x2013, 0x2014)], path)

    def test_norm_and_choose(self):
        self.assertEqual(osk_layouts.norm_layout("TR"), "tr")
        self.assertEqual(osk_layouts.norm_layout("de"), "auto")
        self.assertEqual(osk_layouts.norm_layout(None), "auto")
        self.assertEqual(osk_layouts.choose_layout("us", "tr"), ("us", False))
        self.assertEqual(osk_layouts.choose_layout("auto", "tr"), ("tr", False))
        self.assertEqual(osk_layouts.choose_layout("auto", "de"), ("us", True))
        self.assertEqual(osk_layouts.choose_layout("auto", None), ("us", False))

    def test_detect_order(self):
        kde = ([["tr", "", "Türkçe"], ["us", "", "English"]], 1)
        self.assertEqual(osk_layouts.detect(kde=kde, env={}, kxkbrc="", xorg=""), "us")
        self.assertEqual(osk_layouts.from_kde([["tr", "", "x"]], 3), None)
        self.assertEqual(osk_layouts.detect(env={"XKB_DEFAULT_LAYOUT": "de,us"}, kxkbrc="", xorg=""), "de")
        kx = "[Layout]\nOptions=caps:shift_nocancel\nLayoutList=tr,us\n"
        self.assertEqual(osk_layouts.detect(env={}, kxkbrc=kx, xorg=""), "tr")
        # no list in kxkbrc (this machine): the system layout, not US
        xorg = 'Section "InputClass"\n  Option "XkbLayout" "tr"\nEndSection\n'
        self.assertEqual(osk_layouts.detect(env={}, kxkbrc="[Layout]\nOptions=x\n", xorg=xorg), "tr")
        self.assertIsNone(osk_layouts.detect(env={}, kxkbrc="", xorg=""))

    def test_variants_are_not_taken_for_the_plain_layout(self):
        kde = ([["tr", "", "Türkçe"], ["us", "", "English (US)"]], 0)
        kx = "[Layout]\nLayoutList=tr,us\nVariantList=f,\nUse=true\n"
        self.assertEqual(osk_layouts.detect(kde=kde, env={}, kxkbrc=kx, xorg=""), "tr(f)")
        self.assertEqual(osk_layouts.detect(kde=(kde[0], 1), env={}, kxkbrc=kx, xorg=""), "us")
        self.assertEqual(osk_layouts.choose_layout("auto", "tr(f)"), ("us", True))  # the hint shows
        # no list of its own in kxkbrc: the system variant, when the system layouts match KDE's
        xorg = 'Option "XkbLayout" "us"\nOption "XkbVariant" "dvorak"\n'
        self.assertEqual(osk_layouts.detect(kde=([["us", "", "x"]], 0), env={}, kxkbrc="", xorg=xorg), "us(dvorak)")
        # a stale list that does not match KDE's rows adds nothing
        self.assertEqual(osk_layouts.detect(kde=([["tr", "", "x"]], 0), env={}, kxkbrc="", xorg=xorg), "tr")
        self.assertEqual(osk_layouts.detect(env={"XKB_DEFAULT_LAYOUT": "us", "XKB_DEFAULT_VARIANT": "colemak"},
                                            kxkbrc="", xorg=""), "us(colemak)")
        self.assertEqual(osk_layouts.from_kxkbrc("[Layout]\nLayoutList=us(dvorak),tr\n"), "us(dvorak)")
        self.assertEqual(osk_layouts.from_kxkbrc(kx), "tr(f)")
        self.assertEqual(osk_layouts.from_xorg(xorg), "us(dvorak)")
        self.assertEqual(osk_layouts.from_kde([["tr", "", "x"]], -1), None)

    def test_kde_answer_is_read_with_list_and_index(self):
        answers = {"getLayoutsList": '{"type":"a(sss)","data":[[["tr","","Türkçe"]]]}',
                   "getLayout": '{"type":"u","data":[0]}'}

        def run(args, **kw):
            return MagicMock(returncode=0, stdout=answers[args[-1]])
        with patch.object(osk.subprocess, "run", run):
            layouts, index = osk.kde_layouts()
        self.assertEqual(osk_layouts.from_kde(layouts, index), "tr")
        with patch.object(osk.subprocess, "run", side_effect=FileNotFoundError):
            self.assertIsNone(osk.kde_layouts())


class TestSettingsValues(unittest.TestCase):
    def test_size_and_bool(self):
        self.assertEqual(osk.norm_size("120"), 120)
        self.assertEqual(osk.norm_size(10), 80)
        self.assertEqual(osk.norm_size(999), 150)
        self.assertEqual(osk.norm_size("big"), 100)
        self.assertEqual(osk.norm_size(None), 100)
        for value, expected in (("true", True), ("1", True), ("false", False), ("0", False), (True, True),
                                (None, False), ("junk", False)):
            self.assertEqual(gamepad.norm_bool(value), expected, value)
        self.assertFalse(gamepad.enabled(FakeSettings()))
        self.assertTrue(gamepad.enabled(FakeSettings(gamepad_nav="true")))


class TestLaunch(unittest.TestCase):
    def test_child_finds_the_package_and_uses_xwayland(self):
        env = osk.child_environment({"WAYLAND_DISPLAY": "wayland-1", "PYTHONPATH": "/x",
                                     "QT_QPA_PLATFORM": "wayland;xcb"})
        root = env["PYTHONPATH"].split(os.pathsep)[0]
        self.assertTrue(os.path.isfile(os.path.join(root, "boreas", "__init__.py")))
        self.assertTrue(env["PYTHONPATH"].endswith(os.pathsep + "/x"))
        self.assertEqual(env["QT_QPA_PLATFORM"], "xcb;wayland")
        self.assertNotIn("QT_QPA_PLATFORM", osk.child_environment({}))

    def test_toggle_asks_the_running_one_first(self):
        with patch.object(osk, "send", return_value=True) as send, patch.object(osk, "launch") as launch:
            osk.toggle()
        send.assert_called_once_with(b"toggle")
        launch.assert_not_called()
        with patch.object(osk, "send", return_value=False), patch.object(osk, "launch", return_value=True) as launch:
            self.assertTrue(osk.toggle())
        launch.assert_called_once()

    def test_launch_sets_environment_on_a_process_object(self):
        made = []

        class Proc:
            def __init__(self):
                made.append(self)

            def setProcessEnvironment(self, env):
                self.env = env

            def setProgram(self, program):
                self.program = program

            def setArguments(self, args):
                self.args = args

            def startDetached(self):
                return True  # what PySide6 gives for the method on an object
        with patch.object(osk, "QProcess", Proc), patch.dict(os.environ, {"WAYLAND_DISPLAY": "wayland-1"}):
            self.assertTrue(osk.launch())
        self.assertEqual(made[0].args, ["-m", "boreas.gui.osk"])
        self.assertEqual(made[0].program, sys.executable)
        self.assertEqual(made[0].env.value("QT_QPA_PLATFORM"), "xcb;wayland")
        Proc.startDetached = lambda self: (False, 0)  # the (ok, pid) form of other bindings
        with patch.object(osk, "QProcess", Proc):
            self.assertFalse(osk.launch())

    def test_launch_with_the_real_process_class(self):
        if not os.access("/bin/true", os.X_OK):
            self.skipTest("no /bin/true")
        with patch.object(osk.sys, "executable", "/bin/true"):
            self.assertIs(osk.launch(), True)
        with patch.object(osk.sys, "executable", "/nonexistent/boreas-python"):
            self.assertIs(osk.launch(), False)

    def test_one_keyboard_lock(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        path = os.path.join(folder, "osk.lock")
        first = osk.take_lock(path)
        self.assertIsNotNone(first)
        self.assertIsNone(osk.take_lock(path))  # a second keyboard starting at the same time gives up
        os.close(first)
        again = osk.take_lock(path)
        self.assertIsNotNone(again)
        os.close(again)
        with patch.dict(os.environ, {"XDG_RUNTIME_DIR": folder}):
            self.assertEqual(os.path.dirname(osk.lock_path()), folder)

    def test_second_process_does_not_take_the_socket(self):
        with patch.object(osk, "QApplication"), patch.object(osk, "QSettings"), patch.object(osk, "apply_theme"), \
                patch.object(osk.i18n, "set_language"), patch.object(osk, "send", return_value=False), \
                patch.object(osk, "take_lock", return_value=None), patch.object(osk, "QLocalServer") as server, \
                patch.object(osk, "OskWindow") as window:
            self.assertEqual(osk.main(), 0)
        server.removeServer.assert_not_called()
        window.assert_not_called()

    def test_socket_lives_in_the_private_runtime_folder(self):
        # a relative name puts the socket in shared /tmp, where another user can take the name first
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        os.chmod(folder, 0o700)
        with patch.dict(os.environ, {"XDG_RUNTIME_DIR": folder}):
            self.assertEqual(os.path.dirname(osk.server_name()), folder)
            self.assertTrue(os.path.isabs(common.private_socket("boreas-gui")))

    def test_shared_folder_is_not_used_for_the_socket(self):
        top = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, top, True)
        shared = os.path.join(top, "run")
        os.mkdir(shared)
        os.chmod(shared, 0o777)
        with patch.dict(os.environ, {"XDG_RUNTIME_DIR": shared}), patch.object(common.tempfile, "gettempdir",
                                                                             return_value=top):
            name = osk.server_name()
            self.assertNotEqual(os.path.dirname(name), shared)
            own = os.path.join(top, f"boreas-{os.getuid()}")
            self.assertEqual(os.path.dirname(name), own)
            self.assertEqual(os.stat(own).st_mode & 0o777, 0o700)
            # a folder there that others can write (or a link) is not trusted either
            os.chmod(own, 0o777)
            self.assertIsNone(common.private_dir())
            os.rmdir(own)
            os.symlink(shared, own)
            self.assertIsNone(common.private_dir())

    def test_server_is_owner_only_and_a_failed_listen_is_not_silent(self):
        with patch.object(osk, "QApplication"), patch.object(osk, "QSettings"), patch.object(osk, "apply_theme"), \
                patch.object(osk.i18n, "set_language"), patch.object(osk, "send", return_value=False), \
                patch.object(osk, "take_lock", return_value=3), patch.object(osk, "QLocalServer") as server, \
                patch.object(osk, "OskWindow") as window, patch.object(osk, "layout_for", return_value=("us", False)), \
                patch("sys.stderr") as err:
            server.return_value.listen.return_value = False
            osk.main()
        server.return_value.setSocketOptions.assert_called_once_with(server.UserAccessOption)
        self.assertTrue(err.write.called)
        window.assert_called_once()


class TestKwinRule(unittest.TestCase):
    USER = "[General]\ncount=1\nrules=abc\n\n[abc]\nDescription=mine\nwmclass=foo\n"

    def test_add_and_remove_keep_other_rules(self):
        added = osk.add_kwin_rule(self.USER)
        self.assertTrue(osk.has_kwin_rule(added))
        self.assertIn("rules=abc,boreas-osk", added)
        self.assertIn("count=2", added)
        self.assertIn("[abc]\nDescription=mine\nwmclass=foo", added)
        self.assertIn("acceptfocus=false", added)
        self.assertEqual(osk.add_kwin_rule(added), added)
        removed = osk.remove_kwin_rule(added)
        self.assertFalse(osk.has_kwin_rule(removed))
        self.assertIn("count=1\nrules=abc", removed)
        self.assertIn("[abc]\nDescription=mine\nwmclass=foo", removed)

    def test_empty_files(self):
        for text in ("", "[General]\nrules=\n"):
            added = osk.add_kwin_rule(text)
            self.assertIn("count=1\nrules=boreas-osk", added)
            self.assertIn("count=0\nrules=\n", osk.remove_kwin_rule(added))

    def test_set_keeps_permissions_and_links(self):
        config = os.environ["XDG_CONFIG_HOME"]
        real = os.path.join(config, "dotfiles-kwinrulesrc")
        with open(real, "w") as f:
            f.write(self.USER)
        os.chmod(real, 0o600)
        path = osk.kwinrules_path()
        os.symlink(real, path)
        self.addCleanup(lambda: [os.remove(x) for x in (path, real) if os.path.lexists(x)])
        with patch.object(osk, "reconfigure_kwin"):
            osk.set_kwin_rule(True)
            self.assertTrue(os.path.islink(path))
            self.assertEqual(os.stat(real).st_mode & 0o777, 0o600)
            self.assertTrue(osk.kwin_rule_present())
            osk.set_kwin_rule(False)
        self.assertTrue(os.path.islink(path))
        self.assertEqual(os.stat(real).st_mode & 0o777, 0o600)
        self.assertFalse(osk.kwin_rule_present())
        os.remove(path)
        with patch.object(osk, "reconfigure_kwin"):
            osk.set_kwin_rule(True)  # a new file is private like the one KDE makes
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

    def test_set_writes_only_the_private_config(self):
        path = osk.kwinrules_path()
        self.assertTrue(path.startswith(os.environ["XDG_CONFIG_HOME"]))
        with open(path, "w") as f:
            f.write(self.USER)
        with patch.object(osk, "reconfigure_kwin") as reconfigure:
            osk.set_kwin_rule(True)
            self.assertTrue(osk.kwin_rule_present())
            osk.set_kwin_rule(False)
        self.assertFalse(osk.kwin_rule_present())
        self.assertEqual(reconfigure.call_count, 2)
        os.remove(path)


class TestGamepadDiscovery(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        p = patch.object(hw, "ROOT", self.root)
        p.start()
        self.addCleanup(p.stop)

    def device(self, event, name, key, abs_):
        d = os.path.join(self.root, "sys/class/input", event, "device")
        os.makedirs(os.path.join(d, "capabilities"))
        for file, text in (("name", name + "\n"), ("capabilities/key", key + "\n"),
                           ("capabilities/abs", abs_ + "\n")):
            with open(os.path.join(d, file), "w") as f:
                f.write(text)

    def test_finds_gamepads_and_skips_keyboards(self):
        # BTN_SOUTH is bit 0x130 (word 4 of 64-bit words, bit 48); ABS_X, ABS_Y, ABS_HAT0X/Y
        self.device("event7", "Xbox Wireless Controller", "7cdb000000000000 0 0 0 0", "3001b")
        self.device("event3", "Asus Keyboard", "0 0 0 0 0 0 fffffffffffffffe", "0")
        self.device("event9", "Hat only pad", "1000000000000 0 0 0 0", "30000")
        self.assertEqual(gamepad.discover(), [("/dev/input/event7", "Xbox Wireless Controller"),
                                              ("/dev/input/event9", "Hat only pad")])

    def test_bits(self):
        self.assertEqual(gamepad.bits("1 0"), {64})
        self.assertEqual(gamepad.bits("3"), {0, 1})
        self.assertEqual(gamepad.bits("zz"), set())

    def test_permission_state(self):
        self.device("event7", "Pad", "1000000000000 0 0 0 0", "3")
        nav = gamepad.GamepadNav()
        with patch.object(gamepad.os, "open", side_effect=PermissionError(errno.EACCES, "denied")):
            nav.rescan()
        self.assertEqual(nav.state, "denied")
        self.assertEqual(desktop.gamepad_status(nav), i18n._("No permission to read /dev/input"))
        nav.stop()


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


class TestTranslator(unittest.TestCase):
    def test_events_to_actions(self):
        t = gamepad.Translator(Clock())
        self.assertEqual(t.feed(gamepad.EV_ABS, gamepad.ABS_HAT0Y, 1), ["down"])
        self.assertEqual(t.feed(gamepad.EV_ABS, gamepad.ABS_HAT0Y, 0), [])
        self.assertEqual(t.feed(gamepad.EV_ABS, gamepad.ABS_HAT0Y, -1), ["up"])
        self.assertEqual(t.feed(gamepad.EV_KEY, gamepad.BTN_SOUTH, 1), ["accept"])
        self.assertEqual(t.feed(gamepad.EV_KEY, gamepad.BTN_SOUTH, 0), [])
        self.assertEqual(t.feed(gamepad.EV_KEY, gamepad.BTN_EAST, 1), ["back"])
        self.assertEqual(t.feed(gamepad.EV_KEY, gamepad.BTN_NORTH, 1), ["osk"])
        self.assertEqual(t.feed(gamepad.EV_KEY, gamepad.BTN_SOUTH, 2), [])  # autorepeat of a button

    def test_threshold(self):
        t = gamepad.Translator(Clock())
        t.set_range(gamepad.ABS_X, -100, 100)
        self.assertEqual(t.feed(gamepad.EV_ABS, gamepad.ABS_X, 40), [])
        self.assertEqual(t.feed(gamepad.EV_ABS, gamepad.ABS_X, 60), ["right"])
        self.assertEqual(t.feed(gamepad.EV_ABS, gamepad.ABS_X, 70), [])  # still held
        self.assertEqual(t.feed(gamepad.EV_ABS, gamepad.ABS_X, -60), ["left"])
        # default stick range when the device did not answer
        self.assertEqual(t.feed(gamepad.EV_ABS, gamepad.ABS_Y, 32000), ["down"])
        self.assertEqual(t.feed(gamepad.EV_ABS, gamepad.ABS_RY, -32000), ["scroll_up"])

    def test_each_pad_keeps_its_own_ranges(self):
        nav = gamepad.GamepadNav()
        self.addCleanup(nav.stop)
        acts = []
        nav.act = lambda action: acts.append(action) or True
        reads = {}
        for path, fd in (("/dev/input/event5", 5), ("/dev/input/event6", 6)):
            nav.devices[path] = (fd, MagicMock(), path)
            nav.translators[path] = gamepad.Translator(Clock())
        nav.translators["/dev/input/event5"].set_range(gamepad.ABS_X, 0, 255)   # DualSense style
        def read(fd, n):
            return reads.pop(fd, b"")
        reads[6] = EVENT.pack(0, 0, gamepad.EV_ABS, gamepad.ABS_X, 0)   # an Xbox pad at rest
        reads[5] = EVENT.pack(0, 0, gamepad.EV_ABS, gamepad.ABS_X, 128)  # the other pad at rest
        with patch.object(gamepad.os, "read", read):
            nav._read("/dev/input/event6")
            nav._read("/dev/input/event5")
        self.assertEqual(acts, [])
        nav._tick()
        self.assertEqual(acts, [])
        reads[5] = EVENT.pack(0, 0, gamepad.EV_ABS, gamepad.ABS_X, 0)
        with patch.object(gamepad.os, "read", read):
            nav._read("/dev/input/event5")
        self.assertEqual(acts, ["left"])
        nav.devices.clear()
        nav.translators.clear()

    def test_tick_timer_runs_only_while_a_direction_is_held(self):
        nav = gamepad.GamepadNav()
        self.addCleanup(nav.stop)
        with patch.object(gamepad, "discover", return_value=[]):
            nav.start()
        self.assertFalse(nav.tick_timer.isActive())        # no pad, nothing held: no 30 ms wakeups
        nav.act = lambda action: True
        reads = {}
        nav.devices["/dev/input/event5"] = (5, MagicMock(), "pad")
        nav.translators["/dev/input/event5"] = gamepad.Translator(Clock())
        def read(fd, n):
            return reads.pop(fd, b"")
        reads[5] = EVENT.pack(0, 0, gamepad.EV_KEY, gamepad.BTN_SOUTH, 1)
        with patch.object(gamepad.os, "read", read):
            nav._read("/dev/input/event5")
        self.assertFalse(nav.tick_timer.isActive())        # a button press repeats nothing
        reads[5] = EVENT.pack(0, 0, gamepad.EV_KEY, gamepad.BTN_DPAD_DOWN, 1)
        with patch.object(gamepad.os, "read", read):
            nav._read("/dev/input/event5")
        self.assertTrue(nav.tick_timer.isActive())
        reads[5] = EVENT.pack(0, 0, gamepad.EV_KEY, gamepad.BTN_DPAD_DOWN, 0)
        with patch.object(gamepad.os, "read", read):
            nav._read("/dev/input/event5")
        self.assertFalse(nav.tick_timer.isActive())
        reads[5] = EVENT.pack(0, 0, gamepad.EV_KEY, gamepad.BTN_DPAD_UP, 1)
        with patch.object(gamepad.os, "read", read):
            nav._read("/dev/input/event5")
        self.assertTrue(nav.tick_timer.isActive())
        nav.release_all()                                   # e.g. the window lost the focus
        self.assertFalse(nav.tick_timer.isActive())
        nav.devices.clear()
        nav.translators.clear()

    def test_repeat_timing(self):
        clock = Clock()
        t = gamepad.Translator(clock)
        self.assertEqual(t.feed(gamepad.EV_KEY, gamepad.BTN_DPAD_DOWN, 1), ["down"])
        clock.now += 0.39
        self.assertEqual(t.tick(), [])
        clock.now += 0.02
        self.assertEqual(t.tick(), ["down"])
        clock.now += 0.16
        self.assertEqual(t.tick(), [])
        clock.now += 0.02
        self.assertEqual(t.tick(), ["down"])
        t.feed(gamepad.EV_KEY, gamepad.BTN_DPAD_DOWN, 0)
        clock.now += 1
        self.assertEqual(t.tick(), [])

    def test_key_for(self):
        self.assertEqual(gamepad.key_for("left", QPushButton()), Qt.Key_Backtab)
        self.assertEqual(gamepad.key_for("right", QPushButton()), Qt.Key_Tab)
        self.assertEqual(gamepad.key_for("left", QSlider()), Qt.Key_Left)
        self.assertEqual(gamepad.key_for("down", QSlider()), Qt.Key_Tab)
        self.assertEqual(gamepad.key_for("accept", QPushButton()), Qt.Key_Space)
        self.assertEqual(gamepad.key_for("down", None, popup=True), Qt.Key_Down)

    def test_key_for_a_tab_of_the_settings_or_fans_window(self):
        # the tabs are buttons in a tab bar: left and right step to the neighbour tab (and on from the last one
        # into the page), A opens the tab; a list (no page list any more) gets no special keys
        from boreas.gui.widgets import Segmented
        tabs = Segmented(width=0)
        tabs.setProperty("nav", True)
        first, second = tabs.add("a", "A", stretch=0), tabs.add("b", "B", stretch=0)
        for tab in (first, second):
            self.assertEqual(gamepad.key_for("right", tab), Qt.Key_Tab)
            self.assertEqual(gamepad.key_for("left", tab), Qt.Key_Backtab)
            self.assertEqual(gamepad.key_for("down", tab), Qt.Key_Tab)
            self.assertEqual(gamepad.key_for("up", tab), Qt.Key_Backtab)
            self.assertEqual(gamepad.key_for("accept", tab), Qt.Key_Space)
        sidebar = QListWidget()
        sidebar.setObjectName("sidebar")
        self.assertEqual(gamepad.key_for("down", sidebar), Qt.Key_Tab)
        self.assertEqual(gamepad.key_for("right", sidebar), Qt.Key_Right)
        tabs.deleteLater()


class TestGamepadActs(KeepTheme):
    def test_nothing_happens_without_an_active_boreas_window(self):
        nav = gamepad.GamepadNav(on_osk=MagicMock())
        with patch.object(gamepad.QApplication, "activeWindow", return_value=None), \
                patch.object(gamepad.QApplication, "postEvent") as post:
            self.assertFalse(nav.act("accept"))
            self.assertFalse(nav.act("osk"))
        post.assert_not_called()
        nav.on_osk.assert_not_called()

    def test_accept_presses_space_on_the_focused_widget(self):
        window = QWidget()
        button = QPushButton("x", window)
        with patch.object(gamepad.QApplication, "activeWindow", return_value=window), \
                patch.object(gamepad.QApplication, "activePopupWidget", return_value=None), \
                patch.object(gamepad.QApplication, "focusWidget", return_value=button), \
                patch.object(gamepad.QApplication, "postEvent") as post:
            self.assertTrue(gamepad.GamepadNav().act("accept"))
        kinds = [(c.args[0] is button, c.args[1].type(), c.args[1].key()) for c in post.call_args_list]
        self.assertEqual(kinds, [(True, QEvent.KeyPress, Qt.Key_Space), (True, QEvent.KeyRelease, Qt.Key_Space)])
        window.deleteLater()

    def test_scroll_outside_a_scroll_area_moves_the_page_that_is_shown(self):
        # the focus is on a tab bar or a page list: the stick scrolls the shown page, not one on a hidden tab
        window = QWidget()
        lay = QVBoxLayout(window)
        button = QPushButton("tab", window)
        lay.addWidget(button)
        stack = QStackedWidget()
        areas = []
        for _ in range(2):
            content = QWidget()
            content.setMinimumHeight(2000)
            area = QScrollArea()
            area.setWidgetResizable(True)
            area.setWidget(content)
            stack.addWidget(area)
            areas.append(area)
        lay.addWidget(stack)
        stack.setCurrentIndex(1)
        window.resize(300, 300)
        window.show()
        qa.processEvents()
        with patch.object(gamepad.QApplication, "activeWindow", return_value=window), \
                patch.object(gamepad.QApplication, "activePopupWidget", return_value=None), \
                patch.object(gamepad.QApplication, "focusWidget", return_value=button):
            self.assertTrue(gamepad.GamepadNav().act("scroll_down"))
        self.assertEqual(areas[0].verticalScrollBar().value(), 0)
        self.assertGreater(areas[1].verticalScrollBar().value(), 0)
        window.close()
        window.deleteLater()

    def test_ensure_starts_stops_and_shows_the_focus_ring(self):
        with patch.object(gamepad, "discover", return_value=[]):
            nav = gamepad.ensure(True)
            self.assertIs(gamepad.current(), nav)
            self.assertTrue(common.FOCUS_RING)
            self.assertIn(":focus", qa.styleSheet())
            self.assertEqual(desktop.gamepad_status(nav), i18n._("No gamepad found"))
            gamepad.ensure(False)
        self.assertIsNone(gamepad.current())
        self.assertFalse(common.FOCUS_RING)
        self.assertNotIn(":focus", qa.styleSheet())


class TestOskWindow(unittest.TestCase):
    def make(self, layout="us", **kw):
        self.inj = FakeInjector()
        w = osk.OskWindow(injector_factory=lambda: self.inj, layout=layout, **kw)
        self.addCleanup(w.deleteLater)
        return w

    def test_never_takes_focus(self):
        w = self.make()
        self.assertTrue(w.windowFlags() & Qt.WindowDoesNotAcceptFocus)
        self.assertTrue(w.windowFlags() & Qt.WindowStaysOnTopHint)
        self.assertTrue(w.testAttribute(Qt.WA_ShowWithoutActivating))
        for page in osk_layouts.PAGES:
            w.page = page
            w.build()
            self.assertTrue(w.buttons)
            self.assertTrue(all(b.focusPolicy() == Qt.NoFocus for b in w.buttons))

    def test_plain_key_and_sticky_shift(self):
        w = self.make()
        QTest.mouseClick(w.button("a"), Qt.LeftButton)
        self.assertEqual(self.inj.taps, [(30, [])])
        shift = w.button("Shift")
        QTest.mouseClick(shift, Qt.LeftButton)
        self.assertTrue(shift.isChecked())
        self.assertEqual(w.button("a").text(), "A")
        QTest.mouseClick(w.button("a"), Qt.LeftButton)
        self.assertEqual(self.inj.taps[-1], (30, [42]))
        self.assertFalse(shift.isChecked())          # released after one key
        self.assertEqual(w.button("a").text(), "a")
        QTest.mouseClick(w.button("a"), Qt.LeftButton)
        self.assertEqual(self.inj.taps[-1], (30, []))

    def test_double_shift_is_caps_lock(self):
        clock = Clock()
        w = self.make()
        w.clock = clock
        shift = w.button("Shift")
        shift.click()
        clock.now += 0.2
        shift.click()
        self.assertTrue(w.caps)
        for _ in range(2):
            w.button("a").click()
            self.assertEqual(self.inj.taps[-1], (30, [42]))
        clock.now += 1
        shift.click()
        self.assertFalse(w.caps)
        w.button("a").click()
        self.assertEqual(self.inj.taps[-1], (30, []))

    def test_caps_lock_changes_only_letters(self):
        for layout in ("us", "tr"):
            clock = Clock()
            w = self.make(layout)
            w.clock = clock
            shift = w.button("Shift")
            shift.click()
            clock.now += 0.2
            shift.click()
            self.assertTrue(w.caps)
            for label in (",", ".", "Enter", " "):
                w.button(label).click()
                self.assertEqual(self.inj.taps[-1][1], [], (layout, label))
            w.button("a").click()
            self.assertEqual(self.inj.taps[-1], (30, [42]))

    def test_sticky_shift_ends_on_another_page(self):
        w = self.make()
        w.button("Shift").click()
        w.button("?123").click()
        w.button("1").click()
        self.assertEqual(self.inj.taps[-1], (2, []))

    def test_rows_stay_left_to_right_in_arabic(self):
        qa.setLayoutDirection(Qt.RightToLeft)
        self.addCleanup(qa.setLayoutDirection, Qt.LeftToRight)
        w = self.make()
        w.resize(900, 300)
        w.show()
        QApplication.processEvents()
        self.assertEqual(w.layoutDirection(), Qt.LeftToRight)
        self.assertLess(w.button("q").x(), w.button("p").x())
        w.hide()

    def test_turkish_symbols_and_pc_modifiers(self):
        w = self.make("tr")
        w.button("?123").click()
        self.assertEqual(w.page, "symbols")
        w.button("@").click()
        self.assertEqual(self.inj.taps[-1], (16, [100]))
        w.button("PC").click()
        w.button("Ctrl").click()
        w.button("F5").click()
        self.assertEqual(self.inj.taps[-1], (63, [29]))
        self.assertFalse(w.button("Ctrl").isChecked())
        w.button("ABC").click()
        self.assertEqual(w.page, "letters")
        self.assertIsNotNone(w.button("ş"))

    def test_backspace_repeats_while_held(self):
        w = self.make()
        b = w.button("Bksp")
        b.pressed.emit()
        self.assertEqual(self.inj.taps, [(14, [])])
        self.assertTrue(w.repeat.isActive())
        self.assertEqual(w.repeat.interval(), osk.REPEAT_FIRST_MS)
        w._repeat_tick()
        self.assertEqual(w.repeat.interval(), osk.REPEAT_MS)
        self.assertEqual(len(self.inj.taps), 2)
        b.released.emit()
        self.assertFalse(w.repeat.isActive())

    def test_without_uinput_the_reason_is_shown(self):
        def fail():
            raise PermissionError(errno.EACCES, "denied")
        w = osk.OskWindow(injector_factory=fail)
        self.addCleanup(w.deleteLater)
        self.assertEqual(w.notice.text(), i18n._("No permission for /dev/uinput"))
        w.button("a").click()  # nothing to send, nothing breaks

    def test_us_fallback_hint_and_close(self):
        closed = []
        w = self.make(us_fallback=True, on_close=lambda: closed.append(1))
        self.assertEqual(w.notice.text(), i18n._("Labels show the US layout"))
        self.assertFalse(w.notice.isHidden())
        w.show()
        w.button("✕").click()
        self.assertTrue(self.inj.closed)
        self.assertEqual(closed, [1])

    def test_configure_changes_layout_and_size(self):
        w = self.make()
        height = w.button("a").height()
        w.configure("tr", 150, False)
        self.assertIsNotNone(w.button("ğ"))
        self.assertGreater(w.button("a").height(), height)


class TestDesktopCard(KeepTheme):
    def setUp(self):
        super().setUp()
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.dev = os.path.join(self.dir, "uinput")
        open(self.dev, "w").close()

    def test_status_timer_runs_only_while_shown(self):
        card = desktop.DesktopCard(FakeSettings())
        self.addCleanup(card.deleteLater)
        self.assertFalse(card.status_timer.isActive())
        card.show()
        self.assertTrue(card.status_timer.isActive())
        card.hide()
        self.assertFalse(card.status_timer.isActive())      # a closed Settings window does not poll

    def test_show_disabled_without_uinput(self):
        card = desktop.DesktopCard(FakeSettings())
        self.addCleanup(card.deleteLater)
        self.assertFalse(card.show_button.isEnabled())
        self.assertEqual(card.osk_reason.text(), i18n._("The uinput module is not loaded"))
        with patch.dict(os.environ, {"BOREAS_UINPUT": self.dev}):
            card.refresh()
            self.assertTrue(card.show_button.isEnabled())
            self.assertTrue(card.osk_reason.isHidden())
            with patch.object(osk, "toggle") as toggle:
                card.show_button.click()
            toggle.assert_called_once()

    def test_gamepad_switch_is_off_by_default_and_saved(self):
        settings = FakeSettings()
        card = desktop.DesktopCard(settings)
        self.addCleanup(card.deleteLater)
        self.assertFalse(card.gamepad_switch.isChecked())
        self.assertIsNone(gamepad.current())
        with patch.object(gamepad, "discover", return_value=[]):
            card.gamepad_switch.click()
        self.assertIs(settings.values["gamepad_nav"], True)
        self.assertIsNotNone(gamepad.current())
        self.assertEqual(card.gamepad_state.text(), i18n._("No gamepad found"))
        card.gamepad_switch.click()
        self.assertIs(settings.values["gamepad_nav"], False)
        self.assertIsNone(gamepad.current())

    def test_layout_and_size_are_stored_and_sent(self):
        settings = FakeSettings(osk_size="999", osk_layout="xx")
        with patch.object(osk, "reload") as reload:
            card = desktop.DesktopCard(settings)
            self.addCleanup(card.deleteLater)
            self.assertEqual(card.size_slider.slider.value(), 150)
            self.assertEqual(card.layout_combo.currentData(), "auto")
            card.layout_combo.activated.emit(card.layout_combo.findData("tr"))
            self.assertEqual(settings.values["osk_layout"], "tr")
            card.size_slider.slider.setValue(90)
            self.assertEqual(settings.values["osk_size"], 90)
        self.assertEqual(reload.call_count, 2)

    def test_kde_rule_needs_a_yes(self):
        card = desktop.DesktopCard(FakeSettings())
        self.addCleanup(card.deleteLater)
        with patch.object(desktop.QMessageBox, "question", return_value=desktop.QMessageBox.No), \
                patch.object(osk, "set_kwin_rule") as set_rule:
            card.kde_switch.click()
        set_rule.assert_not_called()
        self.assertFalse(card.kde_switch.isChecked())
        with patch.object(desktop.QMessageBox, "question", return_value=desktop.QMessageBox.Yes), \
                patch.object(osk, "set_kwin_rule") as set_rule, patch.object(osk, "kwin_rule_present", return_value=True):
            card.kde_switch.click()
        set_rule.assert_called_once_with(True)
        self.assertTrue(card.kde_switch.isChecked())
        with patch.object(osk, "set_kwin_rule") as set_rule, patch.object(osk, "kwin_rule_present", return_value=False):
            card.kde_switch.click()
        set_rule.assert_called_once_with(False)


class TestMainWindowParts(unittest.TestCase):
    def setUp(self):
        try:
            from . import test_gui as TG
        except ImportError:
            import test_gui as TG
        from boreas.gui import app as A
        self.A = A
        cardwire = TG.CardwireIsolation("run")
        cardwire.setUp()
        self.addCleanup(cardwire.doCleanups)
        self.w = A.MainWindow()
        self.w.status = dict(TG.TestHeldSelection.STATUS)
        self.w.busy = True

    def tearDown(self):
        self.w.quitting = True
        self.w.tray.hide()

    def test_settings_has_the_desktop_card(self):
        self.w.open_settings()
        sw = self.w.settings_window
        self.assertIsInstance(sw.desktop_card, desktop.DesktopCard)
        titles = [l.text() for l in sw.desktop_card.findChildren(type(sw.game_now))]
        self.assertIn(i18n._("Desktop"), titles)
        sw.hide()

    def test_tray_has_the_keyboard_item(self):
        self.w._build_tray_menu()
        texts = [a.text() for a in self.w.tray_menu.actions()]
        i = texts.index(i18n._("On-screen keyboard"))
        self.assertEqual(texts[i - 1], i18n._("Show"))
        self.assertEqual(texts[i + 1], i18n._("Live monitor"))
        self.assertEqual(texts[i + 2], i18n._("Settings"))
        self.assertFalse(self.w.tray_menu.actions()[i].isEnabled())  # no uinput in the tests
        dev = tempfile.NamedTemporaryFile()
        self.addCleanup(dev.close)
        with patch.dict(os.environ, {"BOREAS_UINPUT": dev.name}):
            self.w.tray_menu.aboutToShow.emit()  # usable later (module loaded): enabled on the next open
            self.assertTrue(self.w.tray_menu.actions()[i].isEnabled())


class TestTexts(unittest.TestCase):
    def test_new_gui_texts_are_translated(self):
        keys = set()
        for f in ("boreas/gui/osk.py", "boreas/gui/gamepad.py", "boreas/gui/desktop.py"):
            with open(os.path.join(ROOT, f), encoding="utf-8") as fh:
                tree = ast.parse(fh.read())
            for n in ast.walk(tree):
                if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "_" and n.args \
                        and isinstance(n.args[0], ast.Constant):
                    keys.add(n.args[0].value)
        keys |= set(inject.REASONS.values()) | {text for _v, text in desktop.LAYOUT_CHOICES}
        self.assertEqual(sorted(keys - set(MESSAGES)), [])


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

