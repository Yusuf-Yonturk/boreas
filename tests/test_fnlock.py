"""Fn lock: the HID feature report, the service command, Fn+Esc, the CLI. Fake sysfs tree only."""

import os
import stat
import struct
import unittest
from unittest.mock import patch

try:
    from .test_boreas import Base, R, put
except ImportError:
    from test_boreas import Base, R, put

from boreas import client, config, daemon, fnlock, keys  # noqa: E402

# The N-KEY keyboard's real report descriptor (0B05:19B6, hidraw0 of a TUF FA506QM), 419 bytes
NKEY_DESCRIPTOR = bytes.fromhex(
    "0689ff0910a10185a50901150026ff0075089510b100c00682ff09cfa10185c10962150026ff007508953cb102096615"
    "0026ff007508951081020961150026ff007508953c910285c2098a150026ff00750895108102098e150026ff00750895"
    "109102c005010906a101850175019508050719e029e71500250181029501750881039505750105081901290591029501"
    "75039103050719002aff00150026ff00951e750881000507190029df1500250195e075018102c00631ff0976a101855a"
    "19002aff00150026ff0075089501810019002aff00150026ff007508953fb100c00631ff0979a101855d19002aff0015"
    "0026ff007508951f810019002aff00150026ff007508953fb10019002aff00150026ff007508953f9102c0050c0901a1"
    "01850219002a3c021500263c02751095018100c00501090ca10185031500250109c69501750181067507810309c77501"
    "910275079103c005010902a1018505750195080509190129051500250195057501810295017503810305010930093109"
    "381581257f750895038106c005010980a10185041981298315002501950875018102c0"
)
NKEY_UEVENT = "HID_ID=0003:00000B05:000019B6\nHID_NAME=ASUSTek Computer Inc. N-KEY Device"


def add_hidraw(n, uevent=NKEY_UEVENT, descriptor=NKEY_DESCRIPTOR):
    put(f"{R}/sys/class/hidraw/hidraw{n}/device/uevent", uevent)
    with open(f"{R}/sys/class/hidraw/hidraw{n}/device/report_descriptor", "wb") as f:
        f.write(descriptor)
    put(f"{R}/dev/hidraw{n}", "")
    return f"/dev/hidraw{n}"


class CharDevice:
    """os.fstat for the fake /dev node: a character device."""

    def __init__(self):
        self.real = os.fstat

    def __call__(self, fd):
        st = self.real(fd)
        return os.stat_result((stat.S_IFCHR | 0o666, *tuple(st)[1:]))


class TestFeatureReports(unittest.TestCase):
    def test_real_nkey_descriptor(self):
        self.assertEqual(len(NKEY_DESCRIPTOR), 419)
        self.assertEqual(fnlock.feature_reports(NKEY_DESCRIPTOR), {0xA5, 0xC1, 0x5A, 0x5D})

    def test_input_only_report_is_not_a_feature(self):
        # Report ID 0x5A, Input (Data,Var,Abs): no Feature item
        self.assertEqual(fnlock.feature_reports(b"\x06\x31\xff\x85\x5a\x81\x02"), set())

    def test_truncated_item_does_not_raise(self):
        self.assertEqual(fnlock.feature_reports(b"\x85\x5a\xb1\x02\x85"), {0x5A})
        self.assertEqual(fnlock.feature_reports(b"\x85\x5a\x96\x10"), set())
        self.assertEqual(fnlock.feature_reports(b"\xfe"), set())
        self.assertEqual(fnlock.feature_reports(b""), set())

    def test_long_item_is_skipped_whole(self):
        # long item: 0xFE, data size 3, tag, then 3 bytes that look like "Report ID 0x5A, Feature"
        long_item = b"\xfe\x03\x10\x85\x5a\xb1"
        self.assertEqual(fnlock.feature_reports(long_item + b"\x85\x5d\xb1\x02"), {0x5D})


