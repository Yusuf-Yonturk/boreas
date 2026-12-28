"""Fan response (ramp up / ramp down) through the raw ASUS WMI debugfs files, on a fake tree only."""

import errno
import os
import unittest
from unittest.mock import patch

try:
    from .test_boreas import R, Base, get, put
except ImportError:
    from test_boreas import R, Base, get, put

from boreas import client, config, daemon, fans, hw, i18n  # noqa: E402

DBG = R + fans.WMI_DEBUGFS


def wmi_tree(dsts="DSTS(0x110034) = 0x10302"):
    """asus-nb-wmi debugfs as the kernel shows it: up 2, down 3, presence bit set."""
    put(DBG + "/dev_id", "0x00000000")
    put(DBG + "/ctrl_param", "0x00000000")
    put(DBG + "/dsts", dsts)
    put(DBG + "/devs", "DEVS(0x110034, 0x0) = 0x1")


class TestFanHysteresisHw(Base):
    def test_read_parses_up_and_down(self):
        wmi_tree()
        self.assertEqual(fans.fan_hysteresis_read(), (2, 3))
        self.assertEqual(get(DBG + "/dev_id"), "0x00110034")

    def test_read_without_debugfs_or_device(self):
        self.assertIsNone(fans.fan_hysteresis_read())            # debugfs absent: nothing created
        self.assertFalse(os.path.exists(DBG))
        wmi_tree("DSTS(0x110034) = 0x302")                       # presence bit clear
        self.assertIsNone(fans.fan_hysteresis_read())
        wmi_tree("DSTS(0x110034) = 0")                           # the kernel prints zero without 0x
        self.assertIsNone(fans.fan_hysteresis_read())
        wmi_tree("garbage")
        self.assertIsNone(fans.fan_hysteresis_read())

    def test_read_refuses_values_outside_one_to_five(self):
        for raw in ("0x10600", "0x10006", "0x10003", "0x10009"):
            wmi_tree(f"DSTS(0x110034) = {raw}")
            self.assertIsNone(fans.fan_hysteresis_read(), raw)

    def test_read_survives_a_refused_select(self):
        wmi_tree()
        with patch.object(fans.os, "open", side_effect=PermissionError(errno.EPERM, "lockdown")):
            self.assertIsNone(fans.fan_hysteresis_read())

    def test_write_sets_the_parameter_for_the_one_allowed_device(self):
        wmi_tree()
        self.assertEqual(fans.fan_hysteresis_write(4, 1), 1)
        self.assertEqual(get(DBG + "/dev_id"), "0x00110034")
        self.assertEqual(int(get(DBG + "/ctrl_param"), 0), (1 << 8) | 4)

    def test_write_validates_values(self):
        wmi_tree()
        for bad in (0, 6, True, "3", 2.0, None, -1, 999):
            with self.assertRaises(ValueError):
                fans.fan_hysteresis_write(bad, 3)
            with self.assertRaises(ValueError):
                fans.fan_hysteresis_write(3, bad)
        self.assertEqual(get(DBG + "/ctrl_param"), "0x00000000")

    def test_only_the_fan_response_device_can_be_selected(self):
        wmi_tree()
        for devid in (0x00120075, 0, 0x00110034 + 1, "0x00110034", True):
            with self.assertRaises(ValueError):
                fans._wmi_select(devid)
        self.assertEqual(get(DBG + "/dev_id"), "0x00000000")

    def test_write_aborts_when_another_user_changed_the_device(self):
        wmi_tree()
        real = fans._debugfs_write

        def other_user(name, value):
            real(name, value)
            if name == "ctrl_param":
                real("dev_id", "0x00120075")
        with patch.object(fans, "_debugfs_write", other_user):
            with self.assertRaises(OSError):
                fans.fan_hysteresis_write(2, 2)

    def test_write_refused_by_the_firmware_is_an_error(self):
        wmi_tree()
        for answer in ("DEVS(0x110034, 0x101) = 0", "DEVS(0x110034, 0x101) = 0x2", "garbage"):
            put(DBG + "/devs", answer)
            with self.assertRaisesRegex(OSError, "the firmware answered"):
                fans.fan_hysteresis_write(1, 1)

    def test_missing_files_are_never_created(self):
        os.makedirs(DBG, exist_ok=True)
        with self.assertRaises(OSError):
            fans.fan_hysteresis_write(2, 2)
        self.assertEqual(os.listdir(DBG), [])