class TestFnLockDevice(Base):
    def test_no_device_in_the_default_tree(self):
        # the default tree has the N-KEY keyboard but no interface with feature report 0x5A
        self.assertIsNone(fnlock.find_device())

    def test_picks_the_nkey_interface_with_feature_5a(self):
        add_hidraw(2)
        self.assertEqual(fnlock.find_device(), "/dev/hidraw2")

    def test_ignores_other_vendors_and_other_asus_keyboards(self):
        add_hidraw(2, "HID_ID=0018:00002808:00000104\nHID_NAME=touchpad")
        add_hidraw(3, "HID_ID=0006:0000046D:0000C52B\nHID_NAME=Logitech")
        # an ASUS keyboard with report 0x5A but a PID the kernel never enables Fn lock for
        add_hidraw(4, "HID_ID=0003:00000B05:00001866\nHID_NAME=ASUS keyboard")
        add_hidraw(5, "garbage")
        self.assertIsNone(fnlock.find_device())

    def test_no_hidraw_at_all(self):
        import shutil
        shutil.rmtree(R + "/sys/class/hidraw")
        self.assertIsNone(fnlock.find_device())

    def test_report_bytes(self):
        self.assertEqual(fnlock.report(True)[:4], b"\x5a\xd0\x4e\x01")
        self.assertEqual(fnlock.report(False)[:4], b"\x5a\xd0\x4e\x00")
        self.assertEqual(len(fnlock.report(True)), 64)
        self.assertEqual(fnlock.report(True)[4:], bytes(60))

    def test_write_sends_the_feature_report(self):
        add_hidraw(2)
        for value, byte in ((True, 1), (False, 0)):
            with patch.object(fnlock.os, "fstat", CharDevice()), patch.object(fnlock.fcntl, "ioctl") as ioctl:
                fnlock.write(value)
            ioctl.assert_called_once()
            _fd, request, buf = ioctl.call_args.args
            self.assertEqual(request, 0xC0404806)
            self.assertEqual(len(buf), 64)
            self.assertEqual(buf[:4], bytes([0x5A, 0xD0, 0x4E, byte]))

    def test_write_refuses_a_node_that_is_not_a_character_device(self):
        add_hidraw(2)
        with patch.object(fnlock.fcntl, "ioctl") as ioctl, \
                self.assertRaisesRegex(ValueError, "^Fn lock is not supported on this keyboard$"):
            fnlock.write(True)
        ioctl.assert_not_called()

    def test_write_without_device_and_with_bad_values(self):
        with self.assertRaisesRegex(ValueError, "^Fn lock is not supported on this keyboard$"):
            fnlock.write(True)
        add_hidraw(2)
        for value in (1, "on", None, []):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "^Invalid Fn lock value$"):
                fnlock.write(value)

    def test_ioctl_error_propagates_as_oserror(self):
        add_hidraw(2)
        with patch.object(fnlock.os, "fstat", CharDevice()), \
                patch.object(fnlock.fcntl, "ioctl", side_effect=OSError(32, "Broken pipe")), \
                self.assertRaises(OSError):
            fnlock.write(True)


class TestFnLockConfig(Base):
    def test_default_and_sanitize(self):
        self.assertIsNone(config.Config()["fn_lock"])
        for value, expected in ((True, True), (False, False), (1, None), ("on", None), ([], None), (None, None)):
            with self.subTest(value=value):
                data = {"fn_lock": value}
                config.sanitize_settings(data)
                self.assertIs(data["fn_lock"], expected)