class TestFanResponseConfig(Base):
    def test_defaults_are_off_and_none(self):
        c = config.Config()
        self.assertFalse(c["fan_response"])
        self.assertIsNone(c["fan_response_default"])
        self.assertIsNone(c.mode(hw.BALANCED)["hyst_up"])
        self.assertIsNone(c.mode(hw.BALANCED)["hyst_down"])

    def test_sanitize_drops_bad_values(self):
        for bad in (9, 0, "x", True, 2.5, [3]):
            entry = config.sanitize_mode({**config._mode_entry(hw.BALANCED, "B"), "hyst_up": bad, "hyst_down": bad})
            self.assertEqual((entry["hyst_up"], entry["hyst_down"]), (None, None), bad)
        entry = config.sanitize_mode({**config._mode_entry(hw.BALANCED, "B"), "hyst_up": 5, "hyst_down": 1})
        self.assertEqual((entry["hyst_up"], entry["hyst_down"]), (5, 1))
        data = {"modes": {"0": config._mode_entry(hw.BALANCED, "B")}, "fan_response": "yes",
                "fan_response_default": [0, 9]}
        config.sanitize_settings(data)
        self.assertFalse(data["fan_response"])
        self.assertIsNone(data["fan_response_default"])

    def test_check_mode_fields(self):
        for bad in (0, 6, True, "3", 1.5, [], -1):
            with self.assertRaisesRegex(ValueError, "Invalid value for hyst_up"):
                config.check_mode_fields({"hyst_up": bad})
        config.check_mode_fields({"hyst_up": 1, "hyst_down": None})