class TestFnLockDaemon(Base):
    def setUp(self):
        super().setUp()
        logger = patch.object(daemon, "log")
        self.log = logger.start()
        self.addCleanup(logger.stop)
        self.d = daemon.Daemon(config.Config())

    def written(self):
        return patch.object(fnlock, "write")

    def test_set_true_writes_then_saves(self):
        with self.written() as write:
            self.assertEqual(self.d.handle({"cmd": "set_fn_lock", "value": True}), {})
        write.assert_called_once_with(True)
        self.assertIs(config.Config()["fn_lock"], True)

    def test_failed_write_is_not_saved(self):
        for error in (OSError(5, "I/O error"), ValueError("Fn lock is not supported on this keyboard")):
            with self.subTest(error=error), patch.object(fnlock, "write", side_effect=error), \
                    self.assertRaises(ValueError):
                self.d.handle({"cmd": "set_fn_lock", "value": False})
            self.assertIsNone(config.Config()["fn_lock"])
            self.assertIsNone(self.d.cfg["fn_lock"])

    def test_os_error_becomes_a_short_refusal(self):
        with patch.object(fnlock, "write", side_effect=OSError(32, "Broken pipe")), \
                self.assertRaisesRegex(ValueError, "^Could not write Fn lock: Broken pipe$"):
            self.d.handle({"cmd": "set_fn_lock", "value": True})
        self.assertIsNone(config.Config()["fn_lock"])
        from boreas import i18n  # the window translates it with an existing string
        previous = i18n.current
        self.addCleanup(i18n.set_language, previous)
        i18n.set_language("tr")
        self.assertEqual(i18n.tr_msg("Could not write Fn lock: Broken pipe"), "Fn kilidi yazılamadı: Broken pipe")

    def test_without_keyboard_the_real_error_reaches_the_client(self):
        with self.assertRaisesRegex(ValueError, "^Fn lock is not supported on this keyboard$"):
            self.d.handle({"cmd": "set_fn_lock", "value": True})

    def test_none_saves_without_writing(self):
        self.d.cfg["fn_lock"] = True
        with self.written() as write:
            self.d.handle({"cmd": "set_fn_lock", "value": None})
        write.assert_not_called()
        self.assertIsNone(config.Config()["fn_lock"])

    def test_invalid_values(self):
        for value in (1, 0, "on", [], {}, 1.0):
            with self.subTest(value=value), self.written() as write, \
                    self.assertRaisesRegex(ValueError, "^Invalid Fn lock value$"):
                self.d.handle({"cmd": "set_fn_lock", "value": value})
            write.assert_not_called()

    def test_reapply_writes_the_saved_value_only_when_set(self):
        with self.written() as write:
            self.d.reapply()
        write.assert_not_called()
        self.d.cfg["fn_lock"] = False
        with self.written() as write:
            self.d.reapply(at_boot=True)
        write.assert_called_once_with(False)

    def test_reapply_survives_a_missing_keyboard(self):
        self.d.cfg["fn_lock"] = True
        with patch.object(fnlock, "write", side_effect=OSError(19, "No such device")):
            self.d.reapply()
        self.assertTrue(any("Fn lock" in str(c.args[0]) for c in self.log.call_args_list))

    def test_status_and_descriptor_cache(self):
        self.assertEqual(self.d.status()["fn_lock"], {"available": False, "value": None})
        add_hidraw(2)
        now = [1000.0]
        with patch.object(daemon.time, "monotonic", side_effect=lambda: now[0]), \
                patch.object(fnlock, "find_device", wraps=fnlock.find_device) as find:
            self.d.fn_lock_cache = None
            self.assertTrue(self.d.fn_lock_available())
            now[0] += 30
            self.assertTrue(self.d.fn_lock_available())
            self.assertEqual(find.call_count, 1)        # not read again within 60 s
            now[0] += 31
            self.assertTrue(self.d.fn_lock_available())
            self.assertEqual(find.call_count, 2)
        self.d.cfg["fn_lock"] = True
        self.assertEqual(self.d.status()["fn_lock"]["value"], True)

    def immediate_timer(self):
        class Timer:
            def __init__(self, delay, fn):
                self.delay, self.fn, self.daemon = delay, fn, False

            def start(self):
                self.fn()
        return patch.object(daemon.threading, "Timer", Timer)

    def test_fn_esc_flips_saves_and_writes(self):
        self.d.cfg["fn_lock"] = True
        with self.immediate_timer(), self.written() as write:
            self.d.key_pressed("fnesc")
        self.assertIs(self.d.cfg["fn_lock"], False)
        self.assertIs(config.Config()["fn_lock"], False)
        write.assert_called_once_with(False)

    def test_fn_esc_is_ignored_while_boreas_does_not_own_the_lock(self):
        with self.immediate_timer(), self.written() as write:
            self.d.key_pressed("fnesc")
        write.assert_not_called()
        self.assertIsNone(self.d.cfg["fn_lock"])

    def test_fn_esc_is_not_debounced(self):
        self.d.cfg["fn_lock"] = False
        now = [500.0]
        with self.immediate_timer(), self.written() as write, \
                patch.object(daemon.time, "monotonic", side_effect=lambda: now[0]):
            self.d.key_pressed("fnesc")
            now[0] += 0.1
            self.d.key_pressed("fnesc")
        self.assertEqual([c.args[0] for c in write.call_args_list], [True, False])
        self.assertIs(self.d.cfg["fn_lock"], False)

    def test_fn_esc_while_stopping_does_nothing(self):
        self.d.cfg["fn_lock"] = False
        self.d.stopping = True
        with self.immediate_timer(), self.written() as write:
            self.d.key_pressed("fnesc")
        write.assert_not_called()
        self.assertIs(self.d.cfg["fn_lock"], False)

    def test_keyboard_found_again_rewrites_only_when_owned(self):
        started = []

        class Thread:
            def __init__(self, target, daemon):
                self.target = target

            def start(self):
                started.append(self.target)
                self.target()
        with patch.object(daemon.threading, "Thread", Thread), self.written() as write:
            self.d.key_device_found("nkey")
            self.d.cfg["fn_lock"] = True
            self.d.key_device_found("wmi")
            self.d.key_device_found("nkey")
        self.assertEqual(len(started), 1)
        write.assert_called_once_with(True)
        self.assertEqual(self.d.key_listener.on_device, self.d.key_device_found)