class TestFanResponseDaemon(Base):
    def setUp(self):
        super().setUp()
        wmi_tree()
        self.writes = []
        real = fans.fan_hysteresis_write
        patcher = patch.object(fans, "fan_hysteresis_write",
                               side_effect=lambda u, d: self.writes.append((u, d)) or real(u, d))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.d = daemon.Daemon(config.Config())

    def enable(self):
        return self.d.handle({"cmd": "set_fan_response", "on": True})

    def test_off_by_default_nothing_is_touched(self):
        with patch.object(fans, "fan_hysteresis_read") as read:
            self.d.cfg.mode(hw.BALANCED)["hyst_up"] = 5
            self.d.apply_mode(hw.BALANCED)
            st = self.d.status()["fan_response"]
        read.assert_not_called()
        self.assertEqual(self.writes, [])
        self.assertEqual(get(DBG + "/dev_id"), "0x00000000")
        self.assertEqual((st["enabled"], st["supported"]), (False, False))

    def test_enable_captures_the_firmware_value_once(self):
        r = self.enable()
        self.assertEqual(self.d.cfg["fan_response_default"], [2, 3])
        self.assertTrue(r["fan_response"]["supported"])
        self.assertEqual(self.writes, [])                      # the active mode has no values: nothing written
        self.d.cfg.save()
        put(DBG + "/dsts", "DSTS(0x110034) = 0x10505")          # a later read (maybe our own write)
        d2 = daemon.Daemon(config.Config())
        d2.apply_mode(hw.BALANCED)
        self.assertEqual(d2.cfg["fan_response_default"], [2, 3])
        self.assertEqual(config.Config()["fan_response_default"], [2, 3])

    def test_enable_on_an_unsupported_device_is_refused_and_stays_off(self):
        put(DBG + "/dsts", "DSTS(0x110034) = 0x302")
        with self.assertRaisesRegex(ValueError, "Fan response is not available on this device"):
            self.enable()
        self.assertFalse(self.d.cfg["fan_response"])
        self.assertFalse(config.Config()["fan_response"])
        self.d.cfg.mode(hw.BALANCED)["hyst_up"] = 5
        self.d.apply_mode(hw.BALANCED)
        self.assertEqual(self.writes, [])

    def test_update_mode_with_only_levels_writes_without_a_full_apply(self):
        self.enable()
        with patch.object(self.d, "apply_mode") as apply_mode:
            self.d.handle({"cmd": "update_mode", "mode": hw.BALANCED, "data": {"hyst_up": 5}})
        apply_mode.assert_not_called()
        self.assertEqual(self.writes, [(5, 3)])                # the missing one follows the firmware value
        self.assertEqual(int(get(DBG + "/ctrl_param"), 0), (3 << 8) | 5)
        self.assertEqual(self.d.status()["fan_response"]["up"], 5)

    def test_mode_switch_rewrites_and_none_restores_the_firmware_value(self):
        self.enable()
        self.d.handle({"cmd": "update_mode", "mode": hw.TURBO, "data": {"hyst_up": 5, "hyst_down": 1}})
        self.assertEqual(self.writes, [])                      # not the running mode
        self.d.set_mode(hw.TURBO)
        self.assertEqual(self.writes, [(5, 1)])
        self.d.apply_mode(hw.TURBO)                            # every apply writes again (firmware may reset it)
        self.assertEqual(self.writes, [(5, 1), (5, 1)])
        self.d.set_mode(hw.BALANCED)                           # no values: back to the firmware's own
        self.assertEqual(self.writes[-1], (2, 3))
        n = len(self.writes)
        self.d.set_mode(hw.SILENT)                             # already the firmware's value: left alone
        self.assertEqual(len(self.writes), n)

    def test_turning_off_restores_the_firmware_value(self):
        self.enable()
        self.d.handle({"cmd": "update_mode", "mode": hw.BALANCED, "data": {"hyst_up": 5, "hyst_down": 5}})
        r = self.d.handle({"cmd": "set_fan_response", "on": False})
        self.assertEqual(self.writes[-1], (2, 3))
        self.assertFalse(r["fan_response"]["enabled"])
        self.assertFalse(config.Config()["fan_response"])
        n = len(self.writes)
        self.d.apply_mode(hw.BALANCED)                         # off: the saved values stay unused
        self.assertEqual(len(self.writes), n)

    def test_write_error_is_a_notice_and_the_mode_still_applies(self):
        self.enable()
        self.d.cfg.mode(hw.TURBO)["hyst_up"] = 4
        with patch.object(fans, "_debugfs_write", side_effect=OSError(errno.EIO, "I/O error")):
            self.d.set_mode(hw.TURBO)
        self.assertEqual(hw.get_profile(), "performance")
        self.assertEqual(self.d.cfg["mode"], hw.TURBO)
        self.assertTrue(self.d.notice.startswith("Could not write fan hysteresis: "), self.d.notice)
        previous = i18n.current
        i18n.set_language("tr")
        try:
            self.assertTrue(i18n.tr_msg(self.d.notice).startswith("Fan histerezisi yazılamadı: "))
        finally:
            i18n.set_language(previous)  # other modules (test_gui) run in their own language

    def test_socket_refuses_bad_levels_and_writes_nothing(self):
        self.enable()
        for bad in (0, 6, 999, -1, 1.5, [3], "3", True):
            with self.assertRaises(ValueError):
                self.d.handle({"cmd": "update_mode", "mode": hw.BALANCED, "data": {"hyst_up": bad}})
            with self.assertRaises(ValueError):
                self.d.handle({"cmd": "update_mode", "mode": hw.BALANCED, "data": {"hyst_down": bad}})
        for bad in ("yes", 1, None):
            with self.assertRaises(ValueError):
                self.d.handle({"cmd": "set_fan_response", "on": bad})
        self.assertEqual(self.writes, [])
        self.assertIsNone(self.d.cfg.mode(hw.BALANCED)["hyst_up"])

    def test_firmware_refusal_is_a_notice_and_not_counted_as_written(self):
        self.enable()
        put(DBG + "/devs", "DEVS(0x110034, 0x105) = 0")
        self.d.handle({"cmd": "update_mode", "mode": hw.BALANCED, "data": {"hyst_up": 5}})
        self.assertTrue(self.d.notice.startswith("Could not write fan hysteresis: the firmware answered"),
                        self.d.notice)
        self.assertIsNone(self.d.status()["fan_response"]["up"])

    def test_way_back_works_after_a_service_restart(self):
        self.enable()
        self.d.handle({"cmd": "update_mode", "mode": hw.TURBO, "data": {"hyst_up": 5, "hyst_down": 1}})
        self.d.set_mode(hw.TURBO)
        self.assertEqual(self.writes, [(5, 1)])
        put(DBG + "/dsts", "DSTS(0x110034) = 0x10105")         # the EC kept Boreas's value
        self.d.cfg["mode"] = hw.BALANCED                       # next boot starts in a mode without levels
        self.d.cfg.save()
        d2 = daemon.Daemon(config.Config())
        d2.apply_mode(hw.BALANCED)
        self.assertEqual(self.writes[-1], (2, 3))              # the firmware's own value is back
        self.assertEqual(d2.status()["fan_response"]["up"], 2)

    def test_switch_off_after_a_restart_restores_the_firmware_value(self):
        self.enable()
        self.d.cfg.save()
        put(DBG + "/dsts", "DSTS(0x110034) = 0x10105")
        d2 = daemon.Daemon(config.Config())                    # no apply yet after the restart
        n = len(self.writes)
        d2.handle({"cmd": "set_fan_response", "on": False})
        self.assertEqual(self.writes[n:], [(2, 3)])
        self.assertFalse(config.Config()["fan_response"])

    def test_failed_probe_is_retried_and_explained(self):
        self.enable()
        self.d.cfg.mode(hw.TURBO)["hyst_up"] = 4
        self.d.fan_hyst_supported = None                       # as after a restart
        with patch.object(fans, "_debugfs_write", side_effect=PermissionError(errno.EPERM, "not yet")):
            self.d.apply_mode(hw.BALANCED)
        self.assertFalse(self.d.status()["fan_response"]["supported"])
        self.assertEqual(self.d.notice, "Fan response is not available on this device")
        previous = i18n.current
        i18n.set_language("tr")
        try:
            self.assertNotEqual(i18n.tr_msg(self.d.notice), self.d.notice)
        finally:
            i18n.set_language(previous)
        self.d.set_mode(hw.TURBO)                              # debugfs is ready now: asked again
        self.assertTrue(self.d.status()["fan_response"]["supported"])
        self.assertEqual(self.writes[-1], (4, 3))

    def test_refused_enable_leaves_no_notice(self):
        put(DBG + "/dsts", "DSTS(0x110034) = 0x302")
        with self.assertRaises(ValueError):
            self.enable()
        self.assertNotEqual(self.d.notice, "Fan response is not available on this device")

    def test_status_does_not_read_debugfs(self):
        self.enable()
        with patch.object(fans, "fan_hysteresis_read") as read:
            self.d.status()
        read.assert_not_called()


class TestFanResponseRefused(Base):
    def test_a_refused_write_is_forgotten_once_it_is_not_wanted(self):
        for back in ("default", "off"):
            with self.subTest(back=back):
                wmi_tree()
                d = daemon.Daemon(config.Config())
                d.handle({"cmd": "set_fan_response", "on": True})

                def edit(**data):
                    return d.handle({"cmd": "update_mode", "mode": d.cfg["mode"], "data": data})
                with patch.object(fans, "fan_hysteresis_write", side_effect=OSError(errno.EIO, "io")):
                    self.assertIn("fan hysteresis", edit(hyst_up=5, hyst_down=4)["error"])
                if back == "default":
                    self.assertNotIn("error", edit(hyst_up=None, hyst_down=None))
                else:
                    d.handle({"cmd": "set_fan_response", "on": False})
                self.assertNotIn("error", edit(cpu_boost="disabled"))
                edit(cpu_boost="default")


class TestFanResponseCli(Base):
    def test_commands(self):
        calls = []

        def call(cmd, **kw):
            calls.append((cmd, kw))
            return {"mode": 1} if cmd == "status" else {}
        with patch.object(client, "call", call):
            self.assertEqual(client.main(["fan-response", "on"]), 0)
            self.assertEqual(client.main(["fan-response", "off"]), 0)
            self.assertEqual(client.main(["fan-response", "4", "2"]), 0)
            self.assertEqual(client.main(["fan-response", "default"]), 0)
            with patch("sys.stderr"):
                self.assertEqual(client.main(["fan-response", "x", "2"]), 2)
        self.assertEqual(calls[0], ("set_fan_response", {"on": True}))
        self.assertEqual(calls[1], ("set_fan_response", {"on": False}))
        self.assertIn(("update_mode", {"mode": 1, "data": {"hyst_up": 4, "hyst_down": 2}}), calls)
        self.assertIn(("update_mode", {"mode": 1, "data": {"hyst_up": None, "hyst_down": None}}), calls)


if __name__ == "__main__":
    unittest.main()