class TestFnLockKeys(Base):
    def setUp(self):
        super().setUp()
        self.pressed, self.found = [], []
        self.listener = keys.Listener(self.pressed.append, lambda: None, lambda m: None, lambda: None,
                                      on_device=self.found.append)

    def event(self, code, value=1, event_type=1):
        return struct.pack("llHHi", 0, 0, event_type, code, value)

    def test_fn_esc_from_nkey_only(self):
        self.listener.dispatch("nkey", self.event(465))
        self.listener.dispatch("nkey", self.event(465, value=0))  # release
        self.listener.dispatch("wmi", self.event(465))
        self.assertEqual(self.pressed, ["fnesc"])

    def test_rescan_reports_each_opened_device(self):
        put(f"{R}/sys/class/input/event5/device/name", "Asus Keyboard")
        put(f"{R}/sys/class/input/event6/device/name", "Asus WMI hotkeys")
        fds = []

        def opener(path):
            r, w = os.pipe()
            os.close(w)
            fds.append(r)
            return r
        with patch.object(keys, "open_device", side_effect=opener):
            self.listener.rescan()
            self.listener.rescan()  # nothing new: no second call
        self.assertEqual(sorted(self.found), ["nkey", "wmi"])
        for path in list(self.listener.devices):
            self.listener.close_device(path)

    def test_failed_open_is_not_reported(self):
        put(f"{R}/sys/class/input/event5/device/name", "Asus Keyboard")
        with patch.object(keys, "open_device", side_effect=OSError(13, "denied")):
            self.listener.rescan()
        self.assertEqual(self.found, [])


class TestFnLockClient(Base):
    def test_cli_values(self):
        for word, value in (("on", True), ("off", False), ("auto", None)):
            with self.subTest(word=word), patch.object(client, "call", return_value={}) as call:
                self.assertEqual(client.main(["fn-lock", word]), 0)
            call.assert_called_once_with("set_fn_lock", value=value)

    def test_cli_rejects_other_words(self):
        for argv in (["fn-lock"], ["fn-lock", "1"], ["fn-lock", "on", "x"]):
            with self.subTest(argv=argv), patch.object(client, "call") as call, \
                    patch("sys.stderr"):
                self.assertEqual(client.main(argv), 2)
            call.assert_not_called()


if __name__ == "__main__":
    unittest.main()
