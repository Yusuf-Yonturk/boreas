"""Tests on a fake sysfs tree: python3 -m unittest discover -s tests"""

import contextlib
import copy
import errno
import io
import json
import os
import shutil
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

TMP = tempfile.mkdtemp(prefix="boreas-test-")
os.environ["BOREAS_SYSFS_ROOT"] = TMP + "/root"
os.environ["BOREAS_CONFIG"] = TMP + "/etc/config.json"
os.environ["BOREAS_SOCKET"] = TMP + "/boreas.sock"
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from boreas import aura, config, daemon, fans, games, gpu, hw, ryzen  # noqa: E402
from boreas import client, i18n  # noqa: E402
from boreas import keys  # noqa: E402
try:
    from .test_gpu_engine import CardwireIsolation
except ImportError:
    from test_gpu_engine import CardwireIsolation

R = TMP + "/root"
ARM = R + hw.ARMOURY
IGPU = "/sys/bus/pci/devices/0000:06:00.0"
DGPU = "/sys/bus/pci/devices/0000:01:00.0"


def put(path, value):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(f"{value}\n")


def get(path):
    with open(path) as f:
        return f.read().strip()


def enter_eco():
    """Eco as the hardware shows it: dgpu_disable=1 and the dGPU gone from the PCI bus."""
    put(f"{ARM}/dgpu_disable/current_value", 1)
    shutil.rmtree(R + DGPU, ignore_errors=True)


def remember_dgpu():
    """What entering Eco through Boreas leaves behind: a built-in NVIDIA dGPU was seen here."""
    put(R + gpu.DGPU_SEEN, "seen")


def pci_bridge(name, child=False, control="auto"):
    """A PCIe port. Without a child it is what the dGPU's port looks like while the dGPU is
    off the bus (Eco, or a dGPU that has not come back yet)."""
    d = R + f"/sys/bus/pci/devices/{name}"
    put(d + "/secondary_bus_number", 1)
    put(d + "/power/control", control)
    # real ports always have these, even with no device (G713PV: pcie002, pcie010)
    for svc in ("pcie002", "pcie010"):
        os.makedirs(f"{d}/{name}:{svc}", exist_ok=True)
    os.makedirs(d + "/pci_bus/0000:01", exist_ok=True)
    if child:
        os.makedirs(d + "/0000:02:00.0", exist_ok=True)
    return d


def build_tree():
    """The real layout, taken from a G713PV."""
    shutil.rmtree(R, ignore_errors=True)
    put(R + hw.PLATFORM_PROFILE, "balanced")
    put(R + hw.NB_WMI + "/charge_mode", 1)
    put(R + hw.PLATFORM_PROFILE + "_choices", "quiet balanced performance")
    attrs = {
        "ppt_pl1_spl": (55, 30, 130, None), "ppt_pl2_sppt": (66, 65, 130, None),
        "ppt_pl3_fppt": (65, 65, 130, None), "nv_dynamic_boost": (25, 5, 25, None),
        "nv_temp_target": (87, 75, 87, None), "panel_overdrive": (1, None, None, "0;1"),
        "dgpu_disable": (0, None, None, "0;1"), "gpu_mux_mode": (1, None, None, "0;1"),
        "boot_sound": (0, None, None, "0;1"),
    }
    for name, (cur, lo, hi, poss) in attrs.items():
        put(f"{ARM}/{name}/current_value", cur)
        if lo is not None:
            put(f"{ARM}/{name}/min_value", lo)
            put(f"{ARM}/{name}/max_value", hi)
        if poss:
            put(f"{ARM}/{name}/possible_values", poss)
    put(f"{ARM}/pending_reboot/current_value", 0)
    put(R + "/sys/class/hwmon/hwmon8/name", "asus")
    put(R + "/sys/class/hwmon/hwmon8/fan1_input", 4000)
    put(R + "/sys/class/hwmon/hwmon8/fan1_label", "cpu_fan")
    put(R + "/sys/class/hwmon/hwmon8/fan2_input", 4300)
    put(R + "/sys/class/hwmon/hwmon8/fan2_label", "gpu_fan")
    c = R + "/sys/class/hwmon/hwmon9"
    put(c + "/name", "asus_custom_fan_curve")
    for n in (1, 2):
        put(f"{c}/pwm{n}_enable", 2)
        for i in range(1, 9):
            put(f"{c}/pwm{n}_auto_point{i}_temp", 40 + i * 5)
            put(f"{c}/pwm{n}_auto_point{i}_pwm", i * 12)
    put(R + "/sys/class/hwmon/hwmon5/name", "k10temp")
    put(R + "/sys/class/hwmon/hwmon5/temp1_input", 54000)
    b = R + "/sys/class/power_supply/BAT0"
    put(b + "/type", "Battery")
    put(b + "/capacity", 76)
    put(b + "/status", "Charging")
    put(b + "/charge_control_end_threshold", 80)
    put(b + "/energy_full", 50000000)          # 50.0 Wh now, 60.0 Wh when new
    put(b + "/energy_full_design", 60000000)
    put(b + "/energy_now", 38000000)
    put(b + "/cycle_count", 0)                 # ASUS firmware often reports 0
    put(R + "/sys/class/power_supply/ADP0/type", "Mains")
    put(R + "/sys/class/power_supply/ADP0/online", 1)
    put(R + hw.KBD_LED + "/brightness", 3)
    put(R + hw.KBD_LED + "/max_brightness", 3)
    put(R + hw.DMI_PRODUCT, "ROG Strix G713PV_G713PV")
    # the GPUs: AMD iGPU (Raphael) and the NVIDIA dGPU (RTX 4060 Laptop), as on the G713PV
    put(R + IGPU + "/vendor", "0x1002")
    put(R + IGPU + "/class", "0x030000")
    put(R + DGPU + "/vendor", "0x10de")
    put(R + DGPU + "/class", "0x030000")
    for n, desc in ((0, b"\x05\x01\x85\x01\x81\x00"), (1, b"\x06\x31\xff\x85\x5d\xb1\x02")):
        put(f"{R}/sys/class/hidraw/hidraw{n}/device/uevent",
            "HID_ID=0003:00000B05:000019B6\nHID_NAME=ASUSTek Computer Inc. N-KEY Device")
        with open(f"{R}/sys/class/hidraw/hidraw{n}/device/report_descriptor", "wb") as f:
            f.write(desc)
    put(R + "/dev/hidraw1", "")
    put(R + ryzen.CPUINFO, "processor\t: 0\nvendor_id\t: AuthenticAMD\ncpu family\t: 25\n"
        "model\t\t: 97\nmodel name\t: AMD Ryzen 9 7845HX with Radeon Graphics\n\nprocessor\t: 1\n")
    build_devices()


# The hardware switches as on the G713PV: the webcam on an internal USB port, the I2C touchpad (with the
# companion Mouse node of the same HID device) and the firmware backlight.
CAM_DEV = "/sys/devices/pci0000:00/0000:00:08.1/0000:08:00.3/usb3/3-1"
CAM_PORT = "/sys/devices/pci0000:00/0000:00:08.1/0000:08:00.3/usb3/3-0:1.0/usb3-port1"
EXT_DEV = "/sys/devices/pci0000:00/0000:00:08.1/0000:08:00.4/usb1/1-2"
EXT_PORT = "/sys/devices/pci0000:00/0000:00:08.1/0000:08:00.4/usb1/1-0:1.0/usb1-port2"
TOUCHPAD_HID = "/sys/devices/platform/AMDI0010:03/i2c-1/i2c-ASUF1204:00/0018:2808:0104.0001"
USB_MOUSE_HID = "/sys/devices/pci0000:00/0000:00:08.1/0000:08:00.4/usb1/1-3/1-3:1.0/0003:046D:C077.0002"
BACKLIGHT = "/sys/class/backlight/nvidia_wmi_ec_backlight"


def link(target, name):
    os.makedirs(os.path.dirname(R + name), exist_ok=True)
    os.symlink(R + target, R + name)


def usb_camera(dev, port, connect_type, interface="1.0"):
    put(R + port + "/disable", 0)
    put(R + port + "/connect_type", connect_type)
    name = os.path.basename(dev)
    put(f"{R}{dev}/{name}:{interface}/bInterfaceClass", "0e")
    if not os.path.lexists(f"{R}/sys/bus/usb/devices/{name}"):
        link(dev, f"/sys/bus/usb/devices/{name}")
        link(port, f"{dev}/port")
    link(f"{dev}/{name}:{interface}", f"/sys/bus/usb/devices/{name}:{interface}")


def input_node(number, hid, name, properties=0, inhibited=0):
    d = f"{hid}/input/input{number}"
    put(R + d + "/name", name)
    put(R + d + "/properties", properties)
    put(R + d + "/inhibited", inhibited)
    link(d, f"/sys/class/input/input{number}")
    return f"/sys/class/input/input{number}"


def build_devices():
    usb_camera(CAM_DEV, CAM_PORT, "not used")
    usb_camera(EXT_DEV, EXT_PORT, "hotplug")       # an external webcam: never switched
    input_node(17, TOUCHPAD_HID, "ASUF1204:00 2808:0104 Touchpad", properties=5)
    input_node(16, TOUCHPAD_HID, "ASUF1204:00 2808:0104 Mouse")
    input_node(20, USB_MOUSE_HID, "Logitech USB Optical Mouse")
    put(R + BACKLIGHT + "/brightness", 100)
    put(R + BACKLIGHT + "/max_brightness", 100)
    put(R + BACKLIGHT + "/type", "firmware")


class Base(CardwireIsolation):
    def setUp(self):
        super().setUp()
        # These modules may have been imported before this test module set its environment.
        for obj, name, value in ((hw, "ROOT", R),
                                  (config.Config.__init__, "__defaults__", (TMP + "/etc/config.json",)),
                                  (daemon, "SOCKET", TMP + "/boreas.sock"),
                                  (client, "SOCKET", TMP + "/boreas.sock")):
            patcher = patch.object(obj, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        build_tree()
        try:
            os.remove(os.environ["BOREAS_CONFIG"])
        except FileNotFoundError:
            pass
        daemon.time.sleep = lambda s: None  # skip the waits
        patcher = patch.object(daemon.ryzen, "ryzenadj_pid", return_value=0)  # never the host's service
        self.ryzenadj_patch = patcher
        self.ryzenadj = patcher.start()
        self.addCleanup(patcher.stop)


class TestCardwireHermetic(Base):
    def setUp(self):
        super().setUp()
        guard = patch.object(gpu.gpu_cardwire.subprocess, "run",
                             side_effect=AssertionError("Unexpected host subprocess"))
        self.run = guard.start()
        self.addCleanup(guard.stop)

    def test_firmware_state_does_not_probe_host_cardwire(self):
        self.assertEqual(gpu.state()["backend"], "firmware")
        self.assertFalse(gpu.gpu_cardwire.available())
        self.run.assert_not_called()

    def test_cardwire_state_does_not_probe_host_cardwire(self):
        with patch.dict(os.environ, BOREAS_GPU_BACKEND="cardwire"), \
                patch.object(gpu.gpu_engine, "get", return_value=Mock(
                    request=Mock(return_value={"policy": "standard", "runtime_status": "active"}))):
            self.assertEqual(gpu.state()["mode"], "standard")
            self.assertFalse(gpu.gpu_cardwire.available())
        self.run.assert_not_called()


class TestFans(Base):
    def test_fix_curve_monotonic(self):
        c = fans.fix_curve([30, 60, 50, 70, 80, 90, 100, 95, 10, 5, 20, 30, 40, 50, 60, 120])
        self.assertEqual(c[:8], [30, 60, 60, 70, 80, 90, 100, 100])
        self.assertEqual(c[8:], [10, 10, 20, 30, 40, 50, 60, 100])

    def test_fix_curve_safety_floor(self):
        # above 70°C speed >= (t - 70) * 1.2
        c = fans.fix_curve([30, 40, 50, 60, 70, 80, 90, 100, 0, 0, 0, 0, 0, 0, 0, 0])
        self.assertEqual(c[8:], [0, 0, 0, 0, 0, 12, 24, 36])

    def test_fix_curve_last_point_covers_everything_above_it(self):
        # the firmware holds the last speed above the last point, so squeezing every point
        # under 70°C must not switch the safety floor off
        c = fans.fix_curve([20, 25, 30, 35, 40, 45, 50, 60, 2, 2, 2, 2, 2, 2, 2, 2])
        self.assertEqual(c[:8], [20, 25, 30, 35, 40, 45, 50, 60])
        self.assertEqual(c[8:], [2, 2, 2, 2, 2, 2, 2, fans.safety_floor(fans.HOLD_TEMP)])
        # a last point that is hotter than the hold temperature keeps its own floor
        self.assertEqual(fans.fix_curve([30, 40, 50, 60, 70, 80, 90, 110] + [0] * 8)[-1], 48)

    def test_unreadable_point_is_not_read_as_zero(self):
        os.remove(R + "/sys/class/hwmon/hwmon9/pwm1_auto_point6_pwm")
        self.assertIsNone(fans.read_curve("cpu"))
        self.assertIsNone(fans.factory_curve("cpu"))
        self.assertEqual(len(fans.read_curve("gpu")), 16)

    def test_a_speed_is_never_rounded_down_on_the_way_to_the_firmware(self):
        # the kernel reads pwm back as a percentage with the fraction cut off
        for pct in range(101):
            pwm = fans.pct_to_pwm(pct)
            self.assertGreaterEqual(pwm * 100 // 255, pct, pct)
            self.assertEqual(fans.pwm_to_pct(pwm), pct, pct)
        self.assertEqual((fans.pct_to_pwm(0), fans.pct_to_pwm(100), fans.pct_to_pwm(12)), (0, 255, 31))

    def test_write_curve_rejects_all_zero(self):
        with self.assertRaises(ValueError):
            fans.write_curve("cpu", [30, 40, 50, 60, 61, 62, 63, 64] + [0] * 8)
        self.assertEqual(get(R + "/sys/class/hwmon/hwmon9/pwm1_enable"), "2")

    def test_pwm_scale(self):
        self.assertEqual(fans.pct_to_pwm(100), 255)
        self.assertEqual(fans.pct_to_pwm(50), 128)
        self.assertEqual(fans.pwm_to_pct(255), 100)

    def test_write_and_read_curve(self):
        curve = fans.DEFAULTS[hw.TURBO]["cpu"]
        fans.write_curve("cpu", curve)
        c = R + "/sys/class/hwmon/hwmon9"
        self.assertEqual(get(c + "/pwm1_enable"), "1")
        self.assertEqual(get(c + "/pwm1_auto_point8_temp"), "98")
        self.assertEqual(get(c + "/pwm1_auto_point8_pwm"), str(round(90 * 255 / 100)))
        self.assertEqual(fans.read_curve("cpu"), curve)

    def test_available(self):
        self.assertEqual(fans.available_fans(), ["cpu", "gpu"])


class TestHw(Base):
    def test_silent_profile_uses_advertised_low_power_alias(self):
        put(R + hw.PLATFORM_PROFILE + "_choices", "low-power balanced performance")
        d = daemon.Daemon(config.Config())
        d.set_mode(hw.SILENT)
        self.assertEqual(get(R + hw.PLATFORM_PROFILE), "low-power")
        self.assertEqual(d.status()["mode"], hw.SILENT)
        self.assertEqual(d.status()["profile"], "low-power")

    def test_silent_profile_keeps_quiet_when_advertised(self):
        put(R + hw.PLATFORM_PROFILE + "_choices", "quiet low-power balanced performance")
        hw.set_profile("quiet")
        self.assertEqual(get(R + hw.PLATFORM_PROFILE), "quiet")

    def test_profile_alias_does_not_replace_other_modes(self):
        put(R + hw.PLATFORM_PROFILE + "_choices", "low-power balanced performance")
        for profile in ("balanced", "performance"):
            hw.set_profile(profile)
            self.assertEqual(get(R + hw.PLATFORM_PROFILE), profile)
        # No guessed alias when the kernel exposes neither spelling.
        put(R + hw.PLATFORM_PROFILE + "_choices", "balanced performance")
        hw.set_profile("quiet")
        self.assertEqual(get(R + hw.PLATFORM_PROFILE), "quiet")

    def test_attr_clamped(self):
        hw.set_attr("ppt_pl1_spl", 500)
        self.assertEqual(get(f"{ARM}/ppt_pl1_spl/current_value"), "130")
        with self.assertRaises(ValueError):
            hw.set_attr("gpu_mux_mode", 5)

    def test_attr_without_adjustable_range_is_skipped(self):
        # nv_dynamic_boost on battery: the firmware reports 0..0 and rejects every write.
        put(f"{ARM}/nv_dynamic_boost/current_value", 0)
        put(f"{ARM}/nv_dynamic_boost/min_value", 0)
        put(f"{ARM}/nv_dynamic_boost/max_value", 0)
        try:
            self.assertFalse(hw.set_attr("nv_dynamic_boost", 25))
            self.assertEqual(get(f"{ARM}/nv_dynamic_boost/current_value"), "0")
            # a real range writes as before
            put(f"{ARM}/nv_dynamic_boost/min_value", 5)
            put(f"{ARM}/nv_dynamic_boost/max_value", 25)
            self.assertTrue(hw.set_attr("nv_dynamic_boost", 25))
            self.assertEqual(get(f"{ARM}/nv_dynamic_boost/current_value"), "25")
        finally:
            put(f"{ARM}/nv_dynamic_boost/min_value", 5)
            put(f"{ARM}/nv_dynamic_boost/max_value", 25)
            put(f"{ARM}/nv_dynamic_boost/current_value", 25)

    def test_legacy_fallback(self):
        shutil.rmtree(ARM + "/panel_overdrive")
        put(R + hw.NB_WMI + "/panel_od", 0)
        self.assertEqual(hw.get_attr("panel_overdrive").current, 0)

    def test_status_bits(self):
        self.assertTrue(hw.ac_online())
        self.assertEqual(hw.fan_rpms(), {"cpu": 4000, "gpu": 4300})
        self.assertEqual(hw.temps()["cpu"], 54)
        self.assertEqual(hw.battery_info()["limit"], 80)
        hw.set_charge_limit(20)
        self.assertEqual(get(R + "/sys/class/power_supply/BAT0/charge_control_end_threshold"), "40")


class TestPowerSource(Base):
    def _power_limits_daemon(self):
        d = daemon.Daemon(config.Config())
        d.cfg["mode_ac"] = d.cfg["mode_battery"] = hw.TURBO
        d.cfg.mode(hw.TURBO).update(power_apply=True, ppt={"ppt_pl1_spl": 80},
                                    battery={"ppt": {"ppt_pl1_spl": 35}, "nv": {}})
        return d

    def test_battery_limits_follow_unplug_and_replug(self):
        d = self._power_limits_daemon()
        with patch.object(hw, "set_attr", wraps=hw.set_attr) as writes, \
                patch.object(daemon, "log") as journal, patch.object(daemon.time, "sleep") as sleep:
            d.set_mode(hw.TURBO)
            self.assertEqual(hw.get_attr("ppt_pl1_spl").current, 80)
            put(R + "/sys/class/power_supply/ADP0/online", 0)
            d.tick()
            self.assertEqual(hw.get_attr("ppt_pl1_spl").current, 35)
            self.assertFalse(d.last_ac)
            self.assertTrue(any("battery limits" in c.args[0] for c in journal.call_args_list))
            put(R + "/sys/class/power_supply/ADP0/online", 1)
            d.tick()
            self.assertEqual(hw.get_attr("ppt_pl1_spl").current, 80)
        self.assertEqual(writes.call_args_list, [unittest.mock.call("ppt_pl1_spl", v) for v in (80, 35, 80)])
        self.assertEqual(sum(c.args == (2,) for c in sleep.call_args_list), 2)
        self.assertEqual(d.cfg.mode(hw.TURBO)["ppt"], {"ppt_pl1_spl": 80})

    def test_battery_limits_fall_back_per_attribute(self):
        d = self._power_limits_daemon()
        m = d.cfg.mode(hw.TURBO)
        m.update(ppt={"ppt_pl1_spl": 80, "ppt_pl2_sppt": 90, "ppt_pl3_fppt": 100},
                 nv={"nv_dynamic_boost": 20, "nv_temp_target": 85},
                 battery={"ppt": {"ppt_pl1_spl": 35, "ppt_pl2_sppt": None},
                          "nv": {"nv_dynamic_boost": None, "nv_temp_target": 78}})
        put(R + "/sys/class/power_supply/ADP0/online", 0)
        d.tick()
        for name, value in {"ppt_pl1_spl": 35, "ppt_pl2_sppt": 90, "ppt_pl3_fppt": 100,
                            "nv_dynamic_boost": 20, "nv_temp_target": 78}.items():
            self.assertEqual(hw.get_attr(name).current, value, name)

    def test_battery_limits_log_requires_a_successful_battery_write(self):
        d = self._power_limits_daemon()
        cases = (
            (False, {"ppt": {"ppt_pl1_spl": 35}}, {"nv_temp_target": 85}, True, False),
            (True, {"ppt": {"ppt_pl1_spl": 35}}, {}, True, True),
            (True, {}, {}, True, False),
            (True, {"ppt": {"ppt_pl1_spl": None}}, {}, True, False),
            (False, {"nv": {"nv_temp_target": 78}}, {}, True, True),
            (True, {"ppt": {"ppt_pl1_spl": 35}}, {}, False, False),
            (True, {"ppt": {"ppt_pl1_spl": 35}}, {}, OSError("write refused"), False),
        )
        d.last_ac = False
        for power_apply, battery, nv, result, expected in cases:
            with self.subTest(power_apply=power_apply, battery=battery, result=result):
                d.cfg.mode(hw.TURBO).update(power_apply=power_apply, battery=battery, nv=nv)
                with patch.object(daemon, "log") as journal, \
                        patch.object(hw, "set_attr", return_value=result,
                                     side_effect=result if isinstance(result, Exception) else None) as writes:
                    d.apply_mode(hw.TURBO)
                line = next(c.args[0] for c in journal.call_args_list if c.args[0].startswith("mode:"))
                self.assertEqual("+battery limits" in line, expected)
                if expected:
                    writes.assert_called()

    def test_replug_restores_firmware_default_for_unset_ac_limit(self):
        d = self._power_limits_daemon()
        d.cfg.mode(hw.TURBO).update(ppt={"ppt_pl2_sppt": None},
                                    battery={"ppt": {"ppt_pl2_sppt": 40}})
        put(f"{ARM}/ppt_pl2_sppt/min_value", 10)
        put(f"{ARM}/ppt_pl2_sppt/default_value", 120)
        with patch.object(hw, "set_attr", wraps=hw.set_attr) as writes:
            d.set_mode(hw.TURBO)
            put(R + "/sys/class/power_supply/ADP0/online", 0)
            d.tick()
            self.assertEqual(hw.get_attr("ppt_pl2_sppt").current, 40)
            writes.reset_mock()
            put(R + "/sys/class/power_supply/ADP0/online", 1)
            d.tick()
            writes.assert_called_once_with("ppt_pl2_sppt", 120)
        self.assertEqual(hw.get_attr("ppt_pl2_sppt").current, 120)
        self.assertIsNone(d.cfg.mode(hw.TURBO)["ppt"]["ppt_pl2_sppt"])

    def test_ac_default_restore_obeys_power_switch_and_always_attrs(self):
        d = self._power_limits_daemon()
        d.cfg.mode(hw.TURBO).update(power_apply=False, ppt={}, nv={},
                                    battery={"ppt": {"ppt_pl1_spl": 35}, "nv": {"nv_temp_target": 78}})
        put(f"{ARM}/ppt_pl1_spl/default_value", 120)
        put(f"{ARM}/nv_temp_target/default_value", 87)
        d.last_ac = False
        with patch.object(hw, "set_attr", wraps=hw.set_attr) as writes:
            d.apply_mode(hw.TURBO, write_profile=False)
            writes.assert_called_once_with("nv_temp_target", 78)
            writes.reset_mock()
            d.last_ac = True
            d.apply_mode(hw.TURBO, write_profile=False)
            writes.assert_called_once_with("nv_temp_target", 87)
        self.assertEqual(hw.get_attr("ppt_pl1_spl").current, 55)
        self.assertEqual(hw.get_attr("nv_temp_target").current, 87)

    def test_ac_default_restore_skips_and_logs_unknown_default(self):
        d = self._power_limits_daemon()
        d.cfg.mode(hw.TURBO).update(ppt={}, battery={"ppt": {"ppt_pl1_spl": 35, "ppt_pl2_sppt": None}})
        with patch.object(hw, "set_attr", wraps=hw.set_attr) as writes, patch.object(daemon, "log") as journal:
            d.apply_mode(hw.TURBO, write_profile=False)
        writes.assert_not_called()
        self.assertTrue(any("ppt_pl1_spl" in c.args[0] and "default" in c.args[0] and "skipped" in c.args[0]
                            for c in journal.call_args_list))
        self.assertFalse(any("ppt_pl2_sppt" in c.args[0] for c in journal.call_args_list))

    def test_battery_limits_cover_all_power_attributes(self):
        d = self._power_limits_daemon()
        for name in ("ppt_apu_sppt", "ppt_platform_sppt"):
            for leaf, value in (("current_value", 80), ("min_value", 10), ("max_value", 130)):
                put(f"{ARM}/{name}/{leaf}", value)
        ppt = {name: 80 for name in hw.PPT_ATTRS}
        battery = {"ppt": {name: 70 for name in hw.PPT_ATTRS},
                   "nv": {"nv_dynamic_boost": 10, "nv_temp_target": 78}}
        d.cfg.mode(hw.TURBO).update(ppt=ppt, nv={"nv_dynamic_boost": 20, "nv_temp_target": 85}, battery=battery)
        put(R + "/sys/class/power_supply/ADP0/online", 0)
        d.tick()
        for values in battery.values():
            for name, value in values.items():
                self.assertEqual(hw.get_attr(name).current, value, name)

    def test_no_battery_limits_preserves_exact_ac_writes_on_unplug(self):
        d = self._power_limits_daemon()
        d.cfg.mode(hw.TURBO).update(battery=None, nv={"nv_dynamic_boost": 20, "nv_temp_target": 80})
        with patch.object(hw, "set_attr", wraps=hw.set_attr) as writes:
            d.set_mode(hw.TURBO)
            ac_writes = list(writes.call_args_list)
            writes.reset_mock()
            put(R + "/sys/class/power_supply/ADP0/online", 0)
            d.tick()
        expected = [unittest.mock.call("ppt_pl1_spl", 80), unittest.mock.call("nv_dynamic_boost", 20),
                    unittest.mock.call("nv_temp_target", 80)]
        self.assertEqual(ac_writes, expected)
        self.assertEqual(writes.call_args_list, expected)

    def test_battery_power_switch_still_allows_gpu_temperature_target(self):
        d = self._power_limits_daemon()
        d.cfg.mode(hw.TURBO).update(power_apply=False, nv={"nv_dynamic_boost": 20, "nv_temp_target": 85},
                                    battery={"ppt": {"ppt_pl1_spl": 35},
                                             "nv": {"nv_dynamic_boost": 10, "nv_temp_target": 78}})
        with patch.object(hw, "set_attr", wraps=hw.set_attr) as writes:
            d.set_mode(hw.TURBO)
            put(R + "/sys/class/power_supply/ADP0/online", 0)
            d.tick()
        self.assertEqual(writes.call_args_list,
                         [unittest.mock.call("nv_temp_target", 85), unittest.mock.call("nv_temp_target", 78)])
        self.assertEqual(hw.get_attr("ppt_pl1_spl").current, 55)
        self.assertEqual(hw.get_attr("nv_dynamic_boost").current, 25)
        self.assertFalse(d.custom_power)

    def test_reapply_on_battery_uses_battery_limits(self):
        d = self._power_limits_daemon()
        d.set_mode(hw.TURBO)
        put(R + "/sys/class/power_supply/ADP0/online", 0)
        d.reapply()
        self.assertFalse(d.last_ac)
        self.assertEqual(hw.get_attr("ppt_pl1_spl").current, 35)

    def test_unadjustable_battery_dynamic_boost_does_not_block_other_limits(self):
        d = self._power_limits_daemon()
        d.cfg.mode(hw.TURBO)["battery"]["nv"] = {"nv_dynamic_boost": 10, "nv_temp_target": 78}
        put(f"{ARM}/nv_dynamic_boost/min_value", 0)
        put(f"{ARM}/nv_dynamic_boost/max_value", 0)
        put(R + "/sys/class/power_supply/ADP0/online", 0)
        d.tick()
        self.assertEqual(hw.get_attr("ppt_pl1_spl").current, 35)
        self.assertEqual(hw.get_attr("nv_dynamic_boost").current, 25)
        self.assertEqual(hw.get_attr("nv_temp_target").current, 78)
        self.assertTrue(d.custom_power)
        self.assertEqual(d.notice, "")

    def test_usb_c_charger_counts_as_ac(self):
        put(R + "/sys/class/power_supply/ADP0/online", 0)
        self.assertFalse(hw.ac_online())
        usb = R + "/sys/class/power_supply/ucsi-source-psy-USBC000:001"
        put(usb + "/type", "USB")
        put(usb + "/online", 0)
        self.assertFalse(hw.ac_online())  # a port with nothing charging through it
        put(usb + "/online", 1)
        self.assertTrue(hw.ac_online())
        put(R + "/sys/class/power_supply/BAT0/online", 1)  # a battery never counts
        put(usb + "/online", 0)
        self.assertFalse(hw.ac_online())

    def test_failed_switch_on_unplug_is_retried(self):
        # the firmware may refuse the profile write right at the unplug (EBUSY): the battery mode
        # must still land on a later tick, not wait for the next plug or unplug
        d = daemon.Daemon(config.Config())
        put(R + "/sys/class/power_supply/ADP0/online", 0)
        real = hw.set_profile
        refused = []

        def set_profile(name):
            if not refused:
                refused.append(name)
                raise OSError(errno.EBUSY, "Device or resource busy")
            return real(name)
        with patch.object(daemon.hw, "set_profile", set_profile):
            d.tick()
            self.assertEqual(refused, ["quiet"])
            self.assertEqual(hw.get_profile(), "balanced")  # nothing of the battery mode ran yet
            for _ in range(daemon.ECO_RETRY_TICKS):
                d.tick()
        self.assertEqual(hw.get_profile(), "quiet")
        self.assertEqual(d.cfg["mode"], hw.SILENT)
        self.assertFalse(d.source_mode_pending)
        self.assertEqual(config.Config()["mode"], hw.SILENT)  # stored, not only in memory

    def test_refused_switch_is_quiet_and_keeps_the_rest_of_the_tick(self):
        # a firmware that never takes the write: one log line, a retry every ECO_RETRY_TICKS,
        # and the Optimized GPU switch and the rest of the tick still run
        d = daemon.Daemon(config.Config())
        d.cfg["gpu_target"] = gpu.OPTIMIZED
        put(R + "/sys/class/power_supply/ADP0/online", 0)
        tries, lines, gpu_targets = [], [], []

        def set_profile(name):
            tries.append(name)
            raise OSError(errno.EBUSY, "Device or resource busy")
        with patch.object(daemon.hw, "set_profile", set_profile), \
                patch.object(daemon, "log", lines.append), \
                patch.object(d, "apply_gpu_target", lambda t, **k: gpu_targets.append(t) or {}), \
                patch.object(d, "maintain_cpu_temp") as maintain:
            for _ in range(1 + 3 * daemon.ECO_RETRY_TICKS):
                d.tick()
        self.assertEqual(len(tries), 4)  # the unplug, then one try per ECO_RETRY_TICKS
        self.assertEqual(len([l for l in lines if "will retry" in l]), 1)
        self.assertEqual(gpu_targets, [gpu.OPTIMIZED])
        self.assertEqual(maintain.call_count, 3 * daemon.ECO_RETRY_TICKS)
        self.assertTrue(d.source_mode_pending)

    def _turbo_on_ac(self):
        put(R + hw.PLATFORM_PROFILE, "performance")
        d = daemon.Daemon(config.Config())
        d.cfg["mode_ac"] = d.cfg["mode"] = hw.TURBO
        return d

    def test_firmware_profile_change_at_unplug_is_not_taken_as_fn_f5(self):
        # the firmware drops the profile itself and refuses our write in the same moment:
        # the stored battery mode must survive and land on the retry
        d = self._turbo_on_ac()
        put(R + "/sys/class/power_supply/ADP0/online", 0)
        real = hw.set_profile
        refused = []

        def set_profile(name):
            if not refused:
                refused.append(name)
                put(R + hw.PLATFORM_PROFILE, "balanced")
                raise OSError(errno.EBUSY, "Device or resource busy")
            return real(name)
        with patch.object(daemon.hw, "set_profile", set_profile):
            for _ in range(1 + daemon.ECO_RETRY_TICKS):
                d.tick()
        self.assertEqual(d.cfg["mode_battery"], hw.SILENT)
        self.assertEqual(hw.get_profile(), "quiet")
        self.assertFalse(d.source_mode_pending)

    def test_fn_f5_on_the_retry_tick_wins(self):
        d = self._turbo_on_ac()
        put(R + "/sys/class/power_supply/ADP0/online", 0)
        real = hw.set_profile
        with patch.object(daemon.hw, "set_profile",
                          lambda n: (_ for _ in ()).throw(OSError(errno.EBUSY, "busy"))):
            for _ in range(daemon.ECO_RETRY_TICKS):
                d.tick()  # the unplug, then up to the tick before the retry
        self.assertTrue(d.source_mode_pending)
        put(R + hw.PLATFORM_PROFILE, "balanced")  # Fn+F5, in the same second as the retry
        with patch.object(daemon.hw, "set_profile", real):
            d.tick()
        self.assertEqual(d.cfg["mode"], hw.BALANCED)
        self.assertEqual(d.cfg["mode_battery"], hw.BALANCED)
        self.assertEqual(hw.get_profile(), "balanced")
        self.assertFalse(d.source_mode_pending)

    def test_editing_running_turbo_keeps_the_pending_battery_switch(self):
        d = self._turbo_on_ac()
        d.cfg["mode_battery"] = hw.SILENT
        put(R + "/sys/class/power_supply/ADP0/online", 0)
        with patch.object(hw, "set_profile", side_effect=OSError(errno.EBUSY, "busy")):
            d.tick()
        self.assertTrue(d.source_mode_pending)
        d.handle({"cmd": "update_mode", "mode": hw.TURBO,
                  "data": {"fan_cpu": list(fans.DEFAULTS[hw.TURBO]["cpu"])}})
        for _ in range(daemon.ECO_RETRY_TICKS):
            d.tick()
        self.assertEqual(hw.get_profile(), "quiet")
        self.assertEqual(d.cfg["mode"], hw.SILENT)
        self.assertFalse(d.source_mode_pending)

    def test_a_chosen_mode_replaces_the_pending_switch(self):
        d = daemon.Daemon(config.Config())
        put(R + "/sys/class/power_supply/ADP0/online", 0)
        real = hw.set_profile
        with patch.object(daemon.hw, "set_profile",
                          lambda n: (_ for _ in ()).throw(OSError(errno.EBUSY, "busy"))):
            d.tick()
        self.assertTrue(d.source_mode_pending)
        with patch.object(daemon.hw, "set_profile", real):
            d.set_mode(hw.TURBO)  # chosen on battery: stored for battery, not for AC
            for _ in range(daemon.ECO_RETRY_TICKS):
                d.tick()
        self.assertEqual(d.cfg["mode_battery"], hw.TURBO)
        self.assertEqual(d.cfg["mode"], hw.TURBO)  # the retry did not put Silent back
        self.assertFalse(d.source_mode_pending)

    def test_failed_reapply_on_resume_is_retried(self):
        d = self._turbo_on_ac()
        d.cfg["mode_battery"] = hw.SILENT
        d.cfg["gpu_target"] = gpu.OPTIMIZED
        put(R + "/sys/class/power_supply/ADP0/online", 0)  # unplugged during sleep
        real = hw.set_profile
        refused = []

        def set_profile(name):
            if not refused:
                refused.append(name)
                raise OSError(errno.EBUSY, "Device or resource busy")
            return real(name)
        with patch.object(hw, "set_profile", set_profile), \
                patch.object(d, "apply_gpu_target") as target, \
                patch.object(d, "eco_pending", return_value=False):
            d.reapply()
            self.assertEqual(refused, ["quiet"])
            self.assertEqual(hw.get_profile(), "performance")
            self.assertTrue(d.source_mode_pending)
            target.assert_called_once_with(gpu.OPTIMIZED)
            for _ in range(daemon.ECO_RETRY_TICKS):
                d.tick()
        self.assertEqual(hw.get_profile(), "quiet")
        self.assertEqual(d.cfg["mode"], hw.SILENT)
        self.assertEqual(d.cfg["mode_battery"], hw.SILENT)
        self.assertFalse(d.source_mode_pending)
        self.assertEqual(config.Config()["mode"], hw.SILENT)

    def test_firmware_profile_change_at_resume_is_not_taken_for_fn_f5(self):
        d = self._turbo_on_ac()
        d.cfg["mode_battery"] = hw.SILENT
        put(R + "/sys/class/power_supply/ADP0/online", 0)
        real = hw.set_profile
        refused = []

        def set_profile(name):
            if not refused:
                refused.append(name)
                put(R + hw.PLATFORM_PROFILE, "balanced")  # the firmware changed it at resume
                raise OSError(errno.EBUSY, "Device or resource busy")
            return real(name)
        with patch.object(hw, "set_profile", set_profile):
            d.reapply()
            for _ in range(daemon.ECO_RETRY_TICKS):
                d.tick()
        self.assertEqual(d.cfg["mode_battery"], hw.SILENT)
        self.assertEqual(d.cfg["mode"], hw.SILENT)
        self.assertEqual(hw.get_profile(), "quiet")
        self.assertFalse(d.source_mode_pending)


class TestGpu(Base):
    def test_saved_smart_on_other_backends_falls_back_to_standard_once(self):
        for backend in ("firmware",):
            with self.subTest(backend=backend):
                d = TestDaemon.make(self)
                d.cfg["gpu_target"], d.cfg["gpu_backend"] = gpu.SMART, backend
                gpu.gpu_engine.set_config_backend(backend)
                with patch.object(gpu, "set_eco") as eco, \
                        patch.object(d, "set_notice", wraps=d.set_notice) as notice:
                    self.assertEqual(d.apply_gpu_target(gpu.SMART), {})
                    self.assertEqual(d.cfg["gpu_target"], gpu.STANDARD)
                    self.assertEqual(config.Config()["gpu_target"], gpu.STANDARD)
                    self.assertEqual(d.notice, "Smart mode needs the cardwire backend. The GPU mode was set to Standard.")
                    d.apply_gpu_target(d.cfg["gpu_target"])
                    self.assertEqual(notice.call_count, 1)
                self.assertEqual(eco.call_args_list, [unittest.mock.call(False), unittest.mock.call(False)])

    def test_other_dgpu_present_counts_only_builtin_display_devices(self):
        cases = (
            ('0x10de', '0x030000', 'fixed', False),
            ('0x1002', '0x030000', 'fixed', True),
            ('0x1002', '0x040300', 'fixed', False),
            ('0x1002', '0x030200', 'removable', False),
            ('0x1002', '0x030200', 'fixed', True),
        )
        for vendor, cls, removable, expected in cases:
            with self.subTest(vendor=vendor, cls=cls, removable=removable):
                put(R + DGPU + '/vendor', vendor)
                put(R + DGPU + '/class', cls)
                put(R + DGPU + '/removable', removable)
                self.assertEqual(gpu.other_dgpu_present(), expected)
        egpu = R + '/sys/bus/pci/devices/0000:64:00.0'
        put(egpu + '/vendor', '0x10de')
        put(egpu + '/class', '0x030000')
        put(egpu + '/removable', 'removable')
        self.assertTrue(gpu.other_dgpu_present())
        put(egpu + '/removable', 'fixed')
        self.assertFalse(gpu.other_dgpu_present())

    def test_other_dgpu_present_ignores_a_device_whose_vendor_cannot_be_read(self):
        put(R + DGPU + '/vendor', '0x1002')
        put(R + DGPU + '/class', '0x030000')
        put(R + DGPU + '/removable', 'fixed')
        self.assertTrue(gpu.other_dgpu_present())
        os.unlink(R + DGPU + '/vendor')        # a read racing a rescan returns None
        self.assertFalse(gpu.other_dgpu_present())

    def test_nvidia_driver_installed_handles_missing_modinfo(self):
        self.assertFalse(gpu.nvidia_driver_loaded())
        with patch.object(gpu, '_run', side_effect=FileNotFoundError(errno.ENOENT, 'modinfo')) as run:
            self.assertFalse(gpu.nvidia_driver_installed())
        run.assert_called_once_with('modinfo', '-F', 'filename', 'nvidia')

    def test_nvidia_driver_installed_finds_the_module_of_another_kernel(self):
        # after a kernel upgrade without a reboot the running kernel's module directory is gone,
        # so modinfo fails although the driver is installed for the new kernel
        dep = R + "/usr/lib/modules/6.18.61-1-cachyos-lts/modules.dep"
        put(dep, "kernel/drivers/net/ethernet/intel/e1000e/e1000e.ko.zst:\n"
                 "kernel/drivers/gpu/drm/nouveau/nouveau.ko.zst: kernel/drivers/video/video.ko.zst\n")
        for failure in ({"return_value": False}, {"side_effect": FileNotFoundError(errno.ENOENT, "modinfo")}):
            with self.subTest(failure=failure), patch.object(gpu, "_run", **failure) as run:
                self.assertFalse(gpu.nvidia_driver_installed())
                with open(dep, "a") as f:
                    f.write("updates/dkms/nvidia.ko.zst: kernel/drivers/video/video.ko.zst\n"
                            "updates/dkms/nvidia-drm.ko.zst: updates/dkms/nvidia-modeset.ko.zst\n")
                self.assertTrue(gpu.nvidia_driver_installed())
                run.assert_called_with("modinfo", "-F", "filename", "nvidia")
                put(dep, "")

    def test_state(self):
        self.assertEqual(gpu.state()["mode"], gpu.STANDARD)
        put(f"{ARM}/dgpu_disable/current_value", 1)
        self.assertEqual(gpu.state()["mode"], gpu.ECO)
        put(f"{ARM}/gpu_mux_mode/current_value", 0)
        self.assertEqual(gpu.state()["mode"], gpu.ULTIMATE)

    def test_busy_defers_eco(self):
        orig = gpu._nvidia_users
        gpu._nvidia_users = lambda ignore=(): ["kwin_wayland(1234)"]
        gpu._run = lambda *a: True
        try:
            d = daemon.Daemon(config.Config())
            r = d.apply_gpu_target(gpu.ECO)
            self.assertTrue(r["deferred"])
            self.assertEqual(get(f"{ARM}/dgpu_disable/current_value"), "0")
        finally:
            gpu._nvidia_users = orig

    def test_deferred_eco_retried(self):
        users = [["kwin_wayland(1234)"]]
        orig = gpu._nvidia_users
        gpu._nvidia_users = lambda ignore=(): users[0]
        gpu._run = lambda *a: True
        try:
            d = daemon.Daemon(config.Config())
            d.handle({"cmd": "set_gpu", "target": gpu.ECO})
            self.assertTrue(d.eco_pending())
            users[0] = []  # the session ended
            for _ in range(daemon.ECO_RETRY_TICKS):
                d.tick()
            self.assertEqual(get(f"{ARM}/dgpu_disable/current_value"), "1")
            self.assertFalse(d.eco_pending())
        finally:
            gpu._nvidia_users = orig

    def test_ultimate_needs_reboot(self):
        gpu._run = lambda *a: True
        d = daemon.Daemon(config.Config())
        self.assertTrue(d.apply_gpu_target(gpu.ULTIMATE, explicit=True)["reboot"])
        self.assertEqual(get(f"{ARM}/gpu_mux_mode/current_value"), "0")

    def test_pending_reboot_plain_file_keeps_ultimate_target(self):
        # Kernel 7.3 asus-armoury: pending_reboot is a plain file, not a directory
        gpu._run = lambda *a: True
        shutil.rmtree(f"{ARM}/pending_reboot")
        put(f"{ARM}/pending_reboot", 1)
        d = daemon.Daemon(config.Config())
        d.cfg["gpu_target"] = gpu.ULTIMATE  # MUX written, waiting for a reboot
        self.assertTrue(gpu.state()["pending_reboot"])
        d.reapply()
        self.assertEqual(d.cfg["gpu_target"], gpu.ULTIMATE)

    def test_boot_adopts_external_mux_change(self):
        # at boot the MUX is not written; the hardware mode is adopted
        gpu._run = lambda *a: True
        d = daemon.Daemon(config.Config())
        d.cfg["gpu_target"] = gpu.ECO
        put(f"{ARM}/gpu_mux_mode/current_value", 0)  # Ultimate was chosen in the BIOS
        d.reapply(at_boot=True)
        self.assertEqual(get(f"{ARM}/gpu_mux_mode/current_value"), "0")
        self.assertEqual(d.cfg["gpu_target"], gpu.ULTIMATE)

        d.cfg["gpu_target"] = gpu.ULTIMATE
        put(f"{ARM}/gpu_mux_mode/current_value", 1)
        d.reapply(at_boot=True)
        self.assertEqual(get(f"{ARM}/gpu_mux_mode/current_value"), "1")
        self.assertEqual(d.cfg["gpu_target"], gpu.STANDARD)

    def test_optimized_unplug_keeps_ultimate(self):
        gpu._run = lambda *a: True
        put(f"{ARM}/gpu_mux_mode/current_value", 0)
        d = daemon.Daemon(config.Config())
        d.cfg["gpu_target"] = gpu.OPTIMIZED
        put(R + "/sys/class/power_supply/ADP0/online", 0)
        d.tick()
        self.assertEqual(get(f"{ARM}/gpu_mux_mode/current_value"), "0")
        self.assertEqual(get(f"{ARM}/pending_reboot/current_value"), "0")

    def _gpu_calls(self, run_ok=lambda cmd: True):
        calls = []
        gpu._run = lambda *cmd: (calls.append(cmd), run_ok(cmd))[1]
        return calls

    def test_busy_eco_does_not_bounce_services(self):
        # while KWin holds the dGPU, nvidia-persistenced must not be stopped and started on every try
        calls = self._gpu_calls()
        orig = gpu._nvidia_users
        gpu._nvidia_users = lambda ignore=(): ["kwin_wayland(1234)"]
        try:
            d = daemon.Daemon(config.Config())
            d.handle({"cmd": "set_gpu", "target": gpu.ECO})
            for _ in range(daemon.ECO_RETRY_TICKS * 2):
                d.tick()
        finally:
            gpu._nvidia_users = orig
        self.assertFalse([c for c in calls if c[:2] == ("systemctl", "stop")])

    def test_module_unload_failure_restores_and_stops_retry(self):
        for m in gpu.NV_MODULES:
            put(R + f"/sys/module/{m}/refcnt", 0)
        calls = self._gpu_calls(lambda cmd: cmd[:2] != ("modprobe", "-r"))
        orig = gpu._nvidia_users
        gpu._nvidia_users = lambda ignore=(): []
        try:
            d = daemon.Daemon(config.Config())
            r = d.handle({"cmd": "set_gpu", "target": gpu.ECO})
            self.assertTrue(r["deferred"])
            self.assertIn(("systemctl", "start", "nvidia-persistenced.service"), calls)
            n = len(calls)
            for _ in range(daemon.ECO_RETRY_TICKS * 2):
                d.tick()
            self.assertEqual(len(calls), n)  # do not try to unload the driver every 15 s
        finally:
            gpu._nvidia_users = orig
        self.assertEqual(get(f"{ARM}/dgpu_disable/current_value"), "0")

    def _fake_dgpu(self):
        d = R + "/sys/bus/pci/devices/0000:01:00.0"
        put(d + "/vendor", "0x10de")
        put(d + "/class", "0x030000")
        os.makedirs(d + "/drm/card1", exist_ok=True)
        for m in gpu.NV_MODULES:
            put(R + f"/sys/module/{m}/refcnt", 1)

    def _fake_proc(self, procs, fuser=False):
        """procs: {pid: (command, [open files])}. fuser=False: look at /proc as if fuser were missing."""
        proc = TMP + "/proc"
        shutil.rmtree(proc, ignore_errors=True)
        for pid, (comm, files) in procs.items():
            put(f"{proc}/{pid}/comm", comm)
            os.makedirs(f"{proc}/{pid}/fd")
            for i, path in enumerate(files):
                os.symlink(path, f"{proc}/{pid}/fd/{i}")
        stack = contextlib.ExitStack()
        stack.enter_context(patch.object(gpu, "PROC", proc))
        if not fuser:
            stack.enter_context(patch.object(gpu, "_fuser_pids", lambda nodes: None))
        return stack

    def test_fuser_pids_read_from_stdout(self):
        # fuser writes the PIDs to stdout and the file names and access letters to stderr
        self._fake_dgpu()
        seen = []

        def run(cmd, *a, **k):
            seen.append(cmd)
            return gpu.subprocess.CompletedProcess(
                cmd, 0, stdout="   883  1510  1651", stderr="/dev/nvidia0:  F.... \n/dev/dri/card1: m\n")
        procs = {883: ("nvidia-powerd", []), 1510: ("kwin_wayland", []), 1651: ("Xwayland", [])}
        with self._fake_proc(procs, fuser=True), patch.object(gpu.subprocess, "run", run):
            self.assertEqual(gpu._nvidia_users(ignore=gpu.NV_SERVICE_COMMANDS),
                             ["Xwayland(1651)", "kwin_wayland(1510)"])
        self.assertEqual(seen[0][0], "fuser")
        self.assertIn("/dev/dri/card1", seen[0])

    def test_nvidia_users_without_fuser_reads_proc(self):
        # without fuser (psmisc), /proc/PID/fd is used;
        # KWin counts; services (nvidia-powerd) and processes not touching the dGPU do not
        self._fake_dgpu()
        procs = {
            1510: ("kwin_wayland", ["/dev/null", "/dev/dri/card1"]),
            1651: ("Xwayland", ["/dev/dri/renderD129"]),
            883: ("nvidia-powerd", ["/dev/nvidia0", "/dev/nvidiactl"]),
            900: ("firefox", ["/dev/nvidia-caps/nvidia-cap1"]),
            42: ("bash", ["/dev/pts/0", "/dev/dri/card0"]),
        }
        os.makedirs(R + "/sys/bus/pci/devices/0000:01:00.0/drm/renderD129", exist_ok=True)
        with self._fake_proc(procs):
            self.assertEqual(gpu._nvidia_users(ignore=gpu.NV_SERVICE_COMMANDS),
                             ["Xwayland(1651)", "firefox(900)", "kwin_wayland(1510)"])
            self.assertIn("nvidia-powerd(883)", gpu._nvidia_users())

    def test_eco_reports_busy_for_a_non_utf8_process_name(self):
        self._fake_dgpu()
        with self._fake_proc({1510: ("placeholder", ["/dev/nvidia0"])}), \
                patch.object(gpu, "_run") as run:
            with open(f"{gpu.PROC}/1510/comm", "wb") as f:
                f.write(b"\xff\xfe")
            with self.assertRaises(gpu.GpuBusy) as raised:
                gpu.set_eco(True)
        self.assertEqual(raised.exception.users, ["\ufffd\ufffd(1510)"])
        run.assert_not_called()
        self.assertEqual(get(f"{ARM}/dgpu_disable/current_value"), "0")

    def test_busy_message_names_kwin(self):
        # if KWin holds the dGPU, postpone without touching the driver and retry every 15 s
        self._fake_dgpu()
        calls = self._gpu_calls()
        with self._fake_proc({1510: ("kwin_wayland", ["/dev/dri/card1"])}):
            d = daemon.Daemon(config.Config())
            r = d.handle({"cmd": "set_gpu", "target": gpu.ECO})
        self.assertEqual(r["busy"], ["kwin_wayland(1510)"])
        self.assertFalse(d.eco_stuck)
        self.assertFalse([c for c in calls if c[0] == "modprobe"])
        self.assertEqual(get(f"{ARM}/dgpu_disable/current_value"), "0")

    def test_eco_stops_nvidia_powerd(self):
        # nvidia-powerd keeps the dGPU open: stop it and apply Eco, start it again when leaving Eco
        self._fake_dgpu()
        running = {"nvidia-powerd.service"}

        def run_ok(cmd):
            if cmd[:3] == ("systemctl", "is-active", "--quiet"):
                return cmd[3] in running
            if cmd[:2] == ("systemctl", "stop"):
                running.discard(cmd[2])
            return True
        calls = self._gpu_calls(run_ok)
        orig = gpu._nvidia_users

        def users(ignore=()):
            if "nvidia-powerd.service" not in running:  # its process ends when the service stops
                shutil.rmtree(TMP + "/proc/883", ignore_errors=True)
            return orig(ignore)
        with self._fake_proc({883: ("nvidia-powerd", ["/dev/nvidia0"])}), \
                patch.object(gpu, "_nvidia_users", users):
            gpu.set_eco(True)
        self.assertIn(("systemctl", "stop", "nvidia-powerd.service"), calls)
        self.assertEqual(get(f"{ARM}/dgpu_disable/current_value"), "1")

    def test_failed_eco_write_brings_dgpu_back(self):
        # if dgpu_disable cannot be written after the device was removed, the dGPU must not vanish
        self._fake_dgpu()
        calls = self._gpu_calls()
        real_set = hw.set_attr

        def set_attr(name, value):
            if name == "dgpu_disable":
                raise OSError(5, "Input/output error")
            return real_set(name, value)
        with patch.object(gpu, "_nvidia_users", lambda ignore=(): []), \
                patch.object(gpu.hw, "set_attr", set_attr):
            with self.assertRaises(OSError):
                gpu.set_eco(True)
        self.assertTrue(os.path.exists(R + "/sys/bus/pci/rescan"))  # the device was rescanned
        unload = calls.index(("modprobe", "-r", "nvidia"))
        self.assertIn(("modprobe", "nvidia_drm"), calls[unload:])  # the driver was reloaded
        self.assertEqual(get(f"{ARM}/dgpu_disable/current_value"), "0")

    def test_leaving_eco_reports_a_dgpu_that_did_not_come_back(self):
        # dgpu_disable=0 was written but the dGPU never shows up on the bus: that is not Standard
        remember_dgpu()  # Boreas took this dGPU off the bus for Eco before
        enter_eco()
        pci_bridge("0000:00:01.1")  # the dGPU's port, empty while the dGPU is off the bus
        calls = self._gpu_calls()
        with self.assertRaises(OSError):
            gpu.set_eco(False)
        self.assertIn(("modprobe", "nvidia_drm"), calls)  # still loaded, binds when the dGPU appears late

    def test_leaving_eco_reports_a_slow_dgpu_when_the_driver_refuses_to_load(self):
        remember_dgpu()  # Boreas took this dGPU off the bus for Eco before
        enter_eco()
        pci_bridge("0000:00:01.1")  # the dGPU's port, empty while the dGPU is off the bus
        calls = self._gpu_calls(lambda cmd: cmd == ("modinfo", "-F", "filename", "nvidia"))
        with patch.object(gpu.subprocess, "run", return_value=Mock(returncode=1)):
            with self.assertRaises(gpu.DgpuSlow):
                gpu.set_eco(False)
        self.assertIn(("modprobe", "nvidia_drm"), calls)
        self.assertIn(("modinfo", "-F", "filename", "nvidia"), calls)
        self.assertEqual(get(f"{ARM}/dgpu_disable/current_value"), "0")

    def test_leaving_eco_without_the_nvidia_driver_is_not_an_error(self):
        # an AMD dGPU: dgpu_present() cannot see it, so there is nothing to wait for
        enter_eco()
        self._gpu_calls(lambda cmd: cmd[0] not in ("modprobe", "modinfo"))
        with patch.object(gpu.subprocess, "run", return_value=Mock(returncode=1)):  # not the host's systemctl
            gpu.set_eco(False)
        self.assertEqual(get(f"{ARM}/dgpu_disable/current_value"), "0")

    def test_ultimate_from_eco_with_a_slow_dgpu_still_writes_the_mux(self):
        # the dGPU comes up at the reboot Ultimate needs anyway
        enter_eco()
        pci_bridge("0000:00:01.1")  # the dGPU's port, empty while the dGPU is off the bus
        self._gpu_calls()
        gpu.set_mux(True)
        self.assertEqual(get(f"{ARM}/dgpu_disable/current_value"), "0")
        self.assertEqual(get(f"{ARM}/gpu_mux_mode/current_value"), "0")

    def test_ultimate_stops_on_any_other_error_leaving_eco(self):
        # only a slow dGPU is let through; a refusal (cardwire, firmware) still reaches the user
        with patch.object(gpu, "set_eco", side_effect=OSError("GPU engine rejected request")):
            with self.assertRaises(OSError):
                gpu.set_mux(True)
        self.assertEqual(get(f"{ARM}/gpu_mux_mode/current_value"), "1")

    def test_leaving_eco_attaches_the_dgpu(self):
        enter_eco()
        calls = self._gpu_calls()
        real_write = hw.write

        def write(path, value):
            real_write(path, value)
            if path.endswith("/sys/bus/pci/rescan"):
                self._fake_dgpu()  # the firmware brought the dGPU back
        with patch.object(gpu.hw, "write", write):
            gpu.set_eco(False)
        self.assertIn(("modprobe", "nvidia_drm"), calls)
        self.assertEqual(get(f"{ARM}/dgpu_disable/current_value"), "0")

    def test_standard_again_looks_for_a_dgpu_that_did_not_come_back(self):
        # dgpu_disable is 0 already, but the dGPU never showed up (DgpuSlow earlier): choosing
        # Standard again rescans instead of returning early
        remember_dgpu()  # Boreas took this dGPU off the bus for Eco before
        shutil.rmtree(R + DGPU)
        pci_bridge("0000:00:01.1")  # the dGPU's port, empty
        calls = self._gpu_calls()
        with patch.object(gpu.subprocess, "run", return_value=Mock(returncode=1)):
            with self.assertRaises(gpu.DgpuSlow):
                gpu.set_eco(False)
            self.assertTrue(os.path.exists(R + "/sys/bus/pci/rescan"))
            self.assertIn(("modprobe", "nvidia_drm"), calls)
            self.assertFalse(gpu.state()["has_eco"])
            real_write = hw.write

            def write(path, value):
                real_write(path, value)
                if path.endswith("/sys/bus/pci/rescan"):
                    self._fake_dgpu()  # this time it comes up
            with patch.object(gpu.hw, "write", write):
                gpu.set_eco(False)
            self.assertTrue(gpu.state()["has_eco"])  # Eco and Optimized are offered again
            os.remove(R + "/sys/bus/pci/rescan")
            calls.clear()
            gpu.set_eco(False)  # with the dGPU on the bus Standard stays a no-op
        self.assertEqual(calls, [])
        self.assertFalse(os.path.exists(R + "/sys/bus/pci/rescan"))
        self.assertEqual(get(f"{ARM}/dgpu_disable/current_value"), "0")

    EGPU = "/sys/bus/pci/devices/0000:64:00.0"

    def _egpu(self):
        """An NVIDIA card on USB4/Thunderbolt: the kernel marks it removable."""
        d = R + self.EGPU
        put(d + "/vendor", "0x10de")
        put(d + "/class", "0x030000")
        put(d + "/removable", "removable")
        put(d + "/power/runtime_status", "active")
        return d

    def test_eco_leaves_an_nvidia_egpu_on_the_bus(self):
        for m in gpu.NV_MODULES:
            put(R + f"/sys/module/{m}/refcnt", 0)
        egpu = self._egpu()
        put(R + DGPU + "/removable", "fixed")
        self._gpu_calls()
        removed = []
        real_write = hw.write

        def write(path, value):
            if path.endswith("/remove"):
                removed.append(path)
            real_write(path, value)
        with patch.object(gpu, "_nvidia_users", lambda ignore=(): []), patch.object(gpu.hw, "write", write):
            gpu.set_eco(True)
        self.assertEqual(removed, [DGPU + "/remove"])
        self.assertFalse(os.path.exists(egpu + "/remove"))
        self.assertEqual(get(f"{ARM}/dgpu_disable/current_value"), "1")

    def test_leaving_eco_with_an_egpu_reports_the_missing_builtin_dgpu(self):
        # the eGPU is not the dGPU dgpu_disable brings back: it must not hide a dGPU that is late
        remember_dgpu()  # Boreas took this dGPU off the bus for Eco before
        enter_eco()
        pci_bridge("0000:00:01.1")
        self._egpu()
        self._gpu_calls()
        self.assertFalse(gpu.dgpu_present())
        self.assertIsNone(gpu.dgpu_runtime_status())
        with patch.object(gpu.subprocess, "run", return_value=Mock(returncode=1)):
            with self.assertRaises(gpu.DgpuSlow):
                gpu.set_eco(False)
        self.assertEqual(get(f"{ARM}/dgpu_disable/current_value"), "0")

    def _bridge(self, name, child=False, control="auto"):
        return pci_bridge(name, child, control)

    def test_leaving_eco_wakes_sleeping_port(self):
        # G713PV: with the port asleep, dgpu_disable=0 waited 30 s in the firmware and failed with EIO
        enter_eco()
        port = self._bridge("0000:00:01.1")             # empty below in Eco: the dGPU's port
        busy = self._bridge("0000:00:02.1", child=True)  # has a device below: left alone
        self._gpu_calls()
        seen = {}
        real_set = hw.set_attr

        def set_attr(name, value):
            if name == "dgpu_disable":
                seen["port"] = get(port + "/power/control")
                seen["busy"] = get(busy + "/power/control")
                self._fake_dgpu()  # with the port awake the dGPU comes back
            return real_set(name, value)
        with patch.object(gpu.hw, "set_attr", set_attr):
            gpu.set_eco(False)
        self.assertEqual(seen, {"port": "on", "busy": "auto"})
        self.assertEqual(get(port + "/power/control"), "auto")  # power management is back on
        self.assertEqual(get(f"{ARM}/dgpu_disable/current_value"), "0")

    def test_port_restored_when_firmware_fails(self):
        enter_eco()
        port = self._bridge("0000:00:01.1")
        self._gpu_calls()

        def set_attr(name, value):
            raise OSError(5, "Input/output error")
        with patch.object(gpu.hw, "set_attr", set_attr):
            with self.assertRaises(OSError):
                gpu.set_eco(False)
        self.assertEqual(get(port + "/power/control"), "auto")

    def test_sysfs_write_is_attempted_once(self):
        # with open() an error repeated the write on close (2 x 30 s of firmware waiting)
        tries = []

        def fail(fd, data):
            tries.append(data)
            raise OSError(5, "Input/output error")
        with patch.object(hw.os, "write", fail):
            with self.assertRaises(OSError):
                hw.write(hw.ARMOURY + "/dgpu_disable/current_value", 0)
        self.assertEqual(tries, [b"0\n"])

    def test_gpu_error_at_boot_does_not_crash(self):
        d = daemon.Daemon(config.Config())
        d.cfg["gpu_target"] = gpu.STANDARD
        put(f"{ARM}/dgpu_disable/current_value", 1)
        with patch.object(gpu, "set_eco", side_effect=OSError(5, "Input/output error")):
            d.reapply(at_boot=True)  # the service must not crash at boot
            self.assertIn("Could not change the GPU mode", d.notice)
            with self.assertRaises(OSError):  # if the user chose it, the error goes back to them
                d.apply_gpu_target(gpu.STANDARD, explicit=True)

    def test_resume_after_unplug_applies_optimized(self):
        # the automatic GPU mode runs on resume; if unplugged during sleep, switch to Eco
        self._gpu_calls()
        orig = gpu._nvidia_users
        gpu._nvidia_users = lambda ignore=(): []
        try:
            d = daemon.Daemon(config.Config())
            d.cfg["gpu_target"] = gpu.OPTIMIZED
            put(R + "/sys/class/power_supply/ADP0/online", 0)
            d.handle({"cmd": "reapply"})
        finally:
            gpu._nvidia_users = orig
        self.assertEqual(get(f"{ARM}/dgpu_disable/current_value"), "1")

    def test_gpu_temp_not_polled_on_battery_hybrid(self):
        # nvidia-smi keeps the dGPU awake; never query it on battery in hybrid mode
        put(R + "/sys/bus/pci/devices/0000:01:00.0/vendor", "0x10de")
        put(R + "/sys/bus/pci/devices/0000:01:00.0/class", "0x030000")
        put(R + "/sys/bus/pci/devices/0000:01:00.0/power/runtime_status", "active")
        ran = []
        orig = daemon.subprocess.run
        daemon.subprocess.run = lambda *a, **k: (
            ran.append(a), daemon.subprocess.CompletedProcess(a, 0, stdout="50\n"))[1]
        try:
            d = daemon.Daemon(config.Config())
            put(R + "/sys/class/power_supply/ADP0/online", 0)
            self.assertIsNone(d.gpu_temp())
            put(R + "/sys/class/power_supply/ADP0/online", 1)
            d.gpu_temp_cache = (0.0, None)
            d.gpu_temp()
        finally:
            daemon.subprocess.run = orig
        self.assertEqual(len(ran), 1)

    def test_gpu_temp_reads_a_fractional_value(self):
        # newer NVIDIA drivers print the temperature with decimals ("47.73"), not a whole number
        put(R + "/sys/bus/pci/devices/0000:01:00.0/vendor", "0x10de")
        put(R + "/sys/bus/pci/devices/0000:01:00.0/class", "0x030000")
        put(R + "/sys/bus/pci/devices/0000:01:00.0/power/runtime_status", "active")
        put(R + "/sys/class/power_supply/ADP0/online", 1)
        orig = daemon.subprocess.run
        daemon.subprocess.run = lambda *a, **k: daemon.subprocess.CompletedProcess(a, 0, stdout="47.73\n")
        try:
            d = daemon.Daemon(config.Config())
            d.gpu_temp_cache = (0.0, None)
            self.assertEqual(d.gpu_temp(), 48)
        finally:
            daemon.subprocess.run = orig

    def test_gpu_temp_with_cardwire_follows_the_engine_state(self):
        # cardwire backend: the service's status says whether the dGPU is awake. nvidia-smi runs
        # only in the standard policy with the device active; never in eco, never to wake it up
        put(R + "/sys/bus/pci/devices/0000:01:00.0/vendor", "0x10de")
        put(R + "/sys/bus/pci/devices/0000:01:00.0/class", "0x030000")
        put(R + "/sys/bus/pci/devices/0000:01:00.0/power/runtime_status", "suspended")
        put(R + "/sys/class/power_supply/ADP0/online", 1)
        ran = []
        orig = daemon.subprocess.run
        daemon.subprocess.run = lambda *a, **k: (
            ran.append(a), daemon.subprocess.CompletedProcess(a, 0, stdout="75\n"))[1]
        self.addCleanup(gpu.gpu_engine.set_config_backend, None)
        try:
            d = daemon.Daemon(config.Config())  # start-up applies the configured backend (firmware)
            gpu.gpu_engine.set_config_backend("cardwire")
            d.gpu_temp_cache = (0.0, None)
            awake = {"engine": {"policy": "standard", "power_state": "D0", "runtime_status": "active"}}
            self.assertEqual(d.gpu_temp(awake), 75)
            d.gpu_temp_cache = (0.0, None)
            asleep = {"engine": {"policy": "standard", "power_state": "D3cold", "runtime_status": "suspended"}}
            self.assertIsNone(d.gpu_temp(asleep))
            d.gpu_temp_cache = (0.0, None)
            eco = {"engine": {"policy": "eco", "power_state": "D0", "runtime_status": "active"}}
            self.assertIsNone(d.gpu_temp(eco))
            d.gpu_temp_cache = (0.0, None)
            self.assertIsNone(d.gpu_temp({"engine": None}))  # service not answering
        finally:
            daemon.subprocess.run = orig
        self.assertEqual(len(ran), 1)

    def test_rejects_unknown_gpu_and_mode(self):
        d = daemon.Daemon(config.Config())
        with self.assertRaises(ValueError):
            d.handle({"cmd": "set_gpu", "target": "foo"})
        with self.assertRaises(ValueError):
            d.handle({"cmd": "set_mode", "mode": 42})
        self.assertNotEqual(d.cfg["gpu_target"], "foo")
        self.assertNotEqual(d.cfg["mode_ac"], 42)


class TestEcoNeedsNvidia(Base):
    """The firmware Eco path only knows how to detach an NVIDIA dGPU. On a Radeon dGPU
    (2022 Zephyrus G14, GA402R) it would write dgpu_disable=1 with amdgpu bound, which can
    freeze the machine, so Eco and Optimized are neither offered nor accepted there."""

    RADEON = "/sys/bus/pci/devices/0000:03:00.0"

    def radeon(self):
        """GA402R: Rembrandt iGPU and Radeon RX 6700S dGPU, both AMD (0x1002); no NVIDIA device."""
        shutil.rmtree(R + DGPU)
        put(R + hw.DMI_PRODUCT, "ROG Zephyrus G14 GA402RJ_GA402RJ")
        put(R + self.RADEON + "/vendor", "0x1002")
        put(R + self.RADEON + "/class", "0x030000")
        put(R + "/sys/module/amdgpu/refcnt", 2)

    def calls(self):
        calls = []
        gpu._run = lambda *cmd: (calls.append(cmd), cmd[0] not in ("modprobe", "modinfo"))[1]  # no NVIDIA driver
        return calls

    def saved_target(self):
        with open(os.environ["BOREAS_CONFIG"]) as f:
            return json.load(f).get("gpu_target")

    # ---- Radeon dGPU ----

    def test_radeon_state_does_not_offer_eco(self):
        self.radeon()
        st = gpu.state()
        self.assertFalse(st["has_eco"])
        self.assertTrue(st["has_mux"])
        self.assertEqual(st["mode"], gpu.STANDARD)
        self.assertEqual(gpu.eco_refusal(st), gpu.NEEDS_NVIDIA)

    def test_radeon_refuses_eco_and_optimized_requests(self):
        self.radeon()
        calls = self.calls()
        d = daemon.Daemon(config.Config())
        self.assertEqual(d.cfg["gpu_target"], gpu.STANDARD)
        for target in (gpu.ECO, gpu.OPTIMIZED):
            with self.assertRaisesRegex(ValueError, "NVIDIA"):
                d.handle({"cmd": "set_gpu", "target": target})
            self.assertEqual(d.cfg["gpu_target"], gpu.STANDARD)
            self.assertEqual(self.saved_target(), gpu.STANDARD)  # nothing to come back at boot
        put(R + "/sys/class/power_supply/ADP0/online", 0)
        with self.assertRaises(ValueError):
            d.handle({"cmd": "set_gpu", "target": gpu.OPTIMIZED})
        with self.assertRaises(ValueError):
            d.apply_gpu_target(gpu.ECO, explicit=True)
        self.assertEqual(get(f"{ARM}/dgpu_disable/current_value"), "0")
        self.assertEqual(calls, [])  # no driver unload, no service touched

    def test_radeon_set_eco_refuses_before_touching_anything(self):
        # the last line of defence: whoever calls it, dgpu_disable=1 is not written
        self.radeon()
        calls = self.calls()
        with self.assertRaisesRegex(ValueError, "NVIDIA"):
            gpu.set_eco(True)
        self.assertEqual(get(f"{ARM}/dgpu_disable/current_value"), "0")
        self.assertEqual(calls, [])
        gpu.set_eco(False)  # Standard stays a no-op

    def test_radeon_standard_and_ultimate_still_work(self):
        self.radeon()
        self.calls()
        d = daemon.Daemon(config.Config())
        self.assertEqual(d.handle({"cmd": "set_gpu", "target": gpu.STANDARD}), {})
        self.assertEqual(d.handle({"cmd": "set_gpu", "target": gpu.ULTIMATE}), {"reboot": True})
        self.assertEqual(get(f"{ARM}/gpu_mux_mode/current_value"), "0")
        self.assertEqual(gpu.state()["mode"], gpu.ULTIMATE)
        self.assertEqual(d.handle({"cmd": "set_gpu", "target": gpu.STANDARD}), {"reboot": True})
        self.assertEqual(get(f"{ARM}/gpu_mux_mode/current_value"), "1")
        self.assertEqual(get(f"{ARM}/dgpu_disable/current_value"), "0")

    def test_radeon_saved_eco_target_falls_back_to_standard_at_boot(self):
        self.radeon()
        calls = self.calls()
        for saved in (gpu.ECO, gpu.OPTIMIZED):
            c = config.Config()
            c["gpu_target"] = saved
            c.save()
            d = daemon.Daemon(config.Config())  # an existing config: not adopted from the hardware
            self.assertEqual(d.cfg["gpu_target"], saved)
            d.reapply(at_boot=True)  # must not raise: the display manager waits for the service
            self.assertEqual(d.cfg["gpu_target"], gpu.STANDARD)
            self.assertEqual(self.saved_target(), gpu.STANDARD)
            self.assertEqual(d.notice, "Eco and Optimized need an NVIDIA dGPU. The GPU mode was set to Standard.")
            self.assertEqual(get(f"{ARM}/dgpu_disable/current_value"), "0")
            self.assertFalse(d.eco_pending())
        self.assertEqual(calls, [])  # a visible Radeon dGPU answers it: no modinfo needed

    def test_radeon_saved_optimized_on_unplug_falls_back(self):
        # the plug/unplug path applies Optimized without the user asking: same fallback, no crash
        self.radeon()
        self.calls()
        d = daemon.Daemon(config.Config())
        d.cfg["gpu_target"] = gpu.OPTIMIZED
        put(R + "/sys/class/power_supply/ADP0/online", 0)
        d.tick()
        self.assertEqual(d.cfg["gpu_target"], gpu.STANDARD)
        self.assertIn("NVIDIA", d.notice)
        self.assertEqual(get(f"{ARM}/dgpu_disable/current_value"), "0")

    def test_radeon_saved_eco_with_nvidia_driver_installed_falls_back_at_boot(self):
        self.radeon()
        with patch.object(gpu, '_run', side_effect=lambda *cmd: cmd == ('modinfo', '-F', 'filename', 'nvidia')):
            self.assertTrue(gpu.nvidia_driver_installed())
            for saved in (gpu.ECO, gpu.OPTIMIZED):
                with self.subTest(saved=saved):
                    c = config.Config()
                    c['gpu_target'] = saved
                    c.save()
                    d = daemon.Daemon(config.Config())
                    d.reapply(at_boot=True)
                    self.assertEqual(d.cfg['gpu_target'], gpu.STANDARD)
                    self.assertEqual(self.saved_target(), gpu.STANDARD)
                    self.assertEqual(d.notice, 'Eco and Optimized need an NVIDIA dGPU. '
                                               'The GPU mode was set to Standard.')
                    self.assertEqual(get(f'{ARM}/dgpu_disable/current_value'), '0')

    def test_igpu_only_saved_eco_with_nvidia_driver_installed_falls_back_at_boot(self):
        # no built-in dGPU (no empty port where one would sit), but the NVIDIA module is on disk,
        # or an NVIDIA eGPU is attached: the saved choice must not be kept waiting forever
        shutil.rmtree(R + DGPU)
        egpu = R + "/sys/bus/pci/devices/0000:64:00.0"
        for with_egpu in (False, True):
            if with_egpu:
                put(egpu + "/vendor", "0x10de")
                put(egpu + "/class", "0x030000")
                put(egpu + "/removable", "removable")
            with patch.object(gpu, "_run", side_effect=lambda *cmd: cmd == ("modinfo", "-F", "filename", "nvidia")):
                self.assertTrue(gpu.nvidia_driver_installed())
                for saved in (gpu.ECO, gpu.OPTIMIZED):
                    with self.subTest(with_egpu=with_egpu, saved=saved):
                        c = config.Config()
                        c["gpu_target"] = saved
                        c.save()
                        d = daemon.Daemon(config.Config())
                        d.reapply(at_boot=True)
                        self.assertEqual(d.cfg["gpu_target"], gpu.STANDARD)
                        self.assertEqual(self.saved_target(), gpu.STANDARD)
                        self.assertEqual(d.notice, "Eco and Optimized need an NVIDIA dGPU. "
                                                   "The GPU mode was set to Standard.")
                        self.assertEqual(get(f"{ARM}/dgpu_disable/current_value"), "0")
        self.assertFalse(os.path.exists(egpu + "/remove"))

    def test_missing_nvidia_in_ultimate_with_installed_driver_adopts_mux(self):
        shutil.rmtree(R + DGPU)
        put(f'{ARM}/gpu_mux_mode/current_value', 0)
        c = config.Config()
        c['gpu_target'] = gpu.ECO
        c.save()
        d = daemon.Daemon(config.Config())
        with patch.object(gpu, '_run', return_value=True), \
                patch.object(gpu, 'set_eco') as eco, patch.object(gpu, 'set_mux') as mux:
            d.reapply(at_boot=True)
        self.assertEqual(d.cfg['gpu_target'], gpu.ULTIMATE)
        self.assertEqual(self.saved_target(), gpu.ULTIMATE)
        self.assertEqual(d.notice, '')
        eco.assert_not_called()
        mux.assert_not_called()

    def test_radeon_leaving_eco_with_nvidia_driver_installed_is_not_slow(self):
        self.radeon()
        put(f'{ARM}/dgpu_disable/current_value', 1)
        shutil.rmtree(R + self.RADEON)
        real_write = hw.write

        def write(path, value):
            real_write(path, value)
            if path == '/sys/bus/pci/rescan':
                put(R + self.RADEON + '/vendor', '0x1002')
                put(R + self.RADEON + '/class', '0x030000')
        with patch.object(gpu, '_run', side_effect=lambda *cmd: cmd == ('modinfo', '-F', 'filename', 'nvidia')), \
                patch.object(gpu.subprocess, 'run', return_value=Mock(returncode=1)), \
                patch.object(gpu.hw, 'write', write):
            self.assertTrue(gpu.nvidia_driver_installed())
            gpu.set_eco(False)
        self.assertEqual(get(f'{ARM}/dgpu_disable/current_value'), '0')
        self.assertEqual(gpu.state()['mode'], gpu.STANDARD)
        self.assertFalse(gpu.state()['has_eco'])

    def test_radeon_eco_never_retried_in_the_background(self):
        self.radeon()
        d = daemon.Daemon(config.Config())
        d.cfg["gpu_target"] = gpu.ECO  # as if written by hand
        self.assertFalse(d.eco_pending())
        with patch.object(gpu, "set_eco") as set_eco:
            for _ in range(daemon.ECO_RETRY_TICKS * 2):
                d.tick()
        set_eco.assert_not_called()

    def test_radeon_first_start_adopts_standard(self):
        self.radeon()
        d = daemon.Daemon(config.Config())
        self.assertEqual(d.cfg["gpu_target"], gpu.STANDARD)
        self.assertEqual(self.saved_target(), gpu.STANDARD)

    def test_radeon_with_an_nvidia_egpu_still_refuses_eco(self):
        # an NVIDIA card on USB4/Thunderbolt is not the dGPU dgpu_disable switches off
        self.radeon()
        egpu = R + "/sys/bus/pci/devices/0000:64:00.0"
        put(egpu + "/vendor", "0x10de")
        put(egpu + "/class", "0x030000")
        put(egpu + "/removable", "removable")
        calls = self.calls()
        self.assertFalse(gpu.state()["has_eco"])
        d = daemon.Daemon(config.Config())
        with self.assertRaisesRegex(ValueError, "NVIDIA"):
            d.handle({"cmd": "set_gpu", "target": gpu.ECO})
        with self.assertRaisesRegex(ValueError, "NVIDIA"):
            gpu.set_eco(True)
        self.assertEqual(get(f"{ARM}/dgpu_disable/current_value"), "0")
        self.assertEqual(calls, [])
        self.assertFalse(os.path.exists(egpu + "/remove"))

    def test_radeon_saved_eco_in_ultimate_adopts_ultimate_without_standard_notice(self):
        self.radeon()
        put(f"{ARM}/gpu_mux_mode/current_value", 0)  # Ultimate chosen in the BIOS
        c = config.Config()
        c["gpu_target"] = gpu.ECO
        c.save()
        d = daemon.Daemon(config.Config())
        d.reapply(at_boot=True)
        self.assertEqual(d.cfg["gpu_target"], gpu.ULTIMATE)
        self.assertEqual(self.saved_target(), gpu.ULTIMATE)
        self.assertNotIn("Standard", d.notice)
        self.assertEqual(get(f"{ARM}/gpu_mux_mode/current_value"), "0")

    def test_mux_only_saved_eco_falls_back(self):
        # no dgpu_disable at all: nothing to switch off, the saved choice goes back to Standard
        shutil.rmtree(ARM + "/dgpu_disable")
        put(R + "/sys/module/nvidia/refcnt", 1)
        c = config.Config()
        c["gpu_target"] = gpu.OPTIMIZED
        c.save()
        d = daemon.Daemon(config.Config())
        d.reapply(at_boot=True)
        self.assertEqual(self.saved_target(), gpu.STANDARD)
        self.assertEqual(d.notice, "Eco and Optimized are not supported on this device. The GPU mode was set to Standard.")

    def test_radeon_already_in_eco_can_leave_it(self):
        # dgpu_disable=1 set elsewhere (Windows, asusctl): Eco shows, and leaving it works
        self.radeon()
        put(f"{ARM}/dgpu_disable/current_value", 1)
        shutil.rmtree(R + self.RADEON)  # in Eco the dGPU is off the bus
        self.calls()
        st = gpu.state()
        self.assertEqual(st["mode"], gpu.ECO)
        self.assertTrue(st["has_eco"])
        d = daemon.Daemon(config.Config())
        self.assertEqual(d.handle({"cmd": "set_gpu", "target": gpu.STANDARD}), {})
        self.assertEqual(get(f"{ARM}/dgpu_disable/current_value"), "0")
        put(R + self.RADEON + "/vendor", "0x1002")  # the Radeon is back on the bus
        put(R + self.RADEON + "/class", "0x030000")
        self.assertFalse(gpu.state()["has_eco"])  # and Eco is no longer offered


    # ---- NVIDIA dGPU (G713PV): unchanged ----

    def test_nvidia_offers_eco(self):
        st = gpu.state()
        self.assertTrue(st["has_eco"])
        self.assertIsNone(gpu.eco_refusal(st))

    def test_nvidia_in_eco_keeps_eco_although_the_dgpu_left_the_bus(self):
        enter_eco()
        self.assertFalse(gpu.dgpu_present())
        st = gpu.state()
        self.assertEqual(st["mode"], gpu.ECO)
        self.assertTrue(st["has_eco"])
        self.assertIsNone(gpu.eco_refusal(st))
        self.calls()
        d = daemon.Daemon(config.Config())
        self.assertEqual(d.cfg["gpu_target"], gpu.ECO)  # first start adopts Eco as before
        for target in (gpu.ECO, gpu.OPTIMIZED):
            put(R + "/sys/class/power_supply/ADP0/online", 0)
            self.assertEqual(d.handle({"cmd": "set_gpu", "target": target}), {})
            self.assertEqual(d.cfg["gpu_target"], target)
        d.reapply(at_boot=True)
        self.assertEqual(d.cfg["gpu_target"], gpu.OPTIMIZED)  # no fallback
        self.assertEqual(d.notice, "")
        self.assertEqual(get(f"{ARM}/dgpu_disable/current_value"), "1")

    def test_nvidia_full_cycle(self):
        # Standard -> Eco -> Standard -> Optimized on battery -> AC, all through the firmware path
        for m in gpu.NV_MODULES:
            put(R + f"/sys/module/{m}/refcnt", 0)
        calls = []
        gpu._run = lambda *cmd: (calls.append(cmd), True)[1]
        real_write = hw.write

        def write(path, value):
            real_write(path, value)
            if path.endswith(DGPU + "/remove"):
                shutil.rmtree(R + DGPU)
            elif path.endswith("/sys/bus/pci/rescan") and get(f"{ARM}/dgpu_disable/current_value") == "0":
                put(R + DGPU + "/vendor", "0x10de")
                put(R + DGPU + "/class", "0x030000")
        with patch.object(gpu.hw, "write", write), patch.object(gpu, "_nvidia_users", lambda ignore=(): []):
            d = daemon.Daemon(config.Config())
            self.assertEqual(d.handle({"cmd": "set_gpu", "target": gpu.ECO}), {})
            self.assertEqual(get(f"{ARM}/dgpu_disable/current_value"), "1")
            self.assertFalse(gpu.dgpu_present())
            self.assertTrue(gpu.state()["has_eco"])
            self.assertEqual(d.handle({"cmd": "set_gpu", "target": gpu.STANDARD}), {})
            self.assertEqual(get(f"{ARM}/dgpu_disable/current_value"), "0")
            self.assertTrue(gpu.dgpu_present())
            put(R + "/sys/class/power_supply/ADP0/online", 0)
            d.tick()  # the service sees the unplug
            self.assertEqual(d.handle({"cmd": "set_gpu", "target": gpu.OPTIMIZED}), {})
            self.assertEqual(get(f"{ARM}/dgpu_disable/current_value"), "1")
            put(R + "/sys/class/power_supply/ADP0/online", 1)
            d.tick()
            self.assertEqual(get(f"{ARM}/dgpu_disable/current_value"), "0")
            self.assertEqual(d.cfg["gpu_target"], gpu.OPTIMIZED)
        self.assertIn(("modprobe", "-r", "nvidia"), calls)
        self.assertIn(("modprobe", "nvidia_drm"), calls)
        self.assertEqual(d.notice, "")
        self.assertTrue(os.path.exists(R + gpu.DGPU_SEEN))  # Eco took a built-in NVIDIA dGPU off the bus

    def test_an_unrelated_empty_port_is_no_sign_of_a_dgpu(self):
        # an iGPU-only laptop with an empty Thunderbolt/M.2 port and the NVIDIA module on disk:
        # Boreas never took a built-in dGPU off the bus here, so none is expected
        shutil.rmtree(R + DGPU)
        pci_bridge("0000:00:07.0")
        rescans = []
        real_write = hw.write

        def write(path, value):
            if path.endswith("/sys/bus/pci/rescan"):
                rescans.append(path)
            real_write(path, value)
        with patch.object(gpu, "_run", side_effect=lambda *cmd: cmd[0] == "modinfo"), \
                patch.object(gpu.hw, "write", write):
            self.assertFalse(gpu.nvidia_dgpu_expected())
            for saved, notice in ((gpu.STANDARD, ""), (gpu.ECO, "Eco and Optimized need an NVIDIA dGPU. "
                                                                  "The GPU mode was set to Standard.")):
                with self.subTest(saved=saved):
                    c = config.Config()
                    c["gpu_target"] = saved
                    c.save()
                    d = daemon.Daemon(config.Config())
                    d.reapply(at_boot=True)
                    self.assertEqual(d.cfg["gpu_target"], gpu.STANDARD)
                    self.assertEqual(d.notice, notice)
        self.assertEqual(rescans, [])  # Standard at boot does not go looking for a dGPU

    def test_nvidia_slow_to_come_back_keeps_the_saved_choice(self):
        # Standard after Eco, but the dGPU has not shown up on the bus yet (DgpuSlow): Eco is not
        # offered for now, nothing is written, and the saved Optimized is not overwritten
        remember_dgpu()  # Boreas took this dGPU off the bus for Eco before
        shutil.rmtree(R + DGPU)
        pci_bridge("0000:00:01.1")  # the dGPU's port, empty while the dGPU is off the bus
        put(R + "/sys/module/nvidia/refcnt", 3)  # the driver was loaded again when leaving Eco
        calls = self.calls()
        self.assertFalse(gpu.state()["has_eco"])
        c = config.Config()
        c["gpu_target"] = gpu.OPTIMIZED
        c.save()
        d = daemon.Daemon(config.Config())
        d.reapply(at_boot=True)
        put(R + "/sys/class/power_supply/ADP0/online", 0)
        d.tick()
        self.assertEqual(d.cfg["gpu_target"], gpu.OPTIMIZED)
        self.assertEqual(self.saved_target(), gpu.OPTIMIZED)
        self.assertEqual(d.notice, "")
        self.assertEqual(get(f"{ARM}/dgpu_disable/current_value"), "0")
        self.assertEqual(calls, [])
        put(R + DGPU + "/vendor", "0x10de")  # the dGPU is back: Optimized works again
        put(R + DGPU + "/class", "0x030000")
        gpu._run = lambda *cmd: True
        with patch.object(gpu, "_nvidia_users", lambda ignore=(): []):
            put(R + "/sys/class/power_supply/ADP0/online", 1)
            d.tick()
            put(R + "/sys/class/power_supply/ADP0/online", 0)
            d.tick()
        self.assertEqual(get(f"{ARM}/dgpu_disable/current_value"), "1")

    def test_nvidia_slow_to_come_back_with_an_unloaded_driver_keeps_the_saved_choice(self):
        remember_dgpu()  # Boreas took this dGPU off the bus for Eco before
        shutil.rmtree(R + DGPU)
        pci_bridge("0000:00:01.1")  # the dGPU's port, empty while the dGPU is off the bus
        self.assertFalse(gpu.nvidia_driver_loaded())
        c = config.Config()
        c["gpu_target"] = gpu.OPTIMIZED
        c.save()
        d = daemon.Daemon(config.Config())
        with patch.object(gpu, "_run", side_effect=lambda *cmd: cmd == ("modinfo", "-F", "filename", "nvidia")), \
                patch.object(gpu, "set_eco") as eco, patch.object(gpu, "set_mux") as mux:
            d.reapply(at_boot=True)
            put(R + "/sys/class/power_supply/ADP0/online", 0)
            d.tick()
        self.assertEqual(d.cfg["gpu_target"], gpu.OPTIMIZED)
        self.assertEqual(self.saved_target(), gpu.OPTIMIZED)
        self.assertEqual(d.notice, "")
        self.assertEqual(get(f"{ARM}/dgpu_disable/current_value"), "0")
        eco.assert_not_called()
        mux.assert_not_called()

    def test_cardwire_eco_keeps_eco_while_the_device_is_hidden(self):
        # in cardwire's Eco the NVIDIA sysfs files are blocked for us: nothing to read
        shutil.rmtree(R + DGPU)
        self.addCleanup(gpu.gpu_engine.set_config_backend, None)
        gpu.gpu_engine.set_config_backend("cardwire")
        engine = Mock()
        engine.request.return_value = {"policy": "eco", "runtime_status": "suspended", "power_state": "D3cold"}
        with patch.dict(os.environ), patch.object(gpu.gpu_engine, "get", return_value=engine):
            os.environ.pop("BOREAS_GPU_BACKEND", None)
            st = gpu.state()
        self.assertEqual(st["mode"], gpu.ECO)
        self.assertTrue(st["has_eco"])
        self.assertIsNone(gpu.eco_refusal(st))


class TestAmdOffload(Base):
    """A Radeon offload dGPU on amdgpu (Strix G15 Advantage Edition: Ryzen iGPU + RX 6800M, both
    0x1002). Firmware Eco stays refused; cardwire handles its own policy."""

    RADEON = "/sys/bus/pci/devices/0000:03:00.0"

    def setUp(self):
        super().setUp()
        self.addCleanup(gpu.gpu_engine.set_config_backend, None)
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("BOREAS_GPU_BACKEND", None)
        # the fake root has no /dev/dri node: the iGPU's FUSION answer is patched in
        gpu._amd_integrated_cache.clear()
        self.addCleanup(gpu._amd_integrated_cache.clear)
        gpu._amd_query_failed.clear()
        self.addCleanup(gpu._amd_query_failed.clear)
        query = patch.object(gpu, "_amd_is_integrated", return_value=True)
        self.query = query.start()
        self.addCleanup(query.stop)

    def display(self, device, vendor, boot_vga, driver):
        put(R + device + "/vendor", vendor)
        put(R + device + "/class", "0x030000")
        put(R + device + "/boot_vga", boot_vga)
        link = R + device + "/driver"
        if os.path.lexists(link):
            os.remove(link)
        if driver:
            os.symlink("../../../../bus/pci/drivers/" + driver, link)

    def amd_layout(self, dgpu_driver="amdgpu", dgpu_boot_vga=0):
        shutil.rmtree(R + DGPU, ignore_errors=True)
        self.display(IGPU, "0x1002", 1, "amdgpu")
        os.makedirs(R + IGPU + "/drm/card1", exist_ok=True)
        os.makedirs(R + IGPU + "/drm/renderD129", exist_ok=True)
        self.display(self.RADEON, "0x1002", dgpu_boot_vga, dgpu_driver)
        os.makedirs(R + self.RADEON + "/drm/renderD128", exist_ok=True)

    def test_amd_offload_present_on_the_amd_layout(self):
        self.amd_layout()
        self.assertTrue(gpu.amd_offload_present())

    def test_other_amd_gpu_integrated_is_asked_through_its_own_render_node(self):
        self.amd_layout()
        self.assertTrue(gpu.amd_offload_present())
        # the iGPU (awake anyway) is asked, never the candidate dGPU (that would wake it)
        self.query.assert_called_once_with(hw.p("/dev/dri/renderD129"))

    def test_other_amd_gpu_not_integrated_means_absent(self):
        # a MUX with the panel on the dGPU: the iGPU looks like the candidate, the "other" is the dGPU
        self.amd_layout()
        self.query.return_value = False
        self.assertFalse(gpu.amd_offload_present())

    def test_failed_integration_query_means_absent_and_is_retried(self):
        self.amd_layout()
        now = [1000.0]
        clock = patch.object(gpu.time, "monotonic", side_effect=lambda: now[0])
        clock.start()
        self.addCleanup(clock.stop)
        for kwargs in ({"return_value": None}, {"side_effect": OSError("EACCES")}):
            with self.subTest(**{k: str(v) for k, v in kwargs.items()}):
                gpu._amd_query_failed.clear()
                self.query.reset_mock(return_value=True, side_effect=True)
                self.query.configure_mock(**kwargs)
                self.assertFalse(gpu.amd_offload_present())
                self.assertEqual(self.query.call_count, 1)
                now[0] += gpu.AMD_QUERY_RETRY - 1
                self.assertFalse(gpu.amd_offload_present())
                self.assertEqual(self.query.call_count, 1)  # inside the back-off window: not asked
                now[0] += 2
                self.assertFalse(gpu.amd_offload_present())
                self.assertEqual(self.query.call_count, 2)  # after it: asked again, still not cached
        self.query.reset_mock(return_value=True, side_effect=True)
        self.query.return_value = True
        self.assertFalse(gpu.amd_offload_present())  # the last failure is still fresh
        self.query.assert_not_called()
        now[0] += gpu.AMD_QUERY_RETRY
        self.assertTrue(gpu.amd_offload_present())
        self.assertEqual(self.query.call_count, 1)

    def test_missing_render_node_means_absent(self):
        self.amd_layout()
        shutil.rmtree(R + IGPU + "/drm")
        self.assertFalse(gpu.amd_offload_present())
        self.query.assert_not_called()

    def test_other_amd_gpu_off_amdgpu_means_absent(self):
        self.amd_layout()
        self.display(IGPU, "0x1002", 1, "radeon")
        self.assertFalse(gpu.amd_offload_present())
        self.query.assert_not_called()

    def test_intel_igpu_and_radeon_present_without_the_query(self):
        self.amd_layout()
        self.display(IGPU, "0x8086", 1, "i915")
        self.assertTrue(gpu.amd_offload_present())
        self.query.assert_not_called()

    def test_other_vendor_means_absent(self):
        self.amd_layout()
        self.display(IGPU, "0x1a03", 1, "ast")
        self.assertFalse(gpu.amd_offload_present())
        self.query.assert_not_called()

    def test_display_controller_radeon_without_boot_vga_is_a_candidate(self):
        # the kernel creates boot_vga only for VGA-class devices; a 0x0380 controller has none
        self.amd_layout()
        os.remove(R + self.RADEON + "/boot_vga")
        put(R + self.RADEON + "/class", "0x038000")
        self.assertTrue(gpu.amd_offload_present())
        self.query.assert_called_once_with(hw.p("/dev/dri/renderD129"))

    def test_vga_radeon_without_boot_vga_is_not_a_candidate(self):
        self.amd_layout()
        os.remove(R + self.RADEON + "/boot_vga")  # class stays 0x030000
        self.assertFalse(gpu.amd_offload_present())
        self.query.assert_not_called()

    def test_both_display_controllers_without_boot_vga_means_absent(self):
        self.amd_layout()
        for device in (IGPU, self.RADEON):
            os.remove(R + device + "/boot_vga")
            put(R + device + "/class", "0x038000")
        self.assertFalse(gpu.amd_offload_present())
        self.display(IGPU, "0x1002", 0, "amdgpu")  # one with boot_vga 0, one 0x0380 without
        self.assertFalse(gpu.amd_offload_present())
        self.query.assert_not_called()

    def test_both_devices_candidates_means_absent(self):
        self.amd_layout()
        self.display(IGPU, "0x1002", 0, "amdgpu")
        self.assertFalse(gpu.amd_offload_present())
        self.query.assert_not_called()

    def test_integration_answer_is_cached(self):
        self.amd_layout()
        for _ in range(3):
            self.assertTrue(gpu.amd_offload_present())
        self.query.return_value = False  # a successful answer is kept for the process
        self.assertTrue(gpu.amd_offload_present())
        self.assertEqual(self.query.call_count, 1)
        gpu._amd_integrated_cache.clear()
        self.assertFalse(gpu.amd_offload_present())
        self.query.return_value = True
        self.assertFalse(gpu.amd_offload_present())  # a successful False is kept as well
        self.assertEqual(self.query.call_count, 2)

    def test_amd_offload_absent_next_to_an_nvidia_dgpu(self):
        self.display(IGPU, "0x1002", 1, "amdgpu")
        self.display(DGPU, "0x10de", 0, "nvidia")
        self.assertFalse(gpu.amd_offload_present())

    def test_amd_offload_absent_with_a_single_gpu(self):
        shutil.rmtree(R + DGPU)
        self.display(IGPU, "0x1002", 0, "amdgpu")
        self.assertFalse(gpu.amd_offload_present())

    def test_amd_offload_absent_on_a_non_amdgpu_driver(self):
        self.amd_layout()
        for driver in ("radeon", "vfio-pci", None):
            with self.subTest(driver=driver):
                self.display(self.RADEON, "0x1002", 0, driver)
                self.assertFalse(gpu.amd_offload_present())

    def test_amd_offload_absent_when_the_radeon_is_the_boot_display(self):
        self.amd_layout(dgpu_boot_vga=1)
        self.assertFalse(gpu.amd_offload_present())

    def test_amd_offload_ignores_a_removable_egpu(self):
        self.amd_layout()
        egpu = "/sys/bus/pci/devices/0000:0a:00.0"
        self.display(egpu, "0x1002", 0, "amdgpu")
        put(R + egpu + "/removable", "removable")
        self.assertTrue(gpu.amd_offload_present())

    def test_firmware_radeon_offload_needs_cardwire(self):
        self.amd_layout()
        st = gpu.state()
        self.assertNotIn("ebpf_available", st)
        self.assertFalse(st["has_eco"])
        self.assertEqual(st["backend"], "firmware")
        self.assertEqual(gpu.eco_refusal(st), gpu.NEEDS_CARDWIRE)

    def test_cardwire_backend_offers_eco_without_dgpu_disable(self):
        # cardwire Eco never writes dgpu_disable, so the attribute is not required.
        self.amd_layout()
        shutil.rmtree(f"{ARM}/dgpu_disable")
        self.assertIsNone(hw.get_attr("dgpu_disable"))
        self.assertFalse(gpu.state()["has_eco"])
        gpu.gpu_engine.set_config_backend("cardwire")
        engine = Mock()
        engine.request.return_value = {"policy": "standard", "runtime_status": "active", "power_state": "D0"}
        with patch.object(gpu.gpu_engine, "get", return_value=engine):
            st = gpu.state()
        self.assertEqual(st["backend"], "cardwire")
        self.assertTrue(st["has_eco"])
        self.assertIsNone(gpu.eco_refusal(st))

    def test_firmware_eco_still_refused_on_the_amd_layout(self):
        self.amd_layout()
        calls = []
        run = patch.object(gpu, "_run", side_effect=lambda *cmd: (calls.append(cmd), cmd[0] not in ("modprobe", "modinfo"))[1])
        run.start()
        self.addCleanup(run.stop)
        d = daemon.Daemon(config.Config())
        for target in (gpu.ECO, gpu.OPTIMIZED):
            with self.assertRaisesRegex(ValueError, gpu.NEEDS_CARDWIRE):
                d.handle({"cmd": "set_gpu", "target": target})
        with self.assertRaisesRegex(ValueError, gpu.NEEDS_NVIDIA):
            gpu.set_eco(True)
        self.assertEqual(d.cfg["gpu_target"], gpu.STANDARD)
        self.assertEqual(get(f"{ARM}/dgpu_disable/current_value"), "0")
        self.assertEqual(calls, [])

    def test_cardwire_eco_in_ultimate_never_reaches_the_client(self):
        for layout in ("amd", "nvidia"):
            with self.subTest(layout=layout):
                build_tree()
                if layout == "amd":
                    self.amd_layout()
                put(f"{ARM}/gpu_mux_mode/current_value", 0)
                engine = Mock()
                d = daemon.Daemon(config.Config())
                gpu.gpu_engine.set_config_backend("cardwire")  # select cardwire after creating the daemon
                with patch.object(gpu.gpu_engine, "get", return_value=engine), \
                        patch.object(gpu, "set_mux") as mux:
                    for target in (gpu.ECO,):
                        d.handle({"cmd": "set_gpu", "target": target})
                        d.apply_gpu_target(target)
                engine.request.assert_not_called()
                engine.set_eco.assert_not_called()
                self.assertEqual(get(f"{ARM}/gpu_mux_mode/current_value"), "0")
                mux.assert_called_with(False)  # leaving Ultimate takes a reboot first, as on firmware

    def test_gpu_temperature_never_runs_nvidia_smi_for_a_radeon(self):
        self.amd_layout()
        d = daemon.Daemon(config.Config())
        gpu.gpu_engine.set_config_backend("cardwire")
        state = {"engine": {"policy": "standard", "runtime_status": "active",
                            "device": {"vendor": "amd", "minor": None}}}
        with patch.object(daemon.subprocess, "run") as run:
            self.assertIsNone(d.gpu_temp(state))
        run.assert_not_called()
        d.gpu_temp_cache = (float("-inf"), None)
        state["engine"]["device"] = {"vendor": "nvidia", "minor": 0}
        with patch.object(daemon.subprocess, "run", return_value=Mock(stdout="61\n")) as run:
            self.assertEqual(d.gpu_temp(state), 61)
        run.assert_called_once()


class TestAmdIntegratedQuery(unittest.TestCase):
    """The real DRM_IOCTL_AMDGPU_INFO query, only where an amdgpu boot display exists."""

    def test_real_query_on_the_boot_amdgpu_returns_a_bool(self):
        import glob
        nodes = []
        for d in sorted(glob.glob("/sys/bus/pci/devices/*")):
            try:
                driver = os.path.basename(os.readlink(d + "/driver"))
                with open(d + "/boot_vga") as f:
                    boot = f.read().strip()
            except OSError:
                continue
            if driver == "amdgpu" and boot == "1":
                nodes += ["/dev/dri/" + os.path.basename(n) for n in sorted(glob.glob(d + "/drm/renderD*"))]
        nodes = [n for n in nodes if os.access(n, os.R_OK | os.W_OK)]
        if not nodes:
            self.skipTest("no accessible amdgpu render node on the boot display")
        result = gpu._amd_is_integrated(nodes[0])
        self.assertIsInstance(result, bool)


class TestCpuDetect(Base):
    def test_detect_dragon_range(self):
        self.assertEqual(ryzen.detect().name, "Dragon Range / Raphael")
        put(R + ryzen.CPUINFO, "vendor_id\t: GenuineIntel\ncpu family\t: 6\nmodel\t\t: 183\n")
        self.assertIsNone(ryzen.detect())  # Intel: no SMU
        put(R + ryzen.CPUINFO, "vendor_id\t: AuthenticAMD\ncpu family\t: 25\nmodel\t\t: 116\n")
        self.assertTrue(ryzen.detect().reapply)  # Phoenix: supported, drops the ceiling under load
        put(R + ryzen.CPUINFO, "vendor_id\t: AuthenticAMD\ncpu family\t: 25\nmodel\t\t: 33\n")
        self.assertIsNone(ryzen.detect())  # Vermeer: its command has a single source, left out

    def test_family_table_matches_the_kernel_module(self):
        # the module picks the command; both tables must list the same (family, model) pairs
        import re
        src = open(os.path.join(os.path.dirname(__file__), "..", "smu", "boreas_smu.c")).read()
        pairs = {(int(f, 16), int(m, 16)) for f, m in re.findall(r"\{\s*0x([0-9A-Fa-f]+)\s*,\s*0x([0-9A-Fa-f]+)\s*,", src)}
        self.assertEqual(pairs, set(ryzen.FAMILIES))

    def test_module_keeps_the_psmu_apart_and_retries_a_transient_probe(self):
        """A PSMU that stopped answering drops only the CO caps (the MP1 ceiling stays); a probe
        that met the BIOS lock or an unready mailbox is run again later."""
        import re
        with open(os.path.join(os.path.dirname(__file__), "..", "smu", "boreas_smu.c")) as f:
            src = f.read()
        caps = re.search(r"static u32 boreas_smu_caps\(void\)\n\{(.*?)\n\}", src, re.S).group(1)
        self.assertRegex(caps, r"co_state > 0 && !READ_ONCE\(boreas_smu_psmu\.wedged\)\)\s*\n\s*"
                               r"caps \|= BOREAS_SMU_CAP_CO \| BOREAS_SMU_CAP_CO_READ")
        probe = re.search(r"static void boreas_smu_probe_co\(void\)\n\{(.*?)\n\}", src, re.S).group(1)
        self.assertRegex(probe, r"ret == -EBUSY \|\| \(ret == -ETIMEDOUT && !boreas_smu_psmu\.wedged\)\) \{"
                                r"\s*boreas_smu_co_state = 0;")

    def test_module_retries_a_probe_the_psmu_answered_busy(self):
        """A busy (0xfc) reply to the read-only probe is as transient as the BIOS lock."""
        import re
        with open(os.path.join(os.path.dirname(__file__), "..", "smu", "boreas_smu.c")) as f:
            src = f.read()
        probe = re.search(r"static void boreas_smu_probe_co\(void\)\n\{(.*?)\n\}", src, re.S).group(1)
        self.assertRegex(probe, r"if \(!ret && status == BOREAS_SMU_BUSY\)\s*ret = -EBUSY;\s*/\*"
                                r"(?:[^*]|\*(?!/))*\*/\s*if \(ret == -EBUSY ")
        self.assertRegex(src, r"#define BOREAS_SMU_BUSY\s+0xfc")

    def test_tuning_tables_match_the_kernel_module(self):
        """Ops, caps bits, limit kinds and ranges, the CO range and the CPUs offering tuning."""
        import re
        src = open(os.path.join(os.path.dirname(__file__), "..", "smu", "boreas_smu.c")).read()
        define = lambda name: int(re.search(rf"#define {name}\s+\(?(-?\w+)\)?", src).group(1), 0)
        self.assertEqual((define("BOREAS_SMU_GET_VERSION"), define("BOREAS_SMU_SET_TCTL"),
                          define("BOREAS_SMU_GET_CAPS"), define("BOREAS_SMU_SET_LIMIT"),
                          define("BOREAS_SMU_SET_CO_ALL"), define("BOREAS_SMU_GET_CO")),
                         (ryzen.OP_VERSION, ryzen.OP_SET_TCTL, ryzen.OP_CAPS, ryzen.OP_SET_LIMIT,
                          ryzen.OP_SET_CO_ALL, ryzen.OP_GET_CO))
        self.assertEqual((define("BOREAS_SMU_CAP_LIMITS"), define("BOREAS_SMU_CAP_CO"),
                          define("BOREAS_SMU_CAP_CO_READ"), define("BOREAS_SMU_CAP_PROBED")),
                         (ryzen.CAP_LIMITS, ryzen.CAP_CO, ryzen.CAP_CO_READ, ryzen.CAP_PROBED))
        self.assertEqual((define("BOREAS_SMU_CO_MIN"), define("BOREAS_SMU_CO_MAX")), (ryzen.CO_MIN, ryzen.CO_MAX))
        kinds = {name: int(v) for name, v in re.findall(r"BOREAS_LIMIT_(\w+) = (\d+),", src)}
        ranges = {name: (int(lo), int(hi)) for name, lo, hi in
                  re.findall(r"\[BOREAS_LIMIT_(\w+)\] = \{ (\d+), (\d+) \}", src)}
        module_name = {"stapm_w": "STAPM_MW", "ppt_fast_w": "FAST_MW", "ppt_slow_w": "SLOW_MW",
                       "stapm_time_s": "STAPM_TIME_S", "slow_time_s": "SLOW_TIME_S", "tdc_a": "TDC_MA"}
        self.assertEqual(set(module_name), set(ryzen.LIMIT_KINDS))
        for kind, (code, mult, lo, hi, _unit) in ryzen.LIMIT_KINDS.items():
            name = module_name[kind]
            self.assertEqual(kinds[name], code, kind)
            mlo, mhi = ranges[name]
            self.assertTrue(mlo <= lo * mult and hi * mult <= mhi, kind)  # the service stays inside
        # group D carries the RyzenAdj Dragon Range commands (lib/api.c) and the PSMU mailbox
        group = re.search(r"\[BOREAS_GROUP_D\] = \{(.*?)\n\t\}", src, re.S).group(1)
        cmds = {name: int(v, 16) for name, v in re.findall(r"\[BOREAS_LIMIT_(\w+)\] = 0x(\w+)", group)}
        self.assertEqual(cmds, {"STAPM_MW": 0x4F, "FAST_MW": 0x3E, "SLOW_MW": 0x5F,
                                "STAPM_TIME_S": 0x4E, "SLOW_TIME_S": 0x60, "TDC_MA": 0x3C})
        for field, value in (("psmu_command", 0x03B10524), ("psmu_response", 0x03B10570),
                             ("psmu_argument0", 0x03B10A40), ("co_set_all_cmd", 0x07), ("co_get_cmd", 0xD5)):
            self.assertEqual(int(re.search(rf"\.{field} = (0x\w+)", group).group(1), 16), value, field)
        for other in "ABCE":
            body = re.search(rf"\[BOREAS_GROUP_{other}\] = \{{(.*?)\n\t\}}", src, re.S).group(1)
            self.assertNotIn("limit_cmd", body)
            self.assertNotIn("psmu", body)
        tuning_cpus = {(int(f, 16), int(m, 16)) for f, m in
                       re.findall(r"\{\s*0x(\w+)\s*,\s*0x(\w+)\s*,\s*BOREAS_GROUP_\w\s*,\s*true\s*\}", src)}
        self.assertEqual(tuning_cpus, {pair for pair, f in ryzen.FAMILIES.items() if f.tuning})

    def test_no_userspace_smu_transport(self):
        """The service reaches the SMU through the kernel bridge only; nothing opens PCI config space."""
        import inspect
        self.assertFalse({"Smu", "CpuTemp"} & set(dir(ryzen)))
        src = inspect.getsource(ryzen)
        for needle in ("/sys/bus/pci", "pwrite", "pread"):
            self.assertNotIn(needle, src)


class _TuningBridge:
    """The bridge as the Tuner sees it: tuning calls recorded, nothing reaches a module."""

    def __init__(self, caps=ryzen.CAP_LIMITS | ryzen.CAP_CO | ryzen.CAP_CO_READ | ryzen.CAP_PROBED):
        self.capbits = caps
        self.calls = []
        self.f = ryzen.FAMILIES[(0x19, 0x61)]
        self.module_old = False
        self.co = 0

    def available(self):
        return True

    def caps(self, probe=False):
        return self.capbits

    def set_limit(self, kind, value):
        self.calls.append(("limit", kind, value))

    def set_co_all(self, value):
        self.calls.append(("co", value))
        self.co = value

    def reset_co(self, value=0):
        self.set_co_all(value)

    def get_co(self, ccd, core):
        return self.co if core == 0 else None


class TestTuningDaemon(Base):
    def _daemon(self, tuning_on=True, caps=None):
        from boreas import tuning
        d = daemon.Daemon(config.Config())
        d.cfg["cpu_tuning"] = tuning_on
        self.bridge = _TuningBridge() if caps is None else _TuningBridge(caps)
        d.tuner = tuning.Tuner(self.bridge, state_dir=TMP + "/tuning-state")
        shutil.rmtree(TMP + "/tuning-state", ignore_errors=True)
        d.tuner.start()
        return d

    def test_update_mode_stores_and_applies_limits_without_a_mode_apply(self):
        d = self._daemon()
        d.apply_mode(hw.BALANCED)
        self.bridge.calls.clear()
        with patch.object(hw, "set_profile") as profile:
            r = d.handle({"cmd": "update_mode", "mode": hw.BALANCED,
                          "data": {"smu_limits": {"stapm_w": 70, "ppt_slow_w": 80}, "co_all": -10}})
            profile.assert_not_called()
        self.assertEqual(r["mode"]["smu_limits"], {"stapm_w": 70, "ppt_slow_w": 80})
        self.assertEqual(self.bridge.calls, [("limit", "stapm_w", 70), ("limit", "ppt_slow_w", 80), ("co", -10)])
        saved = config.Config().mode(hw.BALANCED)
        self.assertEqual((saved["smu_limits"], saved["co_all"]), ({"stapm_w": 70, "ppt_slow_w": 80}, -10))
        st = d.status()["tuning"]
        self.assertEqual(st["applied"], {"stapm_w": 70, "ppt_slow_w": 80})
        self.assertEqual((st["co"]["applied"], st["co"]["readback"]), (-10, {"ccd0": -10, "ccd1": -10}))

    def test_a_refused_limit_is_named_and_the_same_apply_retries_it(self):
        d = self._daemon()
        d.apply_mode(hw.BALANCED)
        req = {"cmd": "update_mode", "mode": hw.BALANCED, "data": {"smu_limits": {"stapm_w": 70}}}
        with patch.object(self.bridge, "set_limit", side_effect=ryzen.SmuError("refused")):
            self.assertEqual(d.handle(req)["error"], "Could not apply CPU tuning: refused")
        self.bridge.calls.clear()
        with patch.object(hw, "set_profile") as profile:
            self.assertNotIn("error", d.handle(req))
            profile.assert_not_called()  # the limit alone is written again
        self.assertEqual(self.bridge.calls, [("limit", "stapm_w", 70)])

    def test_a_running_ryzenadj_is_reported_once(self):
        d = self._daemon()
        d.handle({"cmd": "update_mode", "mode": d.cfg["mode"], "data": {"smu_limits": {"stapm_w": 70}}})
        d.notice = ""
        self.ryzenadj.return_value = 42
        d.check_ryzenadj()
        self.assertIn("ryzenadj is also writing the CPU limit (pid 42)", d.notice)
        d.handle({"cmd": "clear_notice"})
        d.check_ryzenadj()
        self.assertEqual(d.notice, "")  # dismissed: not again for the same process
        self.ryzenadj.return_value = None  # systemd did not answer
        d.check_ryzenadj()
        self.ryzenadj.return_value = 42
        d.check_ryzenadj()
        self.assertEqual(d.notice, "")
        self.ryzenadj.return_value = 43
        d.notice = "another"
        d.check_ryzenadj()
        self.assertEqual(d.notice, "another")
        d.notice = ""
        d.check_ryzenadj()
        self.assertIn("pid 43", d.notice)
        self.ryzenadj.return_value = 0
        d.check_ryzenadj()
        self.assertEqual(d.notice, "")

    def test_ryzenadj_is_not_looked_for_when_boreas_writes_no_limit(self):
        d = self._daemon(tuning_on=False)
        self.ryzenadj.reset_mock()
        d.check_ryzenadj()
        d.cfg["cpu_tuning"] = True  # on, but this mode has no limit; then an offset only
        d.check_ryzenadj()
        d.handle({"cmd": "update_mode", "mode": d.cfg["mode"], "data": {"co_all": -10}})
        d.check_ryzenadj()
        self.ryzenadj.assert_not_called()
        d.cfg.mode(d.cfg["mode"])["cpu_temp"] = 80
        d.check_ryzenadj()
        self.ryzenadj.assert_called_once()

    def test_a_core_error_becomes_one_notice(self):
        from boreas import tuning
        d = self._daemon()
        d.cfg.mode(hw.TURBO)["co_all"] = -20
        d.notice = ""
        d.tuner.core_error(["5"], -20)
        d.log_tuning_events()
        self.assertEqual(d.notice, tuning.CORE_ERROR)
        d.notice = ""  # dismissed
        d.tuner.core_error(["5"], -20)
        d.log_tuning_events()
        self.assertEqual((d.notice, d.status()["tuning"]["co"]["errors"]), ("", 2))

    def test_the_core_error_notice_goes_with_another_offset(self):
        from boreas import tuning
        d = self._daemon()

        def edit(co):
            d.handle({"cmd": "update_mode", "mode": d.cfg["mode"], "data": {"co_all": co}})
        edit(-20)
        d.tuner.core_error(["5"], -20)
        d.log_tuning_events()
        self.assertEqual(d.notice, tuning.CORE_ERROR)
        edit(-10)
        self.assertEqual((d.notice, d.status()["tuning"]["warning"]), ("", ""))

    def test_a_mode_change_does_not_hide_the_core_error(self):
        from boreas import tuning
        d = self._daemon()
        d.cfg["mode_ac"], d.cfg["mode_battery"] = hw.TURBO, hw.BALANCED
        d.cfg.mode(hw.TURBO)["co_all"] = -20
        for other in (None, -10):  # what the mode on battery has
            d.cfg.mode(hw.BALANCED)["co_all"] = other
            d.apply_mode(hw.TURBO)
            d.tuning_warned, d.notice = frozenset(), ""
            d.tuner.core_error(["5"], -20)
            d.log_tuning_events()
            for mode in (hw.BALANCED, hw.TURBO):
                d.apply_mode(mode)
                self.assertEqual((d.notice, d.status()["tuning"]["warning"]), (tuning.CORE_ERROR, tuning.CORE_ERROR))
            d.handle({"cmd": "clear_notice"})
            d.apply_mode(hw.BALANCED)
            d.apply_mode(hw.TURBO)
            self.assertEqual((d.notice, d.status()["tuning"]["warning"]), ("", tuning.CORE_ERROR))  # dismissed

    def test_a_smaller_offset_that_fails_too_is_reported(self):
        from boreas import tuning
        d = self._daemon()
        for mode in (hw.TURBO, hw.BALANCED):
            d.cfg.mode(mode)["co_all"] = -30
        d.tuner.core_error(["5"], -30)
        d.log_tuning_events()
        d.handle({"cmd": "clear_notice"})
        d.handle({"cmd": "update_mode", "mode": hw.BALANCED, "data": {"co_all": -25}})
        d.tuner.core_error(["5"], -25)
        d.log_tuning_events()
        self.assertEqual(d.notice, tuning.CORE_ERROR)  # though Turbo still has the first one
        d.handle({"cmd": "update_mode", "mode": hw.BALANCED, "data": {"co_all": None}})
        d.tick()
        self.assertEqual(d.status()["tuning"]["warning"], tuning.CORE_ERROR)
        d.cfg.mode(hw.TURBO)["co_all"] = None  # edited while another mode runs
        d.tick()
        self.assertEqual((d.notice, d.status()["tuning"]["warning"]), ("", ""))

    def test_an_offset_left_by_a_busy_bios_goes_after_tuning_is_off(self):
        d = self._daemon()
        d.handle({"cmd": "update_mode", "mode": d.cfg["mode"], "data": {"co_all": -20}})
        with patch.object(self.bridge, "reset_co", side_effect=ryzen.SmuBusy("busy")):
            d.handle({"cmd": "tuning_enable", "enabled": False})
        self.assertEqual(d.tuner.co_applied, -20)
        d.tuner.resend_at = [0]
        d.tick()
        self.assertEqual((d.tuner.co_applied, d.tuner.active), (None, False))

    def test_a_ryzenadj_notice_another_one_replaced_comes_back(self):
        d = self._daemon()
        d.handle({"cmd": "update_mode", "mode": d.cfg["mode"], "data": {"smu_limits": {"stapm_w": 70}}})
        d.notice = ""
        self.ryzenadj.return_value = 42
        d.check_ryzenadj()
        d.set_notice("another")
        d.check_ryzenadj()
        d.handle({"cmd": "clear_notice"})  # closes the other one
        d.check_ryzenadj()
        self.assertIn("pid 42", d.notice)

    def test_a_dismissed_ryzenadj_notice_survives_a_mode_without_a_limit(self):
        d = self._daemon()
        d.cfg.mode(hw.TURBO)["smu_limits"] = {"stapm_w": 70}
        self.ryzenadj.return_value = 42

        def there_and_back():
            for mode in (hw.BALANCED, hw.TURBO):
                d.apply_mode(mode)
                d.notice = d.notice if d.notice.startswith("ryzenadj") else ""
                d.check_ryzenadj()
        there_and_back()
        self.assertIn("pid 42", d.notice)
        there_and_back()
        self.assertIn("pid 42", d.notice)  # never dismissed: it comes back with the limit
        d.handle({"cmd": "clear_notice"})
        there_and_back()
        self.assertEqual(d.notice, "")

    def test_the_service_starts_both_checks(self):
        from boreas import tuning
        tuner = tuning.Tuner.start

        def crashed(t):
            tuner(t)
            t.crashed = ("boot-a", -20, 5.0)
        with patch.object(tuning.Tuner, "start", crashed), \
                patch.object(daemon.Daemon, "_background") as background:
            d = daemon.Daemon(config.Config())
        self.assertIn("check_last_boot", [getattr(c.args[0], "__name__", "") for c in background.call_args_list])
        for ticks, calls in ((1, 1), (2, 0)):
            d.ticks = ticks
            with patch.object(d, "settle_sleep", side_effect=[None, SystemExit]), patch.object(d, "tick"), \
                    patch.object(d, "check_ryzenadj") as check, self.assertRaises(SystemExit):
                d.watch()
            self.assertEqual(check.call_count, calls)

    def test_ryzenadj_pid_reads_systemd(self):
        self.ryzenadj_patch.stop()
        self.addCleanup(self.ryzenadj_patch.start)
        sp = ryzen.subprocess

        def out(text):
            return sp.CompletedProcess([], 0, stdout=text, stderr="")
        for answer, pid in ((out("42\n"), 42), (out("0\n"), 0), (sp.TimeoutExpired("systemctl", 2), None),
                            (FileNotFoundError(), None)):
            with patch.object(ryzen.subprocess, "run", side_effect=[answer]):
                self.assertEqual(ryzen.ryzenadj_pid(), pid)

    def test_a_slow_systemd_does_not_hold_the_service_lock(self):
        d = self._daemon()
        d.cfg.mode(d.cfg["mode"])["cpu_temp"] = 80
        free = []

        def slow():
            def other():
                free.append(d.lock.acquire(timeout=1))
                if free[-1]:
                    d.lock.release()
            t = threading.Thread(target=other)
            t.start()
            t.join()
            return 0
        self.ryzenadj.side_effect = slow
        d.ticks = 0
        d.tick()  # holds the lock: must not ask systemd
        d.check_ryzenadj()
        self.assertEqual(free, [True])

    def test_the_last_boot_is_searched_after_a_crash_with_an_offset(self):
        from boreas import tuning
        d = self._daemon()
        d.notice = ""
        d.cfg.mode(hw.TURBO)["co_all"] = -20
        d.tuner.crashed = ("boot-a", -20, 5.0)
        with patch.object(tuning, "last_boot_errors", return_value=[]):
            d.check_last_boot()
        self.assertEqual(d.notice, "")
        with patch.object(tuning, "last_boot_errors", return_value=["3"]) as search:
            d.check_last_boot()
        search.assert_called_once_with("boot-a", 5.0)
        self.assertEqual(d.notice, tuning.CORE_ERROR)

    def test_nothing_wanted_after_a_bridge_fault_is_no_error(self):
        d = self._daemon()
        d.apply_mode(hw.BALANCED)
        req = {"cmd": "update_mode", "mode": hw.BALANCED, "data": {"smu_limits": {"stapm_w": 70}}}
        with patch.object(self.bridge, "set_limit", side_effect=ryzen.SmuError("SMU bridge disabled: x")):
            self.assertIn("SMU bridge disabled", d.handle(req)["error"])
        self.bridge.capbits = 0  # as BridgeSmu.caps() answers after the fault
        self.assertIn("error", d.handle(req))
        self.assertNotIn("error", d.handle({**req, "data": {"smu_limits": {}, "co_all": None}}))

    def test_an_undervolt_that_stays_after_the_reset_is_named(self):
        d = self._daemon()
        d.apply_mode(hw.BALANCED)

        def edit(co):
            return d.handle({"cmd": "update_mode", "mode": hw.BALANCED, "data": {"co_all": co}})
        self.assertNotIn("error", edit(-10))
        with patch.object(self.bridge, "get_co", lambda ccd, core: -10):
            for _ in range(2):  # the same Apply again tries again
                self.bridge.calls.clear()
                self.assertIn("Curve Optimizer", edit(None)["error"])
                self.assertEqual(self.bridge.calls, [("co", 0)])
        self.assertNotIn("error", edit(None))
        self.assertIsNone(d.tuner.co_applied)

    def test_removing_a_limit_rewrites_the_profile(self):
        d = self._daemon()
        d.handle({"cmd": "update_mode", "mode": d.cfg["mode"], "data": {"smu_limits": {"stapm_w": 70, "tdc_a": 100}}})
        with patch.object(d, "apply_mode", wraps=d.apply_mode) as apply:
            d.handle({"cmd": "update_mode", "mode": d.cfg["mode"], "data": {"smu_limits": {"stapm_w": 70}}})
            apply.assert_called_once_with(d.cfg["mode"])
        self.assertEqual(d.status()["tuning"]["unrestored"], {"tdc_a": 100})

    def test_invalid_values_are_refused_and_nothing_is_stored(self):
        d = self._daemon()
        for data in ({"smu_limits": {"edc_a": 100}}, {"smu_limits": {"stapm_w": 500}},
                     {"smu_limits": {"stapm_w": True}}, {"smu_limits": {"stapm_w": 90, "ppt_fast_w": 50}},
                     {"co_all": -31}, {"co_all": 1}, {"co_all": True}, {"co_all": "5"}):
            with self.subTest(data=data), self.assertRaises(ValueError):
                d.handle({"cmd": "update_mode", "mode": d.cfg["mode"], "data": data})
        m = config.Config().mode(d.cfg["mode"])
        self.assertEqual((m["smu_limits"], m["co_all"]), ({}, None))
        self.assertEqual(self.bridge.calls, [])

    def test_out_of_range_message_is_translated(self):
        d = self._daemon()
        with self.assertRaises(ValueError) as cm:
            d.handle({"cmd": "update_mode", "mode": d.cfg["mode"], "data": {"smu_limits": {"tdc_a": 5}}})
        self.addCleanup(i18n.set_language, i18n.current)  # other modules test in their own language
        i18n.set_language("tr")
        # the setting's own (translated) name and its unit, not an English short label
        self.assertEqual(i18n.tr_msg(str(cm.exception)), "Akım sınırı (TDC) 20..150 A arasında olmalı")
        with self.assertRaises(ValueError) as cm:
            d.handle({"cmd": "update_mode", "mode": d.cfg["mode"],
                      "data": {"smu_limits": {"ppt_slow_w": 200}}})
        self.assertEqual(i18n.tr_msg(str(cm.exception)), "Orta süreli güç (yavaş PPT) 65..130 W arasında olmalı")
        self.assertEqual(i18n.tr_msg("Could not apply CPU tuning: The SMU rejected the command (0x42)"),
                         "CPU ayarı uygulanamadı: SMU komutu reddetti (0x42)")
        self.assertEqual(i18n.tr_msg("Curve Optimizer offset must be -30..0"),
                         "Curve Optimizer farkı -30..0 arasında olmalı")

    def test_tuning_off_means_no_bridge_call(self):
        d = self._daemon(tuning_on=False)
        d.cfg.mode(hw.BALANCED).update(smu_limits={"stapm_w": 70}, co_all=-20)
        d.apply_mode(hw.BALANCED)
        d.tick()
        self.assertEqual(self.bridge.calls, [])
        self.assertFalse(os.path.exists(TMP + "/tuning-state/" + "cpu-tuning-pending"))
        self.assertFalse(d.status()["tuning"]["enabled"])

    def test_tuning_enable_on_an_unsupported_device_is_refused(self):
        d = daemon.Daemon(config.Config())  # the real bridge: no /etc/boreas/smu in the tree
        with patch.object(ryzen.BridgeSmu, "send", side_effect=AssertionError("SMU forbidden")):
            with self.assertRaisesRegex(ValueError, "not supported on this device"):
                d.handle({"cmd": "tuning_enable", "enabled": True})
            self.assertFalse(d.cfg["cpu_tuning"])
            self.assertEqual(d.status()["tuning"]["supported"], False)
        with self.assertRaises(ValueError):
            d.handle({"cmd": "tuning_enable", "enabled": "yes"})

    def test_old_module_is_named(self):
        d = self._daemon(tuning_on=False, caps=0)
        self.bridge.module_old = True
        with self.assertRaisesRegex(ValueError, "older than this Boreas"):
            d.handle({"cmd": "tuning_enable", "enabled": True})

    def test_enable_applies_and_disable_releases(self):
        d = self._daemon(tuning_on=False)
        d.cfg.mode(d.cfg["mode"]).update(smu_limits={"stapm_w": 70}, co_all=-20)
        d.handle({"cmd": "tuning_enable", "enabled": True})
        self.assertTrue(config.Config()["cpu_tuning"])
        self.assertEqual(self.bridge.calls, [("limit", "stapm_w", 70), ("co", -20)])
        self.bridge.calls.clear()
        with patch.object(d, "apply_mode", wraps=d.apply_mode) as apply:
            d.handle({"cmd": "tuning_enable", "enabled": False})
            apply.assert_called_once_with(d.cfg["mode"])  # the profile write gives the limits back
        self.assertEqual(self.bridge.calls, [("co", 0)])
        self.assertFalse(config.Config()["cpu_tuning"])

    def test_apply_mode_writes_tuning_after_the_ceiling(self):
        d = self._daemon()
        d.cfg.mode(hw.BALANCED).update(power_apply=True, ppt={"ppt_pl1_spl": 60}, smu_limits={"stapm_w": 70})
        order = []
        real_set_attr = hw.set_attr
        with patch.object(hw, "set_attr", side_effect=lambda n, v: order.append(("ppt", n)) or real_set_attr(n, v)), \
                patch.object(d, "apply_cpu_temp", side_effect=lambda *a: order.append(("ceiling",))), \
                patch.object(d.tuner, "apply", wraps=d.tuner.apply,
                             side_effect=None) as tuner_apply:
            tuner_apply.side_effect = lambda *a: order.append(("tuning",)) or False
            d.apply_mode(hw.BALANCED)
        self.assertIn(("ppt", "ppt_pl1_spl"), order)
        self.assertLess(order.index(("ppt", "ppt_pl1_spl")), order.index(("ceiling",)))
        self.assertEqual(order[-1], ("tuning",))

    def test_status_shape(self):
        d = self._daemon()
        st = d.status()["tuning"]
        self.assertEqual(set(st), {"supported", "enabled", "family", "caps", "module_old", "limits", "applied",
                                   "unrestored", "error", "warning", "suspended", "co"})
        self.assertEqual(st["limits"]["stapm_w"], {"min": 30, "max": 130, "unit": "W"})
        self.assertEqual(st["limits"]["ppt_slow_w"], {"min": 65, "max": 130, "unit": "W"})
        self.assertEqual(st["caps"], ["limits", "co"])
        self.assertEqual(set(st["co"]), {"supported", "probed", "min", "max", "applied", "before", "errors", "log_unreadable", "readback", "stable",
                                         "pending_seconds"})

    def test_shutdown_puts_the_offset_back(self):
        d = self._daemon()
        d.handle({"cmd": "update_mode", "mode": d.cfg["mode"], "data": {"co_all": -15}})
        self.bridge.calls.clear()
        d.shutdown()
        self.assertEqual(self.bridge.calls, [("co", 0)])

    def test_resume_after_a_pause(self):
        d = self._daemon()
        d.cfg.mode(d.cfg["mode"])["co_all"] = -15
        d.tuner.suspended = "paused"
        d.apply_mode(d.cfg["mode"])
        self.assertEqual(self.bridge.calls, [])
        d.handle({"cmd": "tuning_resume"})
        self.assertEqual(self.bridge.calls, [("co", -15)])
        self.assertEqual(d.status()["tuning"]["suspended"], "")

    def test_hand_edited_config_is_sanitized(self):
        path = config.Config().path
        data = json.loads(json.dumps(config.DEFAULT))
        data["cpu_tuning"] = "on"
        data["modes"]["0"].update(co_all=-99, smu_limits={"stapm_w": 70, "tdc_a": "big"})
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump(data, f)
        c = config.Config()
        self.assertIs(c["cpu_tuning"], False)
        self.assertEqual((c.mode(0)["co_all"], c.mode(0)["smu_limits"]), (None, {"stapm_w": 70}))

    def test_cli_commands(self):
        sent = []
        def fake(cmd, **kw):
            sent.append((cmd, kw))
            if cmd == "status":
                return {"mode": 1}
            if cmd == "get_mode":
                return {"mode": {"smu_limits": {"stapm_w": 70}}}
            return {}
        with patch.object(client, "call", side_effect=fake):
            self.assertEqual(client.main(["tuning", "on"]), 0)
            self.assertEqual(client.main(["smu-limit", "tdc_a", "100"]), 0)
            self.assertEqual(client.main(["smu-limit", "stapm_w", "default"]), 0)
            self.assertEqual(client.main(["co", "-12"]), 0)
            self.assertEqual(client.main(["co", "default"]), 0)
            self.assertEqual(client.main(["tuning", "resume"]), 0)
            self.assertEqual(client.main(["smu-limit", "edc_a", "1"]), 2)
        updates = [kw["data"] for cmd, kw in sent if cmd == "update_mode"]
        self.assertEqual(updates, [{"smu_limits": {"stapm_w": 70, "tdc_a": 100}}, {"smu_limits": {}},
                                   {"co_all": -12}, {"co_all": None}])
        self.assertIn(("tuning_enable", {"enabled": True}), sent)
        self.assertIn(("tuning_resume", {}), sent)


class TestThermalDaemon(Base):
    def test_temperature_controller_uses_battery_caps_and_ceilings(self):
        d, _, _clock = self._daemon(85)
        d.cfg["mode_ac"] = d.cfg["mode_battery"] = hw.BALANCED
        d.cfg.mode(hw.BALANCED).update(power_apply=True,
            ppt={"ppt_pl1_spl": 80, "ppt_pl2_sppt": 90, "ppt_pl3_fppt": 100},
            battery={"ppt": {"ppt_pl1_spl": 35, "ppt_pl2_sppt": None}, "nv": {"nv_dynamic_boost": 10}})
        ac_caps = {"ppt_pl1_spl": 80, "ppt_pl2_sppt": 90, "ppt_pl3_fppt": 100}
        battery_caps = {**ac_caps, "ppt_pl1_spl": 35}
        d.apply_mode(hw.BALANCED)
        self.assertEqual(d.cpu.user_caps, ac_caps)
        put(R + "/sys/class/power_supply/ADP0/online", 0)
        d.tick()
        self.assertEqual(d.cpu.user_caps, battery_caps)
        self.assertEqual(d.cpu.ceilings, battery_caps)
        # A target-only edit must also keep the battery caps.
        d.handle({"cmd": "update_mode", "mode": hw.BALANCED, "data": {"cpu_temp": 81}})
        self.assertEqual(d.cpu.user_caps, battery_caps)
        put(R + "/sys/class/power_supply/ADP0/online", 1)
        d.tick()
        self.assertEqual(d.cpu.user_caps, ac_caps)
        self.assertEqual(d.cpu.ceilings, ac_caps)

    def _daemon(self, temp):
        d = daemon.Daemon(config.Config())
        d.cfg.mode(hw.BALANCED)["cpu_temp"] = temp
        clock = [100.0]
        timer = patch.object(daemon.time, "monotonic", side_effect=lambda: clock[0])
        timer.start()
        self.addCleanup(timer.stop)
        return d, None, clock

    def test_no_smu_access_and_target_edit(self):
        # without the opt-in the bridge is never called either: the power limits do the work
        with patch.object(ryzen.BridgeSmu, "send", side_effect=AssertionError("SMU forbidden")):
            d, _, clock = self._daemon(85)
            d.apply_mode(hw.BALANCED)
            self.assertTrue(fans.is_enabled("cpu"))
            put(R + "/sys/class/hwmon/hwmon5/temp1_input", 90000)
            clock[0] += 1
            d.tick()
            self.assertLess(hw.get_attr("ppt_pl1_spl").current, 55)
            with patch.object(hw, "set_profile") as profile:
                d.handle({"cmd": "update_mode", "mode": hw.BALANCED, "data": {"cpu_temp": 81}})
                profile.assert_not_called()
            self.assertEqual(d.status()["cpu_temp"]["target"], 81)
            self.assertEqual(d.status()["cpu_temp"]["control"], "power-feedback")
            d.handle({"cmd": "update_mode", "mode": hw.BALANCED, "data": {"cpu_temp": None}})
            self.assertEqual(hw.get_attr("ppt_pl1_spl").current, 55)
            self.assertFalse(fans.is_enabled("cpu"))

    def test_temperature_control_continues_while_the_service_lock_is_held(self):
        # a GPU switch or a hung systemctl holds d.lock for tens of seconds
        d, _, clock = self._daemon(85)
        d.apply_mode(hw.BALANCED)
        d.tick()
        self.assertFalse(d.cover_stalled_tick())  # the watcher is ticking: nothing to cover
        put(R + "/sys/class/hwmon/hwmon5/temp1_input", 95000)
        stepped, caps = [], []

        def step():
            stepped.append(d.cover_stalled_tick())
            caps.append(hw.get_attr("ppt_pl1_spl").current)

        with d.lock:
            clock[0] += 10
            for _ in range(3):  # once stalled, every second gets its step
                clock[0] += 1
                t = threading.Thread(target=step)
                t.start()
                t.join(5)
        self.assertEqual(stepped, [True, True, True])
        self.assertTrue(55 > caps[0] > caps[1] > caps[2], caps)
        d.tick()
        self.assertFalse(d.cover_stalled_tick())  # the watcher is back: the fallback steps aside

    def test_shutdown_is_final_for_the_controller(self):
        d, _, clock = self._daemon(85)
        d.apply_mode(hw.BALANCED)
        self.assertEqual(d.cpu.target, 85)
        d.shutdown()
        self.assertIsNone(d.cpu.target)
        put(R + "/sys/class/hwmon/hwmon5/temp1_input", 95000)
        clock[0] += 10
        self.assertFalse(d.cover_stalled_tick())           # the fallback thread
        d.maintain_cpu_temp()                               # the watcher
        self.assertFalse(d.apply_cpu_temp(85, d.cfg.mode(hw.BALANCED)))  # a request still in flight
        self.assertIsNone(d.cpu.target)
        self.assertEqual(hw.get_attr("ppt_pl1_spl").current, 55)

    def test_inactive_edit_and_invalid_values(self):
        d, _, _ = self._daemon(None)
        for value in (50, 100, "85", True, 85.5):
            with self.assertRaises(ValueError):
                d.handle({"cmd": "update_mode", "mode": hw.BALANCED, "data": {"cpu_temp": value}})
        with patch.object(hw, "set_attr") as write:
            d.handle({"cmd": "update_mode", "mode": hw.TURBO, "data": {"cpu_temp": 80}})
            write.assert_not_called()
        self.assertEqual(d.cfg.mode(hw.TURBO)["cpu_temp"], 80)

    def test_custom_power_caps_and_mode_change(self):
        d, _, clock = self._daemon(85)
        d.cfg.mode(hw.BALANCED).update(power_apply=True, ppt={"ppt_pl1_spl": 45})
        d.apply_mode(hw.BALANCED)
        self.assertEqual(d.cpu.ceilings["ppt_pl1_spl"], 45)
        put(R + "/sys/class/hwmon/hwmon5/temp1_input", 95000)
        clock[0] += 1
        d.tick()
        d.apply_mode(hw.TURBO)
        self.assertEqual(hw.get_attr("ppt_pl1_spl").current, 45)
        self.assertIsNone(d.cpu.target)

    def test_external_profile_does_not_restore_old_caps(self):
        d, _, clock = self._daemon(85)
        d.apply_mode(hw.BALANCED)
        put(R + "/sys/class/hwmon/hwmon5/temp1_input", 95000)
        clock[0] += 1
        d.tick()
        hw.set_attr("ppt_pl1_spl", 35)
        hw.set_profile("quiet")
        d.tick()
        self.assertEqual(hw.get_attr("ppt_pl1_spl").current, 35)
        self.assertIsNone(d.cpu.target)

    def test_missing_fans_prevents_control_on_required_model(self):
        d, _, _ = self._daemon(85)
        with patch.object(fans, "available_fans", return_value=[]):
            d.apply_mode(hw.BALANCED)
        self.assertIsNone(d.cpu.target)
        self.assertIn("fan curve", d.cpu.error)

    def _cpufreq(self, governor="powersave", epp="performance", boost=1):
        """cpufreq files the ladder writes; the G713PV tree has none by default."""
        put(R + hw.CPU_BOOST_PATH, boost)
        for i in range(2):
            cpu = R + f"/sys/devices/system/cpu/cpu{i}/cpufreq"
            put(cpu + "/scaling_governor", governor)
            put(cpu + "/scaling_available_governors", "performance powersave")
            put(cpu + "/energy_performance_preference", epp)
            put(cpu + "/energy_performance_available_preferences",
                "default performance balance_performance balance_power power")

    def _policy(self):
        cpu = R + "/sys/devices/system/cpu/cpu0/cpufreq"
        return (get(cpu + "/scaling_governor"), get(cpu + "/energy_performance_preference"), get(R + hw.CPU_BOOST_PATH))

    def test_floor_edit_is_light_and_validated(self):
        d, _, clock = self._daemon(85)
        d.apply_mode(hw.BALANCED)
        for bad in (20, 200, "40", 40.0):
            with self.assertRaisesRegex(ValueError, "30..130 W"):
                d.handle({"cmd": "update_mode", "mode": hw.BALANCED, "data": {"cpu_temp_floor_w": bad}})
        with patch.object(hw, "set_profile") as profile:
            d.handle({"cmd": "update_mode", "mode": hw.BALANCED, "data": {"cpu_temp_floor_w": 40}})
            profile.assert_not_called()
        self.assertEqual(d.cpu.floor_w, 40)
        put(R + "/sys/class/hwmon/hwmon5/temp1_input", 95000)
        for _ in range(10):
            clock[0] += 1
            d.tick()
        self.assertEqual(hw.get_attr("ppt_pl1_spl").current, 40)
        self.assertEqual(d.status()["cpu_temp"]["floor_w"], 40)
        d.handle({"cmd": "update_mode", "mode": hw.BALANCED, "data": {"cpu_temp_floor_w": None}})
        self.assertIsNone(d.cpu.floor_w)

    def test_policy_written_before_controller_starts(self):
        d, _, _ = self._daemon(85)
        order = []
        with patch.object(d, "apply_cpu_policy", side_effect=lambda m: order.append("policy")), \
                patch.object(d, "apply_cpu_temp", side_effect=lambda t, m=None: order.append("target")):
            d.apply_mode(hw.BALANCED)
        self.assertEqual(order, ["policy", "target"])

    def test_ladder_runs_through_daemon_and_mode_change_restores(self):
        self._cpufreq()
        d, _, clock = self._daemon(85)
        d.cfg.mode(hw.BALANCED).update(cpu_boost="max")
        d.cfg.mode(hw.TURBO).update(cpu_boost="aggressive")
        d.apply_mode(hw.BALANCED)
        self.assertEqual(d.cpu.baseline.boost_mode, "max")
        self.assertEqual(d.cpu.ladder[0], ("epp", "balance_performance"))
        put(R + "/sys/class/hwmon/hwmon5/temp1_input", 95000)
        lines = []
        with patch.object(daemon, "log", side_effect=lines.append):
            for _ in range(40):
                clock[0] += 1
                d.tick()
        self.assertEqual(d.status()["cpu_temp"]["state"], "limited")
        self.assertGreaterEqual(d.cpu.stage, 1)
        self.assertEqual(self._policy()[1], d.cpu.effective["epp"])
        self.assertNotEqual(self._policy()[1], "performance")
        self.assertTrue(any("stage 1/4" in l for l in lines), lines)
        d.apply_mode(hw.TURBO)
        self.assertEqual(d.cpu.stage, 0)
        self.assertEqual(self._policy(), ("powersave", "balance_performance", "1"))  # Turbo's baseline

    def test_firmware_reset_after_profile_does_not_latch(self):
        d, _, clock = self._daemon(85)
        d.cfg.mode(hw.BALANCED).update(power_apply=True, ppt={"ppt_pl1_spl": 45})
        d.apply_mode(hw.BALANCED)
        put(R + "/sys/class/hwmon/hwmon5/temp1_input", 95000)
        clock[0] += 1
        d.tick()
        hw.set_attr("ppt_pl1_spl", 120)  # the delayed throttle-policy rerun undid the user's cap
        lines = []
        with patch.object(daemon, "log", side_effect=lines.append):
            clock[0] += 1
            d.tick()
        self.assertEqual(d.cpu.error, "")
        self.assertLess(hw.get_attr("ppt_pl1_spl").current, 45)
        self.assertTrue(any("re-asserted" in l for l in lines), lines)

    def test_clear_notice_is_not_undone_by_the_same_error(self):
        d, _, clock = self._daemon(85)
        d.apply_mode(hw.BALANCED)
        os.remove(R + "/sys/class/hwmon/hwmon5/temp1_input")
        clock[0] += 1
        d.tick()
        self.assertIn("sensor", d.status()["notice"])
        d.handle({"cmd": "clear_notice"})
        clock[0] += 1
        d.tick()
        self.assertEqual(d.status()["notice"], "")
        put(R + "/sys/class/hwmon/hwmon5/temp1_input", 90000)
        d.apply_mode(hw.BALANCED)  # a clean restart clears the record: a new fault is shown again
        os.remove(R + "/sys/class/hwmon/hwmon5/temp1_input")
        clock[0] += 1
        d.tick()
        self.assertIn("sensor", d.status()["notice"])

    def _hot_run(self, d, clock, temps):
        lines = []
        with patch.object(daemon, "log", side_effect=lines.append):
            for t in temps:
                put(R + "/sys/class/hwmon/hwmon5/temp1_input", t * 1000)
                clock[0] += 1
                d.track_temp()
        return lines

    def test_hot_episode_logged_once_with_peak(self):
        d, smn, clock = self._daemon(None)
        lines = self._hot_run(d, clock, [70, 94, 96, 99, 97, 93, 92, 70])
        hot = [l for l in lines if "°C" in l]
        self.assertEqual(len(hot), 2, hot)  # start + end, not every second
        self.assertIn("96°C", hot[0])
        self.assertIn("threshold 95", hot[0])
        self.assertIn("peak 99°C", hot[1])
        self.assertEqual(d.status()["temp_peak"]["max"], 99)

    def test_hot_threshold_follows_lowered_limit(self):
        d, smn, clock = self._daemon(80)
        d.apply_mode(hw.BALANCED)
        lines = self._hot_run(d, clock, [84, 86, 80])
        hot = [l for l in lines if "°C" in l]
        self.assertEqual(len(hot), 2, hot)
        self.assertIn("threshold 85", hot[0])

    def test_hot_episode_ends_when_the_threshold_changes(self):
        d, smn, clock = self._daemon(80)
        d.apply_mode(hw.BALANCED)
        lines = self._hot_run(d, clock, [86, 87])
        d.cfg.mode(hw.BALANCED)["cpu_temp"] = 88  # threshold 85 -> 93: 87 is no longer hot
        lines += self._hot_run(d, clock, [87, 87])
        d.cfg.mode(hw.BALANCED)["cpu_temp"] = 80  # back to 85: a new episode, logged again
        lines += self._hot_run(d, clock, [87])
        hot = [l for l in lines if "high temperature" in l]
        self.assertEqual(len(hot), 3, hot)
        self.assertIn("threshold changed to 93", hot[1])
        self.assertIn("threshold 85", hot[2])

    def test_target_change_of_the_running_mode_is_logged(self):
        d, smn, clock = self._daemon(82)
        d.apply_mode(hw.BALANCED)
        lines = []
        with patch.object(daemon, "log", side_effect=lines.append):
            d.handle({"cmd": "update_mode", "mode": hw.BALANCED, "data": {"cpu_temp": 85}})
            d.handle({"cmd": "update_mode", "mode": hw.BALANCED, "data": {"cpu_temp": 85}})
        hits = [l for l in lines if l.startswith("cpu target: 85°C")]
        self.assertEqual(len(hits), 1, lines)  # the change, not the unchanged resend

    def _hot_notice_setup(self):
        d, smn, clock = self._daemon(80)
        d.apply_mode(hw.BALANCED)
        return d, clock

    def test_hot_notice_after_a_minute_above_lowered_limit(self):
        d, clock = self._hot_notice_setup()
        self._hot_run(d, clock, [88] * 60)  # the episode opens on the first call: 59 s so far
        self.assertEqual(d.notice, "")
        self._hot_run(d, clock, [88])
        self.assertIn("88 °C", d.notice)
        self.assertIn("80 °C limit is not being held", d.notice)

    def test_hot_notice_waits_for_other_notice_and_comes_later(self):
        d, clock = self._hot_notice_setup()
        d.set_notice("something else")
        self._hot_run(d, clock, [88] * 70)
        self.assertEqual(d.notice, "something else")
        d.handle({"cmd": "clear_notice"})
        self._hot_run(d, clock, [88])
        self.assertIn("limit is not being held", d.notice)

    def test_hot_notice_not_raised_again_after_dismissal(self):
        d, clock = self._hot_notice_setup()
        self._hot_run(d, clock, [88] * 61)
        self.assertIn("limit is not being held", d.notice)
        d.handle({"cmd": "clear_notice"})
        self._hot_run(d, clock, [88] * 30)
        self.assertEqual(d.notice, "")

    def test_hot_notice_goes_away_with_the_episode_but_not_others(self):
        d, clock = self._hot_notice_setup()
        self._hot_run(d, clock, [88] * 61)
        self.assertIn("limit is not being held", d.notice)
        self._hot_run(d, clock, [70])
        self.assertEqual(d.notice, "")
        self._hot_run(d, clock, [88] * 61)
        d.set_notice("something else")
        self._hot_run(d, clock, [70])
        self.assertEqual(d.notice, "something else")

    def test_hot_notice_goes_away_when_the_threshold_changes(self):
        d, clock = self._hot_notice_setup()
        self._hot_run(d, clock, [88] * 61)
        self.assertIn("limit is not being held", d.notice)
        d.cfg.mode(hw.BALANCED)["cpu_temp"] = 90
        self._hot_run(d, clock, [88])
        self.assertEqual(d.notice, "")

    def test_no_hot_notice_without_lowered_limit(self):
        d, smn, clock = self._daemon(None)
        self._hot_run(d, clock, [96] * 120)
        self.assertEqual(d.notice, "")

    def test_hot_notice_clock_starts_again_with_a_new_limit(self):
        # 92 keeps the threshold at 95, so the episode goes on: the limit still gets its own minute
        d, smn, clock = self._daemon(None)
        self._hot_run(d, clock, [96] * 120)
        d.cfg.mode(hw.BALANCED)["cpu_temp"] = 92
        self._hot_run(d, clock, [96] * 60)
        self.assertEqual(d.notice, "")
        self._hot_run(d, clock, [96])
        self.assertIn("92 °C limit is not being held", d.notice)

    def test_hot_notice_does_not_outlive_its_limit(self):
        d, smn, clock = self._daemon(90)
        d.apply_mode(hw.BALANCED)
        self._hot_run(d, clock, [96] * 61)
        self.assertIn("90 °C limit is not being held", d.notice)
        d.cfg.mode(hw.BALANCED)["cpu_temp"] = None  # the threshold stays 95
        self._hot_run(d, clock, [96] * 90)
        self.assertEqual(d.notice, "")

    def test_no_hot_notice_while_under_the_threshold(self):
        d, clock = self._hot_notice_setup()
        self._hot_run(d, clock, [88] + [84] * 70)  # 84 keeps the episode open, but is not over 85
        self.assertEqual(d.notice, "")

    def test_normal_temperature_not_logged(self):
        d, smn, clock = self._daemon(85)
        d.apply_mode(hw.BALANCED)
        lines = self._hot_run(d, clock, [60, 85, 89, 70])
        self.assertEqual([l for l in lines if "high temperature" in l], [])
        self.assertEqual(d.status()["temp_peak"]["max"], 89)


class TestAura(Base):
    def test_message(self):
        m = aura.message("static", (255, 0, 0), speed="normal")
        self.assertEqual(list(m), [0x5D, 0xB3, 0, 0, 255, 0, 0, 0xEB, 0, 0, 255, 0, 0])
        self.assertEqual(aura.message("breathe", (0, 0, 0))[9], 0xFF)

    def test_find_device(self):
        self.assertEqual(aura.find_device(), "/dev/hidraw1")  # the interface with report 0x5D

    def test_apply_writes_output_reports(self):
        # HID output report, padded to 64 bytes
        open(R + "/dev/hidraw1", "w").close()
        aura.apply("static", (255, 0, 0))
        with open(R + "/dev/hidraw1", "rb") as f:
            data = f.read()
        self.assertEqual(len(data), 3 * 64)
        self.assertEqual(data[:5], bytes([0x5D, 0xB3, 0, 0, 255]))
        self.assertEqual(data[64:69], bytes([0x5D, 0xB5, 0, 0, 0]))
        self.assertEqual(data[128:130], bytes([0x5D, 0xB4]))


class TestConfig(Base):
    def test_old_modes_default_to_no_battery_limits(self):
        c = config.Config()
        for mode in c["modes"].values():
            self.assertIsNone(mode.pop("battery"))
        c.save()
        for mode in config.Config()["modes"].values():
            self.assertIsNone(mode["battery"])

    def test_battery_limits_survive_load(self):
        c = config.Config()
        for battery in (None, {}, {"ppt": {}}, {"nv": {"nv_temp_target": 80}},
                        {"ppt": {"ppt_pl1_spl": 35, "ppt_pl2_sppt": None}, "nv": {"nv_dynamic_boost": 10}}):
            with self.subTest(battery=battery):
                c.mode(hw.TURBO)["battery"] = battery
                c.save()
                self.assertEqual(config.Config().mode(hw.TURBO)["battery"], battery)

    def test_bad_battery_limits_are_dropped_at_load(self):
        c = config.Config()
        for bad in ([], True, "35", {"ppt": []}, {"nv": None}, {"ppt": {"unknown": 35}},
                    {"ppt": {"ppt_pl1_spl": True}}, {"ppt": {"ppt_pl1_spl": "35"}},
                    {"nv": {"nv_dynamic_boost": 10.0}}, {"nv": {"ppt_pl1_spl": 35}},
                    {"ppt": {"ppt_pl1_spl": 35}, "extra": {}},
                    {"ppt": {"ppt_pl1_spl": 35, "../../etc/victim": 0}}):
            with self.subTest(bad=bad):
                c.mode(hw.TURBO)["battery"] = bad
                c.save()
                self.assertIsNone(config.Config().mode(hw.TURBO)["battery"])

    def test_add_mode_deep_copies_battery_limits(self):
        c = config.Config()
        battery = {"ppt": {"ppt_pl1_spl": 35}, "nv": {"nv_temp_target": 78}}
        c.mode(hw.TURBO)["battery"] = battery
        added = c.add_mode(hw.TURBO)
        self.assertEqual(c.mode(added)["battery"], battery)
        c.mode(added)["battery"]["ppt"]["ppt_pl1_spl"] = 40
        c.mode(added)["battery"]["nv"]["nv_temp_target"] = 80
        self.assertEqual(c.mode(hw.TURBO)["battery"], battery)
        self.assertEqual(battery["ppt"]["ppt_pl1_spl"], 35)
        self.assertEqual(battery["nv"]["nv_temp_target"], 78)

    MIGRATION_NOTICE = "The built-in eBPF GPU engine was removed. eBPF GPU switching now uses cardwire: install cardwire and pick it as the GPU backend."

    def test_retired_backend_migrates_before_routing_and_is_saved_once(self):
        for installed in (False, True):
            for target in (gpu.ECO, gpu.OPTIMIZED, gpu.STANDARD, gpu.ULTIMATE, None):
                with self.subTest(installed=installed, target=target):
                    c = config.Config()
                    c["gpu_backend"], c["gpu_target"] = "ebpf", target
                    c.save()
                    loaded = config.Config()
                    self.assertEqual(loaded["gpu_backend"], "ebpf")
                    self.assertEqual(loaded["gpu_target"], target)
                    expected_backend = "cardwire" if installed else "firmware"
                    expected_target = gpu.STANDARD if not installed and target in (gpu.ECO, gpu.OPTIMIZED) else target
                    real_set_backend = gpu.gpu_engine.set_config_backend
                    def set_backend(backend):
                        saved = config.Config()
                        self.assertEqual((saved["gpu_backend"], saved["gpu_target"]),
                                         (expected_backend, expected_target))
                        real_set_backend(backend)
                    with patch.object(gpu.gpu_cardwire, "installed", return_value=installed), \
                            patch.object(gpu.gpu_engine, "set_config_backend", side_effect=set_backend) as route, \
                            patch.object(loaded, "save", wraps=loaded.save) as save:
                        d = daemon.Daemon(loaded)
                    route.assert_called_once_with(expected_backend)
                    save.assert_called_once_with()
                    self.assertEqual((d.cfg["gpu_backend"], d.cfg["gpu_target"]),
                                     (expected_backend, expected_target))
                    self.assertEqual(gpu.gpu_engine.backend(), expected_backend)
                    self.assertEqual(d.shown_notice(), self.MIGRATION_NOTICE)
                    with patch.object(gpu.gpu_cardwire, "installed", return_value=installed), \
                            patch.object(config.Config, "save") as save:
                        restarted = daemon.Daemon(config.Config())
                    save.assert_not_called()
                    self.assertEqual(restarted.shown_notice(), "")

    def test_retired_backend_optimized_migration_uses_existing_cardwire_fallback(self):
        c = config.Config()
        c["gpu_backend"], c["gpu_target"] = "ebpf", gpu.OPTIMIZED
        c.save()
        with patch.object(gpu.gpu_cardwire, "installed", return_value=True):
            d = daemon.Daemon(config.Config())
        self.assertEqual(d.shown_notice(), self.MIGRATION_NOTICE)
        state = {"mode": gpu.STANDARD, "mux": 1, "has_mux": True, "pending_reboot": False}
        with patch.object(gpu, "state", return_value=state), patch.object(gpu, "set_eco") as eco:
            d.reapply(at_boot=True)  # the real boot path: its GPU notice must not hide the migration
        self.assertEqual(d.cfg["gpu_target"], gpu.STANDARD)
        self.assertEqual(config.Config()["gpu_target"], gpu.STANDARD)
        self.assertEqual(config.Config()["gpu_backend"], "cardwire")
        fallback = "Optimized is not available with the cardwire backend. The GPU mode was set to Standard."
        self.assertEqual(d.notice, fallback)
        self.assertEqual(d.shown_notice(), self.MIGRATION_NOTICE + " " + fallback)
        eco.assert_called_once_with(False)
        old = i18n.current
        try:
            i18n.current = "tr"
            translated = i18n.tr_msg(d.shown_notice())
            self.assertEqual(translated, i18n.tr_msg(self.MIGRATION_NOTICE) + " " + i18n.tr_msg(fallback))
            self.assertTrue(translated.startswith(i18n.MESSAGES[self.MIGRATION_NOTICE]["tr"]))
            self.assertNotIn("Optimized is not available", translated)
        finally:
            i18n.current = old

    def test_migration_notice_outlives_self_clearing_notices_until_dismissed(self):
        c = config.Config()
        c["gpu_backend"], c["gpu_target"] = "ebpf", gpu.ECO
        c.save()
        with patch.object(gpu.gpu_cardwire, "installed", return_value=True):
            d = daemon.Daemon(config.Config())
        failed = "cardwire D-Bus request failed: not ready"
        with patch.object(d, "apply_gpu_target", side_effect=lambda t: d.set_notice(failed)):
            d.reapply(at_boot=True)
        self.assertEqual(d.shown_notice(), self.MIGRATION_NOTICE + " " + failed)
        self.assertEqual(d.status()["notice"], self.MIGRATION_NOTICE + " " + failed)
        d.notice = ""  # what a successful retry or a self-clearing notice does
        self.assertEqual(d.status()["notice"], self.MIGRATION_NOTICE)
        d.set_notice("cardwire D-Bus request failed: another")  # a later error does not replace it
        self.assertTrue(d.shown_notice().startswith(self.MIGRATION_NOTICE + " "))
        self.assertEqual(d.handle({"cmd": "clear_notice"}), {})
        self.assertEqual(d.status()["notice"], "")
        with patch.object(d, "apply_gpu_target", side_effect=lambda t: d.set_notice("later")):
            d.reapply(at_boot=True)
        self.assertEqual(d.status()["notice"], "later")  # gone for good once dismissed

    def test_retired_environment_alias_logs_once_at_daemon_start(self):
        c = config.Config()
        c["gpu_backend"], c["gpu_target"] = "firmware", gpu.SMART
        c.save()
        with patch.dict(os.environ, BOREAS_GPU_BACKEND="ebpf"), patch.object(daemon, "log") as log:
            loaded = config.Config()
            self.assertEqual(loaded["gpu_target"], gpu.SMART)
            d = daemon.Daemon(loaded)
            self.assertEqual(gpu.gpu_engine.backend(), "cardwire")
            self.assertTrue(gpu.gpu_engine.selected())
            self.assertEqual(d.cfg["gpu_backend"], "firmware")
        log.assert_called_once_with("BOREAS_GPU_BACKEND=ebpf is retired; using cardwire")

    def test_optimized_target_survives_loading_on_every_backend(self):
        # cardwire has no Optimized, but the loader keeps it: the daemon converts it to
        # Standard with a notice when it applies the saved mode.
        for backend in ("cardwire", "firmware", "ebpf", "invalid"):
            with self.subTest(backend=backend):
                c = config.Config()
                c["gpu_target"], c["gpu_backend"] = gpu.OPTIMIZED, backend
                c.save()
                loaded = config.Config()
                self.assertEqual(loaded["gpu_target"], gpu.OPTIMIZED)
                loaded.save()
                with open(loaded.path) as stream:
                    self.assertEqual(json.load(stream)["gpu_target"], gpu.OPTIMIZED)

    def test_optimized_target_survives_loading_with_any_backend_override(self):
        for backend in ("cardwire", "firmware", "ebpf"):
            for override in ("cardwire", "firmware", "ebpf", "invalid", "", None):
                with self.subTest(backend=backend, override=override), patch.dict(os.environ):
                    if override is None:
                        os.environ.pop("BOREAS_GPU_BACKEND", None)
                    else:
                        os.environ["BOREAS_GPU_BACKEND"] = override
                    c = config.Config()
                    c["gpu_target"], c["gpu_backend"] = gpu.OPTIMIZED, backend
                    c.save()
                    loaded = config.Config()
                    self.assertEqual(loaded["gpu_target"], gpu.OPTIMIZED)
                    self.assertEqual(loaded["gpu_backend"], backend)

    def test_smart_target_requires_cardwire_backend_when_loading(self):
        for backend, target in (("cardwire", gpu.SMART), ("firmware", None), ("ebpf", None), ("invalid", None)):
            with self.subTest(backend=backend):
                c = config.Config()
                c["gpu_target"], c["gpu_backend"] = gpu.SMART, backend
                c.save()
                self.assertEqual(config.Config()["gpu_target"], target)

    def test_smart_target_sanitizing_follows_environment_before_saved_backend(self):
        for override, backend, expected in (("cardwire", "firmware", gpu.SMART),
                                           ("cardwire", "ebpf", gpu.SMART),
                                           ("firmware", "cardwire", None),
                                           ("ebpf", "cardwire", gpu.SMART),
                                           ("invalid", "cardwire", None),
                                           ("", "cardwire", None),
                                           (None, "firmware", None),
                                           (None, "ebpf", None)):
            with self.subTest(override=override, backend=backend), patch.dict(os.environ):
                if override is None:
                    os.environ.pop("BOREAS_GPU_BACKEND", None)
                else:
                    os.environ["BOREAS_GPU_BACKEND"] = override
                c = config.Config()
                c["gpu_target"], c["gpu_backend"] = gpu.SMART, backend
                c.save()
                self.assertEqual(config.Config()["gpu_target"], expected)

    def test_save_syncs_the_folder_after_the_rename(self):
        c = config.Config()
        synced = []
        real = os.fsync
        with patch.object(config.os, "fsync", side_effect=lambda fd: (synced.append(os.fstat(fd).st_mode), real(fd))[1]):
            c.save()
        import stat as st
        self.assertEqual([st.S_ISDIR(m) for m in synced], [False, True])

    def test_modes(self):
        c = config.Config()
        self.assertEqual(c.mode_list(), [2, 0, 1])
        new = c.add_mode(hw.TURBO)
        self.assertEqual(new, 3)
        self.assertEqual(c.mode(3)["base"], hw.TURBO)
        self.assertEqual(c.next_mode(1), 3)
        self.assertEqual(c.next_mode(3), 2)
        c["mode_ac"] = 3
        c.remove_mode(3)
        self.assertEqual(c["mode_ac"], hw.BALANCED)

    def test_persist(self):
        c = config.Config()
        c["charge_limit"] = 60
        c.mode(1)["fans_apply"] = True
        c.save()
        c2 = config.Config()
        self.assertEqual(c2["charge_limit"], 60)
        self.assertTrue(c2.mode(1)["fans_apply"])

    def test_bad_values_are_sanitized_at_load(self):
        c = config.Config()
        c.mode(0).update(cpu_temp=96, cpu_boost="turbo", cpu_governor="ondemand", cpu_temp_floor_w="x", ppt=None)
        c.mode(1).update(cpu_temp="85", power_apply=1)
        c.mode(2).update(cpu_temp=50)
        c.save()
        c2 = config.Config()
        self.assertEqual([c2.mode(i)["cpu_temp"] for i in (0, 1, 2)], [None, None, None])
        self.assertEqual((c2.mode(0)["cpu_boost"], c2.mode(0)["cpu_governor"]), ("default", "default"))
        self.assertEqual((c2.mode(0)["cpu_temp_floor_w"], c2.mode(0)["ppt"]), (None, {}))
        self.assertIs(c2.mode(1)["power_apply"], True)
        # an older config without the floor key loads with the default
        del c2.mode(0)["cpu_temp_floor_w"]
        c2.save()
        self.assertIsNone(config.Config().mode(0)["cpu_temp_floor_w"])


class TestKeyboardProfileConfig(Base):
    def profile(self, **kw):
        return {"name": "Game", "aura": {"mode": "static", "color": [1, 2, 3]},
                "brightness": 2, **kw}

    def clean(self, profiles, bindings=None):
        data = {"kbd_profiles": profiles, "game_profiles": bindings or []}
        config.sanitize_settings(data)
        return data

    def test_unknown_lighting_fields_are_dropped(self):
        extra = {"mode": "static", "color": [1, 2, 3], "speed": "fast", "junk": "x" * 5000}
        data = self.clean({"1": self.profile(aura=dict(extra))})
        self.assertEqual(data["kbd_profiles"]["1"]["aura"], {"mode": "static", "color": [1, 2, 3], "speed": "fast"})
        data = {"aura": dict(extra)}
        config.sanitize_aura(data)
        self.assertEqual(data["aura"], {"mode": "static", "color": [1, 2, 3], "speed": "fast"})
        data = {"aura": {"mode": "keys", "color": [1, 2, 3], "keys": {"esc": [4, 5, 6], "nokey": [1, 1, 1]}, "junk": 1}}
        config.sanitize_aura(data)                             # per-key colors stay, checked as before
        self.assertEqual(data["aura"], {"mode": "keys", "color": [1, 2, 3], "keys": {"esc": [4, 5, 6]}})

    def test_old_config_gets_independent_empty_defaults(self):
        c = config.Config()
        del c.data["kbd_profiles"], c.data["game_profiles"]
        del c.data["kbd_profile_active"]
        c.save()
        loaded = config.Config()
        self.assertEqual(loaded["kbd_profiles"], {})
        self.assertEqual(loaded["game_profiles"], [])
        self.assertIsNone(loaded["kbd_profile_active"])
        a, b = {}, {}
        config.sanitize_settings(a)
        config.sanitize_settings(b)
        a["kbd_profiles"]["1"] = self.profile()
        a["game_profiles"].append({"match": "game", "profile": "1"})
        self.assertEqual(b["kbd_profiles"], {})
        self.assertEqual(b["game_profiles"], [])
        self.assertEqual(config.DEFAULT["kbd_profiles"], {})
        self.assertEqual(config.DEFAULT["game_profiles"], [])

    def test_wrong_container_types_never_raise(self):
        for bad in (None, True, 1, "bad", [], {}):
            with self.subTest(bad=bad):
                data = {"kbd_profiles": bad, "game_profiles": bad}
                config.sanitize_settings(data)
                self.assertEqual(data["kbd_profiles"], {})
                self.assertEqual(data["game_profiles"], [])

    def test_invalid_profile_ids_and_entries_are_dropped(self):
        profiles = {key: self.profile() for key in ("0", "-1", "01", "1.0", "١", "", " 1", 2, None)}
        profiles.update({"1": [], "2": None, "3": self.profile()})
        self.assertEqual(list(self.clean(profiles)["kbd_profiles"]), ["3"])

    def test_profile_names_are_trimmed_and_validated(self):
        for bad in (None, 1, True, [], {}, "", "  ", "x" * 41,
                    "a\nb", "a\tb", "a\u202eb", "a\0b", "a\x7fb", "a\u200bb", "\nDesk", "Desk\t"):
            with self.subTest(name=bad):
                self.assertEqual(self.clean({"1": self.profile(name=bad)})["kbd_profiles"], {})
        data = self.clean({"1": self.profile(name="  " + "x" * 40 + "  ")})
        self.assertEqual(data["kbd_profiles"]["1"]["name"], "x" * 40)

    def test_profile_aura_uses_the_full_aura_validation(self):
        for bad in (None, [], "static", {}, {"mode": "bad", "color": [1, 2, 3]},
                    {"mode": "static", "color": [True, 2, 3]},
                    {"mode": "static", "color": [1, 2, 256]},
                    {"mode": "static", "color": [1, 2, 3], "speed": []},
                    {"mode": "zones", "color": [1, 2, 3], "zones": [[1, 2, 3]]}):
            with self.subTest(aura=bad):
                self.assertEqual(self.clean({"1": self.profile(aura=bad)})["kbd_profiles"], {})
        for mode in ("static", "heatmap", "zones"):
            lighting = {"mode": mode, "color": [1, 2, 3], "zones": [[3, 2, 1]] * aura.ZONE_COUNT}
            self.assertEqual(self.clean({"1": self.profile(aura=lighting)})["kbd_profiles"]["1"]["aura"], lighting)

    def test_profile_brightness_rejects_bool_wrong_type_and_range(self):
        for bad in (True, False, "2", [], {}, -1, 4, 1.5):
            with self.subTest(brightness=bad):
                self.assertEqual(self.clean({"1": self.profile(brightness=bad)})["kbd_profiles"], {})
        for good in (None, 0, 1, 2, 3):
            self.assertEqual(self.clean({"1": self.profile(brightness=good)})["kbd_profiles"]["1"]["brightness"], good)

    def test_bindings_validate_names_refs_and_duplicates(self):
        bad_names = (None, 1, [], {}, "", " ", "UPPER.exe", "game ", " game", "a/b", "a\\b", "a\0b", "x" * 65,
                     "a\nb", "a\tb", "a\u202eb", "a\x7fb", "a\u200bb")
        bindings = [None, [], "bad"] + [{"match": m, "profile": "1"} for m in bad_names]
        # a missing or unknown profile no longer drops the binding: it keeps the entry with profile None
        bindings += [{"match": f"open{i}", "profile": p} for i, p in enumerate((None, [], {}, 1, "2"))]
        bindings += [{"match": "game", "profile": "1"}, {"match": "game", "profile": "1"},
                     {"match": "x" * 64, "profile": "1"}]
        self.assertEqual(self.clean({"1": self.profile()}, bindings)["game_profiles"],
                         [{"match": f"open{i}", "profile": None, "mode": None} for i in range(5)]
                         + [{"match": "game", "profile": "1", "mode": None},
                            {"match": "x" * 64, "profile": "1", "mode": None}])

    def test_profile_and_binding_limits_count_only_valid_entries(self):
        profiles = {"0": self.profile(), **{str(i): self.profile() for i in range(1, 23)}}
        bindings = [{"match": "Missing", "profile": "21"}, {}]
        bindings += [{"match": f"game{i}", "profile": "1"} for i in range(53)]
        data = self.clean(profiles, bindings)
        self.assertEqual(len(data["kbd_profiles"]), config.MAX_KBD_PROFILES)
        self.assertEqual(len(data["game_profiles"]), config.MAX_GAME_PROFILES)
        self.assertEqual(data["game_profiles"][0]["match"], "game0")

    def test_valid_profiles_and_bindings_survive_reload_without_aliasing(self):
        source = self.profile()
        data = self.clean({"1": source}, [{"match": "game.exe", "profile": "1"}])
        source["aura"]["color"][0] = 255
        self.assertEqual(data["kbd_profiles"]["1"]["aura"]["color"], [1, 2, 3])
        c = config.Config()
        c.data.update(data)
        c.save()
        self.assertEqual(config.Config().data, c.data)

    def test_active_profile_accepts_only_existing_sanitized_profile_ids(self):
        for active in (None, True, False, 1, [], {}, "", "01", "2", "3", "1"):
            with self.subTest(active=active):
                data = {"kbd_profiles": {"1": self.profile(), "2": self.profile(aura=None)},
                        "kbd_profile_active": active}
                config.sanitize_settings(data)
                self.assertEqual(data["kbd_profile_active"], "1" if active == "1" else None)

    def test_active_profile_survives_reload_and_dropped_profile_clears_it(self):
        c = config.Config()
        c["kbd_profiles"] = {"1": self.profile()}
        c["kbd_profile_active"] = "1"
        c.save()
        self.assertEqual(config.Config()["kbd_profile_active"], "1")
        c["kbd_profiles"]["1"]["name"] = ""
        c.save()
        self.assertIsNone(config.Config()["kbd_profile_active"])


class TestGames(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        proc = patch.object(games, "PROC", self.tmp.name)
        proc.start()
        self.addCleanup(proc.stop)

    def process(self, pid, comm="game", argv=("/usr/bin/game",), exe=None, uid=1000, environ=None, start=None):
        path = os.path.join(self.tmp.name, str(pid))
        put(path + "/comm", comm)
        put(path + "/status", f"Name:\t{comm}\nUid:\t{uid}\t0\t0\t0")
        with open(path + "/cmdline", "wb") as f:
            f.write(("\0".join(argv) + ("\0" if argv else "")).encode())
        if exe is not None:
            os.symlink(exe, path + "/exe")
        if environ is not None:
            with open(path + "/environ", "wb") as f:
                f.write(environ)
        if start is not None:
            put(path + "/stat", f"{pid} ({comm}) S " + " ".join(["0"] * 18) + f" {start} 0 0")
        return path

    def test_process_names_cover_comm_exe_argv0_and_all_windows_exes(self):
        path = self.process(1, comm="Wine-Preloader", exe="/opt/Wine (deleted)",
                            argv=("/usr/bin/Launcher", r"Z:\Games\Some Game.EXE", "/games/Other.exe", "--flag"))
        self.assertEqual(games.process_names(path), {"wine-preloader", "wine", "launcher", "some game.exe", "other.exe"})

    def test_backslash_argv0_is_a_basename_even_without_exe_suffix(self):
        path = self.process(1, comm="prefix", argv=(r"C:\Games\NativeGame", "other-argument"))
        self.assertEqual(games.process_names(path), {"prefix", "nativegame"})

    def test_missing_and_unreadable_process_files_are_ignored(self):
        self.assertEqual(games.process_names(os.path.join(self.tmp.name, "missing")), set())
        path = self.process(1)
        with patch.object(games.os, "readlink", side_effect=PermissionError()), \
                patch("builtins.open", side_effect=PermissionError()):
            self.assertEqual(games.process_names(path), set())
            self.assertIsNone(games.scan(["game"]))

    def test_scan_matches_truncated_comm_and_exe_and_proton(self):
        long_name = "long-game-title-64.exe"
        self.process(1, comm=long_name[:15], argv=("wrapper",))
        self.process(2, comm="wrapper", exe="/opt/Native", argv=("wrapper",))
        self.process(3, comm="wine-preloader", argv=("wine", r"C:\Games\Windows.EXE"))
        for match in (long_name, "native", "windows.exe", "wrapper"):
            with self.subTest(match=match):
                self.assertEqual(games.scan([match]), match)
        self.assertIsNone(games.scan(["absent"]))

    def test_scan_uses_binding_order_and_enumerates_proc_only_once(self):
        self.process(1, comm="second")
        self.process(2, comm="first")
        self.process("not-a-pid", comm="ignored")
        with patch.object(games.os, "scandir", wraps=os.scandir) as dirs:
            self.assertEqual(games.scan(["first", "second"]), "first")
        dirs.assert_called_once_with(self.tmp.name)
        self.assertIsNone(games.scan(["ignored"]))

    def test_empty_matches_do_not_open_proc(self):
        with patch.object(games.os, "scandir") as dirs:
            self.assertIsNone(games.scan([]))
        dirs.assert_not_called()

    def test_scan_stops_at_time_budget(self):
        self.process(1)
        with patch.object(games.time, "monotonic", side_effect=(0.0, 0.51)), \
                patch.object(games, "_process") as read:
            self.assertIs(games.scan(["game"]), games.INCOMPLETE)
        read.assert_not_called()

    def test_bounded_scan_gives_up_on_a_read_that_never_returns(self):
        # /proc/PID/cmdline is read from the process's own memory and can block for ever
        release, calls = threading.Event(), []

        def stuck(matches):
            calls.append(matches)
            release.wait(5)
            return matches[0]

        bounded = games.Bounded(lambda matches: games.scan(matches), timeout=0.05)
        with patch.object(games, "scan", side_effect=stuck):
            self.assertIs(bounded(["game"]), games.INCOMPLETE)
            self.assertTrue(bounded.stuck)
            started = time.monotonic()
            self.assertIs(bounded(["game"]), games.INCOMPLETE)     # no second worker beside the stuck one
            self.assertLess(time.monotonic() - started, 0.04)
            self.assertEqual(calls, [["game"]])
            release.set()
            bounded._thread.join(5)
            self.assertEqual(bounded(["other"]), "other")           # usable again once the read returned
            self.assertFalse(bounded.stuck)

    def test_bounded_scan_returns_results_and_raises_errors_of_the_scan(self):
        self.process(1)
        self.assertEqual(games.scan_bounded(["game"]), "game")
        self.assertEqual(games.candidates_bounded(), ["game"])
        with patch.object(games, "scan", side_effect=RuntimeError("broken")), self.assertRaises(RuntimeError):
            games.scan_bounded(["game"])

    def test_a_process_entry_that_blocks_does_not_hang_the_caller(self):
        path = self.process(7)
        os.unlink(path + "/cmdline")
        os.mkfifo(path + "/cmdline")                               # open() waits for a writer that never comes
        bounded = games.Bounded(lambda matches: games.scan(matches), timeout=0.2)
        started = time.monotonic()
        self.assertIs(bounded(["game"]), games.INCOMPLETE)
        self.assertLess(time.monotonic() - started, 2)
        with open(path + "/cmdline", "wb"):                        # let the worker go
            pass
        bounded._thread.join(5)

    def test_scan_visits_numeric_pids_newest_first(self):
        for pid in (2, 11, 9, 100):
            self.process(pid, comm=f"game{pid}")
        with patch.object(games, "_process", wraps=games._process) as read:
            self.assertEqual(games.scan(["game100", "game2"]), "game100")
        self.assertEqual([os.path.basename(call.args[0]) for call in read.call_args_list], ["100"])
        with patch.object(games, "_process", wraps=games._process) as read:
            self.assertIsNone(games.scan(["absent"]))
        self.assertEqual([os.path.basename(call.args[0]) for call in read.call_args_list], ["100", "11", "9", "2"])

    def test_incomplete_scan_does_not_return_lower_priority_match(self):
        self.process(1, comm="first")
        self.process(2, comm="second")
        now = [0.0]

        def read(path):
            now[0] = 1.0
            return "second", "", ["second"]

        with patch.object(games.time, "monotonic", side_effect=lambda: now[0]), \
                patch.object(games, "_process", side_effect=read):
            self.assertIs(games.scan(["first", "second"]), games.INCOMPLETE)

    def test_candidates_return_partial_results_on_budget_expiry(self):
        self.process(1, comm="older")
        self.process(2, comm="newest")
        now = [0.0]

        def read(path):
            now[0] = 1.0
            return "newest", "", ["newest"]

        with patch.object(games.time, "monotonic", side_effect=lambda: now[0]), \
                patch.object(games, "_process", side_effect=read):
            self.assertEqual(games.running_candidates(), ["newest"])

    def test_unavailable_proc_is_empty(self):
        with patch.object(games.os, "scandir", side_effect=PermissionError()):
            self.assertIsNone(games.scan(["game"]))
            self.assertEqual(games.running_candidates(), [])

    def test_candidates_use_real_uid_and_prefer_exe_arg_then_symlink_then_comm(self):
        self.process(1, comm="wine", exe="/usr/bin/wine-preloader",
                     argv=("wine", r"Z:\Games\My Game.EXE"))
        self.process(2, comm="truncated", exe="/games/FullNativeName", argv=("wrapper",))
        self.process(3, comm="Fallback", argv=("ignored-argv0",))
        self.process(4, comm="root", uid=0)
        self.process(5, comm="service", uid=999)
        self.process(6, comm="kernel", argv=())
        self.process(7, comm="duplicate", exe="/games/FullNativeName")
        self.assertEqual(games.running_candidates(), ["fallback", "fullnativename", "my game.exe"])

    def test_candidates_ignore_missing_or_malformed_uids(self):
        path = self.process(1)
        for value in ("", "Uid:", "Uid: nope", "Uid: -1", "Uid: " + "9" * 5000):
            with self.subTest(status=value[:30]):
                put(path + "/status", value)
                self.assertEqual(games.running_candidates(), [])
                self.assertIsNone(games.scan(["game"]))
        os.unlink(path + "/status")
        self.assertEqual(games.running_candidates(), [])
        self.assertIsNone(games.scan(["game"]))

    def test_scan_and_candidates_only_include_normal_real_uids(self):
        for pid, uid in enumerate((0, 999, 1000, 59999, 60000, 61184, 65534, 1000000), 1):
            self.process(pid, comm=f"game{uid}", uid=uid)
        for uid in (0, 999, 1000, 59999, 60000, 61184, 65534, 1000000):
            with self.subTest(uid=uid):
                name = f"game{uid}"
                self.assertEqual(games.scan([name]), name if 1000 <= uid <= 59999 else None)
        self.assertEqual(games.running_candidates(), ["game1000", "game59999"])

    def test_scan_and_candidates_skip_unreadable_status(self):
        path = self.process(1)
        real_open = open

        def read(pathname, *args, **kwargs):
            if pathname == path + "/status":
                raise PermissionError("status is not readable")
            return real_open(pathname, *args, **kwargs)

        with patch("builtins.open", side_effect=read):
            self.assertIsNone(games.scan(["game"]))
            self.assertEqual(games.running_candidates(), [])

    def test_candidates_are_sorted_unique_and_capped_at_300(self):
        for i in range(305):
            self.process(i, comm=f"game{i:03}")
        self.process(500, comm="game000")
        self.assertEqual(games.running_candidates(), [f"game{i:03}" for i in range(300)])


class TestAuraZonesAndFollow(Base):
    """Zone colors and the colors that follow the machine (heatmap, GPU mode, battery)."""

    def setUp(self):
        super().setUp()
        open(R + "/dev/hidraw1", "w").close()

    def packets(self):
        """What was sent to the keyboard since the last call (each send starts the fake device file over)."""
        with open(R + "/dev/hidraw1", "rb") as f:
            data = f.read()
        open(R + "/dev/hidraw1", "w").close()
        return [data[i:i + 13] for i in range(0, len(data), 64)]

    def set_aura(self, d, **kw):
        return d.handle({"cmd": "set_aura", "color": [255, 0, 0], **kw})

    def test_zone_message(self):
        self.assertEqual(list(aura.message("static", (1, 2, 3), zone=3))[:7], [0x5D, 0xB3, 3, 0, 1, 2, 3])
        self.assertEqual(aura.message("static", (0, 0, 0), zone=1)[9], 0)   # off, not a random color

    def test_unstored_effect_and_zones_send_no_apply_packet(self):
        self.packets()
        aura.apply("breathe", (1, 2, 3), (4, 5, 6), "slow", keep=False)
        sent = self.packets()
        self.assertEqual([p[:2] for p in sent], [bytes([0x5D, 0xB3]), bytes([0x5D, 0xB5])])
        aura.apply_zones([(1, 1, 1)] * aura.ZONE_COUNT, keep=False)
        sent = self.packets()
        self.assertEqual(len(sent), aura.ZONE_COUNT + 1)
        self.assertNotIn(bytes([0x5D, 0xB4]), [p[:2] for p in sent])
        aura.apply("static", (1, 2, 3))
        self.assertEqual(self.packets()[-1][:2], bytes([0x5D, 0xB4]))    # a user's own choice is stored

    def test_zone_colors_are_written_left_to_right_and_stored(self):
        aura.apply_zones([(255, 0, 0), (0, 255, 0), (0, 0, 255), (9, 9, 9)])
        p = self.packets()
        self.assertEqual([(x[2], tuple(x[4:7])) for x in p[:4]],
                         [(1, (255, 0, 0)), (2, (0, 255, 0)), (3, (0, 0, 255)), (4, (9, 9, 9))])
        self.assertEqual([x[1] for x in p[4:]], [0xB5, 0xB4])
        with self.assertRaises(ValueError):
            aura.apply_zones([(1, 1, 1)])

    def test_effects_follow_the_kind_of_keyboard(self):
        # the answer of a G713PV with a per-key keyboard, as read from the machine
        answer = bytes.fromhex("5d0520310020030100032305020246031501")
        self.assertEqual(aura.kind_of(answer), "perkey")
        self.assertEqual(aura.kind_of(answer[:9] + b"\x02" + answer[10:]), "zones")
        self.assertEqual(aura.kind_of(answer[:9] + b"\x04" + answer[10:]), "single")
        self.assertIsNone(aura.kind_of(answer[:9] + b"\x7f" + answer[10:]))
        self.assertIsNone(aura.kind_of(b"\x5d\x00\x00"))
        self.assertIsNone(aura.kind_of(bytes(64)))             # no answer: the buffer came back empty
        perkey, zones, single = (aura.modes_for(k) for k in ("perkey", "zones", "single"))
        for m in aura.PER_KEY_MODES:
            self.assertIn(m, perkey)
            self.assertNotIn(m, zones)
            self.assertNotIn(m, aura.modes_for(None))
        self.assertEqual(zones[:2], ["static", "zones"])
        self.assertNotIn("zones", perkey)
        self.assertNotIn("rainbow", single)
        self.assertEqual(aura.modes_for(None)[:5], ["static", "breathe", "cycle", "rainbow", "strobe"])
        for kind in ("perkey", "zones", "single", None):
            self.assertEqual(aura.modes_for(kind)[-len(aura.FOLLOW_MODES):], list(aura.FOLLOW_MODES))
            self.assertLessEqual(set(aura.modes_for(kind)), set(aura.ALL_MODES))

    def test_keyboard_is_asked_once_and_never_through_a_plain_file(self):
        self.assertIsNone(aura.probe())                         # the fake device is a file: nothing is sent
        self.assertEqual(self.packets(), [])
        d = TestDaemon.make(self)
        asked = []
        with patch.object(aura, "probe", side_effect=lambda: asked.append(1) or "perkey"):
            self.assertIn("star", d.status()["aura_modes"])
            self.assertIn("star", d.status()["aura_modes"])
        self.assertEqual(len(asked), 1)
        d = TestDaemon.make(self)
        with patch.object(aura, "probe", side_effect=lambda: asked.append(1)):
            self.assertNotIn("star", d.status()["aura_modes"])
            d.status()
        self.assertEqual(len(asked), 2)                         # no answer is not asked again either

    def tuf_only(self):
        """A TUF laptop: no Aura USB device, the firmware path instead."""
        import shutil
        shutil.rmtree(R + "/sys/class/hidraw")
        put(R + aura.TUF_RGB, "")

    def test_tuf_keyboard_is_colored_through_the_firmware(self):
        self.assertFalse(aura.tuf_available())
        self.assertEqual(aura.tuf_line("breathe", (1, 2, 3), "fast"), "1 1 1 2 3 2")
        self.assertEqual(aura.tuf_line("strobe", (255, 0, 0), keep=False), "0 10 255 0 0 1")
        self.assertEqual(aura.modes_for(aura.TUF), ["static", "breathe", "cycle", "strobe", aura.AMBIENT,
                                                   *aura.FOLLOW_MODES])
        self.tuf_only()
        self.assertIsNone(aura.find_device())
        self.assertTrue(aura.available())
        aura.apply("static", (255, 128, 0), speed="slow")
        self.assertEqual(hw.read(aura.TUF_RGB), "1 0 255 128 0 0")
        aura.show((0, 140, 255))                                # a follow color is not stored
        self.assertEqual(hw.read(aura.TUF_RGB), "0 0 0 140 255 1")
        with self.assertRaises(ValueError):
            aura.apply("rainbow", (1, 2, 3))
        with self.assertRaises(ValueError):
            aura.apply_zones([(1, 2, 3)] * aura.ZONE_COUNT)
        self.assertEqual(hw.read(aura.TUF_RGB), "0 0 0 140 255 1")
        aura.apply("breathe", (9, 8, 7), speed="fast", keep=False)   # a game profile is not stored either
        self.assertEqual(hw.read(aura.TUF_RGB), "0 1 9 8 7 2")

    def test_tuf_keyboard_in_the_service(self):
        self.assertFalse(TestDaemon.make(self).status()["aura_one_color"])
        self.tuf_only()
        d = TestDaemon.make(self)
        s = d.status()
        self.assertTrue(s["aura_device"])
        self.assertTrue(s["aura_one_color"])
        self.assertEqual(s["aura_modes"], aura.modes_for(aura.TUF))
        self.set_aura(d, mode="breathe", color=[10, 20, 30])
        self.assertEqual(hw.read(aura.TUF_RGB), "1 1 10 20 30 1")
        self.assertEqual(self.packets(), [])                    # nothing went to a USB device

    def test_usb_keyboard_wins_over_the_firmware_path(self):
        put(R + aura.TUF_RGB, "")
        aura.apply("static", (1, 2, 3))
        self.assertEqual(hw.read(aura.TUF_RGB), "")
        self.assertNotEqual(self.packets(), [])
        self.assertNotEqual(TestDaemon.make(self).aura_kind(), aura.TUF)

    def test_per_key_effect_numbers(self):
        self.assertEqual([aura.message(m, (1, 2, 3))[3] for m in ("star", "rain", "highlight", "laser", "ripple",
                                                                 "comet", "flash")], [4, 5, 6, 7, 8, 11, 12])
        d = TestDaemon.make(self)
        self.set_aura(d, mode="star")
        self.assertEqual(self.packets()[0][3], 4)

    def test_color_scales(self):
        self.assertEqual(aura.scale(aura.HEAT_STOPS, 10), aura.BLUE)
        self.assertEqual(aura.scale(aura.HEAT_STOPS, 60), aura.GREEN)
        self.assertEqual(aura.scale(aura.HEAT_STOPS, 82.5), (255, 85, 0))     # halfway from amber to red
        self.assertEqual(aura.scale(aura.HEAT_STOPS, 104), aura.RED)
        self.assertEqual(aura.scale(aura.BATTERY_STOPS, 5), aura.RED)
        self.assertEqual(aura.scale(aura.BATTERY_STOPS, 100), aura.GREEN)
        self.assertEqual(aura.follow_color("gpu", None, None, "eco"), aura.GREEN)
        self.assertEqual(aura.follow_color("gpu", None, None, "ultimate"), aura.RED)
        self.assertEqual(aura.follow_color("gpu", None, None, "unknown"), aura.GPU_COLOR_OTHER)
        self.assertIsNone(aura.follow_color("heatmap", None, None, None))

    def test_smart_gpu_follow_color_is_distinct(self):
        color = aura.follow_color("gpu", None, None, gpu.SMART)
        self.assertEqual(color, (180, 80, 255))
        self.assertNotIn(color, [aura.GPU_COLORS[m] for m in (gpu.ECO, gpu.STANDARD, gpu.OPTIMIZED, gpu.ULTIMATE)])

    def test_set_zones_through_the_service(self):
        d = TestDaemon.make(self)
        zones = [[255, 0, 0], [0, 255, 0], [0, 0, 255], [255, 255, 255]]
        self.set_aura(d, mode="zones", zones=zones)
        self.assertEqual(d.cfg["aura"]["zones"], zones)
        self.assertEqual([x[2] for x in self.packets()[:4]], [1, 2, 3, 4])
        for bad in (None, zones[:3], [[1, 2]] * 4, "red"):
            with self.assertRaises(ValueError, msg=bad):
                self.set_aura(d, mode="zones", zones=bad)
        self.assertEqual(d.cfg["aura"]["zones"], zones)   # a refused request changes nothing
        with self.assertRaises(ValueError):
            self.set_aura(d, mode="disco")

    def test_heatmap_writes_only_when_the_color_moved(self):
        d = TestDaemon.make(self)
        put(R + "/sys/class/hwmon/hwmon5/temp1_input", 60000)
        self.set_aura(d, mode="heatmap")
        p = self.packets()
        self.assertEqual(tuple(p[0][4:7]), aura.GREEN)
        self.assertEqual([x[1] for x in p], [0xB3, 0xB5])     # shown, not stored in the keyboard
        d.follow_aura()
        d.follow_aura()
        self.assertEqual(self.packets(), [])                    # same temperature: nothing written
        put(R + "/sys/class/hwmon/hwmon5/temp1_input", 60400)
        d.follow_aura()
        self.assertEqual(self.packets(), [])                    # a change too small to see
        put(R + "/sys/class/hwmon/hwmon5/temp1_input", 90000)
        d.follow_aura()
        self.assertEqual(tuple(self.packets()[0][4:7]), (255, 0, 0))

    def test_battery_and_gpu_modes(self):
        d = TestDaemon.make(self)
        self.set_aura(d, mode="battery")                        # the tree's battery is at 76 %
        self.assertEqual(tuple(self.packets()[0][4:7]), aura.scale(aura.BATTERY_STOPS, 76))
        self.set_aura(d, mode="gpu")
        self.assertEqual(tuple(self.packets()[0][4:7]), aura.BLUE)              # the tree is in Standard

    def test_follow_mode_is_put_back_by_reapply_and_left_by_a_plain_effect(self):
        d = TestDaemon.make(self)
        self.set_aura(d, mode="heatmap")
        self.packets()
        d.apply_extras()                                        # after sleep the keyboard forgot the color
        self.assertEqual([x[1] for x in self.packets()], [0xB3, 0xB5])
        self.set_aura(d, mode="static")
        self.packets()
        put(R + "/sys/class/hwmon/hwmon5/temp1_input", 95000)
        d.follow_aura()
        self.assertEqual(self.packets(), [])

    def test_missing_keyboard_does_not_stop_the_tick(self):
        d = TestDaemon.make(self)
        self.set_aura(d, mode="heatmap")
        os.remove(R + "/dev/hidraw1")
        put(R + "/sys/class/hwmon/hwmon5/temp1_input", 95000)
        d.tick()
        d.tick()
        self.assertTrue(d.aura_follow_error)

    def test_stored_zones_and_follow_modes_survive_a_reload(self):
        c = config.Config()
        c["aura"] = {"mode": "zones", "color": [1, 2, 3], "color2": None, "speed": "normal",
                     "zones": [[1, 2, 3]] * 4}
        c.save()
        self.assertEqual(config.Config()["aura"]["mode"], "zones")
        for broken in ({"mode": "zones", "color": [1, 2, 3]},
                       {"mode": "zones", "color": [1, 2, 3], "zones": [[1, 2, 3]] * 5},
                       {"mode": "static", "color": [1, 2, 3], "zones": "x"}):
            data = {"aura": broken}
            config.sanitize_aura(data)
            self.assertIsNone(data["aura"], broken)
        ok = {"aura": {"mode": "heatmap", "color": [1, 2, 3]}}
        config.sanitize_aura(ok)
        self.assertIsNotNone(ok["aura"])


class TestDaemon(Base):
    def test_update_mode_rejects_bad_battery_limits_atomically(self):
        d = self.make()
        for bad in ([], True, "35", {"ppt": []}, {"nv": None}, {"ppt": {"unknown": 35}},
                    {"ppt": {"ppt_pl1_spl": True}}, {"ppt": {"ppt_pl1_spl": "35"}},
                    {"nv": {"nv_dynamic_boost": 10.0}}, {"nv": {"ppt_pl1_spl": 35}},
                    {"ppt": {"ppt_pl1_spl": 35}, "extra": {}},
                    {"ppt": {"ppt_pl1_spl": 35, "../../etc/victim": 0}}):
            with self.subTest(bad=bad), patch.object(d, "apply_mode") as apply:
                with self.assertRaisesRegex(ValueError, "^Invalid value for battery$"):
                    d.handle({"cmd": "update_mode", "mode": 0, "data": {"power_apply": True, "battery": bad}})
                self.assertIsNone(d.cfg.mode(0)["battery"])
                self.assertFalse(d.cfg.mode(0)["power_apply"])
                apply.assert_not_called()

    CURVE = [30, 40, 50, 60, 70, 80, 90, 100, 10, 20, 30, 40, 50, 60, 70, 80]

    def _edit(self, d, **data):
        return d.handle({"cmd": "update_mode", "mode": d.cfg["mode"], "data": data})

    def test_apply_again_after_a_refused_profile_write_writes_the_mode(self):
        d = self.make()
        edit = {"fans_apply": True, "fan_cpu": self.CURVE}
        with patch.object(daemon.hw, "set_profile", side_effect=OSError(errno.EBUSY, "busy")), \
                patch.object(daemon.fans, "write_curve") as write:
            for _ in range(2):  # the second one has nothing new to store, and still must not answer "saved"
                with self.assertRaises(OSError):
                    self._edit(d, **edit)
            write.assert_not_called()
        with patch.object(daemon.fans, "write_curve") as write:
            self.assertNotIn("error", self._edit(d, **edit))
            write.assert_called_once_with("cpu", self.CURVE)
        with patch.object(d, "apply_mode") as apply:
            self._edit(d, **edit)  # complete now: an Apply without a change leaves the profile alone
            apply.assert_not_called()

    def test_apply_names_a_refused_write_and_the_next_one_retries(self):
        d = self.make()
        edit = {"fans_apply": True, "fan_cpu": self.CURVE}
        with patch.object(daemon.fans, "write_curve", side_effect=OSError(5, "Input/output error")):
            for _ in range(2):
                self.assertIn("Could not write the cpu fan curve", self._edit(d, **edit)["error"])
        self.assertEqual(d.cfg.mode(d.cfg["mode"])["fan_cpu"], self.CURVE)  # stored all the same
        with patch.object(daemon.fans, "write_curve") as write:
            self.assertNotIn("error", self._edit(d, **edit))
            write.assert_called_once_with("cpu", self.CURVE)

    def test_a_refused_power_limit_is_named_too(self):
        d = self.make()
        edit = {"power_apply": True, "ppt": {"ppt_pl1_spl": 60}}
        with patch.object(daemon.hw, "set_attr", side_effect=OSError(5, "Input/output error")):
            self.assertIn("Could not write ppt_pl1_spl", self._edit(d, **edit)["error"])
        self.assertNotIn("error", self._edit(d, **edit))
        self.assertEqual(get(f"{ARM}/ppt_pl1_spl/current_value"), "60")

    def test_a_part_that_is_always_refused_does_not_reset_the_profile_on_other_edits(self):
        d = self.make()
        with patch.object(daemon.fans, "write_curve", side_effect=OSError(5, "Input/output error")):
            self._edit(d, fans_apply=True, fan_cpu=self.CURVE)
            with patch.object(d, "apply_mode") as apply:
                r = self._edit(d, cpu_boost="disabled", fans_apply=True, fan_cpu=self.CURVE)
                apply.assert_not_called()
            self.assertIn("fan curve", r["error"])  # and the page still does not say "saved"

    def test_a_refused_switch_says_nothing_about_the_running_mode(self):
        d = self.make()
        other = hw.TURBO if d.cfg["mode"] != hw.TURBO else hw.SILENT
        with patch.object(daemon.hw, "set_profile", side_effect=OSError(errno.EBUSY, "busy")), \
                self.assertRaises(OSError):
            d.apply_mode(other)
        self.assertEqual(d.apply_errors, {})

    def test_a_refused_temperature_target_is_named(self):
        d = self.make()
        with patch.object(d.cpu, "start", lambda *a, **k: setattr(d.cpu, "error", "x")):
            self.assertEqual(self._edit(d, cpu_temp=80)["error"], "Could not apply the CPU temperature limit: x")

    def test_a_refused_profile_is_not_blamed_on_the_mode_fn_f5_switched_to(self):
        d = self.make()
        d.apply_mode(hw.BALANCED)
        with patch.object(daemon.hw, "set_profile", side_effect=OSError(errno.EBUSY, "busy")), \
                self.assertRaises(OSError):
            self._edit(d, fans_apply=True, fan_cpu=self.CURVE)
        self.assertEqual(list(d.apply_errors), ["profile"])
        put(R + hw.PLATFORM_PROFILE, "performance")
        d.last_ac = hw.ac_online()
        d.tick()
        self.assertEqual(d.cfg["mode"], hw.TURBO)
        self.assertNotIn("error", self._edit(d, cpu_boost="disabled"))

    def test_a_limit_the_periodic_check_wrote_is_no_longer_refused(self):
        d = self.make()
        d.apply_mode(d.cfg["mode"])
        fields = {"power_apply": True, "ppt": {"ppt_pl1_spl": 60}}
        with patch.object(hw, "set_attr", side_effect=OSError(errno.EBUSY, "busy")):
            self.assertIn("ppt_pl1_spl", self._edit(d, **fields)["error"])
        self.assertGreater(d.reapply_limits(), 0)
        self.assertNotIn("error", self._edit(d, cpu_boost="disabled", **fields))

    def test_a_refused_switch_keeps_the_temperature_error_of_the_running_mode(self):
        d = self.make()
        d.apply_mode(hw.BALANCED)
        with patch.object(daemon.thermal.Controller, "attributes", staticmethod(lambda: {})):
            error = self._edit(d, cpu_temp=80)["error"]
            self.assertIn("temperature", error)
            with patch.object(daemon.hw, "set_profile", side_effect=OSError(errno.EBUSY, "busy")), \
                    self.assertRaises(OSError):
                d.set_mode(hw.TURBO)
            self.assertEqual(self._edit(d, cpu_boost="disabled", cpu_temp=80).get("error"), error)

    def test_a_curve_read_does_not_hide_a_refused_profile(self):
        d = self.make()
        with patch.object(daemon.hw, "set_profile", side_effect=OSError(errno.EBUSY, "busy")), \
                self.assertRaises(OSError):
            self._edit(d, fans_apply=True, fan_cpu=self.CURVE)
        d.apply_mode(d.cfg["mode"], write_profile=False)
        with patch.object(d, "apply_mode") as apply:
            self._edit(d, name="Renamed")
            apply.assert_not_called()
            self._edit(d, fans_apply=True, fan_cpu=self.CURVE)
            apply.assert_called_once()

    def test_update_only_battery_limits_on_ac_saves_without_applying(self):
        d = self.make()
        battery = {"ppt": {"ppt_pl1_spl": 35}, "nv": {}}
        with patch.object(d, "apply_mode", wraps=d.apply_mode) as apply, patch.object(hw, "set_profile") as profile:
            d.handle({"cmd": "update_mode", "mode": d.cfg["mode"], "data": {"battery": battery}})
            apply.assert_not_called()
            profile.assert_not_called()
        self.assertEqual(config.Config().mode(d.cfg["mode"])["battery"], battery)

    def test_update_only_battery_limits_on_battery_applies(self):
        d = self.make()
        mode = d.cfg["mode"]
        d.cfg["mode_battery"] = mode
        d.cfg.mode(mode).update(power_apply=True, ppt={"ppt_pl1_spl": 80})
        put(R + "/sys/class/power_supply/ADP0/online", 0)
        d.tick()
        with patch.object(d, "apply_mode", wraps=d.apply_mode) as apply, \
                patch.object(hw, "set_profile", wraps=hw.set_profile) as profile:
            d.handle({"cmd": "update_mode", "mode": mode,
                      "data": {"battery": {"ppt": {"ppt_pl1_spl": 35}}}})
            apply.assert_called_once_with(mode)
            profile.assert_called_once()
        self.assertEqual(hw.get_attr("ppt_pl1_spl").current, 35)

    def test_update_battery_and_boost_on_ac_matches_boost_only(self):
        d = self.make()
        mode = d.cfg["mode"]
        battery = {"ppt": {"ppt_pl1_spl": 35}, "nv": {}}
        for data in ({"cpu_boost": "disabled"}, {"battery": battery, "cpu_boost": "disabled"}):
            with self.subTest(data=data):
                d.cfg.mode(mode)["cpu_boost"] = "default"
                with patch.object(d, "apply_mode", wraps=d.apply_mode) as apply, \
                        patch.object(hw, "set_profile") as profile, \
                        patch.object(hw, "cpu_boost_supported", return_value=True), \
                        patch.object(hw, "set_cpu_boost") as boost, \
                        patch.object(d, "apply_cpu_policy", wraps=d.apply_cpu_policy) as policy:
                    d.handle({"cmd": "update_mode", "mode": mode, "data": data})
                    apply.assert_not_called()
                    profile.assert_not_called()
                    policy.assert_called_once_with(d.cfg.mode(mode))
                    boost.assert_called_once_with("disabled", d.cfg.mode(mode)["base"])
        saved = config.Config().mode(mode)
        self.assertEqual(saved["battery"], battery)
        self.assertEqual(saved["cpu_boost"], "disabled")

    def test_update_battery_and_boost_on_battery_applies_mode(self):
        d = self.make()
        mode = d.cfg["mode"]
        d.cfg["mode_battery"] = mode
        d.cfg.mode(mode).update(power_apply=True, ppt={"ppt_pl1_spl": 80})
        put(R + "/sys/class/power_supply/ADP0/online", 0)
        d.tick()
        with patch.object(d, "apply_mode", wraps=d.apply_mode) as apply, \
                patch.object(hw, "set_profile", wraps=hw.set_profile) as profile:
            d.handle({"cmd": "update_mode", "mode": mode,
                      "data": {"battery": {"ppt": {"ppt_pl1_spl": 35}}, "cpu_boost": "disabled"}})
            apply.assert_called_once_with(mode)
            profile.assert_called_once()
        self.assertEqual(hw.get_attr("ppt_pl1_spl").current, 35)
        self.assertEqual(d.cfg.mode(mode)["cpu_boost"], "disabled")

    def make(self):
        return daemon.Daemon(config.Config())

    def test_governor_only_update_holds_cpu_lock(self):
        d = self.make()
        held = []
        with patch.object(hw, "cpu_governor_choices", return_value=["default", "performance"]), \
                patch.object(hw, "set_cpu_governor",
                             side_effect=lambda value: held.append((d.lock._is_owned(), d.cpu_lock._is_owned()))):
            d.handle({"cmd": "update_mode", "mode": d.cfg["mode"],
                      "data": {"cpu_governor": "performance"}})
        self.assertEqual(held, [(True, True)])

    def test_boot_profile_failure_keeps_independent_controls(self):
        d = self.make()
        d.cfg["charge_limit"] = 60
        d.cfg["overdrive"] = None
        put(R + hw.PLATFORM_PROFILE, "low-power")
        d.cfg.mode(hw.BALANCED).update(power_apply=True, ppt={"ppt_pl1_spl": 100})
        error = OSError(errno.EOPNOTSUPP, "Operation not supported")
        with patch.object(hw, "set_profile", side_effect=error), \
                patch.object(fans, "write_curve") as curve, \
                patch.object(hw, "set_attr") as attr, \
                patch.object(d, "apply_gpu_target") as target:
            d.reapply(at_boot=True)
        self.assertEqual(get(R + "/sys/class/power_supply/BAT0/charge_control_end_threshold"), "60")
        target.assert_called_once_with(d.cfg["gpu_target"])
        curve.assert_not_called()
        attr.assert_not_called()
        self.assertFalse(d.custom_power)
        self.assertIn("startup performance mode", d.notice)
        self.assertIn("Operation not supported", d.notice)
        self.assertEqual(d.status()["profile"], "low-power")
        self.assertTrue(d.source_mode_pending)
        self.assertEqual(d.last_profile, "low-power")
        # The independent command path remains usable after the failed reapply.
        d.handle({"cmd": "set_charge_limit", "value": 70})
        self.assertEqual(d.status()["battery"]["limit"], 70)

    def test_failed_mode_change_keeps_the_running_mode_whole(self):
        d = self.make()
        d.cfg.mode(hw.BALANCED)["cpu_temp"] = 85
        d.apply_mode(hw.BALANCED)
        self.assertEqual(d.cpu.target, 85)
        error = OSError(errno.EOPNOTSUPP, "Operation not supported")
        with patch.object(hw, "set_profile", side_effect=error):
            with self.assertRaises(OSError):
                d.handle({"cmd": "set_mode", "mode": hw.TURBO})
        self.assertEqual(d.cfg["mode"], hw.BALANCED)
        self.assertEqual(d.cfg[d.source_key()], hw.BALANCED)  # a later save does not store Turbo
        self.assertEqual(d.cpu.target, 85)                    # the temperature target is still held
        self.assertEqual(d.status()["cpu_temp"]["state"], "active")

    def test_resume_retries_profile_but_explicit_mode_failure_is_reported(self):
        d = self.make()
        d.cfg["gpu_target"] = gpu.OPTIMIZED
        error = OSError(errno.EOPNOTSUPP, "Operation not supported")
        with patch.object(hw, "set_profile", side_effect=error), \
                patch.object(d, "apply_gpu_target") as target:
            d.reapply()  # resume retries the refused profile and still applies Optimized
            with self.assertRaises(OSError):
                d.handle({"cmd": "set_mode", "mode": hw.TURBO})
        target.assert_called_once_with(gpu.OPTIMIZED)
        self.assertEqual(get(R + hw.PLATFORM_PROFILE), "balanced")

    def test_boot_profile_retry_clears_startup_notice(self):
        d = self.make()
        d.cfg['mode_ac'] = hw.TURBO
        error = OSError(errno.EBUSY, 'Device or resource busy')
        with patch.object(hw, 'set_profile', side_effect=error):
            d.reapply(at_boot=True)
        self.assertTrue(d.source_mode_pending)
        self.assertTrue(d.notice.startswith('Could not apply the startup performance mode'))
        self.assertEqual(hw.get_profile(), 'balanced')
        for _ in range(daemon.ECO_RETRY_TICKS):
            d.tick()
        self.assertEqual(hw.get_profile(), 'performance')
        self.assertEqual(d.cfg['mode'], hw.TURBO)
        self.assertFalse(d.source_mode_pending)
        self.assertEqual(d.notice, '')

    def test_reading_a_factory_curve_keeps_the_pending_switch_and_the_notice(self):
        # the fan page reads the firmware curve 400 ms after the window connects; that re-applies
        # the running mode with write_profile=False, which is not the refused mode landing
        d = self.make()
        d.cfg['mode_ac'] = hw.TURBO
        with patch.object(hw, 'set_profile', side_effect=OSError(errno.EBUSY, 'busy')):
            d.reapply(at_boot=True)
        notice = d.notice
        self.assertTrue(notice.startswith('Could not apply the startup performance mode'))
        d.apply_mode(d.cfg['mode'], write_profile=False)
        self.assertTrue(d.source_mode_pending)
        self.assertEqual(d.notice, notice)
        for _ in range(daemon.ECO_RETRY_TICKS):
            d.tick()
        self.assertEqual(hw.get_profile(), 'performance')
        self.assertEqual(d.notice, '')

    def test_chosen_mode_clears_the_startup_notice(self):
        d = self.make()
        error = OSError(errno.EBUSY, 'Device or resource busy')
        with patch.object(hw, 'set_profile', side_effect=error):
            d.reapply(at_boot=True)
        self.assertTrue(d.notice.startswith('Could not apply the startup performance mode'))
        d.set_mode(hw.SILENT)
        self.assertEqual(hw.get_profile(), 'quiet')
        self.assertEqual(d.notice, '')

    def test_apply_turbo_with_fans_and_power(self):
        d = self.make()
        m = d.cfg.mode(hw.TURBO)
        m.update(fans_apply=True, fan_cpu=fans.DEFAULTS[1]["cpu"], fan_gpu=fans.DEFAULTS[1]["gpu"],
                 power_apply=True, ppt={"ppt_pl1_spl": 100}, nv={"nv_dynamic_boost": 20})
        d.set_mode(hw.TURBO)
        self.assertEqual(get(R + hw.PLATFORM_PROFILE), "performance")
        self.assertEqual(get(R + "/sys/class/hwmon/hwmon9/pwm2_enable"), "1")
        self.assertEqual(get(f"{ARM}/ppt_pl1_spl/current_value"), "100")
        self.assertEqual(get(f"{ARM}/nv_dynamic_boost/current_value"), "20")
        self.assertTrue(d.custom_power)
        self.assertEqual(config.Config()["mode_ac"], hw.TURBO)

    def test_gpu_temp_target_does_not_wait_for_the_power_switch(self):
        d = self.make()
        m = d.cfg.mode(hw.TURBO)
        m.update(power_apply=False, ppt={"ppt_pl1_spl": 100}, nv={"nv_dynamic_boost": 20, "nv_temp_target": 80})
        spl, boost = get(f"{ARM}/ppt_pl1_spl/current_value"), get(f"{ARM}/nv_dynamic_boost/current_value")
        d.set_mode(hw.TURBO)
        self.assertEqual(get(f"{ARM}/nv_temp_target/current_value"), "80")
        self.assertEqual(get(f"{ARM}/ppt_pl1_spl/current_value"), spl)  # the limits stay with the switch
        self.assertEqual(get(f"{ARM}/nv_dynamic_boost/current_value"), boost)
        self.assertFalse(d.custom_power)

    def test_mode_without_fans_disables_curve(self):
        d = self.make()
        put(R + "/sys/class/hwmon/hwmon9/pwm1_enable", 1)
        d.set_mode(hw.SILENT)
        self.assertEqual(get(R + hw.PLATFORM_PROFILE), "quiet")
        self.assertEqual(get(R + "/sys/class/hwmon/hwmon9/pwm1_enable"), "2")

    def test_external_profile_change(self):
        d = self.make()
        put(R + hw.PLATFORM_PROFILE, "performance")  # Fn+F5
        d.tick()
        self.assertEqual(d.cfg["mode"], hw.TURBO)
        self.assertEqual(d.cfg["mode_ac"], hw.TURBO)

    def test_custom_mode_survives_same_base(self):
        d = self.make()
        new = d.cfg.add_mode(hw.TURBO)
        d.set_mode(new)
        put(R + hw.PLATFORM_PROFILE, "performance")
        d.tick()
        self.assertEqual(d.cfg["mode"], new)

    def test_unplug_switches_mode(self):
        d = self.make()
        d.cfg["mode_battery"] = hw.SILENT
        put(R + "/sys/class/power_supply/ADP0/online", 0)
        d.tick()
        self.assertEqual(get(R + hw.PLATFORM_PROFILE), "quiet")
        self.assertEqual(d.cfg["mode"], hw.SILENT)

    def test_charger_bounce_ignored(self):
        # wait until the power source settles; do nothing if it switched back
        d = self.make()
        d.cfg["mode_battery"] = hw.SILENT
        put(R + "/sys/class/power_supply/ADP0/online", 0)
        daemon.time.sleep = lambda s: put(R + "/sys/class/power_supply/ADP0/online", 1)
        d.tick()
        self.assertEqual(get(R + hw.PLATFORM_PROFILE), "balanced")
        self.assertEqual(d.cfg["mode"], hw.BALANCED)

    def test_power_forces_fans_on_fan_required_model(self):
        # on the G713P and similar models the power limits need a custom fan curve
        d = self.make()
        d.cfg.mode(hw.TURBO).update(power_apply=True, ppt={"ppt_pl1_spl": 100})
        d.set_mode(hw.TURBO)
        self.assertEqual(get(R + "/sys/class/hwmon/hwmon9/pwm1_enable"), "1")
        self.assertEqual(get(f"{ARM}/ppt_pl1_spl/current_value"), "100")

        put(R + hw.DMI_PRODUCT, "ROG Zephyrus G14 GA401QM")
        put(R + "/sys/class/hwmon/hwmon9/pwm1_enable", 2)
        d.set_mode(hw.TURBO)
        self.assertEqual(get(R + "/sys/class/hwmon/hwmon9/pwm1_enable"), "2")

    def test_profile_always_written_without_toggle(self):
        # the profile is written every time (the firmware resets the power limits)
        d = self.make()
        d.cfg.mode(hw.TURBO).update(power_apply=True, ppt={"ppt_pl1_spl": 100})
        d.set_mode(hw.TURBO)
        new = d.cfg.add_mode(hw.TURBO)
        d.cfg.mode(new)["power_apply"] = False
        calls = []
        orig = hw.set_profile
        hw.set_profile = lambda v: (calls.append(v), orig(v))
        try:
            d.set_mode(new)
        finally:
            hw.set_profile = orig
        self.assertEqual(calls, ["performance"])
        self.assertFalse(d.custom_power)

    def test_reapply_extras(self):
        d = self.make()
        d.cfg["charge_limit"] = 60
        d.cfg["kbd_brightness"] = 1
        d.cfg["overdrive"] = 0
        d.reapply()
        self.assertEqual(get(R + "/sys/class/power_supply/BAT0/charge_control_end_threshold"), "60")
        self.assertEqual(get(R + hw.KBD_LED + "/brightness"), "1")
        self.assertEqual(get(f"{ARM}/panel_overdrive/current_value"), "0")

    def test_update_mode_rejects_unknown_power_attribute_names(self):
        # the name becomes part of a path root writes to: only the known limits are accepted
        victim = R + "/etc/victim"
        put(victim, "IMPORTANT")
        d = self.make()
        for key, name in (("ppt", "../../../../etc/victim"), ("nv", "../../../../etc/victim"),
                          ("ppt", "dgpu_disable"), ("nv", "ppt_pl1_spl")):
            with self.assertRaisesRegex(ValueError, key):
                d.handle({"cmd": "update_mode", "mode": 0, "data": {"power_apply": True, key: {name: 0}}})
        self.assertEqual(get(victim), "IMPORTANT")
        self.assertEqual(d.cfg.mode(0)["ppt"].get("../../../../etc/victim"), None)
        d.handle({"cmd": "update_mode", "mode": 0, "data": {"ppt": {"ppt_pl1_spl": 60}, "nv": {"nv_temp_target": 80}}})
        self.assertEqual(d.cfg.mode(0)["ppt"], {"ppt_pl1_spl": 60})

    def test_stored_unknown_power_attribute_names_are_dropped(self):
        entry = config.sanitize_mode({"base": 0, "ppt": {"../../../../etc/victim": 0, "ppt_pl1_spl": 60},
                                      "nv": {"x/y": 1, "nv_dynamic_boost": 10}})
        self.assertEqual(entry["ppt"], {"ppt_pl1_spl": 60})
        self.assertEqual(entry["nv"], {"nv_dynamic_boost": 10})

    def test_attr_names_cannot_leave_the_attribute_folders(self):
        victim = R + "/etc/victim"
        put(victim, "IMPORTANT")
        for name in ("../../../../etc/victim", "a/b", "..", ""):
            self.assertIsNone(hw.attr_path(name))
            with self.assertRaises(ValueError):
                hw.set_attr(name, 5)
        self.assertEqual(get(victim), "IMPORTANT")

    def test_factory_read_does_not_switch_off_a_curve_just_written(self):
        # asus-wmi: pwmN_enable=3 sends the throttle policy again, which switches every custom curve off
        real_write = hw.write

        def kernel_write(path, value):
            real_write(path, value)
            if path.endswith("_enable") and int(value) == 3:
                for n in (1, 2):
                    real_write(f"{os.path.dirname(path)}/pwm{n}_enable", 2)

        d = self.make()
        m = d.cfg.mode(hw.BALANCED)
        m.update(fans_apply=True, cpu_temp=85, fan_cpu=list(fans.DEFAULTS[hw.BALANCED]["cpu"]), fan_gpu=None)
        with patch.object(hw, "write", side_effect=kernel_write):
            d.apply_mode(hw.BALANCED)
        self.assertTrue(fans.is_enabled("cpu"))
        self.assertTrue(fans.is_enabled("gpu"))

    def test_update_mode_fixes_curve(self):
        d = self.make()
        r = d.handle({"cmd": "update_mode", "mode": 0,
                      "data": {"fan_cpu": [30, 20, 50, 60, 70, 80, 90, 100, 0, 0, 0, 0, 0, 0, 0, 0],
                               "base": 1}})
        self.assertEqual(r["mode"]["fan_cpu"][1], 30)
        self.assertEqual(r["mode"]["base"], 0)

    def test_first_run_imports_hardware(self):
        put(R + hw.PLATFORM_PROFILE, "performance")
        put(f"{ARM}/gpu_mux_mode/current_value", 0)
        d = self.make()
        self.assertEqual(d.cfg["charge_limit"], 80)
        self.assertEqual(d.cfg["mode"], hw.TURBO)
        self.assertEqual(d.cfg["gpu_target"], gpu.ULTIMATE)
        self.assertFalse(config.Config().fresh)
        # the first start must not touch the GPU
        self.assertEqual(d.apply_gpu_target(d.cfg["gpu_target"]), {})

    def test_status_shape(self):
        s = self.make().status()
        self.assertEqual(s["fans"], {"cpu": 4000, "gpu": 4300})
        self.assertEqual(s["gpu"]["mode"], gpu.STANDARD)
        self.assertIn("ppt_pl1_spl", s["attrs"])
        self.assertTrue(s["aura_device"])
        self.assertEqual(set(s["cpu_policy"]), {"governor", "epp", "boost"})
        for key in ("stage", "stage_max", "ladder", "floor_w", "effective", "baseline"):
            self.assertIn(key, s["cpu_temp"])
        json.dumps(s)


class TestKeyboardProfilesDaemon(Base):
    def make(self):
        d = daemon.Daemon(config.Config())
        # Each subtest starts with an independent profile collection, including names.
        d.cfg["kbd_profiles"] = {}
        d.cfg["kbd_profile_active"] = None
        d.cfg["game_profiles"] = []
        d.cfg["aura"] = {"mode": "static", "color": [1, 2, 3]}
        d.cfg["kbd_brightness"] = 3
        return d

    def save(self, d, name="Game", **kw):
        return d.handle({"cmd": "kbd_profile_save", "name": name, **kw})["id"]

    def game(self, mode="static", brightness=1):
        d = self.make()
        persistent = copy.deepcopy(d.cfg["aura"])
        d.cfg["aura"] = {"mode": mode, "color": [200, 20, 30]}
        d.cfg["kbd_brightness"] = brightness
        key = self.save(d)
        # These game-override tests edit persistent lighting without editing a selected profile.
        d.handle({"cmd": "kbd_profile_apply", "id": None})
        d.cfg["aura"], d.cfg["kbd_brightness"] = persistent, 3
        d.handle({"cmd": "game_bind", "match": "game.exe", "profile": key})
        d.follow_game("game.exe")
        return d, key

    def watch_steps(self, d, count):
        now = [0.0]

        def sleep(seconds):
            now[0] += seconds
            if now[0] > count:
                raise KeyboardInterrupt()

        with patch.object(d, "settle_sleep", side_effect=sleep), patch.object(d, "tick"), \
                patch.object(daemon.time, "monotonic", side_effect=lambda: now[0]):
            with self.assertRaises(KeyboardInterrupt):
                d.watch()

    def test_new_save_selects_profile_and_exposes_persistent_active_id_in_status(self):
        d = self.make()
        self.assertIsNone(d.handle({"cmd": "status"})["kbd_profile_active"])
        first = self.save(d, "First")
        with patch.object(d, "apply_aura") as apply, patch.object(hw, "set_kbd_brightness") as brightness:
            second = self.save(d, "Second")
        self.assertNotEqual(first, second)
        self.assertEqual(d.handle({"cmd": "status"})["kbd_profile_active"], second)
        self.assertEqual(config.Config()["kbd_profile_active"], second)
        apply.assert_not_called()
        brightness.assert_not_called()

    def test_apply_selects_profile_and_keeps_active_id_after_restart(self):
        d = self.make()
        first = self.save(d, "First")
        self.save(d, "Second")
        d.handle({"cmd": "kbd_profile_apply", "id": first})
        restarted = daemon.Daemon(config.Config())
        self.assertEqual(restarted.cfg["kbd_profile_active"], first)
        self.assertEqual(restarted.status()["kbd_profile_active"], first)

    def test_no_profile_saves_selection_and_wins_over_a_running_game(self):
        for game in (False, True):
            with self.subTest(game=game):
                d = self.game()[0] if game else self.make()
                self.save(d, "Selected")
                before = copy.deepcopy(d.cfg.data)
                active = copy.deepcopy(d.game_active)
                effective = copy.deepcopy(d.effective_aura())
                with patch.object(d, "apply_aura") as apply, patch.object(hw, "set_kbd_brightness") as brightness:
                    self.assertEqual(d.handle({"cmd": "kbd_profile_apply", "id": None}), {})
                self.assertEqual(d.cfg.data, {**before, "kbd_profile_active": None})
                self.assertEqual(config.Config().data, d.cfg.data)
                self.assertIsNone(d.status()["kbd_profile_active"])
                # unchanged since the profile was made: the same lighting again, also over a game's profile
                apply.assert_called_once_with(before["aura"])
                brightness.assert_called_once_with(before["kbd_brightness"])
                if game:                      # the explicit choice overrides the game's lighting until it exits
                    self.assertEqual(d.game_active, {**active, "overridden": True})
                    self.assertFalse(d.game_lighting_shown())
                    self.assertEqual(d.effective_aura(), before["aura"])
                else:
                    self.assertEqual(d.game_active, active)
                    self.assertEqual(d.effective_aura(), effective)

    def test_active_profile_autosaves_aura_colors_speed_zones_and_brightness(self):
        d = self.make()
        other = self.save(d, "Other")
        key = self.save(d, "Selected")
        untouched = copy.deepcopy(d.cfg["kbd_profiles"][other])
        for request in ({"mode": "breathe", "color": [40, 50, 60], "color2": [70, 80, 90], "speed": "fast"},
                        {"mode": "zones", "color": [1, 2, 3], "zones": [[10, 20, 30]] * aura.ZONE_COUNT},
                        {"mode": "battery", "color": [90, 80, 70], "speed": "slow"}):
            with self.subTest(request=request):
                d.handle({"cmd": "set_aura", **request})
                profile = d.cfg["kbd_profiles"][key]
                self.assertEqual(profile["aura"], d.cfg["aura"])
                self.assertIsNot(profile["aura"], d.cfg["aura"])
                self.assertIsNot(profile["aura"]["color"], d.cfg["aura"]["color"])
                if request.get("zones"):
                    self.assertIsNot(profile["aura"]["zones"][0], d.cfg["aura"]["zones"][0])
                self.assertEqual(config.Config()["kbd_profiles"][key], profile)
        for value in (0, 2, 3):
            d.handle({"cmd": "set_kbd", "brightness": value})
            self.assertEqual(d.cfg["kbd_profiles"][key]["brightness"], value)
            self.assertEqual(config.Config()["kbd_profiles"][key]["brightness"], value)
            self.assertEqual(hw.kbd_brightness()[0], value)
        self.assertEqual(d.cfg["kbd_profiles"][other], untouched)
        self.assertEqual(d.cfg["kbd_profile_active"], key)

    def test_edits_with_no_profile_leave_all_saved_profiles_unchanged(self):
        d = self.make()
        self.save(d)
        d.handle({"cmd": "kbd_profile_apply", "id": None})
        before = copy.deepcopy(d.cfg["kbd_profiles"])
        d.handle({"cmd": "set_aura", "mode": "breathe", "color": [7, 8, 9], "speed": "fast"})
        d.handle({"cmd": "set_kbd", "brightness": 0})
        self.assertEqual(d.cfg["kbd_profiles"], before)
        self.assertEqual(config.Config()["kbd_profiles"], before)

    def test_stale_window_lighting_edits_leave_state_and_hardware_untouched(self):
        d = self.make()
        first = self.save(d, "First")
        second = self.save(d, "Second")
        for active, stale in ((first, second), (first, None), (None, first)):
            d.handle({"cmd": "kbd_profile_apply", "id": active})
            before = copy.deepcopy(d.cfg.data)
            for request in ({"cmd": "set_aura", "mode": "static", "color": [8, 9, 10]},
                            {"cmd": "set_aura", "mode": "keys", "keys": {"esc": [8, 9, 10]}},
                            {"cmd": "set_kbd", "brightness": 0}):
                with self.subTest(active=active, stale=stale, request=request), \
                        patch.object(d.cfg, "save") as save, patch.object(d, "apply_aura") as apply, \
                        patch.object(hw, "set_kbd_brightness") as brightness, \
                        patch.object(d, "override_game_lighting") as override:
                    with self.assertRaisesRegex(ValueError, r"^The keyboard profile changed$"):
                        d.handle({**request, "profile": stale})
                    for effect in (save, apply, brightness, override):
                        effect.assert_not_called()
                    self.assertEqual(d.cfg.data, before)
                    self.assertEqual(config.Config().data, before)

    def test_lighting_edits_accept_matching_profile_or_explicit_no_profile(self):
        d = self.make()
        key = self.save(d)
        d.handle({"cmd": "set_kbd", "profile": key, "brightness": 2})
        d.handle({"cmd": "set_aura", "profile": key, "mode": "static", "color": [4, 5, 6]})
        self.assertEqual(d.cfg["kbd_profiles"][key]["brightness"], 2)
        self.assertEqual(d.cfg["kbd_profiles"][key]["aura"]["color"], [4, 5, 6])
        d.handle({"cmd": "kbd_profile_apply", "id": None})
        d.handle({"cmd": "set_kbd", "profile": None, "brightness": 1})
        d.handle({"cmd": "set_aura", "profile": None, "mode": "static", "color": [7, 8, 9]})
        self.assertEqual(d.cfg["kbd_brightness"], 1)
        self.assertEqual(d.cfg["aura"]["color"], [7, 8, 9])
        self.assertEqual(d.cfg["kbd_profiles"][key]["brightness"], 2)
        self.assertEqual(d.cfg["kbd_profiles"][key]["aura"]["color"], [4, 5, 6])

    def test_failed_lighting_changes_do_not_modify_active_profile_or_persistent_settings(self):
        d = self.make()
        self.save(d)
        before = copy.deepcopy(d.cfg.data)
        with patch.object(d, "apply_aura", side_effect=OSError("offline")), self.assertRaises(OSError):
            d.handle({"cmd": "set_aura", "mode": "static", "color": [8, 9, 10]})
        with patch.object(hw, "set_kbd_brightness", side_effect=OSError("offline")), self.assertRaises(OSError):
            d.handle({"cmd": "set_kbd", "brightness": 0})
        self.assertEqual(d.cfg.data, before)
        self.assertEqual(config.Config().data, before)

    def test_selected_running_game_profile_follows_autosaved_edits_on_tick_resume_and_exit(self):
        d, key = self.game()
        d.follow_game(None)
        d.handle({"cmd": "kbd_profile_apply", "id": key})
        d.follow_game("game.exe")
        d.handle({"cmd": "set_aura", "mode": "battery", "color": [10, 20, 30], "speed": "fast"})
        d.handle({"cmd": "set_kbd", "brightness": 2})
        self.assertEqual(d.cfg["kbd_profiles"][key]["aura"], d.effective_aura())
        self.assertEqual(d.cfg["kbd_profiles"][key]["brightness"], d.effective_brightness())
        self.assertEqual(d.status()["game_active"], {"match": "game.exe", "profile": key, "mode": None})
        self.assertTrue(d.game_active["overridden"])
        d.aura_shown = None
        with patch.object(aura, "show") as show:
            d.follow_aura()
        show.assert_called_once_with(aura.scale(aura.BATTERY_STOPS, 76))
        with patch.object(d, "apply_aura") as apply:
            d.apply_extras()
        apply.assert_called_once_with(d.cfg["kbd_profiles"][key]["aura"], keep=True)
        with patch.object(d, "apply_aura") as apply:
            d.follow_game("game.exe")
        apply.assert_not_called()
        d.follow_game(None)
        self.assertIsNone(d.game_active)
        self.assertEqual(config.Config()["kbd_profiles"][key]["aura"], d.effective_aura())
        self.assertEqual(hw.kbd_brightness()[0], 2)

    def test_edits_to_selected_profile_keep_other_running_game_profile_intact(self):
        d, game_key = self.game()
        before = copy.deepcopy(d.cfg["kbd_profiles"][game_key])
        selected = self.save(d, "Selected")
        d.handle({"cmd": "set_aura", "mode": "heatmap", "color": [10, 20, 30]})
        d.handle({"cmd": "set_kbd", "brightness": 2})
        self.assertEqual(d.cfg["kbd_profiles"][game_key], before)
        self.assertEqual(d.cfg["kbd_profiles"][selected]["aura"], d.effective_aura())
        self.assertEqual(d.effective_brightness(), 2)
        self.assertTrue(d.game_active["overridden"])

    def test_rename_changes_only_name_and_preserves_selection_and_bindings(self):
        d, key = self.game()
        selected = self.save(d, "Selected")
        before = copy.deepcopy(d.cfg.data)
        active_game = copy.deepcopy(d.game_active)
        with patch.object(d, "apply_aura") as apply, patch.object(hw, "set_kbd_brightness") as brightness:
            self.assertEqual(d.handle({"cmd": "kbd_profile_rename", "id": key, "name": "  Renamed  "}), {})
        before["kbd_profiles"][key]["name"] = "Renamed"
        self.assertEqual(d.cfg.data, before)
        self.assertEqual(config.Config().data, before)
        self.assertEqual(d.cfg["kbd_profile_active"], selected)
        self.assertEqual(d.game_active, active_game)
        apply.assert_not_called()
        brightness.assert_not_called()

    def test_duplicate_copies_saved_lighting_independently_then_selects_and_applies(self):
        d = self.make()
        key = self.save(d, "Original")
        d.cfg["aura"] = {"mode": "static", "color": [80, 90, 100]}
        d.cfg["kbd_brightness"] = 0
        with patch.object(d, "apply_aura") as apply, \
                patch.object(hw, "set_kbd_brightness", wraps=hw.set_kbd_brightness) as brightness:
            new_key = d.handle({"cmd": "kbd_profile_duplicate", "id": key, "name": "  Copy  "})["id"]
        self.assertNotEqual(key, new_key)
        original = d.cfg["kbd_profiles"][key]
        duplicate = d.cfg["kbd_profiles"][new_key]
        self.assertEqual(duplicate, {**original, "name": "Copy"})
        self.assertEqual(d.cfg["aura"], original["aura"])
        self.assertEqual(d.cfg["kbd_brightness"], 3)
        self.assertEqual(d.cfg["kbd_profile_active"], new_key)
        self.assertEqual(config.Config().data, d.cfg.data)
        apply.assert_called_once_with(original["aura"])
        brightness.assert_called_once_with(3)
        duplicate["aura"]["color"][0] = 99
        self.assertEqual(original["aura"]["color"][0], 1)
        self.assertEqual(d.cfg["aura"]["color"][0], 1)

    def test_duplicate_during_game_wins_over_the_game_lighting_until_exit(self):
        d, game_key = self.game()
        key = self.save(d, "Persistent")
        d.cfg["kbd_profiles"][key]["brightness"] = None
        with patch.object(d, "apply_aura") as apply, patch.object(hw, "set_kbd_brightness") as brightness:
            new_key = d.handle({"cmd": "kbd_profile_duplicate", "id": key, "name": "Copy"})["id"]
        self.assertEqual(d.cfg["kbd_profile_active"], new_key)
        self.assertEqual(d.game_active, {"match": "game.exe", "profile": game_key, "overridden": True})
        self.assertEqual(d.effective_aura(), d.cfg["kbd_profiles"][new_key]["aura"])
        apply.assert_called_once_with(d.cfg["kbd_profiles"][new_key]["aura"])
        brightness.assert_not_called()
        self.assertEqual(config.Config()["kbd_profiles"][new_key]["brightness"], None)
        d.follow_game(None)
        self.assertEqual(d.effective_aura(), d.cfg["kbd_profiles"][new_key]["aura"])
        self.assertEqual(hw.kbd_brightness()[0], 3)

    def test_new_save_rename_duplicate_reject_casefolded_trimmed_name_collisions_without_mutation(self):
        d = self.make()
        original = self.save(d, "Straße")
        other = self.save(d, "Other")
        before = copy.deepcopy(d.cfg.data)
        for cmd, args in (("kbd_profile_save", {}), ("kbd_profile_rename", {"id": other}),
                          ("kbd_profile_duplicate", {"id": original})):
            for name in ("Straße", "  straße  ", "STRASSE"):
                with self.subTest(cmd=cmd, name=name), self.assertRaisesRegex(
                        ValueError, "^A keyboard profile with this name already exists$"):
                    d.handle({"cmd": cmd, "name": name, **args})
                self.assertEqual(d.cfg.data, before)
                self.assertEqual(config.Config().data, before)

    def test_rename_allows_own_name_and_case_changes(self):
        d = self.make()
        key = self.save(d, "Desk")
        for name in ("Desk", "  desk  ", "DESK"):
            d.handle({"cmd": "kbd_profile_rename", "id": key, "name": name})
            self.assertEqual(config.Config()["kbd_profiles"][key]["name"], name.strip())
            self.assertEqual(d.cfg["kbd_profile_active"], key)

    def test_rename_duplicate_validate_names_and_ids_without_mutation(self):
        d = self.make()
        key = self.save(d)
        before = copy.deepcopy(d.cfg.data)
        for cmd in ("kbd_profile_rename", "kbd_profile_duplicate"):
            for bad in (None, True, 1, [], {}, "", " ", "x" * 41, "a\nb", "a\tb", "a\u202eb", "a\0b"):
                with self.subTest(cmd=cmd, name=bad), self.assertRaisesRegex(ValueError, "^Invalid keyboard profile name$"):
                    d.handle({"cmd": cmd, "id": key, "name": bad})
            for bad in (None, True, 1, [], {}, "", "99"):
                with self.subTest(cmd=cmd, id=bad), self.assertRaisesRegex(ValueError, "^Unknown keyboard profile$"):
                    d.handle({"cmd": cmd, "id": bad, "name": "Valid"})
        self.assertEqual(d.cfg.data, before)
        self.assertEqual(config.Config().data, before)

    def test_duplicate_respects_limit_and_rename_is_allowed_at_limit(self):
        d = self.make()
        for i in range(config.MAX_KBD_PROFILES):
            self.save(d, str(i))
        before = copy.deepcopy(d.cfg.data)
        with self.assertRaisesRegex(ValueError, "^Too many keyboard profiles$"):
            d.handle({"cmd": "kbd_profile_duplicate", "id": "1", "name": "Copy"})
        self.assertEqual(d.cfg.data, before)
        self.assertEqual(config.Config().data, before)
        d.handle({"cmd": "kbd_profile_rename", "id": "1", "name": "Renamed"})
        self.assertEqual(len(d.cfg["kbd_profiles"]), config.MAX_KBD_PROFILES)
        self.assertEqual(config.Config()["kbd_profiles"]["1"]["name"], "Renamed")

    def test_delete_selected_profile_clears_selection_and_restores_lighting(self):
        d = self.make()
        first = self.save(d, "First")
        selected = self.save(d, "Selected")
        before = copy.deepcopy(d.cfg.data)
        with patch.object(d, "apply_aura") as apply, patch.object(hw, "set_kbd_brightness") as brightness:
            d.handle({"cmd": "kbd_profile_delete", "id": selected})
        self.assertIsNone(d.status()["kbd_profile_active"])
        self.assertIsNone(config.Config()["kbd_profile_active"])
        self.assertEqual(d.cfg["aura"], before["aura"])
        self.assertEqual(d.cfg["kbd_brightness"], before["kbd_brightness"])
        self.assertEqual(list(d.cfg["kbd_profiles"]), [first])
        # "First" was selected before "Selected" was made: nothing newer was remembered than the start
        apply.assert_called_once_with(before["kbd_base"]["aura"])
        brightness.assert_called_once_with(before["kbd_base"]["brightness"])

    def test_delete_other_profile_preserves_active_selection(self):
        d = self.make()
        first = self.save(d, "First")
        selected = self.save(d, "Selected")
        d.handle({"cmd": "kbd_profile_delete", "id": first})
        self.assertEqual(d.status()["kbd_profile_active"], selected)
        self.assertEqual(config.Config()["kbd_profile_active"], selected)

    def test_save_snapshots_and_persists_without_aliasing(self):
        d = self.make()
        key = self.save(d, "  Favorite  ")
        self.assertEqual(key, "1")
        expected = {"name": "Favorite", "aura": {"mode": "static", "color": [1, 2, 3]}, "brightness": 3}
        self.assertEqual(config.Config()["kbd_profiles"][key], expected)
        d.cfg["aura"]["color"][0] = 99
        self.assertEqual(d.cfg["kbd_profiles"][key], expected)

    def test_save_overwrites_existing_id_and_allocates_after_max(self):
        d = self.make()
        self.save(d)
        d.cfg["kbd_profiles"]["9"] = copy.deepcopy(d.cfg["kbd_profiles"]["1"])
        self.assertEqual(self.save(d, "Other", id="404"), "10")
        d.cfg["aura"]["color"] = [4, 5, 6]
        self.assertEqual(self.save(d, "Updated", id="1"), "1")
        self.assertEqual(d.cfg["kbd_profiles"]["1"]["name"], "Updated")
        self.assertEqual(d.cfg["kbd_profiles"]["1"]["aura"]["color"], [4, 5, 6])
        self.assertEqual(len(d.cfg["kbd_profiles"]), 3)
        self.assertEqual(self.save(d, "Unknown ID", id="does-not-exist"), "11")

    def test_save_requires_lighting_and_valid_name_and_optional_id(self):
        d = self.make()
        for bad in (None, [], {}, 1, "", "  ", "x" * 41,
                    "a\nb", "a\tb", "a\u202eb", "a\0b", "a\x7fb", "a\u200bb", "\nDesk", "Desk\t"):
            with self.subTest(name=bad), self.assertRaisesRegex(ValueError, "Invalid keyboard profile name"):
                self.save(d, bad)
        for bad in (None, [], {}, 1, True):
            with self.subTest(id=bad), self.assertRaisesRegex(ValueError, "Invalid keyboard profile id"):
                self.save(d, id=bad)
        d.cfg["aura"] = None
        with self.assertRaisesRegex(ValueError, "^No keyboard lighting to save$"):
            self.save(d)
        self.assertEqual(d.cfg["kbd_profiles"], {})

    def test_save_without_stored_lighting_uses_the_lighting_sent(self):
        d = self.make()
        d.cfg["aura"] = None
        sent = {"mode": "static", "color": [170, 0, 255], "color2": None, "zones": None, "speed": "slow"}
        with patch.object(d, "apply_aura") as apply:
            key = self.save(d, "Purple", aura=sent)
        apply.assert_called_once_with(sent)          # the keyboard shows what the profile holds
        self.assertEqual(d.cfg["kbd_profiles"][key]["aura"], sent)
        self.assertEqual(d.cfg["aura"], sent)        # and it is the persistent lighting from now on
        self.assertEqual(d.cfg["kbd_profile_active"], key)
        self.assertEqual(config.Config()["kbd_profiles"][key]["aura"], sent)

    def test_save_with_bad_sent_lighting_is_refused(self):
        d = self.make()
        d.cfg["aura"] = None
        for bad in ({"mode": "nope", "color": [1, 2, 3]}, {"mode": "static", "color": [300, 0, 0]}, "x", [], 1):
            with self.subTest(aura=bad), self.assertRaises(ValueError):
                self.save(d, aura=bad)
        self.assertEqual(d.cfg["kbd_profiles"], {})
        self.assertIsNone(d.cfg["aura"])

    def test_stored_lighting_wins_over_the_lighting_sent(self):
        d = self.make()
        stored = copy.deepcopy(d.cfg["aura"])
        with patch.object(d, "apply_aura") as apply:
            key = self.save(d, aura={"mode": "static", "color": [9, 9, 9]})
        apply.assert_not_called()
        self.assertEqual(d.cfg["kbd_profiles"][key]["aura"], stored)

    def test_no_profile_goes_back_to_the_lighting_from_before(self):
        d = self.make()
        before = copy.deepcopy(d.cfg["aura"])
        d.cfg["kbd_brightness"] = 1
        key = self.save(d, "CS")
        d.handle({"cmd": "set_aura", "color": [200, 0, 0], "mode": "static"})    # edits the profile
        d.handle({"cmd": "set_kbd", "brightness": 3})
        with patch.object(d, "apply_aura") as apply, patch.object(daemon.hw, "set_kbd_brightness") as level:
            d.handle({"cmd": "kbd_profile_apply", "id": None})
        apply.assert_called_once_with(before)
        level.assert_called_once_with(1)
        self.assertEqual((d.cfg["aura"], d.cfg["kbd_brightness"]), (before, 1))
        self.assertEqual(d.cfg["kbd_profiles"][key]["aura"]["color"], [200, 0, 0])
        self.assertEqual(config.Config()["aura"], before)

    def test_edits_without_a_profile_become_what_no_profile_returns_to(self):
        d = self.make()
        key = self.save(d, "CS")
        d.handle({"cmd": "kbd_profile_apply", "id": None})
        d.handle({"cmd": "set_aura", "color": [0, 90, 0], "mode": "static"})
        d.handle({"cmd": "kbd_profile_apply", "id": key})
        d.handle({"cmd": "kbd_profile_apply", "id": None})
        self.assertEqual(d.cfg["aura"]["color"], [0, 90, 0])

    def test_deleting_the_selected_profile_goes_back(self):
        d = self.make()
        before = copy.deepcopy(d.cfg["aura"])
        key = self.save(d, "CS")
        d.handle({"cmd": "set_aura", "color": [200, 0, 0], "mode": "static"})
        d.handle({"cmd": "kbd_profile_delete", "id": key})
        self.assertEqual(d.cfg["aura"], before)
        self.assertIsNone(d.cfg["kbd_profile_active"])

    def test_no_profile_without_a_remembered_lighting_changes_nothing(self):
        d = self.make()
        key = self.save(d, "CS")
        d.cfg["kbd_base"] = None                 # settings written before it was remembered
        shown = copy.deepcopy(d.cfg["aura"])
        with patch.object(d, "apply_aura") as apply:
            d.handle({"cmd": "kbd_profile_apply", "id": None})
        apply.assert_not_called()
        self.assertEqual(d.cfg["aura"], shown)
        self.assertIsNone(d.cfg["kbd_profile_active"])
        self.assertIn(key, d.cfg["kbd_profiles"])

    def test_stored_base_lighting_is_checked(self):
        for bad in ("x", [], {"aura": None}, {"aura": {"mode": "nope"}}):
            data = {**copy.deepcopy(config.DEFAULT), "kbd_base": bad}
            config.sanitize_settings(data)
            self.assertIsNone(data["kbd_base"], bad)

    def test_save_profile_limit_allows_overwriting(self):
        d = self.make()
        for i in range(config.MAX_KBD_PROFILES):
            self.save(d, str(i))
        for args in ({}, {"id": "999"}):
            with self.assertRaisesRegex(ValueError, "^Too many keyboard profiles$"):
                self.save(d, **args)
        self.save(d, "Replacement", id="1")
        self.assertEqual(len(d.cfg["kbd_profiles"]), config.MAX_KBD_PROFILES)

    def test_apply_sets_persistent_lighting_and_hardware(self):
        d = self.make()
        key = self.save(d)
        d.cfg["aura"] = None
        d.cfg["kbd_brightness"] = 0
        with patch.object(d, "apply_aura") as apply:
            self.assertEqual(d.handle({"cmd": "kbd_profile_apply", "id": key}), {})
        apply.assert_called_once_with(d.cfg["kbd_profiles"][key]["aura"])
        self.assertEqual(hw.kbd_brightness()[0], 3)
        self.assertEqual(config.Config()["aura"], d.cfg["kbd_profiles"][key]["aura"])
        d.cfg["aura"]["color"][0] = 8
        self.assertEqual(d.cfg["kbd_profiles"][key]["aura"]["color"][0], 1)

    def test_apply_without_profile_brightness_keeps_persistent_brightness(self):
        d = self.make()
        d.cfg["kbd_brightness"] = None
        key = self.save(d)
        d.cfg["kbd_brightness"] = 2
        with patch.object(hw, "set_kbd_brightness") as brightness:
            d.handle({"cmd": "kbd_profile_apply", "id": key})
        brightness.assert_not_called()
        self.assertEqual(config.Config()["kbd_brightness"], 2)

    def test_apply_and_delete_reject_unknown_or_wrong_type_ids(self):
        d = self.make()
        for cmd in ("kbd_profile_apply", "kbd_profile_delete"):
            for bad in (None, [], {}, 1, "", "99"):
                if cmd == "kbd_profile_apply" and bad is None:
                    before = copy.deepcopy(d.cfg.data)
                    self.assertEqual(d.handle({"cmd": cmd, "id": bad}), {})
                    self.assertEqual(d.cfg.data, before)
                    continue
                with self.subTest(cmd=cmd, id=bad), self.assertRaisesRegex(ValueError, "^Unknown keyboard profile$"):
                    d.handle({"cmd": cmd, "id": bad})

    def test_delete_removes_its_profile_and_unsets_it_in_bindings(self):
        d = self.make()
        first, second = self.save(d), self.save(d, "Other")
        for match, key in (("first", first), ("another", first), ("second", second)):
            d.handle({"cmd": "game_bind", "match": match, "profile": key})
        d.handle({"cmd": "kbd_profile_delete", "id": first})
        loaded = config.Config()
        self.assertEqual(list(loaded["kbd_profiles"]), [second])
        self.assertEqual(loaded["game_profiles"], [{"match": "first", "profile": None, "mode": None},
                                                   {"match": "another", "profile": None, "mode": None},
                                                   {"match": "second", "profile": second, "mode": None}])

    def test_bind_normalizes_paths_replaces_in_place_and_saves(self):
        d = self.make()
        first, second = self.save(d), self.save(d, "Other")
        d.handle({"cmd": "game_bind", "match": r"  C:\Games\Some Game.EXE  ", "profile": first})
        d.handle({"cmd": "game_bind", "match": "/games/Native", "profile": first})
        d.handle({"cmd": "game_bind", "match": "SOME GAME.exe", "profile": second})
        self.assertEqual(config.Config()["game_profiles"],
                         [{"match": "some game.exe", "profile": second, "mode": None},
                          {"match": "native", "profile": first, "mode": None}])

    def test_bind_and_unbind_reject_invalid_executable_names(self):
        d = self.make()
        key = self.save(d)
        for cmd in ("game_bind", "game_unbind"):
            for bad in (None, [], {}, 1, "", "  ", "/games/", "C:\\games\\", "a\0b", "x" * 65, "/games/ bad",
                        "a\nb", "a\tb", "a\u202eb", "a\x7fb", "a\u200bb"):
                with self.subTest(cmd=cmd, match=bad), self.assertRaisesRegex(ValueError, "^Invalid game executable name$"):
                    d.handle({"cmd": cmd, "match": bad, "profile": key})

    def test_bind_rejects_missing_profile_and_enforces_limit(self):
        d = self.make()
        key = self.save(d)
        for bad in ([], {}, 1, "99"):      # None is valid now: the binding then follows the game default
            with self.subTest(profile=bad), self.assertRaisesRegex(ValueError, "^Unknown keyboard profile$"):
                d.handle({"cmd": "game_bind", "match": "game", "profile": bad})
        for i in range(config.MAX_GAME_PROFILES):
            d.handle({"cmd": "game_bind", "match": f"game{i}", "profile": key})
        with self.assertRaisesRegex(ValueError, "^Too many game profiles$"):
            d.handle({"cmd": "game_bind", "match": "new", "profile": key})
        d.handle({"cmd": "game_bind", "match": "game0", "profile": key})
        self.assertEqual(len(d.cfg["game_profiles"]), config.MAX_GAME_PROFILES)

    def test_unbind_is_normalized_idempotent_and_persisted(self):
        d = self.make()
        key = self.save(d)
        d.handle({"cmd": "game_bind", "match": "game.exe", "profile": key})
        for match in (r"C:\Games\GAME.EXE", "game.exe"):
            self.assertEqual(d.handle({"cmd": "game_unbind", "match": match}), {})
        self.assertEqual(config.Config()["game_profiles"], [])

    def test_processes_command_runs_outside_lock(self):
        d = self.make()

        def candidates():
            # the bounded call waits up to SCAN_TIMEOUT: holding the service lock here would stall every command
            self.assertFalse(d.lock._is_owned())
            return ["game.exe", "native"]

        with patch.object(games, "candidates_bounded", side_effect=candidates) as bounded:
            self.assertEqual(d.handle({"cmd": "processes"}), {"processes": ["game.exe", "native"]})
        bounded.assert_called_once_with()

    def test_processes_command_answers_empty_when_the_scan_is_stuck(self):
        d = self.make()
        with patch.object(games, "candidates_bounded", return_value=games.INCOMPLETE):
            self.assertEqual(d.handle({"cmd": "processes"}), {"processes": []})

    def test_watch_scans_through_the_bounded_worker(self):
        d, _ = self.game()
        with patch.object(games, "scan_bounded", return_value=games.INCOMPLETE) as bounded, \
                patch.object(games, "scan") as direct, patch.object(d, "follow_game") as follow:
            self.watch_steps(d, 1)
        bounded.assert_called_once_with(["game.exe"])
        direct.assert_not_called()
        follow.assert_called_once_with(games.INCOMPLETE)

    def test_saved_lighting_keeps_only_known_fields(self):
        d = self.make()
        d.cfg["aura"] = None
        sent = {"mode": "static", "color": [1, 2, 3], "junk": "x" * 60000, "nested": {"a": [1]}}
        with patch.object(d, "apply_aura"):
            key = self.save(d, aura=sent)
        for stored in (d.cfg["aura"], d.cfg["kbd_profiles"][key]["aura"], config.Config()["aura"],
                       config.Config()["kbd_profiles"][key]["aura"]):
            self.assertEqual(stored, {"mode": "static", "color": [1, 2, 3]})
        self.assertLess(os.path.getsize(d.cfg.path), 20000)

    def test_game_lighting_is_never_stored_in_the_keyboard(self):
        d, key = self.game()                                  # game() already entered the game
        with patch.object(aura, "apply") as write:
            d.follow_game(None)
            d.follow_game("game.exe")
            d.follow_game(None)
        self.assertEqual(write.call_count, 3)
        for call in write.call_args_list:
            self.assertIs(call.kwargs["keep"], False)
        d.cfg["kbd_profiles"][key]["aura"] = {"mode": "zones", "color": [1, 2, 3],
                                              "zones": [[1, 2, 3]] * aura.ZONE_COUNT}
        with patch.object(aura, "apply_zones") as zones:
            d.follow_game("game.exe")
        self.assertIs(zones.call_args.kwargs["keep"], False)
        with patch.object(aura, "apply") as write:
            d.handle({"cmd": "set_aura", "mode": "static", "color": [5, 6, 7]})
        self.assertIsNot(write.call_args.kwargs.get("keep", True), False)   # the user's own choice is stored

    def test_reapply_and_fan_key_during_a_game_do_not_store_the_game_lighting(self):
        d, key = self.game()
        with patch.object(aura, "apply") as write:
            d.handle({"cmd": "reapply"})
        self.assertEqual([c.args[1] for c in write.call_args_list], [(200, 20, 30)])   # the game's color
        self.assertIs(write.call_args.kwargs["keep"], False)
        with patch.object(aura, "has_fan_key", return_value=True), patch.object(d, "apply_aura") as apply:
            d.handle({"cmd": "set_fan_led", "value": "off" if d.cfg["fan_led"] != "off" else "mode"})
        self.assertIs(apply.call_args.kwargs["keep"], False)
        d.handle({"cmd": "set_aura", "mode": "static", "color": [5, 6, 7]})    # the user overrides the game
        with patch.object(aura, "apply") as write:
            d.handle({"cmd": "reapply"})
        self.assertEqual(write.call_args.args[1], (5, 6, 7))
        self.assertIs(write.call_args.kwargs["keep"], True)                      # their own choice is stored
        d.follow_game(None)
        with patch.object(aura, "apply") as write:
            d.handle({"cmd": "reapply"})
        self.assertIs(write.call_args.kwargs["keep"], True)

    def test_stuck_game_scan_is_logged_once_and_again_when_it_answers(self):
        d, _ = self.game()
        lines, bounded = [], Mock()
        states = iter([(games.INCOMPLETE, True), (games.INCOMPLETE, True), (None, False), (None, False)])

        def scan(matches):
            found, bounded.stuck = next(states)
            return found

        bounded.side_effect = scan
        with patch.object(daemon, "log", side_effect=lines.append), patch.object(games, "scan_bounded", bounded):
            self.watch_steps(d, 7)
        self.assertEqual(bounded.call_count, 4)
        self.assertEqual([line.split(":")[0] for line in lines if line.startswith("game scan")], ["game scan"] * 2)
        self.assertIn("does not answer", lines[0])

    def test_status_has_numeric_profile_order_summaries_and_active_binding(self):
        d, key = self.game()
        d.cfg["kbd_profiles"]["10"] = copy.deepcopy(d.cfg["kbd_profiles"][key])
        d.cfg["kbd_profiles"]["2"] = copy.deepcopy(d.cfg["kbd_profiles"][key])
        status = d.handle({"cmd": "status"})
        self.assertEqual(status["kbd_profiles"], [{"id": k, "name": "Game", "brightness": 1, "mode": "static"}
                                                  for k in ("1", "2", "10")])
        self.assertEqual(status["game_profiles"], [{"match": "game.exe", "profile": key, "mode": None}])
        self.assertEqual(status["game_active"], {"match": "game.exe", "profile": key, "mode": None})
        self.assertEqual(status["aura"], d.cfg["aura"])
        status["game_active"]["profile"] = "missing"
        status["game_profiles"].clear()
        self.assertEqual(d.game_active["profile"], key)
        self.assertEqual(len(d.cfg["game_profiles"]), 1)

    def test_follow_game_applies_and_restores_without_persisting_game_lighting(self):
        d = self.make()
        key = self.save(d)
        d.cfg["kbd_profiles"][key]["aura"]["color"] = [9, 8, 7]
        d.cfg["kbd_profiles"][key]["brightness"] = 1
        d.handle({"cmd": "game_bind", "match": "game", "profile": key})
        before = copy.deepcopy(d.cfg.data)
        with patch.object(d, "apply_aura") as apply, patch.object(d.cfg, "save") as save:
            d.follow_game("game")
            d.follow_game("game")
            self.assertEqual(apply.call_count, 1)
            self.assertEqual(hw.kbd_brightness()[0], 1)
            d.follow_game(None)
            d.follow_game(None)
        self.assertEqual([call.args[0] for call in apply.call_args_list],
                         [d.cfg["kbd_profiles"][key]["aura"], d.cfg["aura"]])
        self.assertEqual(hw.kbd_brightness()[0], 3)
        self.assertIsNone(d.game_active)
        self.assertEqual(d.cfg.data, before)
        save.assert_not_called()

    def test_game_restart_starts_with_persistent_lighting(self):
        d, _ = self.game()
        restarted = daemon.Daemon(config.Config())
        self.assertIsNone(restarted.game_active)
        self.assertEqual(restarted.effective_aura(), d.cfg["aura"])
        self.assertNotEqual(restarted.effective_aura(), d.effective_aura())

    def test_game_hardware_errors_are_not_retried_on_every_scan(self):
        for error in (OSError("offline"), ValueError("unsupported"), KeyError("missing")):
            with self.subTest(error=error):
                d, key = self.game()
                d.follow_game(None)
                with patch.object(d, "apply_aura", side_effect=error) as apply, \
                        patch.object(hw, "set_kbd_brightness", side_effect=error) as brightness:
                    d.follow_game("game.exe")
                    d.follow_game("game.exe")
                    self.assertEqual(d.game_active, {"match": "game.exe", "profile": key})
                    self.assertEqual(d.notice, f"Could not apply the game keyboard profile: {error}")
                    d.follow_game(None)
                    d.follow_game(None)
                    self.assertIsNone(d.game_active)
                self.assertEqual(apply.call_count, 2)
                self.assertEqual(brightness.call_count, 2)

    def test_effective_lighting_is_used_for_resume_and_follow(self):
        d, key = self.game(mode="battery")
        with patch.object(d, "apply_aura") as apply:
            d.apply_extras()
        apply.assert_called_once_with(d.cfg["kbd_profiles"][key]["aura"], keep=False)
        self.assertEqual(hw.kbd_brightness()[0], 1)
        d.aura_shown = None
        with patch.object(aura, "show") as show:
            d.follow_aura()
        show.assert_called_once_with(aura.scale(aura.BATTERY_STOPS, 76))

    def test_game_with_no_brightness_keeps_current_and_resume_uses_persistent(self):
        d, _ = self.game(brightness=None)
        self.assertEqual(hw.kbd_brightness()[0], 3)
        self.assertEqual(d.effective_brightness(), 3)
        put(R + hw.KBD_LED + "/brightness", 0)
        d.apply_extras()
        self.assertEqual(hw.kbd_brightness()[0], 3)

    def test_applying_a_profile_during_game_writes_it_now_and_keeps_it_after_the_game(self):
        d, key = self.game()
        other = self.save(d, "Persistent")
        d.cfg["kbd_profiles"][other]["aura"] = {"mode": "static", "color": [9, 8, 7]}
        d.cfg["kbd_profiles"][other]["brightness"] = 2
        self.assertTrue(d.game_lighting_shown())
        with patch.object(aura, "apply") as write:
            d.handle({"cmd": "kbd_profile_apply", "id": other})
        self.assertEqual(write.call_args.args[1], (9, 8, 7))             # the keyboard shows the choice now
        self.assertEqual(hw.kbd_brightness()[0], 2)
        self.assertFalse(d.game_lighting_shown())
        self.assertEqual(d.status()["game_active"], {"match": "game.exe", "profile": key, "mode": None})
        self.assertEqual(d.effective_aura(), d.cfg["kbd_profiles"][other]["aura"])
        self.assertEqual(d.effective_brightness(), 2)
        self.assertEqual(config.Config()["aura"], d.cfg["kbd_profiles"][other]["aura"])
        with patch.object(d, "apply_aura") as apply:
            d.follow_game("game.exe")                                    # the same game is not applied again
        apply.assert_not_called()
        with patch.object(aura, "apply") as write:
            d.follow_game(None)
        self.assertEqual(write.call_args.args[1], (9, 8, 7))             # the chosen profile stays
        self.assertEqual(hw.kbd_brightness()[0], 2)
        self.assertEqual(d.effective_aura(), d.cfg["kbd_profiles"][other]["aura"])
        self.assertIsNone(d.game_active)

    def test_applying_a_second_profile_over_an_overridden_game_refreshes_the_override(self):
        d, key = self.game()
        first, second = self.save(d, "First"), self.save(d, "Second")
        d.cfg["kbd_profiles"][second]["aura"] = {"mode": "static", "color": [4, 4, 4]}
        d.handle({"cmd": "kbd_profile_apply", "id": first})
        with patch.object(d, "apply_aura") as apply:
            d.handle({"cmd": "kbd_profile_apply", "id": second})
        apply.assert_called_once_with({"mode": "static", "color": [4, 4, 4]})
        self.assertEqual(d.effective_aura(), {"mode": "static", "color": [4, 4, 4]})
        self.assertEqual(d.game_override[0], {"mode": "static", "color": [4, 4, 4]})
        d.follow_game(None)
        self.assertEqual(d.effective_aura(), {"mode": "static", "color": [4, 4, 4]})

    def test_save_during_game_snapshots_persistent_lighting(self):
        d, _ = self.game()
        key = self.save(d, "Persistent")
        self.assertEqual(d.cfg["kbd_profiles"][key]["aura"], d.cfg["aura"])
        self.assertEqual(d.cfg["kbd_profiles"][key]["brightness"], 3)

    def test_explicit_choices_keep_persistent_follow_modes_on_tick_and_resume(self):
        for cmd in ("set_aura", "set_kbd", "kbd_profile_apply"):
            for mode in ("static", "heatmap", "battery", "gpu"):
                with self.subTest(cmd=cmd, mode=mode):
                    d, key = self.game(mode="heatmap" if mode == "static" else "static")
                    persistent = {"mode": mode, "color": [30, 40, 50]}
                    if cmd == "set_aura":
                        request = {"cmd": cmd, **persistent}
                    else:
                        d.cfg["aura"] = copy.deepcopy(persistent)
                        request = {"cmd": cmd, "brightness": 2} if cmd == "set_kbd" else {
                            "cmd": cmd, "id": self.save(d, "Persistent")}
                    with patch.object(aura, "apply") as static, patch.object(aura, "show") as show:
                        d.handle(request)
                        self.assertEqual(d.effective_aura()["mode"], mode)
                        self.assertEqual(d.effective_brightness(), d.cfg["kbd_brightness"])
                        self.assertEqual(hw.kbd_brightness()[0], d.cfg["kbd_brightness"])
                        if mode == "static":
                            static.assert_called_once()
                            self.assertEqual(static.call_args.args[1], (30, 40, 50))
                        else:
                            show.assert_called_once()
                        show.reset_mock()
                        d.aura_shown = None
                        d.tick()
                        self.assertEqual(show.call_count, 0 if mode == "static" else 1)
                    with patch.object(d, "apply_aura") as apply:
                        d.apply_extras()
                    apply.assert_called_once_with(d.cfg["aura"], keep=True)
                    self.assertEqual(d.handle({"cmd": "status"})["game_active"],
                                     {"match": "game.exe", "profile": key, "mode": None})

    def test_override_is_per_active_game_and_clears_on_exit(self):
        d, key = self.game(mode="heatmap")
        d.handle({"cmd": "set_aura", "mode": "static", "color": [4, 5, 6]})
        d.handle({"cmd": "game_bind", "match": "other.exe", "profile": key})
        with patch.object(d, "apply_aura") as apply:
            d.follow_game("game.exe")
            apply.assert_not_called()
            d.follow_game("other.exe")
        apply.assert_called_once_with(d.cfg["kbd_profiles"][key]["aura"], keep=False)
        self.assertEqual(d.game_active, {"match": "other.exe", "profile": key})
        self.assertEqual(d.effective_brightness(), 1)
        d.handle({"cmd": "set_kbd", "brightness": 2})
        d.follow_game(None)
        self.assertIsNone(d.game_active)
        d.follow_game("game.exe")
        self.assertEqual(d.effective_aura()["mode"], "heatmap")
        self.assertEqual(d.effective_brightness(), 1)

    def test_apply_profile_without_brightness_during_game_overrides_the_color_only(self):
        d, game_key = self.game()
        key = self.save(d, "Persistent")
        d.cfg["kbd_profiles"][key]["brightness"] = None
        d.handle({"cmd": "kbd_profile_apply", "id": key})
        self.assertEqual(hw.kbd_brightness()[0], 1)            # no brightness in the profile: untouched
        self.assertEqual(d.cfg["kbd_brightness"], 3)
        self.assertEqual(d.effective_aura(), d.cfg["kbd_profiles"][key]["aura"])
        self.assertFalse(d.game_lighting_shown())
        d.follow_game(None)
        self.assertEqual(hw.kbd_brightness()[0], 3)
        self.assertEqual(d.effective_brightness(), 3)

    def test_overwriting_active_game_profile_immediately_reapplies_new_snapshot(self):
        for mode in ("static", "battery"):
            with self.subTest(mode=mode):
                d, key = self.game()
                d.cfg["aura"] = {"mode": mode, "color": [60, 70, 80]}
                with patch.object(d, "apply_aura", wraps=d.apply_aura) as apply:
                    self.save(d, "Updated", id=key)
                apply.assert_called_once_with(d.cfg["aura"], keep=False)
                self.assertEqual(hw.kbd_brightness()[0], 3)
                self.assertFalse(d.game_active.get("overridden", False))
                self.assertEqual(config.Config()["kbd_profiles"][key]["name"], "Updated")

    def test_overwriting_overridden_or_inactive_profile_does_not_reapply(self):
        d, key = self.game()
        other = self.save(d, "Other")
        with patch.object(d, "apply_aura") as apply:
            self.save(d, "Other updated", id=other)
        apply.assert_not_called()
        d.handle({"cmd": "set_kbd", "brightness": 2})
        with patch.object(d, "apply_aura") as apply, patch.object(hw, "set_kbd_brightness") as brightness:
            self.save(d, "Game updated", id=key)
        apply.assert_not_called()
        brightness.assert_not_called()

    def test_overwriting_active_profile_reports_hardware_failure_without_retry(self):
        d, key = self.game()
        with patch.object(d, "apply_aura", side_effect=OSError("offline")) as apply:
            self.save(d, "Updated", id=key)
            d.follow_game("game.exe")
        apply.assert_called_once_with(d.cfg["aura"], keep=False)
        self.assertEqual(d.notice, "Could not apply the game keyboard profile: offline")

    def test_explicit_aura_and_brightness_during_game_win_and_restore_new_values(self):
        d, _ = self.game()
        active = dict(d.game_active)
        d.handle({"cmd": "set_aura", "mode": "static", "color": [30, 40, 50]})
        with open(R + "/dev/hidraw1", "rb") as f:
            self.assertEqual(list(f.read()[4:7]), [30, 40, 50])
        d.handle({"cmd": "set_kbd", "brightness": 2})
        self.assertEqual(hw.kbd_brightness()[0], 2)
        self.assertEqual(d.game_active, {**active, "overridden": True})
        d.follow_game("game.exe")  # the same game does not overwrite the explicit action
        with patch.object(d, "apply_aura") as apply:
            d.follow_game(None)
        apply.assert_called_once_with(d.cfg["aura"], keep=False)
        self.assertEqual(config.Config()["aura"]["color"], [30, 40, 50])
        self.assertEqual(hw.kbd_brightness()[0], 2)

    def test_delete_active_profile_restores_persistent_lighting(self):
        d, key = self.game()
        with patch.object(d, "apply_aura") as apply:
            d.handle({"cmd": "kbd_profile_delete", "id": key})
        apply.assert_called_once_with(d.cfg["aura"], keep=False)
        self.assertEqual(hw.kbd_brightness()[0], 3)
        self.assertIsNone(d.game_active)
        loaded = config.Config()
        self.assertEqual(loaded["kbd_profiles"], {})
        self.assertEqual(loaded["game_profiles"], [{"match": "game.exe", "profile": None, "mode": None}])

    def test_unbind_active_game_restores_persistent_lighting(self):
        d, _ = self.game()
        with patch.object(d, "apply_aura") as apply:
            d.handle({"cmd": "game_unbind", "match": "/games/GAME.EXE"})
        apply.assert_called_once_with(d.cfg["aura"], keep=False)
        self.assertIsNone(d.game_active)
        self.assertEqual(hw.kbd_brightness()[0], 3)

    def test_binding_change_of_the_running_game_is_applied_at_once(self):
        d, _ = self.game()
        key = self.save(d, "New")
        with patch.object(d, "apply_aura") as apply:
            d.handle({"cmd": "game_bind", "match": "game.exe", "profile": key})
            apply.assert_called_once_with(d.cfg["kbd_profiles"][key]["aura"], keep=False)   # before any scan
            d.follow_game("game.exe")      # the next scan finds nothing left to do
        apply.assert_called_once()
        self.assertEqual(d.game_active["profile"], key)

    def test_restore_skips_absent_persistent_lighting_and_brightness(self):
        d, _ = self.game()
        d.cfg["aura"], d.cfg["kbd_brightness"] = None, None
        with patch.object(d, "apply_aura") as apply, patch.object(hw, "set_kbd_brightness") as brightness:
            d.follow_game(None)
        apply.assert_not_called()
        brightness.assert_not_called()
        self.assertIsNone(d.game_active)

    def test_watch_does_not_scan_without_bindings(self):
        d = self.make()
        with patch.object(games, "scan") as scan:
            self.watch_steps(d, 4)
        scan.assert_not_called()

    def test_incomplete_scan_keeps_current_game_and_override_without_writes(self):
        for active in (False, True):
            for overridden in (False, True):
                with self.subTest(active=active, overridden=overridden):
                    d, _ = self.game()
                    if overridden:
                        d.handle({"cmd": "set_kbd", "brightness": 2})
                    if not active:
                        d.follow_game(None)
                    before = copy.deepcopy(d.game_active)
                    with patch.object(games, "scan", return_value=games.INCOMPLETE), \
                            patch.object(d, "apply_aura") as apply, \
                            patch.object(hw, "set_kbd_brightness") as brightness:
                        self.watch_steps(d, 3)
                    self.assertEqual(d.game_active, before)
                    apply.assert_not_called()
                    brightness.assert_not_called()

    def test_watch_scans_every_two_seconds_outside_lock_then_follows_under_lock(self):
        d, _ = self.game()

        def scan(matches):
            self.assertFalse(d.lock._is_owned())
            self.assertEqual(matches, ["game.exe"])
            return "game.exe"

        def follow(match):
            self.assertTrue(d.lock._is_owned())
            self.assertEqual(match, "game.exe")

        with patch.object(games, "scan", side_effect=scan) as scans, \
                patch.object(d, "follow_game", side_effect=follow) as follows:
            self.watch_steps(d, 5)
        self.assertEqual(scans.call_count, 3)
        self.assertEqual(follows.call_count, 3)

    def test_watch_restores_if_bindings_become_empty(self):
        d, _ = self.game()
        d.cfg["game_profiles"] = []
        with patch.object(games, "scan") as scan, patch.object(d, "apply_aura") as apply:
            self.watch_steps(d, 1)
        scan.assert_not_called()
        apply.assert_called_once_with(d.cfg["aura"], keep=False)
        self.assertIsNone(d.game_active)

    def test_watch_discards_scan_when_bindings_change_during_it(self):
        d, key = self.game()
        replacement = self.save(d, "Replacement")

        def scan(matches):
            # edited behind the command path (which now applies a change of the running game at once)
            d.cfg["game_profiles"] = [{"match": "game.exe", "profile": replacement, "mode": None}]
            return "game.exe"

        with patch.object(games, "scan", side_effect=scan), patch.object(d, "follow_game") as follow:
            self.watch_steps(d, 1)
        follow.assert_not_called()
        self.assertEqual(d.game_active["profile"], key)


class TestBatteryDetails(Base):
    BAT = R + "/sys/class/power_supply/BAT0"

    def use_charge_files(self, voltage=15000000):
        for name in ("energy_full", "energy_full_design", "energy_now"):
            os.remove(f"{self.BAT}/{name}")
        put(self.BAT + "/charge_full", 4000000)
        put(self.BAT + "/charge_full_design", 5000000)
        put(self.BAT + "/charge_now", 2000000)
        if voltage is not None:
            put(self.BAT + "/voltage_min_design", voltage)

    def test_energy_files_give_health_and_watt_hours(self):
        info = hw.battery_info()
        self.assertEqual((info["health"], info["energy_full_wh"], info["energy_design_wh"]), (83, 50.0, 60.0))
        self.assertEqual((info["capacity"], info["status"], info["limit"]), (76, "Charging", 80))
        self.assertIsNone(info["power_w"])
        self.assertIsNone(info["minutes_left"])

    def test_cycle_count_zero_is_unknown_and_a_positive_count_is_an_int(self):
        self.assertIsNone(hw.battery_info()["cycles"])
        put(self.BAT + "/cycle_count", 212)
        self.assertEqual(hw.battery_info()["cycles"], 212)
        put(self.BAT + "/cycle_count", "n/a")
        self.assertIsNone(hw.battery_info()["cycles"])
        os.remove(self.BAT + "/cycle_count")
        self.assertIsNone(hw.battery_info()["cycles"])

    def test_minutes_left_only_while_discharging_with_a_drain(self):
        put(self.BAT + "/power_now", 19000000)             # 19 W from 38 Wh: two hours
        self.assertIsNone(hw.battery_info()["minutes_left"])            # Charging
        put(self.BAT + "/status", "Discharging")
        info = hw.battery_info()
        self.assertEqual((info["minutes_left"], info["power_w"]), (120, 19.0))
        for drain in (0, -5, "x"):
            put(self.BAT + "/power_now", drain)
            self.assertIsNone(hw.battery_info()["minutes_left"], drain)
        os.remove(self.BAT + "/power_now")
        self.assertIsNone(hw.battery_info()["minutes_left"])
        put(self.BAT + "/power_now", 19000000)
        os.remove(self.BAT + "/energy_now")
        self.assertIsNone(hw.battery_info()["minutes_left"])

    def test_charge_files_are_the_fallback_and_need_the_design_voltage_for_watt_hours(self):
        self.use_charge_files()
        put(self.BAT + "/status", "Discharging")
        put(self.BAT + "/current_now", 1000000)             # 1 A from 2 Ah: two hours
        info = hw.battery_info()
        self.assertEqual((info["health"], info["energy_full_wh"], info["energy_design_wh"]), (80, 60.0, 75.0))
        self.assertEqual(info["minutes_left"], 120)
        os.remove(self.BAT + "/voltage_min_design")
        info = hw.battery_info()
        self.assertEqual((info["health"], info["energy_full_wh"], info["energy_design_wh"]), (80, None, None))
        self.assertEqual(info["minutes_left"], 120)

    def test_energy_files_win_over_charge_files(self):
        put(self.BAT + "/charge_full", 1)
        put(self.BAT + "/charge_full_design", 100)
        self.assertEqual(hw.battery_info()["health"], 83)

    def test_missing_or_unreadable_files_give_none_and_never_raise(self):
        for name in ("energy_full", "energy_full_design", "energy_now"):
            os.remove(f"{self.BAT}/{name}")
        info = hw.battery_info()
        self.assertEqual({k: info[k] for k in ("health", "energy_full_wh", "energy_design_wh", "minutes_left")},
                         dict.fromkeys(("health", "energy_full_wh", "energy_design_wh", "minutes_left")))
        self.assertEqual(info["capacity"], 76)
        put(self.BAT + "/energy_full", "garbage")
        put(self.BAT + "/energy_full_design", 60000000)
        self.assertIsNone(hw.battery_info()["health"])
        put(self.BAT + "/energy_full", 50000000)
        put(self.BAT + "/energy_full_design", 0)
        info = hw.battery_info()
        self.assertEqual((info["health"], info["energy_design_wh"]), (None, 0.0))

    def test_health_is_clamped_to_zero_and_one_hundred(self):
        put(self.BAT + "/energy_full", 70000000)
        self.assertEqual(hw.battery_info()["health"], 100)
        put(self.BAT + "/energy_full", 0)
        self.assertEqual(hw.battery_info()["health"], 0)

    def test_no_battery_is_an_empty_answer(self):
        shutil.rmtree(self.BAT)
        self.assertEqual(hw.battery_info(), {})


class TestGameRules(unittest.TestCase):
    """Reserved matches: @any, @steam:<id>, @path:<program>."""

    process = TestGames.process

    def setUp(self):
        TestGames.setUp(self)
        games._env_cache.clear()
        self.addCleanup(games._env_cache.clear)

    @staticmethod
    def env(**values):
        return b"".join(f"{k}={v}".encode() + b"\0" for k, v in values.items())

    def test_any_matches_processes_a_launcher_marked(self):
        cases = ({"SteamAppId": "730"}, {"HEROIC_APP_NAME": "abc"}, {"LUTRIS_GAME_UUID": "u-1"},
                 {"STEAM_COMPAT_DATA_PATH": "/home/p/.steam/steamapps/compatdata/730"},
                 {"SteamAppId": "0", "SteamGameId": "heroic-abc"})
        for values in cases:
            with self.subTest(values=values):
                games._env_cache.clear()
                path = self.process(1, comm="game", environ=b"PATH=/usr/bin\0" + self.env(**values))
                self.assertEqual(games.scan(["@any"]), "@any")
                shutil.rmtree(path)

    def test_any_needs_a_mark(self):
        self.process(1, comm="game", environ=self.env(SteamAppId="0", HOME="/home/p"))
        self.process(2, comm="other", environ=self.env(SteamGameId="", SteamAppId=""))
        self.process(3, comm="plain")
        self.assertIsNone(games.scan(["@any", "@steam:0"]))

    def test_launchers_and_wine_helpers_are_not_games(self):
        for pid, comm in enumerate(("steamwebhelper", "wineserver", "steam", "fossilize_repla", "services.exe"), 1):
            self.process(pid, comm=comm, environ=self.env(SteamAppId="730", STEAM_COMPAT_DATA_PATH="/c/730"))
        self.assertIsNone(games.scan(["@any", "@steam:730"]))

    def test_steam_id_from_app_id_game_id_and_compat_path(self):
        cases = ({"SteamAppId": "730"}, {"SteamGameId": "730"},
                 {"STEAM_COMPAT_DATA_PATH": "/home/p/.local/share/Steam/steamapps/compatdata/730/"})
        for values in cases:
            with self.subTest(values=values):
                games._env_cache.clear()
                path = self.process(1, comm="game", environ=self.env(**values))
                self.assertEqual(games.scan(["@steam:570", "@steam:730"]), "@steam:730")
                shutil.rmtree(path)

    def test_non_steam_shortcut_id(self):
        shortcut = 0x80000001
        self.process(1, comm="game", environ=self.env(SteamGameId=str((shortcut << 32) | 0x02000000)))
        self.assertEqual(games.scan([f"@steam:{shortcut}"]), "@steam:2147483649")
        self.assertIsNone(games.scan(["@steam:1"]))

    def test_path_matches_the_whole_program_path_only(self):
        self.process(1, comm="game", exe="/opt/g/bin")
        self.process(2, comm="gone", exe="/opt/h/bin (deleted)")
        self.assertEqual(games.scan(["@path:/opt/g/bin"]), "@path:/opt/g/bin")
        self.assertEqual(games.scan(["@path:/opt/h/bin"]), "@path:/opt/h/bin")
        self.assertIsNone(games.scan(["@path:/other/g/bin", "@path:/opt/g"]))

    def test_a_process_named_like_a_rule_does_not_match_it(self):
        self.process(1, comm="@any", argv=("@any",))
        self.process(2, comm="x", argv=("@path:/opt/g/bin",))
        self.assertIsNone(games.scan(["@any", "@path:/opt/g/bin"]))

    def test_plain_names_never_open_environ(self):
        self.process(1, comm="game", environ=self.env(SteamAppId="730"))
        real_open = open
        opened = []

        def tracked(path, *args, **kwargs):
            opened.append(str(path))
            return real_open(path, *args, **kwargs)

        with patch("builtins.open", side_effect=tracked):
            self.assertEqual(games.scan(["game"]), "game")
            self.assertIsNone(games.scan(["absent"]))
        self.assertFalse([p for p in opened if p.endswith("environ")])
        with patch("builtins.open", side_effect=tracked):
            self.assertEqual(games.scan(["@any"]), "@any")
        self.assertTrue([p for p in opened if p.endswith("environ")])

    def test_large_environ_is_cut_and_unreadable_environ_is_no_game(self):
        self.process(1, comm="game", environ=b"X=" + b"a" * (games.ENVIRON_LIMIT + 10) + b"\0SteamAppId=730\0")
        self.assertIsNone(games.scan(["@any"]))
        games._env_cache.clear()
        self.process(2, comm="other", environ=self.env(SteamAppId="730"))
        self.assertEqual(games.scan(["@any"]), "@any")
        games._env_cache.clear()
        real_open = open

        def refuse(path, *args, **kwargs):
            if str(path).endswith("environ"):
                raise PermissionError(path)
            return real_open(path, *args, **kwargs)

        with patch("builtins.open", side_effect=refuse):
            self.assertIsNone(games.scan(["@any"]))

    def test_environ_keeps_only_launcher_variables(self):
        path = self.process(1, environ=self.env(SECRET_TOKEN="x", SteamAppId="730", HOME="/h"))
        self.assertEqual(games._environ(path), {"SteamAppId": "730"})

    def test_list_order_is_priority_with_rules_and_names(self):
        self.process(1, comm="game.exe", environ=self.env(SteamAppId="730"))
        self.process(2, comm="other", environ=self.env(SteamAppId="570"))
        self.assertEqual(games.scan(["game.exe", "@any"]), "game.exe")
        self.assertEqual(games.scan(["@steam:570", "game.exe"]), "@steam:570")
        self.assertEqual(games.scan(["absent", "@steam:730", "@any"]), "@steam:730")

    def test_environ_cache_follows_cmdline_and_start_time(self):
        path = self.process(1, comm="game", environ=self.env(SteamAppId="730"), start=100)
        self.assertEqual(games.scan(["@any"]), "@any")
        with open(path + "/environ", "wb") as f:
            f.write(self.env(HOME="/h"))
        self.assertEqual(games.scan(["@any"]), "@any")          # same process: cached
        put(path + "/stat", "1 (game) S " + " ".join(["0"] * 18) + " 200 0 0")
        self.assertIsNone(games.scan(["@any"]))                 # pid reused by a new process
        with open(path + "/environ", "wb") as f:
            f.write(self.env(SteamAppId="730"))
        with open(path + "/cmdline", "wb") as f:
            f.write(b"/usr/bin/game\0--exec\0")
        self.assertEqual(games.scan(["@any"]), "@any")          # exec rewrote the command line

    def test_environ_cache_is_pruned_after_a_full_pass_only(self):
        self.process(5, comm="game", environ=self.env(SteamAppId="730"))
        self.process(3, comm="other", environ=self.env(SteamAppId="570"))
        self.assertIsNone(games.scan(["@steam:1"]))
        self.assertEqual(set(games._env_cache), {3, 5})
        games._env_cache[99] = (("", ""), {})
        self.assertEqual(games.scan(["@steam:730"]), "@steam:730")   # early return: nothing dropped
        self.assertIn(99, games._env_cache)
        self.assertIsNone(games.scan(["@steam:1"]))
        self.assertEqual(set(games._env_cache), {3, 5})

    def test_environ_cache_is_emptied_once_no_rule_reads_environ(self):
        self.process(5, comm="game", environ=self.env(SteamAppId="730"))
        for later in (["game"], []):
            with self.subTest(later=later):
                self.assertEqual(games.scan(["@any"]), "@any")
                self.assertEqual(set(games._env_cache), {5})
                games.scan(later)
                self.assertEqual(games._env_cache, {})

    def test_environ_cache_has_a_size_cap(self):
        for pid in range(games.ENV_CACHE_MAX):
            games._env_cache[100000 + pid] = (("", ""), {})
        self.process(1, comm="game", environ=self.env(SteamAppId="730"))
        self.assertEqual(games.scan(["@any"]), "@any")
        self.assertLessEqual(len(games._env_cache), games.ENV_CACHE_MAX)

    def test_incomplete_scan_with_rules(self):
        self.process(1, comm="game", environ=self.env(SteamAppId="730"))
        games._env_cache[99] = (("", ""), {})
        with patch.object(games.time, "monotonic", side_effect=(0.0, 0.51)):
            self.assertIs(games.scan(["@any"]), games.INCOMPLETE)
        self.assertIn(99, games._env_cache)


class TestGameMatchForms(unittest.TestCase):
    GOOD = ("@any", "@steam:730", "@steam:4294967295", "@steam:" + "9" * 20, "@path:/opt/game/bin/game",
            "@path:/opt/My Game/Game")
    BAD = ("@", "@steam:", "@steam:0", "@steam:012", "@steam:12ab", "@steam:" + "9" * 21, "@steam:\u0661",
           "@path:rel/x", "@path:/a/../b", "@path:/a/", "@path:/", "@path:" + "/a" * 200, "@path:/a\nb",
           "@path:", "@unknown", "@any ", "@ANY")

    def test_valid_forms(self):
        for value in self.GOOD:
            with self.subTest(value=value):
                self.assertTrue(config.valid_game_match(value))
                self.assertEqual(config.normalize_game_match("  " + value + " "), value)
        for value in self.BAD:
            with self.subTest(value=value):
                self.assertFalse(config.valid_game_match(value))

    def test_errors_name_the_form(self):
        for value, error in (("@steam:abc", "Invalid Steam app ID"), ("@steam:0", "Invalid Steam app ID"),
                             ("@path:rel", "Invalid program path"), ("@path:/a/../b", "Invalid program path"),
                             ("@unknown", "Invalid game executable name"), ("@", "Invalid game executable name")):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, f"^{error}$"):
                config.normalize_game_match(value)

    def test_paths_keep_case_and_names_keep_old_rules(self):
        self.assertEqual(config.normalize_game_match("@path:/Opt/Game"), "@path:/Opt/Game")
        self.assertEqual(config.normalize_game_match(r"C:\Games\GAME.EXE"), "game.exe")
        self.assertEqual(config.normalize_game_match("/games/Native"), "native")

    def test_load_keeps_valid_rules_and_drops_bad_ones(self):
        data = {"game_profiles": [{"match": m, "profile": None, "mode": None}
                                  for m in ("@any", "@steam:730", "@path:/opt/g", "@steam:0", "@path:x",
                                            "@nope", "game.exe")]}
        config.sanitize_settings(data)
        self.assertEqual([b["match"] for b in data["game_profiles"]],
                         ["@any", "@steam:730", "@path:/opt/g", "game.exe"])


class TestGameScanOrder(unittest.TestCase):
    def test_specific_binding_before_any_before_one_that_changes_nothing(self):
        bindings = [{"match": "steam"}, {"match": "@any"}, {"match": "game.exe"}, {"match": "@steam:730"}]
        effects = {"steam": None, "@any": (1, None), "game.exe": (2, None), "@steam:730": (2, None)}
        self.assertEqual([b["match"] for b in daemon.game_scan_order(bindings, effects)],
                         ["game.exe", "@steam:730", "@any", "steam"])
        effects["@any"] = None
        self.assertEqual([b["match"] for b in daemon.game_scan_order(bindings, effects)][-2:], ["steam", "@any"])


class TestGameConfig(Base):
    def clean(self, **extra):
        data = {"kbd_profiles": {"1": {"name": "A", "aura": {"mode": "static", "color": [1, 2, 3]},
                                       "brightness": 2}}, **extra}
        config.sanitize_settings(data)
        return data

    def test_defaults_are_none(self):
        for key in ("game_mode", "game_profile", "battery_kbd_profile"):
            self.assertIsNone(config.DEFAULT[key])
            self.assertIsNone(self.clean()[key])

    def test_old_bindings_load_with_mode_none(self):
        data = self.clean(game_profiles=[{"match": "old.exe", "profile": "1"}])
        self.assertEqual(data["game_profiles"], [{"match": "old.exe", "profile": "1", "mode": None}])

    def test_binding_mode_is_kept_only_for_an_existing_mode(self):
        data = self.clean(game_profiles=[
            {"match": "a", "profile": None, "mode": 1}, {"match": "b", "profile": "1", "mode": 99},
            {"match": "c", "profile": "9", "mode": True}, {"match": "d", "profile": "1", "mode": "1"},
            {"match": "e", "profile": "1", "mode": 2}, {"match": "a", "profile": "1", "mode": 0}])
        self.assertEqual(data["game_profiles"], [
            {"match": "a", "profile": None, "mode": 1}, {"match": "b", "profile": "1", "mode": None},
            {"match": "c", "profile": None, "mode": None}, {"match": "d", "profile": "1", "mode": None},
            {"match": "e", "profile": "1", "mode": 2}])

    def test_game_defaults_and_battery_profile_are_checked(self):
        data = self.clean(game_mode=1, game_profile="1", battery_kbd_profile="1")
        self.assertEqual((data["game_mode"], data["game_profile"], data["battery_kbd_profile"]), (1, "1", "1"))
        for bad in (99, True, "1", [], {}, 1.5):
            data = self.clean(game_mode=bad)
            self.assertIsNone(data["game_mode"], bad)
        for bad in ("9", 1, True, [], {}):
            data = self.clean(game_profile=bad, battery_kbd_profile=bad)
            self.assertEqual((data["game_profile"], data["battery_kbd_profile"]), (None, None), bad)

    def test_remove_mode_clears_every_reference(self):
        c = config.Config()
        new = c.add_mode(hw.TURBO)
        other = c.add_mode(hw.TURBO)
        c["game_mode"] = new
        c["game_profiles"] = [{"match": "a", "profile": None, "mode": new},
                              {"match": "b", "profile": None, "mode": other}]
        c.remove_mode(new)
        self.assertIsNone(c["game_mode"])
        self.assertEqual([b["mode"] for b in c["game_profiles"]], [None, other])
        c["game_mode"] = other
        c.remove_mode(other)
        self.assertIsNone(c["game_mode"])
        self.assertEqual([b["mode"] for b in c["game_profiles"]], [None, None])

    def test_new_keys_survive_save_and_load(self):
        c = config.Config()
        c["kbd_profiles"] = self.clean()["kbd_profiles"]
        c["game_profile"], c["battery_kbd_profile"], c["game_mode"] = "1", "1", 1
        c["game_profiles"] = [{"match": "a", "profile": None, "mode": 1}]
        c.save()
        loaded = config.Config()
        self.assertEqual((loaded["game_profile"], loaded["battery_kbd_profile"], loaded["game_mode"]), ("1", "1", 1))
        self.assertEqual(loaded["game_profiles"], [{"match": "a", "profile": None, "mode": 1}])


PROFILE_FILE = R + hw.PLATFORM_PROFILE


class GameDaemon(Base):
    """A service with a custom mode (id 3, a Turbo copy) and one bound game."""

    custom = 3

    def make(self, mode=hw.TURBO, profile=None, binding_mode="unset"):
        d = daemon.Daemon(config.Config())
        d.cfg["mode_ac"], d.cfg["mode_battery"] = hw.BALANCED, hw.SILENT
        d.reapply()
        d.cfg.save()
        if not d.cfg.has_mode(self.custom):
            self.assertEqual(d.cfg.add_mode(hw.TURBO), self.custom)
        d.cfg.mode(self.custom)["name"] = "Arena"
        d.cfg["game_profiles"] = []
        d.cfg["game_mode"] = None
        if binding_mode != "unset" or mode is not None:
            d.handle({"cmd": "game_bind", "match": "game.exe", "profile": profile,
                      "mode": mode if binding_mode == "unset" else binding_mode})
        else:
            d.handle({"cmd": "game_bind", "match": "game.exe"})
        return d

    def running(self):
        return get(PROFILE_FILE)

    def unplug(self, d):
        put(R + "/sys/class/power_supply/ADP0/online", 0)
        d.tick()

    def plug(self, d):
        put(R + "/sys/class/power_supply/ADP0/online", 1)
        d.tick()


class TestGameMode(GameDaemon):
    def test_game_mode_is_applied_and_the_source_mode_comes_back(self):
        d = self.make()
        self.assertEqual(self.running(), "balanced")
        d.follow_game("game.exe")
        self.assertEqual(self.running(), "performance")
        self.assertEqual(d.cfg["mode"], hw.TURBO)
        self.assertEqual((d.cfg["mode_ac"], d.cfg["mode_battery"]), (hw.BALANCED, hw.SILENT))
        loaded = config.Config()
        self.assertEqual((loaded["mode_ac"], loaded["mode_battery"]), (hw.BALANCED, hw.SILENT))
        self.assertEqual(d.status()["game_active"], {"match": "game.exe", "profile": None, "mode": hw.TURBO})
        self.assertEqual(d.status()["mode"], hw.TURBO)
        d.follow_game(None)
        self.assertEqual(self.running(), "balanced")
        self.assertEqual(d.cfg["mode"], hw.BALANCED)
        self.assertIsNone(d.status()["game_active"])

    def test_status_says_the_service_takes_game_rules(self):
        self.assertIs(self.make().status()["game_rules"], True)

    def test_a_game_without_a_mode_leaves_the_mode_alone(self):
        d = self.make(mode=None)
        with patch.object(hw, "set_profile") as write:
            d.follow_game("game.exe")
            d.follow_game(None)
        write.assert_not_called()

    def test_game_default_mode_fills_in_and_a_binding_mode_wins(self):
        d = self.make(mode=None)
        d.handle({"cmd": "set_game_defaults", "mode": hw.SILENT})
        d.follow_game("game.exe")
        self.assertEqual(self.running(), "quiet")
        d.follow_game(None)
        d.handle({"cmd": "game_bind", "match": "game.exe", "mode": hw.TURBO})
        d.follow_game("game.exe")
        self.assertEqual(self.running(), "performance")

    def test_charger_change_during_a_game_keeps_the_game_mode(self):
        d = self.make()
        d.follow_game("game.exe")
        self.unplug(d)
        self.assertEqual(self.running(), "performance")
        self.assertEqual(d.cfg["mode"], hw.TURBO)
        self.plug(d)
        self.assertEqual(self.running(), "performance")
        self.unplug(d)
        d.follow_game(None)                         # the game ends on battery: the battery source mode
        self.assertEqual(self.running(), "quiet")
        self.assertEqual((d.cfg["mode_ac"], d.cfg["mode_battery"]), (hw.BALANCED, hw.SILENT))

    def test_reapply_during_a_game_keeps_the_game_mode(self):
        d = self.make()
        d.follow_game("game.exe")
        put(PROFILE_FILE, "balanced")               # the firmware forgot it over sleep
        d.handle({"cmd": "reapply"})
        self.assertEqual(self.running(), "performance")
        d.reapply(at_boot=True)
        self.assertEqual(self.running(), "performance")

    def test_pending_source_mode_retry_applies_the_game_mode(self):
        d = self.make()
        d.follow_game("game.exe")
        with patch.object(hw, "set_profile", side_effect=OSError(errno.EBUSY, "busy")):
            self.unplug(d)
        self.assertTrue(d.source_mode_pending)
        d.ticks = daemon.ECO_RETRY_TICKS - 1
        d.tick()
        self.assertFalse(d.source_mode_pending)
        self.assertEqual(self.running(), "performance")
        self.assertEqual(d.cfg["mode_battery"], hw.SILENT)

    def test_a_manual_mode_choice_is_not_undone(self):
        for how in ("set_mode", "cycle_mode", "rog_key", "fan_key"):
            with self.subTest(how=how):
                d = self.make()
                d.follow_game("game.exe")
                if how == "set_mode":
                    d.handle({"cmd": "set_mode", "mode": hw.SILENT})
                elif how == "cycle_mode":
                    d.handle({"cmd": "cycle_mode"})
                else:
                    d.cycle_key_mode(how)
                chosen = self.running()
                self.assertNotEqual(d.cfg["mode"], hw.TURBO)         # the game's mode no longer runs
                if how == "set_mode":
                    self.assertEqual(chosen, "quiet")
                    self.assertEqual(d.cfg["mode_ac"], hw.SILENT)       # saved as the source mode, as before
                self.assertIsNone(d.status()["game_active"]["mode"])
                with patch.object(hw, "set_profile") as write:
                    d.tick()
                    d.handle({"cmd": "set_game_defaults", "mode": hw.TURBO})
                    d.follow_game("game.exe")
                    d.follow_game(None)                                  # the game exits: nothing is forced back
                write.assert_not_called()
                self.assertEqual(self.running(), chosen)

    def test_an_override_holds_across_reapply_and_charger_change_until_the_game_exits(self):
        d = self.make()
        d.follow_game("game.exe")
        d.handle({"cmd": "set_mode", "mode": hw.SILENT})
        d.reapply()
        self.assertEqual(self.running(), "quiet")
        self.unplug(d)
        self.assertEqual(self.running(), "quiet")                       # the battery source mode, not the game's
        d.follow_game(None)
        d.follow_game("game.exe")                                       # a new run of the game: forced again
        self.assertEqual(self.running(), "performance")

    def test_an_external_profile_change_counts_as_an_override(self):
        d = self.make()
        d.follow_game("game.exe")
        put(PROFILE_FILE, "quiet")                                      # Fn+F5 or the desktop's power profile
        d.tick()
        self.assertTrue(d.game_mode_overridden)
        self.assertEqual(d.cfg["mode_ac"], hw.SILENT)
        with patch.object(hw, "set_profile") as write:
            d.tick()
            d.tick()
            d.follow_game("game.exe")
        write.assert_not_called()
        self.assertEqual(self.running(), "quiet")
        self.assertIsNone(d.status()["game_active"]["mode"])

    def test_changing_the_defaults_or_binding_of_the_running_game_applies_at_once(self):
        d = self.make(mode=None)
        d.follow_game("game.exe")                                       # nothing to do yet
        self.assertEqual(self.running(), "balanced")
        d.handle({"cmd": "set_game_defaults", "mode": hw.TURBO})
        self.assertEqual(self.running(), "performance")
        d.handle({"cmd": "game_bind", "match": "game.exe", "mode": hw.SILENT})
        self.assertEqual(self.running(), "quiet")
        self.assertEqual(d.status()["game_active"]["mode"], hw.SILENT)
        d.handle({"cmd": "game_bind", "match": "game.exe"})             # back to the default
        self.assertEqual(self.running(), "performance")
        d.handle({"cmd": "set_game_defaults"})                          # no default: the source mode returns
        self.assertEqual(self.running(), "balanced")
        d.handle({"cmd": "game_bind", "match": "game.exe", "mode": hw.TURBO})
        d.handle({"cmd": "game_unbind", "match": "game.exe"})
        self.assertEqual(self.running(), "balanced")
        self.assertIsNone(d.game_active)

    def test_an_override_survives_a_default_change_and_clears_on_exit(self):
        d = self.make()
        d.follow_game("game.exe")
        d.handle({"cmd": "set_mode", "mode": hw.SILENT})
        d.handle({"cmd": "set_game_defaults", "mode": self.custom})
        d.handle({"cmd": "game_bind", "match": "game.exe", "mode": hw.TURBO})
        self.assertEqual(self.running(), "quiet")
        d.follow_game(None)
        self.assertFalse(d.game_mode_overridden)

    def test_a_failed_game_mode_is_reported_once_and_not_retried_every_tick(self):
        d = self.make()
        with patch.object(hw, "set_profile", side_effect=OSError(errno.EBUSY, "busy")) as write:
            d.follow_game("game.exe")
            calls = write.call_count
            for _ in range(5):
                d.tick()
            d.follow_game("game.exe")
            self.assertEqual(write.call_count, calls)
        self.assertTrue(d.notice.startswith("Could not apply the game performance mode: "))
        self.assertFalse(d.source_mode_pending)
        d.follow_game(None)
        self.assertEqual(self.running(), "balanced")

    def test_removing_the_game_mode_clears_references_and_restores_the_source_mode(self):
        d = self.make(mode=self.custom)
        d.handle({"cmd": "set_game_defaults", "mode": self.custom})
        d.follow_game("game.exe")
        self.assertEqual(self.running(), "performance")
        d.handle({"cmd": "remove_mode", "mode": self.custom})
        loaded = config.Config()
        self.assertIsNone(loaded["game_mode"])
        self.assertEqual(loaded["game_profiles"], [{"match": "game.exe", "profile": None, "mode": None}])
        self.assertEqual(self.running(), "balanced")
        self.assertIsNone(d.game_active)

    def test_removing_another_mode_keeps_the_game_mode_running(self):
        d = self.make()
        spare = d.cfg.add_mode(hw.SILENT)
        d.follow_game("game.exe")
        d.handle({"cmd": "remove_mode", "mode": spare})
        self.assertEqual(self.running(), "performance")
        self.assertEqual(d.cfg["mode"], hw.TURBO)

    def test_game_without_lighting_profile_leaves_the_keyboard_alone(self):
        d = self.make()
        d.cfg["aura"] = {"mode": "static", "color": [1, 2, 3]}
        with patch.object(d, "apply_aura") as apply, patch.object(hw, "set_kbd_brightness") as brightness:
            d.follow_game("game.exe")
            d.follow_game(None)
        apply.assert_not_called()
        brightness.assert_not_called()

    def test_default_profile_lights_bindings_without_their_own(self):
        d = self.make(mode=None)
        d.cfg["aura"] = {"mode": "static", "color": [1, 2, 3]}
        d.cfg["kbd_profiles"]["1"] = {"name": "Red", "aura": {"mode": "static", "color": [200, 0, 0]},
                                      "brightness": 1}
        d.cfg["kbd_profiles"]["2"] = {"name": "Blue", "aura": {"mode": "static", "color": [0, 0, 200]},
                                      "brightness": 2}
        d.handle({"cmd": "set_game_defaults", "profile": "1"})
        with patch.object(d, "apply_aura") as apply:
            d.follow_game("game.exe")
            self.assertEqual(apply.call_args.args[0]["color"], [200, 0, 0])
            d.handle({"cmd": "game_bind", "match": "game.exe", "profile": "2"})      # the binding's own wins
            self.assertEqual(apply.call_args.args[0]["color"], [0, 0, 200])
            d.follow_game(None)
            self.assertEqual(apply.call_args.args[0], d.cfg["aura"])
        self.assertEqual(hw.kbd_brightness()[0], 3)

    def test_status_carries_the_new_game_fields(self):
        d = self.make()
        d.handle({"cmd": "set_game_defaults", "mode": self.custom})
        status = d.status()
        self.assertEqual((status["game_mode"], status["game_profile"], status["battery_kbd_profile"]),
                         (self.custom, None, None))
        self.assertEqual(status["game_profiles"], [{"match": "game.exe", "profile": None, "mode": hw.TURBO}])
        self.assertIsNone(status["game_active"])


class TestGameCommands(GameDaemon):
    def test_game_bind_is_an_upsert_with_profile_and_mode(self):
        d = self.make(mode=None)
        d.cfg["kbd_profiles"]["1"] = {"name": "A", "aura": {"mode": "static", "color": [1, 2, 3]}, "brightness": 1}
        self.assertEqual(d.handle({"cmd": "game_bind", "match": "Game.EXE", "profile": "1", "mode": hw.SILENT}), {})
        self.assertEqual(config.Config()["game_profiles"], [{"match": "game.exe", "profile": "1", "mode": hw.SILENT}])
        d.handle({"cmd": "game_bind", "match": "game.exe"})                    # replaces both fields
        self.assertEqual(config.Config()["game_profiles"], [{"match": "game.exe", "profile": None, "mode": None}])

    def test_game_bind_rejects_unknown_ids_without_changing_anything(self):
        d = self.make(mode=None)
        before = copy.deepcopy(d.cfg.data)
        for field, bad, error in (("profile", "9", "Unknown keyboard profile"), ("profile", 1, "Unknown keyboard profile"),
                                  ("mode", 99, "No such mode: 99"), ("mode", True, "No such mode: True"),
                                  ("mode", "1", "No such mode: 1"), ("mode", [1], r"No such mode: \[1\]")):
            with self.subTest(field=field, bad=bad), self.assertRaisesRegex(ValueError, f"^{error}$"):
                d.handle({"cmd": "game_bind", "match": "x", field: bad})
        self.assertEqual(d.cfg.data, before)

    def test_set_game_defaults_writes_both_keys_and_validates(self):
        d = self.make(mode=None)
        d.cfg["kbd_profiles"]["1"] = {"name": "A", "aura": {"mode": "static", "color": [1, 2, 3]}, "brightness": 1}
        d.handle({"cmd": "set_game_defaults", "mode": hw.SILENT, "profile": "1"})
        loaded = config.Config()
        self.assertEqual((loaded["game_mode"], loaded["game_profile"]), (hw.SILENT, "1"))
        d.handle({"cmd": "set_game_defaults", "mode": hw.TURBO})               # both are always written
        loaded = config.Config()
        self.assertEqual((loaded["game_mode"], loaded["game_profile"]), (hw.TURBO, None))
        with self.assertRaisesRegex(ValueError, "^Unknown keyboard profile$"):
            d.handle({"cmd": "set_game_defaults", "profile": "9"})
        with self.assertRaisesRegex(ValueError, "^No such mode: 77$"):
            d.handle({"cmd": "set_game_defaults", "mode": 77})
        self.assertEqual((config.Config()["game_mode"], config.Config()["game_profile"]), (hw.TURBO, None))

    def test_set_source_mode_applies_only_for_the_current_source(self):
        d = self.make(mode=None)
        d.handle({"cmd": "set_source_mode", "source": "battery", "mode": hw.TURBO})
        self.assertEqual(self.running(), "balanced")                           # on AC: only stored
        self.assertEqual(config.Config()["mode_battery"], hw.TURBO)
        d.handle({"cmd": "set_source_mode", "source": "ac", "mode": hw.SILENT})
        self.assertEqual(self.running(), "quiet")
        self.assertEqual((config.Config()["mode_ac"], d.cfg["mode"]), (hw.SILENT, hw.SILENT))
        self.unplug(d)
        self.assertEqual(self.running(), "performance")

    def test_set_source_mode_waits_for_a_game_mode_in_force(self):
        d = self.make()
        d.follow_game("game.exe")
        d.handle({"cmd": "set_source_mode", "source": "ac", "mode": hw.SILENT})
        self.assertEqual(self.running(), "performance")
        self.assertEqual(config.Config()["mode_ac"], hw.SILENT)
        d.follow_game(None)
        self.assertEqual(self.running(), "quiet")

    def test_set_source_mode_validates_and_undoes_a_refused_write(self):
        d = self.make(mode=None)
        for bad, error in (("ac ", "Power source must be 'ac', 'battery' or 'usbc'"),
                           (None, "Power source must be 'ac', 'battery' or 'usbc'"),
                           (1, "Power source must be 'ac', 'battery' or 'usbc'")):
            with self.assertRaisesRegex(ValueError, f"^{error}$"):
                d.handle({"cmd": "set_source_mode", "source": bad, "mode": 0})
        for bad in (None, 99, True, "1", []):
            with self.assertRaisesRegex(ValueError, "^No such mode: "):
                d.handle({"cmd": "set_source_mode", "source": "ac", "mode": bad})
        with patch.object(hw, "set_profile", side_effect=OSError(errno.EBUSY, "busy")), self.assertRaises(OSError):
            d.handle({"cmd": "set_source_mode", "source": "ac", "mode": hw.TURBO})
        self.assertEqual((d.cfg["mode_ac"], config.Config()["mode_ac"]), (hw.BALANCED, hw.BALANCED))


    def test_a_running_binding_without_effect_does_not_hide_a_later_game_with_one(self):
        d = self.make(mode=None)
        d.cfg["game_profiles"] = []
        d.handle({"cmd": "game_bind", "match": "steam"})                       # bound, changes nothing
        d.handle({"cmd": "game_bind", "match": "game.exe", "mode": hw.TURBO})
        self.assertEqual([b["match"] for b in d.cfg["game_profiles"]], ["steam", "game.exe"])
        running = {"steam", "game.exe"}
        now = [0.0]

        def sleep(seconds):
            now[0] += seconds
            if now[0] > 1:
                raise KeyboardInterrupt()

        # like games.scan: the first running match in the order it is given
        with patch.object(games, "scan_bounded", side_effect=lambda m: next((x for x in m if x in running), None)), \
                patch.object(d, "settle_sleep", side_effect=sleep), patch.object(d, "tick"), \
                patch.object(daemon.time, "monotonic", side_effect=lambda: now[0]):
            with self.assertRaises(KeyboardInterrupt):
                d.watch()
        self.assertEqual(d.game_active, {"match": "game.exe", "profile": None})
        self.assertEqual(d.game_mode_id, hw.TURBO)
        self.assertEqual(self.running(), "performance")


    def test_game_bind_applies_at_once_to_a_running_game_that_was_inactive(self):
        d = self.make(mode=None)
        d.follow_game("game.exe")                      # found running, but it changes nothing
        self.assertIsNone(d.game_active)
        self.assertEqual(self.running(), "balanced")
        d.handle({"cmd": "game_bind", "match": "game.exe", "mode": hw.TURBO})
        self.assertEqual(self.running(), "performance")   # before any new scan
        self.assertEqual(d.game_active["match"], "game.exe")

    def test_remove_mode_applies_the_mode_once(self):
        d = self.make(mode=self.custom)
        d.follow_game("game.exe")                      # the game runs in the mode that gets removed
        self.assertEqual(self.running(), "performance")
        with patch.object(hw, "set_profile", wraps=hw.set_profile) as write:
            d.handle({"cmd": "remove_mode", "mode": self.custom})
        self.assertEqual(write.call_count, 1)
        self.assertEqual(self.running(), "balanced")
        d.follow_game(None)
        d.handle({"cmd": "game_bind", "match": "game.exe"})
        with patch.object(hw, "set_profile", wraps=hw.set_profile) as write:
            d.handle({"cmd": "remove_mode", "mode": d.cfg.add_mode(hw.TURBO)})   # no game involved
        self.assertEqual(write.call_count, 1)


class KeyboardDaemon(Base):
    def make(self, battery=True):
        d = daemon.Daemon(config.Config())
        d.cfg["aura"] = {"mode": "static", "color": [1, 2, 3]}
        d.cfg["kbd_brightness"] = 3
        d.cfg["kbd_profiles"] = {
            "1": {"name": "Saver", "aura": {"mode": "static", "color": [10, 0, 0]}, "brightness": 1},
            "2": {"name": "Game", "aura": {"mode": "static", "color": [0, 0, 200]}, "brightness": 2}}
        if battery:
            d.cfg["battery_kbd_profile"] = "1"
        d.cfg.save()
        return d

    def set_ac(self, d, online):
        put(R + "/sys/class/power_supply/ADP0/online", 1 if online else 0)
        d.tick()

    def color(self, apply):
        return apply.call_args.args[0]["color"]


class TestBatteryKeyboardProfile(KeyboardDaemon):
    def test_profile_shows_on_battery_and_the_saved_lighting_returns_on_ac(self):
        d = self.make()
        with patch.object(d, "apply_aura") as apply:
            self.set_ac(d, False)
            self.assertEqual(self.color(apply), [10, 0, 0])
            self.assertIs(apply.call_args.kwargs["keep"], False)
            self.assertEqual(hw.kbd_brightness()[0], 1)
            self.assertEqual(d.cfg["aura"], {"mode": "static", "color": [1, 2, 3]})
            self.assertEqual(d.cfg["kbd_brightness"], 3)
            self.assertEqual(config.Config()["kbd_brightness"], 3)
            self.set_ac(d, True)
            self.assertEqual(self.color(apply), [1, 2, 3])
            self.assertEqual(hw.kbd_brightness()[0], 3)
        self.assertEqual(config.Config()["aura"], {"mode": "static", "color": [1, 2, 3]})

    def test_nothing_is_written_while_the_profile_is_unset(self):
        d = self.make(battery=False)
        with patch.object(d, "apply_aura") as apply:
            self.set_ac(d, False)
            self.set_ac(d, True)
        apply.assert_not_called()
        self.assertEqual(hw.kbd_brightness()[0], 3)

    def test_boot_and_resume_on_battery_show_the_profile_without_storing_it(self):
        d = self.make()
        put(R + "/sys/class/power_supply/ADP0/online", 0)
        restarted = daemon.Daemon(config.Config())
        with patch.object(restarted, "apply_aura") as apply:
            restarted.reapply(at_boot=True)
        self.assertEqual(self.color(apply), [10, 0, 0])
        self.assertIs(apply.call_args.kwargs["keep"], False)
        self.assertEqual(hw.kbd_brightness()[0], 1)

    def test_game_lighting_has_priority_and_the_battery_profile_returns_after_the_game(self):
        d = self.make()
        d.cfg["game_profiles"] = [{"match": "game.exe", "profile": "2", "mode": None}]
        with patch.object(d, "apply_aura") as apply:
            self.set_ac(d, False)
            d.follow_game("game.exe")
            self.assertEqual(self.color(apply), [0, 0, 200])
            self.assertEqual(hw.kbd_brightness()[0], 2)
            d.reapply()
            self.assertEqual(self.color(apply), [0, 0, 200])
            d.follow_game(None)
            self.assertEqual(self.color(apply), [10, 0, 0])
            self.assertEqual(hw.kbd_brightness()[0], 1)
            self.set_ac(d, True)
            d.follow_game("game.exe")                    # a game on AC: its profile, then the saved lighting
            self.assertEqual(self.color(apply), [0, 0, 200])
            d.follow_game(None)
            self.assertEqual(self.color(apply), [1, 2, 3])

    def test_unplugging_during_a_game_keeps_the_game_lighting_and_leaves_it_to_the_battery_profile_after(self):
        d = self.make()
        d.cfg["game_profiles"] = [{"match": "game.exe", "profile": "2", "mode": None}]
        with patch.object(d, "apply_aura") as apply:
            d.follow_game("game.exe")
            self.set_ac(d, False)
            self.assertEqual(self.color(apply), [0, 0, 200])
            calls = apply.call_count
            self.assertEqual(d.lighting_key(), ("game", "2"))
            d.follow_game(None)
            self.assertGreater(apply.call_count, calls)
            self.assertEqual(self.color(apply), [10, 0, 0])

    def test_a_manual_lighting_change_overrides_it_until_the_power_source_changes(self):
        d = self.make()
        with patch.object(d, "apply_aura") as apply:
            self.set_ac(d, False)
            d.handle({"cmd": "set_aura", "mode": "static", "color": [5, 6, 7]})
            self.assertEqual(self.color(apply), [5, 6, 7])
            calls = apply.call_count
            d.tick()
            d.tick()
            self.assertEqual(apply.call_count, calls)
            self.assertEqual(d.effective_aura()["color"], [5, 6, 7])
            self.assertIsNone(d.lighting_key())
            d.reapply()                                   # resume: the user's own choice, stored as before
            self.assertEqual(self.color(apply), [5, 6, 7])
            self.assertIs(apply.call_args.kwargs["keep"], True)
            self.set_ac(d, True)
            self.assertEqual(self.color(apply), [5, 6, 7])
            self.set_ac(d, False)
            self.assertEqual(self.color(apply), [10, 0, 0])
            self.assertEqual(d.lighting_key(), ("battery", "1"))

    def test_a_brightness_change_overrides_it_too(self):
        d = self.make()
        with patch.object(d, "apply_aura"):
            self.set_ac(d, False)
            d.handle({"cmd": "set_kbd", "brightness": 0})
            self.assertEqual(hw.kbd_brightness()[0], 0)
            self.assertIsNone(d.lighting_key())
            self.assertEqual(d.effective_brightness(), 0)
            d.tick()
        self.assertEqual(hw.kbd_brightness()[0], 0)

    def test_setting_and_clearing_the_profile_takes_effect_at_once(self):
        d = self.make(battery=False)
        with patch.object(d, "apply_aura") as apply:
            d.handle({"cmd": "set_battery_kbd_profile", "profile": "1"})          # on AC: stored only
            apply.assert_not_called()
            self.assertEqual(config.Config()["battery_kbd_profile"], "1")
            self.set_ac(d, False)
            self.assertEqual(self.color(apply), [10, 0, 0])
            d.handle({"cmd": "set_battery_kbd_profile", "profile": "2"})
            self.assertEqual(self.color(apply), [0, 0, 200])
            self.assertEqual(hw.kbd_brightness()[0], 2)
            d.handle({"cmd": "set_battery_kbd_profile"})
            self.assertEqual(self.color(apply), [1, 2, 3])
            self.assertEqual(hw.kbd_brightness()[0], 3)
            self.assertIsNone(config.Config()["battery_kbd_profile"])
            self.assertEqual(d.status()["battery_kbd_profile"], None)

    def test_setting_the_profile_clears_an_earlier_override(self):
        d = self.make()
        with patch.object(d, "apply_aura") as apply:
            self.set_ac(d, False)
            d.handle({"cmd": "set_aura", "mode": "static", "color": [5, 6, 7]})
            d.handle({"cmd": "set_battery_kbd_profile", "profile": "2"})
            self.assertEqual(self.color(apply), [0, 0, 200])

    def test_saving_over_the_shown_profile_rewrites_it(self):
        d = self.make()
        with patch.object(d, "apply_aura") as apply:
            self.set_ac(d, False)
            calls = apply.call_count
            d.handle({"cmd": "kbd_profile_rename", "id": "1", "name": "Saver 2"})
            self.assertEqual(apply.call_count, calls)
            d.cfg["aura"] = {"mode": "static", "color": [30, 0, 0]}
            d.handle({"cmd": "kbd_profile_save", "name": "Saver 2", "id": "1"})
            self.assertEqual(self.color(apply), [30, 0, 0])
            self.assertIs(apply.call_args.kwargs["keep"], False)

    def test_choosing_a_profile_wins_over_the_shown_battery_profile_until_the_source_changes(self):
        d = self.make()
        with patch.object(d, "apply_aura") as apply:
            self.set_ac(d, False)
            d.handle({"cmd": "kbd_profile_apply", "id": "2"})
            self.assertEqual(self.color(apply), [0, 0, 200])
            self.assertEqual(hw.kbd_brightness()[0], 2)
            self.assertIs(apply.call_args.kwargs.get("keep", True), True)
            self.assertIsNone(d.lighting_key())
            self.assertEqual(d.cfg["aura"]["color"], [0, 0, 200])
            calls = apply.call_count
            d.tick()
            self.assertEqual(apply.call_count, calls)
            d.handle({"cmd": "kbd_profile_apply", "id": None})            # "no profile": the lighting from before
            self.assertEqual(self.color(apply), [1, 2, 3])
            self.assertEqual(hw.kbd_brightness()[0], 3)
            self.assertIsNone(d.lighting_key())
            self.assertEqual(d.effective_aura()["color"], [1, 2, 3])
            self.set_ac(d, True)
            self.set_ac(d, False)
            self.assertEqual(d.lighting_key(), ("battery", "1"))            # the profile is back after a replug

    def test_deleting_the_profile_clears_the_setting_and_restores_the_lighting(self):
        d = self.make()
        d.cfg["game_profile"] = "1"
        d.cfg["game_profiles"] = [{"match": "a", "profile": "1", "mode": hw.TURBO}]
        with patch.object(d, "apply_aura") as apply:
            self.set_ac(d, False)
            d.handle({"cmd": "kbd_profile_delete", "id": "1"})
            self.assertEqual(self.color(apply), [1, 2, 3])
        loaded = config.Config()
        self.assertEqual((loaded["battery_kbd_profile"], loaded["game_profile"]), (None, None))
        self.assertEqual(loaded["game_profiles"], [{"match": "a", "profile": None, "mode": hw.TURBO}])

    def test_manual_lighting_during_a_game_does_not_override_the_unshown_battery_profile(self):
        d = self.make()
        d.cfg["game_profiles"] = [{"match": "game.exe", "profile": "2", "mode": None}]
        with patch.object(d, "apply_aura") as apply:
            self.set_ac(d, False)
            d.follow_game("game.exe")
            self.assertEqual(self.color(apply), [0, 0, 200])
            d.handle({"cmd": "set_aura", "mode": "static", "color": [5, 6, 7]})
            self.assertIsNone(d.battery_override)                  # the battery profile was never shown
            d.follow_game(None)
            self.assertEqual(self.color(apply), [10, 0, 0])
            self.assertEqual(d.lighting_key(), ("battery", "1"))

    def test_manual_lighting_on_battery_without_a_game_still_overrides_the_battery_profile(self):
        d = self.make()
        with patch.object(d, "apply_aura"):
            self.set_ac(d, False)
            d.handle({"cmd": "set_aura", "mode": "static", "color": [5, 6, 7]})
        self.assertIsNotNone(d.battery_override)
        self.assertIsNone(d.lighting_key())

    def test_deleting_the_active_persistent_profile_keeps_the_game_lighting(self):
        d = self.make(battery=False)
        d.cfg["kbd_profiles"]["3"] = {"name": "Mine", "aura": {"mode": "static", "color": [7, 7, 7]}, "brightness": 3}
        d.handle({"cmd": "kbd_profile_apply", "id": "3"})
        d.cfg["game_profiles"] = [{"match": "game.exe", "profile": "2", "mode": None}]
        with patch.object(d, "apply_aura") as apply:
            d.follow_game("game.exe")
            apply.reset_mock()
            d.handle({"cmd": "kbd_profile_delete", "id": "3"})
            apply.assert_not_called()                              # the game's lighting stays on the keyboard
            self.assertEqual(hw.kbd_brightness()[0], 2)
            self.assertTrue(d.game_lighting_shown())
            self.assertFalse(d.game_active.get("overridden"))
            self.assertIsNone(config.Config()["kbd_profile_active"])
            d.follow_game(None)
            self.assertEqual(self.color(apply), [1, 2, 3])         # the base lighting comes back
        self.assertEqual(hw.kbd_brightness()[0], 3)

    def test_deleting_the_active_persistent_profile_keeps_the_battery_lighting(self):
        d = self.make()
        d.cfg["kbd_profiles"]["3"] = {"name": "Mine", "aura": {"mode": "static", "color": [7, 7, 7]}, "brightness": 3}
        d.handle({"cmd": "kbd_profile_apply", "id": "3"})
        with patch.object(d, "apply_aura") as apply:
            self.set_ac(d, False)
            apply.reset_mock()
            d.handle({"cmd": "kbd_profile_delete", "id": "3"})
            apply.assert_not_called()
            self.assertIsNone(d.battery_override)
            self.assertEqual(d.lighting_key(), ("battery", "1"))
            self.set_ac(d, True)
            self.assertEqual(self.color(apply), [1, 2, 3])

    def test_explicit_apply_none_during_a_game_still_overrides_it(self):
        d = self.make(battery=False)
        d.cfg["kbd_profiles"]["3"] = {"name": "Mine", "aura": {"mode": "static", "color": [7, 7, 7]}, "brightness": 3}
        d.handle({"cmd": "kbd_profile_apply", "id": "3"})
        d.cfg["game_profiles"] = [{"match": "game.exe", "profile": "2", "mode": None}]
        with patch.object(d, "apply_aura") as apply:
            d.follow_game("game.exe")
            d.handle({"cmd": "kbd_profile_apply", "id": None})
            self.assertEqual(self.color(apply), [1, 2, 3])
            self.assertTrue(d.game_active["overridden"])

    def test_the_keyboard_is_not_scanned_on_every_tick_on_battery(self):
        d = self.make()
        with patch.object(d, "apply_aura"):
            self.set_ac(d, False)
            with patch.object(aura, "available", return_value=True) as scan:
                for _ in range(5):
                    d.tick()
                    d.effective_aura()
                    d.lighting_key()
                self.assertEqual(scan.call_count, 0)          # decided at the power change, kept since
                d.handle({"cmd": "set_battery_kbd_profile", "profile": "2"})
                d.lighting_key()
                d.lighting_key()
                self.assertEqual(scan.call_count, 1)          # asked again when the profile was chosen
                d.reapply()
                d.tick()
                d.lighting_key()
                self.assertEqual(scan.call_count, 2)          # and on reapply
                d.cfg["game_profiles"] = [{"match": "game.exe", "profile": "2", "mode": None}]
                d.follow_game("game.exe")
                d.follow_game(None)
                d.tick()
                d.lighting_key()
                self.assertEqual(scan.call_count, 3)          # and when a game ends

    def test_a_keyboard_without_lighting_is_not_an_error(self):
        d = self.make()
        shutil.rmtree(R + hw.KBD_LED)
        d.cfg["kbd_brightness"] = None
        with patch.object(aura, "available", return_value=False), patch.object(d, "apply_aura") as apply:
            self.set_ac(d, False)
            self.set_ac(d, True)
            self.set_ac(d, False)
            d.reapply()
            d.handle({"cmd": "set_battery_kbd_profile", "profile": "2"})
        # only the user's own lighting is ever written, never the battery profile's
        self.assertTrue(all(c.args[0]["color"] == [1, 2, 3] for c in apply.call_args_list))
        self.assertEqual(d.notice, "")

    def test_a_refused_write_is_reported_like_game_lighting(self):
        d = self.make()
        with patch.object(d, "apply_aura", side_effect=OSError("offline")):
            self.set_ac(d, False)
        self.assertEqual(d.notice, "Could not apply the battery keyboard profile: offline")

    def test_command_rejects_unknown_and_wrongly_typed_ids(self):
        d = self.make()
        before = copy.deepcopy(d.cfg.data)
        for bad in ("9", 1, True, [], {}, ""):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "^Unknown keyboard profile$"):
                d.handle({"cmd": "set_battery_kbd_profile", "profile": bad})
        self.assertEqual(d.cfg.data, before)


class TestFullChargeOnce(Base):
    BAT = R + "/sys/class/power_supply/BAT0"

    def make(self):
        d = daemon.Daemon(config.Config())
        d.cfg["charge_limit"] = 80
        d.reapply()
        return d

    def limit(self):
        return int(get(self.BAT + "/charge_control_end_threshold"))

    def test_start_writes_100_and_remembers_nothing_in_the_config(self):
        d = self.make()
        before = copy.deepcopy(d.cfg.data)
        self.assertEqual(d.handle({"cmd": "charge_full_once", "on": True}), {})
        self.assertEqual(self.limit(), 100)
        self.assertTrue(d.full_once)
        self.assertTrue(d.status()["battery"]["full_once"])
        self.assertEqual(d.cfg.data, before)
        self.assertEqual(config.Config()["charge_limit"], 80)

    def test_status_reports_false_when_off_and_nothing_without_a_battery(self):
        d = self.make()
        self.assertIs(d.status()["battery"]["full_once"], False)
        shutil.rmtree(self.BAT)
        self.assertEqual(d.status()["battery"], {})

    def test_cancel_writes_the_saved_limit_back(self):
        d = self.make()
        d.handle({"cmd": "charge_full_once", "on": True})
        d.handle({"cmd": "charge_full_once", "on": False})
        self.assertEqual(self.limit(), 80)
        self.assertFalse(d.full_once)
        d.handle({"cmd": "charge_full_once", "on": False})        # nothing to cancel
        self.assertEqual(self.limit(), 80)

    def test_cancel_without_a_saved_limit_restores_what_the_hardware_held(self):
        d = self.make()
        d.cfg["charge_limit"] = None
        put(self.BAT + "/charge_control_end_threshold", 65)
        d.handle({"cmd": "charge_full_once", "on": True})
        d.handle({"cmd": "charge_full_once", "on": True})        # starting twice keeps the first value
        self.assertEqual(self.limit(), 100)
        d.handle({"cmd": "charge_full_once", "on": False})
        self.assertEqual(self.limit(), 65)

    def test_it_ends_by_itself_when_the_battery_reports_full(self):
        d = self.make()
        d.handle({"cmd": "charge_full_once", "on": True})
        d.tick()
        self.assertEqual(self.limit(), 100)
        put(self.BAT + "/status", "Full")
        d.tick()
        self.assertEqual(self.limit(), 80)
        self.assertFalse(d.full_once)

    def test_it_ends_by_itself_at_capacity_100(self):
        d = self.make()
        d.handle({"cmd": "charge_full_once", "on": True})
        put(self.BAT + "/capacity", 100)
        d.tick()
        self.assertEqual(self.limit(), 80)
        self.assertFalse(d.full_once)

    def test_it_ends_by_itself_when_the_charger_is_unplugged(self):
        d = self.make()
        d.handle({"cmd": "charge_full_once", "on": True})
        put(R + "/sys/class/power_supply/ADP0/online", 0)
        d.tick()
        self.assertEqual(self.limit(), 80)
        self.assertFalse(d.full_once)
        put(R + "/sys/class/power_supply/ADP0/online", 1)
        d.tick()
        self.assertEqual(self.limit(), 80)                       # the plug-in path writes the saved limit again

    def test_set_charge_limit_while_on_turns_it_off_and_applies_the_new_limit(self):
        d = self.make()
        d.handle({"cmd": "charge_full_once", "on": True})
        d.handle({"cmd": "set_charge_limit", "value": 60})
        self.assertEqual(self.limit(), 60)
        self.assertFalse(d.full_once)
        self.assertEqual(config.Config()["charge_limit"], 60)
        d.tick()
        self.assertEqual(self.limit(), 60)

    def test_a_refused_new_limit_keeps_it_on(self):
        d = self.make()
        d.handle({"cmd": "charge_full_once", "on": True})
        with patch.object(hw, "set_charge_limit", side_effect=OSError("busy")), self.assertRaises(OSError):
            d.handle({"cmd": "set_charge_limit", "value": 60})
        self.assertTrue(d.full_once)

    def test_every_rewrite_path_writes_100_while_on(self):
        d = self.make()
        d.handle({"cmd": "charge_full_once", "on": True})
        put(self.BAT + "/charge_control_end_threshold", 55)       # the firmware dropped it
        d.reapply()
        self.assertEqual(self.limit(), 100)
        put(self.BAT + "/charge_control_end_threshold", 55)
        d.apply_extras()
        self.assertEqual(self.limit(), 100)
        d.last_ac = False                                         # a plug-in seen by the tick
        put(self.BAT + "/charge_control_end_threshold", 55)
        with patch.object(hw, "ac_online", return_value=True), patch.object(d, "maintain_full_once"):
            d.tick()
        self.assertEqual(self.limit(), 100)
        self.assertEqual(config.Config()["charge_limit"], 80)

    def test_reapply_with_the_charger_gone_ends_it(self):
        d = self.make()
        d.handle({"cmd": "charge_full_once", "on": True})
        put(R + "/sys/class/power_supply/ADP0/online", 0)
        d.reapply()
        self.assertEqual(self.limit(), 80)
        self.assertFalse(d.full_once)

    def test_it_is_refused_on_battery_and_changes_nothing(self):
        d = self.make()
        put(R + "/sys/class/power_supply/ADP0/online", 0)
        d.tick()
        with self.assertRaisesRegex(ValueError, "^Connect the charger first$"):
            d.handle({"cmd": "charge_full_once", "on": True})
        self.assertFalse(d.full_once)
        self.assertEqual(self.limit(), 80)
        d.handle({"cmd": "charge_full_once", "on": False})        # cancelling is always fine
        put(R + "/sys/class/power_supply/ADP0/online", 1)
        d.tick()
        d.handle({"cmd": "charge_full_once", "on": True})
        self.assertTrue(d.full_once)

    def test_it_needs_a_battery_with_a_charge_limit(self):
        d = self.make()
        os.remove(self.BAT + "/charge_control_end_threshold")
        with self.assertRaisesRegex(ValueError, "^Charge limit is not supported on this device$"):
            d.handle({"cmd": "charge_full_once", "on": True})
        self.assertFalse(d.full_once)
        shutil.rmtree(self.BAT)
        with self.assertRaisesRegex(ValueError, "^Charge limit is not supported on this device$"):
            d.handle({"cmd": "charge_full_once", "on": True})

    def test_it_is_not_persisted_across_a_restart(self):
        d = self.make()
        d.handle({"cmd": "charge_full_once", "on": True})
        restarted = daemon.Daemon(config.Config())
        self.assertFalse(restarted.full_once)
        restarted.reapply(at_boot=True)
        self.assertEqual(self.limit(), 80)

    def test_a_wrongly_typed_flag_is_refused(self):
        d = self.make()
        for bad in (None, 1, "yes", [], {}):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "^Invalid value for on$"):
                d.handle({"cmd": "charge_full_once", "on": bad})
        self.assertFalse(d.full_once)

    def test_the_command_line_starts_it(self):
        with patch.object(client, "call") as call:
            self.assertEqual(client.main(["charge", "full"]), 0)
            call.assert_called_once_with("charge_full_once", on=True)
            call.reset_mock()
            self.assertEqual(client.main(["charge", "60"]), 0)
            call.assert_called_once_with("set_charge_limit", value=60)
        self.assertIn("charge full", client.USAGE)



class TestBoot(Base):
    def test_waits_for_asus_drivers(self):
        # udev loads asus_wmi late at boot (~5 s); the service may start before it
        shutil.rmtree(R + "/sys/class/firmware-attributes")
        os.remove(R + hw.PLATFORM_PROFILE)
        steps = []

        def fake_sleep(s):
            steps.append(s)
            if len(steps) == 3:
                build_tree()
        daemon.time.sleep = fake_sleep
        self.assertTrue(daemon.wait_for_hardware(timeout=10))
        self.assertEqual(len(steps), 3)

    def test_wait_gives_up(self):
        shutil.rmtree(R + "/sys/class/firmware-attributes")
        os.remove(R + hw.PLATFORM_PROFILE)
        now = [0.0]
        daemon.time.sleep = lambda s: now.__setitem__(0, now[0] + s)
        orig = daemon.time.monotonic
        daemon.time.monotonic = lambda: now[0]
        try:
            self.assertFalse(daemon.wait_for_hardware(timeout=5))
        finally:
            daemon.time.monotonic = orig


class TestSocket(Base):
    def test_failed_connections_close_the_socket(self):
        created = []
        original = client.socket.socket

        def tracked(*args, **kwargs):
            sock = original(*args, **kwargs)
            created.append(sock)
            return sock

        with patch.object(client, "SOCKET", TMP + "/nonexistent.sock"), \
                patch.object(client.socket, "socket", side_effect=tracked):
            for _ in range(3):
                with self.assertRaises(client.DaemonError):
                    client.call("status")
        self.assertEqual(len(created), 3)
        self.assertTrue(all(sock.fileno() == -1 for sock in created))

    def _serve_raw(self, reply, hold=0.0):
        """A stand-in service on the socket that sends `reply` (bytes) and closes."""
        import socket
        path = TMP + "/raw.sock"
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path)
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(path)
        srv.listen(1)

        def run():
            conn, _ = srv.accept()
            conn.recv(65536)
            time.sleep(hold)
            if reply:
                conn.sendall(reply)
            conn.close()
            srv.close()
        threading.Thread(target=run, daemon=True).start()
        return path

    def test_broken_answers_are_daemon_errors_not_tracebacks(self):
        for reply, hold in ((b'{"ok": true, "mo', 0.0), (b"", 0.0), (b"[1, 2]\n", 0.0), (b"", 0.6)):
            with patch.object(client, "SOCKET", self._serve_raw(reply, hold)):
                with self.assertRaises(client.DaemonError):
                    client.call("status", timeout=0.2)
        with open(os.devnull, "w") as null, patch.object(client, "SOCKET", self._serve_raw(b'{"ok": true, "mo')), \
                contextlib.redirect_stderr(null):
            self.assertEqual(client.main(["status"]), 1)

    def test_idle_connection_is_dropped(self):
        import socket
        sock = TMP + "/idle.sock"
        with contextlib.suppress(FileNotFoundError):
            os.unlink(sock)
        with patch.object(daemon.Handler, "timeout", 0.2):
            srv = daemon.Server(sock, daemon.Handler)
            srv.daemon_obj = daemon.Daemon(config.Config())
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                    s.settimeout(3)
                    s.connect(sock)
                    started = time.time()
                    self.assertEqual(s.recv(16), b"")  # closed by the service, nothing was sent
                    self.assertLess(time.time() - started, 2.5)
            finally:
                srv.shutdown()
                srv.server_close()
        self.assertEqual(daemon.Handler.timeout, daemon.IDLE_TIMEOUT)

    def test_refused_requests_log_one_line_and_faults_keep_the_traceback(self):
        d = daemon.Daemon(config.Config())
        sock = TMP + "/log.sock"
        with contextlib.suppress(FileNotFoundError):
            os.unlink(sock)
        srv = daemon.Server(sock, daemon.Handler)
        srv.daemon_obj = d
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with patch.object(client, "SOCKET", sock), patch.object(daemon, "log") as log:
                with self.assertRaisesRegex(client.DaemonError, "GPU backend must be"):
                    client.call("set_gpu_backend", backend="nope")
                self.assertEqual([c.args[0] for c in log.call_args_list],
                                 ["refused set_gpu_backend: GPU backend must be 'firmware' or 'cardwire'"])
                log.reset_mock()
                with patch.object(d, "handle", side_effect=OSError("disk fault")):
                    with self.assertRaisesRegex(client.DaemonError, "disk fault"):
                        client.call("status")
                self.assertEqual(log.call_count, 1)
                self.assertIn("Traceback", log.call_args.args[0])
                self.assertIn("disk fault", log.call_args.args[0])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_roundtrip(self):
        d = daemon.Daemon(config.Config())
        sock = daemon.SOCKET
        try:
            os.unlink(sock)
        except FileNotFoundError:
            pass
        srv = daemon.Server(sock, daemon.Handler)
        srv.daemon_obj = d
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            self.assertEqual(client.call("status")["profile"], "balanced")
            client.call("set_mode", mode=2)
            self.assertEqual(get(R + hw.PLATFORM_PROFILE), "quiet")
            with self.assertRaises(client.DaemonError):
                client.call("nope")
            self.assertEqual(client.main(["mode", "turbo"]), 0)
            self.assertEqual(get(R + hw.PLATFORM_PROFILE), "performance")
            self.assertEqual(client.main(["cpufloor", "45"]), 0)
            self.assertEqual(d.cfg.mode(hw.TURBO)["cpu_temp_floor_w"], 45)
            self.assertEqual(client.main(["cpufloor", "min"]), 0)
            self.assertIsNone(d.cfg.mode(hw.TURBO)["cpu_temp_floor_w"])
            # a line that never ends is cut off at the limit, and the service keeps answering
            import socket
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as c:
                c.settimeout(10)
                c.connect(sock)
                c.sendall(b"x" * (daemon.MAX_REQUEST + 4096))
                reply = c.makefile().readline()
            self.assertEqual(json.loads(reply), {"ok": False, "error": "Request too large"})
            self.assertEqual(client.call("status")["profile"], "performance")
        finally:
            srv.shutdown()
            srv.server_close()


class TestKeys(Base):
    def setUp(self):
        super().setUp()
        self.d = daemon.Daemon(config.Config())
        self.listener = self.d.key_listener
        self.pipes = {}
        opener = patch.object(keys, "open_device", side_effect=self.open_pipe)
        self.opener = opener.start()
        self.addCleanup(opener.stop)
        self.addCleanup(self.close_listener)
        logger = patch.object(daemon, "log")
        self.log = logger.start()
        self.addCleanup(logger.stop)

    def close_listener(self):
        self.listener.stop()
        for path in list(self.listener.devices):
            self.listener.close_device(path)

    def open_pipe(self, path):
        # Only descriptors made by the test: never open any real /dev/input node.
        self.assertIn(path, self.pipes)
        return os.dup(self.pipes[path][0])

    def device(self, number=5, name="Asus Keyboard"):
        put(f"{R}/sys/class/input/event{number}/device/name", name)
        path = f"/dev/input/event{number}"
        r, w = os.pipe()
        os.set_blocking(r, False)
        self.pipes[path] = (r, w)
        self.addCleanup(os.close, r)
        self.addCleanup(os.close, w)
        return path

    def event(self, code, value=1, event_type=1):
        return struct.pack("llHHi", 0, 0, event_type, code, value)

    def press(self, code, kind="nkey"):
        self.listener.dispatch(kind, self.event(code))

    def test_discovery_accepts_both_nkey_names_and_wmi_case_insensitively(self):
        for n, name in enumerate(("Asus Keyboard", "ASUSTek Computer Inc. N-KEY Device",
                                  "asustek computer inc. n-key device Keyboard", "ASUS WMI HOTKEYS")):
            self.device(n, name)
        self.device(9, "Other Keyboard")
        self.listener.rescan()
        self.assertEqual(set(self.listener.devices), {f"/dev/input/event{n}" for n in range(4)})
        self.assertEqual(self.opener.call_count, 4)
        self.assertTrue(self.listener.listening)

    def test_rescan_closes_disappeared_device_and_finds_new_event_number(self):
        path = self.device()
        self.listener.rescan()
        shutil.rmtree(R + "/sys/class/input/event5")
        replacement = self.device(8)
        self.listener.next_scan = 0
        with patch.object(keys.select, "select", return_value=([], [], [])):
            self.listener.step()
        self.assertNotIn(path, self.listener.devices)
        self.assertIn(replacement, self.listener.devices)
        # A rescan may reuse the descriptor number; its original pipe is no longer listened to.
        os.write(self.pipes[path][1], self.event(148))
        self.assertEqual(self.d.open_counter, 0)
        self.assertEqual(set(self.listener.buffers), {self.listener.devices[replacement][0]})

    def test_rescan_reopens_replaced_node_at_the_same_event_number(self):
        path = self.device()
        self.listener.rescan()
        old = self.listener.devices[path][2]
        # Keep the old directory alive so its inode cannot be immediately reused.
        os.rename(R + "/sys/class/input/event5", R + "/sys/class/input/old5")
        put(R + "/sys/class/input/event5/device/name", "Asus Keyboard")
        self.listener.rescan()
        self.assertNotEqual(old, self.listener.devices[path][2])
        self.assertEqual(self.opener.call_count, 2)

    def test_no_matching_devices_does_not_open_any_input(self):
        self.device(name="Generic keyboard")
        self.listener.rescan()
        self.opener.assert_not_called()
        self.assertFalse(self.listener.listening)

    def test_periodic_rescan_discovers_a_new_device_while_another_is_open(self):
        self.device(5)
        with patch.object(keys.time, "monotonic", return_value=100):
            self.listener.rescan()
        new_path = self.device(8, "Asus WMI hotkeys")
        with patch.object(keys.time, "monotonic", return_value=110), \
                patch.object(keys.select, "select", return_value=([], [], [])):
            self.listener.step()
        self.assertIn(new_path, self.listener.devices)

    def test_native_24_byte_events_press_only_and_unknown_codes_ignored(self):
        self.assertEqual(keys.INPUT_EVENT.size, 24)
        path = self.device()
        self.listener.rescan()
        data = (self.event(148, 0) + self.event(148, 2) + self.event(99)
                + self.event(148, event_type=0) + self.event(202) + self.event(148))
        os.write(self.pipes[path][1], data)
        self.listener.step()
        self.assertEqual(self.d.open_counter, 1)

    def test_partial_events_are_buffered_across_reads(self):
        path = self.device()
        self.listener.rescan()
        data = self.event(148)
        os.write(self.pipes[path][1], data[:13])
        self.listener.step()
        self.assertEqual(self.d.open_counter, 0)
        os.write(self.pipes[path][1], data[13:])
        self.listener.step()
        self.assertEqual(self.d.open_counter, 1)

    def test_enodev_closes_and_rescans_after_retry(self):
        path = self.device()
        self.listener.rescan()
        fd = self.listener.devices[path][0]
        with patch.object(keys.select, "select", return_value=([fd], [], [])), \
                patch.object(keys.os, "read", side_effect=OSError(errno.ENODEV, "gone")):
            self.listener.step()
        self.assertFalse(self.listener.listening)
        self.assertLessEqual(self.listener.next_scan - time.monotonic(), keys.RETRY_SECONDS)
        self.listener.next_scan = 0
        with patch.object(keys.select, "select", return_value=([], [], [])):
            self.listener.step()
        self.assertIn(path, self.listener.devices)

    def test_open_failure_is_logged_once_and_retried(self):
        self.device()
        self.opener.side_effect = PermissionError(errno.EACCES, "denied")
        logger = Mock()
        self.listener.log = logger
        for _ in range(3):
            self.listener.rescan()
        self.assertEqual(logger.call_count, 1)
        self.opener.side_effect = self.open_pipe
        self.listener.rescan()
        self.assertTrue(self.listener.listening)

    def test_select_failure_closes_devices_and_does_not_crash(self):
        self.device()
        self.listener.rescan()
        with patch.object(keys.select, "select", side_effect=OSError(errno.ENODEV, "gone")):
            self.listener.step()
        self.assertFalse(self.listener.listening)
        self.assertLessEqual(self.listener.next_scan - time.monotonic(), keys.RETRY_SECONDS)

    def test_action_failure_is_logged_once_and_listener_keeps_dispatching(self):
        callback = Mock(side_effect=[OSError("failed"), OSError("failed"), None])
        self.listener.on_key = callback
        logger = Mock()
        self.listener.log = logger
        self.listener.dispatch("nkey", self.event(148) * 3)
        self.assertEqual(callback.call_count, 3)
        self.assertEqual(logger.call_count, 1)

    def test_listener_thread_stops_and_closes_devices(self):
        self.device()
        self.listener.rescan()
        thread = threading.Thread(target=self.listener.run)
        thread.start()
        self.listener.stop()
        thread.join(1)
        self.assertFalse(thread.is_alive())
        self.assertFalse(self.listener.listening)

    def test_rog_open_increments_counter_and_wakes_wait_key(self):
        waiting = threading.Event()
        real_wait = self.d.key_condition.wait
        result = []

        def wait(timeout=None):
            waiting.set()
            return real_wait(timeout)
        with patch.object(self.d.key_condition, "wait", side_effect=wait):
            thread = threading.Thread(target=lambda: result.append(self.d.handle(
                {"cmd": "wait_key", "since": 0, "timeout": 0.5})))
            thread.start()
            self.assertTrue(waiting.wait(1))
            self.press(148)
            thread.join(1)
        self.assertEqual(result, [{"open": 1}])
        self.assertIn(unittest.mock.call("ROG key: open window"), self.log.call_args_list)

    def test_rog_next_mode_uses_the_same_cycle_as_a_request(self):
        self.d.handle({"cmd": "set_rog_key", "value": "next_mode"})
        expected = self.d.cfg.next_mode(self.d.cfg["mode"])
        self.press(148)
        self.assertEqual(self.d.cfg["mode"], expected)
        self.assertEqual(hw.get_profile(), "performance")
        self.assertEqual(self.d.open_counter, 0)
        self.assertIn(unittest.mock.call("ROG key: next mode -> Turbo"), self.log.call_args_list)

    def test_rog_none_and_wrong_device_codes_do_nothing(self):
        self.d.cfg["rog_key"] = "none"
        for code, kind in ((148, "nkey"), (202, "wmi"), (202, "nkey"), (148, "wmi")):
            self.press(code, kind)
        self.assertEqual(self.d.open_counter, 0)
        self.assertEqual(self.d.cfg["mode"], hw.BALANCED)
        self.assertEqual(self.d.key_last_press, {})

    def test_wmi_prog3_is_the_rog_key(self):
        self.press(202, "wmi")
        self.assertEqual(self.d.open_counter, 1)

    def test_rog_debounce_ignores_repeated_presses(self):
        with patch.object(daemon.time, "monotonic", return_value=10):
            self.press(148)
            self.press(148)
        with patch.object(daemon.time, "monotonic", return_value=10.5):
            self.press(148)
        self.assertEqual(self.d.open_counter, 2)

    def test_fan_unchanged_profile_waits_then_cycles_once(self):
        with patch.object(daemon.time, "monotonic", return_value=10), \
                patch.object(keys, "FAN_WAIT_SECONDS", 1):
            self.press(203)
        with patch.object(daemon.time, "monotonic", return_value=10.9):
            self.d.poll_keys()
        self.assertEqual(self.d.cfg["mode"], hw.BALANCED)
        with patch.object(daemon.time, "monotonic", return_value=11):
            self.d.poll_keys()
            self.d.poll_keys()
        self.assertEqual(self.d.cfg["mode"], hw.TURBO)
        self.assertIn(unittest.mock.call("fan key: next mode -> Turbo"), self.log.call_args_list)

    def test_fan_kernel_profile_change_does_not_cycle_and_tick_follows_it(self):
        with patch.object(keys, "FAN_WAIT_SECONDS", 0):
            self.press(203)
        put(R + hw.PLATFORM_PROFILE, "quiet")
        with patch.object(self.d, "set_mode", wraps=self.d.set_mode) as mode:
            self.d.tick()
            self.d.poll_keys()
            mode.assert_not_called()
        self.assertEqual(self.d.cfg["mode"], hw.SILENT)
        self.assertEqual(self.d.last_profile, "quiet")

    def test_fan_kernel_change_already_visible_at_dispatch_is_not_overridden(self):
        put(R + hw.PLATFORM_PROFILE, "performance")
        with patch.object(keys, "FAN_WAIT_SECONDS", 0):
            self.press(470, "wmi")
        self.d.poll_keys()
        self.assertEqual(self.d.cfg["mode"], hw.BALANCED)
        self.assertEqual(hw.get_profile(), "performance")

    def test_fan_profile_change_and_back_during_wait_still_skips_fallback(self):
        with patch.object(daemon.time, "monotonic", return_value=10):
            self.press(203)
            put(R + hw.PLATFORM_PROFILE, "quiet")
            self.d.poll_keys()
        put(R + hw.PLATFORM_PROFILE, "balanced")
        with patch.object(daemon.time, "monotonic", return_value=11):
            self.d.poll_keys()
        self.assertEqual(self.d.cfg["mode"], hw.BALANCED)

    def test_fan_debounce_and_wmi_fn_f5(self):
        with patch.object(keys, "FAN_WAIT_SECONDS", 0):
            self.press(470, "wmi")
            self.press(470, "wmi")
        self.d.poll_keys()
        self.assertEqual(self.d.cfg["mode"], hw.TURBO)
        self.assertEqual(self.d.fan_presses, [])

    def test_fan_distinct_presses_during_wait_both_cycle(self):
        with patch.object(daemon.time, "monotonic", return_value=10):
            self.press(203)
        with patch.object(daemon.time, "monotonic", return_value=10.6):
            self.press(203)
        with patch.object(daemon.time, "monotonic", return_value=11):
            self.d.poll_keys()
        self.assertEqual(self.d.cfg["mode"], hw.TURBO)
        with patch.object(daemon.time, "monotonic", return_value=11.6):
            self.d.poll_keys()
        self.assertEqual(self.d.cfg["mode"], hw.SILENT)

    def test_fan_none_ignores_press_and_cancels_pending_fallback(self):
        self.press(203)
        self.d.handle({"cmd": "set_fan_key", "value": "none"})
        self.press(203)
        with patch.object(daemon.time, "monotonic", return_value=float("inf")):
            self.d.poll_keys()
        self.assertEqual(self.d.cfg["mode"], hw.BALANCED)
        self.assertEqual(self.d.fan_presses, [])

    def test_rog_open_does_not_wait_for_pending_fan_fallback(self):
        self.press(203)
        self.press(148)
        self.assertEqual(self.d.open_counter, 1)
        self.assertEqual(self.d.cfg["mode"], hw.BALANCED)

    def test_wait_key_returns_immediately_for_a_new_counter(self):
        self.press(148)
        with patch.object(self.d.key_condition, "wait") as wait:
            self.assertEqual(self.d.handle({"cmd": "wait_key", "since": 0, "timeout": 25}), {"open": 1})
        wait.assert_not_called()

    def test_wait_key_times_out_with_the_same_counter(self):
        self.d.open_counter = 3
        started = time.monotonic()
        self.assertEqual(self.d.handle({"cmd": "wait_key", "since": 3, "timeout": 0.02}), {"open": 3})
        self.assertGreaterEqual(time.monotonic() - started, 0.015)

    def test_wait_key_caps_timeout_and_validates_arguments(self):
        with patch.object(self.d.key_condition, "wait_for") as wait:
            self.assertEqual(self.d.handle({"cmd": "wait_key", "since": 0, "timeout": 999}), {"open": 0})
            self.assertEqual(wait.call_args.kwargs["timeout"], 25)
        for field, bad in (("since", -1), ("since", True), ("since", "0"), ("timeout", -1),
                           ("timeout", True), ("timeout", "1"), ("timeout", float("nan")),
                           ("timeout", float("inf"))):
            with self.subTest(field=field, bad=bad), self.assertRaises(ValueError):
                self.d.handle({"cmd": "wait_key", field: bad})

    def test_wait_key_does_not_hold_the_command_lock(self):
        entered = threading.Event()
        real_wait = self.d.key_condition.wait
        result = []

        def wait(timeout=None):
            entered.set()
            return real_wait(timeout)
        with patch.object(self.d.key_condition, "wait", side_effect=wait):
            thread = threading.Thread(target=lambda: result.append(self.d.wait_key(0, 1)))
            thread.start()
            try:
                self.assertTrue(entered.wait(1))
                self.d.handle({"cmd": "set_rog_key", "value": "next_mode"})
                self.assertEqual(self.d.handle({"cmd": "status"})["rog_key"], "next_mode")
                self.assertTrue(thread.is_alive())
            finally:
                self.d.shutdown()
                thread.join(1)
        self.assertEqual(result, [{"open": 0}])

    def test_key_defaults_sanitize_bad_values_and_preserve_valid_settings(self):
        self.assertEqual((self.d.cfg["rog_key"], self.d.cfg["fan_key"]), ("open", "next_mode"))
        for bad in ("bad", None, [], {}, True, 4):
            for key in ("rog_key", "fan_key"):
                self.d.cfg[key] = bad
            self.d.cfg.save()
            c = config.Config()
            self.assertEqual((c["rog_key"], c["fan_key"]), ("open", "next_mode"))
        for rog in config.KEY_ACTIONS["rog_key"]:
            for fan in config.KEY_ACTIONS["fan_key"]:
                self.d.cfg["rog_key"], self.d.cfg["fan_key"] = rog, fan
                self.d.cfg.save()
                c = config.Config()
                self.assertEqual((c["rog_key"], c["fan_key"]), (rog, fan))

    def test_set_key_commands_strict_values_persist_and_status_reports_listener(self):
        for key, values in config.KEY_ACTIONS.items():
            for value in values:
                self.d.handle({"cmd": "set_" + key, "value": value})
                self.assertEqual(config.Config()[key], value)
                self.assertEqual(self.d.handle({"cmd": "status"})[key], value)
            for bad in ("next", "bad", [], {}, None, True, 1):
                with self.subTest(key=key, bad=bad), self.assertRaises(ValueError):
                    self.d.handle({"cmd": "set_" + key, "value": bad})
        with self.assertRaises(ValueError):
            self.d.handle({"cmd": "set_fan_key", "value": "open"})
        self.d.cfg["fan_key"] = "next_mode"
        self.press(203)
        self.assertTrue(self.d.fan_presses)
        self.d.handle({"cmd": "set_fan_key", "value": "none"})
        self.assertEqual(self.d.fan_presses, [])
        self.assertFalse(self.d.status()["keys_listening"])
        self.device()
        self.listener.rescan()
        self.assertTrue(self.d.status()["keys_listening"])
        self.close_listener()
        self.assertFalse(self.d.status()["keys_listening"])

    def test_cli_key_actions_translate_next_to_next_mode(self):
        with patch.object(client, "call", return_value={}) as call:
            for command, values in (("rog-key", ("open", "next", "none")), ("fan-key", ("next", "none"))):
                for value in values:
                    self.assertEqual(client.main([command, value]), 0)
                    call.assert_called_with("set_" + command.replace("-", "_"),
                                            value="next_mode" if value == "next" else value)

    def test_cli_key_bad_words_missing_and_extra_args_are_usage_errors(self):
        with patch.object(client, "call") as call, contextlib.redirect_stderr(open(os.devnull, "w")):
            for command in ("rog-key", "fan-key"):
                for args in ([], ["bad"], ["next_mode"], ["next", "extra"], ["NEXT"]):
                    self.assertEqual(client.main([command, *args]), 2)
            self.assertEqual(client.main(["fan-key", "open"]), 2)
        call.assert_not_called()

    def test_client_wait_key_sends_duration_with_transport_margin(self):
        with patch.object(client.socket, "socket") as factory:
            sock = factory.return_value.__enter__.return_value
            sock.recv.return_value = b'{"ok": true, "open": 4}\n'
            for duration, transport in ((0, 5), (25, 30), (100, 30)):
                self.assertEqual(client.call("wait_key", since=4, timeout=duration), {"open": 4})
                sock.settimeout.assert_called_with(transport)
                payload = json.loads(sock.sendall.call_args.args[0])
                self.assertEqual(payload, {"cmd": "wait_key", "since": 4, "timeout": duration})

    def test_client_wait_key_can_cancel_a_long_poll_and_closes_socket(self):
        stopped = threading.Event()

        def receive(_size):
            stopped.set()
            raise client.socket.timeout()
        with patch.object(client.socket, "socket") as factory:
            sock = factory.return_value.__enter__.return_value
            sock.recv.side_effect = receive
            with self.assertRaisesRegex(client.DaemonError, "cancelled"):
                client.call("wait_key", since=0, timeout=25, _stop=stopped)
            factory.return_value.__exit__.assert_called_once()
            self.assertEqual(sock.recv.call_count, 1)

    def test_wait_key_socket_long_poll_allows_other_requests_and_outlasts_read_deadline(self):
        # Run the real Handler: REQUEST_TIMEOUT only bounds reading a request, not its execution.
        sock = TMP + "/key-wait.sock"
        with contextlib.suppress(FileNotFoundError):
            os.unlink(sock)
        server = daemon.Server(sock, daemon.Handler)
        server.daemon_obj = self.d
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        result = []
        waiting = threading.Event()
        real_wait = self.d.key_condition.wait

        def wait(timeout=None):
            waiting.set()
            return real_wait(timeout)
        try:
            with patch.object(client, "SOCKET", sock), patch.object(daemon, "REQUEST_TIMEOUT", 0.05), \
                    patch.object(daemon.Handler, "timeout", 0.1), \
                    patch.object(self.d.key_condition, "wait", side_effect=wait):
                poll = threading.Thread(target=lambda: result.append(client.call("wait_key", since=0, timeout=0.3)))
                poll.start()
                self.assertTrue(waiting.wait(1))
                self.assertEqual(client.call("status")["mode"], hw.BALANCED)
                poll.join(2)
                self.assertEqual(result, [{"open": 0}])
                self.assertEqual(client.call("wait_key", since=0, timeout=0), {"open": 0})
        finally:
            server.shutdown()
            server.server_close()

    def test_wait_key_handler_tolerates_a_cancelled_client(self):
        handler = daemon.Handler.__new__(daemon.Handler)
        handler.server = Mock(daemon_obj=self.d)
        handler.connection = Mock()
        handler.wfile = Mock()
        handler.wfile.write.side_effect = BrokenPipeError("window quit")
        handler._read_request = Mock(return_value=b'{"cmd":"wait_key","since":0,"timeout":0}\n')
        handler.handle()
        handler._read_request.assert_called_once()
        handler.wfile.write.assert_called_once()

    def test_fan_then_rog_next_mode_cycles_for_both_presses(self):
        self.d.handle({"cmd": "set_rog_key", "value": "next_mode"})
        with patch.object(daemon.time, "monotonic", return_value=10):
            self.press(203)
        with patch.object(daemon.time, "monotonic", return_value=10.5):
            self.press(148)
            self.d.poll_keys()
        self.assertEqual(self.d.cfg["mode"], hw.TURBO)
        with patch.object(daemon.time, "monotonic", return_value=11):
            self.d.poll_keys()
        self.assertEqual(self.d.cfg["mode"], hw.SILENT)
        self.assertEqual(hw.get_profile(), "quiet")
        self.assertIn(unittest.mock.call("ROG key: next mode -> Turbo"), self.log.call_args_list)
        self.assertIn(unittest.mock.call("fan key: next mode -> Silent"), self.log.call_args_list)
        self.assertNotIn(unittest.mock.call("fan key: kernel switched profile"), self.log.call_args_list)

    def test_fan_then_client_mode_change_cycles_from_the_new_mode(self):
        for request in ({"cmd": "set_mode", "mode": hw.TURBO}, {"cmd": "cycle_mode"}):
            with self.subTest(request=request):
                self.d.set_mode(hw.BALANCED)
                self.d.key_last_press.clear()
                self.log.reset_mock()
                with patch.object(daemon.time, "monotonic", return_value=10):
                    self.press(203)
                with patch.object(daemon.time, "monotonic", return_value=10.5):
                    self.d.handle(request)
                self.assertEqual(self.d.cfg["mode"], hw.TURBO)
                with patch.object(daemon.time, "monotonic", return_value=11):
                    self.d.poll_keys()
                self.assertEqual(self.d.cfg["mode"], hw.SILENT)
                self.assertEqual(hw.get_profile(), "quiet")
                self.assertIn(unittest.mock.call("fan key: next mode -> Silent"), self.log.call_args_list)
                self.assertNotIn(unittest.mock.call("fan key: kernel switched profile"), self.log.call_args_list)

    def test_boreas_profile_write_preserves_a_pending_kernel_change(self):
        for kernel_before_press in (False, True):
            with self.subTest(kernel_before_press=kernel_before_press):
                self.d.set_mode(hw.BALANCED)
                self.d.key_last_press.clear()
                self.log.reset_mock()
                if kernel_before_press:
                    put(R + hw.PLATFORM_PROFILE, "quiet")
                with patch.object(daemon.time, "monotonic", return_value=10):
                    self.press(203)
                if not kernel_before_press:
                    put(R + hw.PLATFORM_PROFILE, "quiet")
                # No listener poll occurred between the kernel change and our write.
                with patch.object(daemon.time, "monotonic", return_value=10.5):
                    self.d.handle({"cmd": "set_mode", "mode": hw.TURBO})
                with patch.object(daemon.time, "monotonic", return_value=11):
                    self.d.poll_keys()
                self.assertEqual(self.d.cfg["mode"], hw.TURBO)
                self.assertIn(unittest.mock.call("fan key: kernel switched profile"), self.log.call_args_list)

    def test_listener_idle_select_waits_at_least_point_nine_seconds(self):
        self.device()
        with patch.object(keys.time, "monotonic", return_value=10):
            self.listener.rescan()
            with patch.object(keys.select, "select", return_value=([], [], [])) as select_wait:
                self.listener.step()
        self.assertGreaterEqual(select_wait.call_args.args[3], 0.9)
        self.assertLessEqual(select_wait.call_args.args[3], 1)

    def test_listener_idle_without_devices_waits_at_least_point_nine_seconds(self):
        with patch.object(keys.time, "monotonic", return_value=10), \
                patch.object(self.listener.stopped, "wait") as wait:
            self.listener.step()
        self.assertGreaterEqual(wait.call_args.args[0], 0.9)
        self.assertLessEqual(wait.call_args.args[0], 1)

    def test_listener_wait_does_not_exceed_the_earliest_fan_deadline(self):
        self.device()
        with patch.object(keys.time, "monotonic", return_value=10):
            self.listener.rescan()
            self.press(203)
        with patch.object(keys.time, "monotonic", return_value=10.6):
            self.press(203)
        for now, remaining in ((10.75, 0.25), (11, 0), (11.5, 0.1)):
            with self.subTest(now=now), patch.object(keys.time, "monotonic", return_value=now), \
                    patch.object(keys.select, "select", return_value=([], [], [])) as select_wait:
                self.listener.step()
                self.assertGreaterEqual(select_wait.call_args.args[3], 0)
                self.assertLessEqual(select_wait.call_args.args[3], remaining + 1e-9)

    def test_listener_wait_does_not_exceed_the_next_rescan(self):
        for with_device in (False, True):
            with self.subTest(with_device=with_device):
                if with_device:
                    self.device()
                    self.listener.rescan()
                self.listener.next_scan = 10.25
                with patch.object(keys.time, "monotonic", return_value=10), \
                        patch.object(keys.select, "select", return_value=([], [], [])) as select_wait, \
                        patch.object(self.listener.stopped, "wait") as event_wait:
                    self.listener.step()
                wait = select_wait if with_device else event_wait
                timeout = wait.call_args.args[3 if with_device else 0]
                self.assertAlmostEqual(timeout, 0.25)

    def test_rog_autorepeat_outside_debounce_is_ignored(self):
        for kind, code in (("nkey", 148), ("wmi", 202)):
            with self.subTest(kind=kind):
                self.d.key_last_press.clear()
                counter = self.d.open_counter
                with patch.object(daemon.time, "monotonic", return_value=10):
                    self.press(code, kind)
                with patch.object(daemon.time, "monotonic", return_value=11):
                    self.listener.dispatch(kind, self.event(code, value=2))
                self.assertEqual(self.d.open_counter, counter + 1)
                with patch.object(daemon.time, "monotonic", return_value=12):
                    self.press(code, kind)
                self.assertEqual(self.d.open_counter, counter + 2)

    def test_fan_autorepeat_outside_debounce_is_ignored(self):
        for kind, code in (("nkey", 203), ("wmi", 470)):
            with self.subTest(kind=kind):
                self.d.set_mode(hw.BALANCED)
                self.d.key_last_press.clear()
                with patch.object(daemon.time, "monotonic", return_value=10):
                    self.press(code, kind)
                with patch.object(daemon.time, "monotonic", return_value=11):
                    self.d.poll_keys()
                self.assertEqual(self.d.cfg["mode"], hw.TURBO)
                with patch.object(daemon.time, "monotonic", return_value=12):
                    self.listener.dispatch(kind, self.event(code, value=2))
                with patch.object(daemon.time, "monotonic", return_value=13):
                    self.d.poll_keys()
                self.assertEqual(self.d.cfg["mode"], hw.TURBO)
                self.assertEqual(self.d.fan_presses, [])

    def test_shutdown_wakes_a_long_wait_key_immediately(self):
        entered = threading.Event()
        real_wait = self.d.key_condition.wait
        result = []

        def wait(timeout=None):
            entered.set()
            return real_wait(timeout)

        with patch.object(self.d.key_condition, "wait", side_effect=wait):
            thread = threading.Thread(target=lambda: result.append(self.d.handle(
                {"cmd": "wait_key", "since": 0, "timeout": 20})), daemon=True)
            thread.start()
            try:
                self.assertTrue(entered.wait(1))
                started = time.monotonic()
                self.d.shutdown()
                thread.join(0.5)
                self.assertFalse(thread.is_alive())
                self.assertLess(time.monotonic() - started, 0.5)
                self.assertEqual(result, [{"open": 0}])
            finally:
                with self.d.key_condition:
                    self.d.stopping = True
                    self.d.key_condition.notify_all()
                thread.join(1)

    def test_shutdown_stops_the_key_listener_and_closes_devices(self):
        self.device()
        self.listener.rescan()
        entered = threading.Event()
        real_select = keys.select.select

        def select_wait(*args):
            entered.set()
            return real_select(*args)

        with patch.object(keys.select, "select", side_effect=select_wait):
            thread = threading.Thread(target=self.listener.run, daemon=True)
            thread.start()
            try:
                self.assertTrue(entered.wait(1))
                self.press(203)
                self.assertTrue(self.d.fan_presses)
                started = time.monotonic()
                self.d.shutdown()
                self.assertTrue(self.listener.stopped.is_set())
                thread.join(0.5)
                self.assertFalse(thread.is_alive())
                self.assertLess(time.monotonic() - started, 0.5)
                self.assertFalse(self.listener.listening)
                self.assertIsNone(self.listener.wake_read)
                self.assertIsNone(self.listener.wake_write)
                self.assertEqual(self.d.fan_presses, [])
            finally:
                self.listener.stop()
                thread.join(2)

    def test_key_action_translations_use_clear_japanese_and_turkish(self):
        self.addCleanup(i18n.set_language, i18n.current)
        i18n.set_language("ja")
        self.assertEqual(i18n._("Fan key"), "ファン キー")
        i18n.set_language("tr")
        self.assertEqual(i18n._("Nothing"), "Hiçbir şey yapma")


if __name__ == "__main__":
    unittest.main()


class TestSelfUpdate(unittest.TestCase):
    """In-app update: the archive is extracted safely, a pkexec cancel is handled separately (no network, no root)."""

    def _tarball(self, files: dict, prefix="boreas-main/") -> bytes:
        import io
        import tarfile as tf
        buf = io.BytesIO()
        with tf.open(fileobj=buf, mode="w:gz") as t:
            for name, data in files.items():
                info = tf.TarInfo(prefix + name if not name.startswith(("/", "..")) else name)
                info.size = len(data)
                info.mode = 0o755 if name.endswith(".sh") else 0o644
                t.addfile(info, io.BytesIO(data))
        return buf.getvalue()

    def _serve(self, payload: bytes):
        import io
        from unittest.mock import patch
        from boreas import update

        class R(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False
        self.requested = []

        def urlopen(req, *a, **k):
            self.requested.append(req.full_url)
            return R(payload)
        return patch.object(update.urllib.request, "urlopen", urlopen)

    def test_latest_is_a_published_release_without_helper_assets(self):
        from boreas import update
        ok = {"tag_name": "v9.0.0", "draft": False, "prerelease": False}
        with self._serve(json.dumps(ok).encode()):
            self.assertEqual(update.fetch_latest(), "9.0.0")
        self.assertEqual(self.requested, ["https://api.github.com/repos/Yusuf-Yonturk/boreas/releases/latest"])
        for assets in ([], None, [{"name": "unrelated"}]):
            with self.subTest(assets=assets):
                self.assertEqual(update.parse_release(json.dumps({**ok, "assets": assets})), "9.0.0")
        for bad in ({**ok, "draft": True}, {**ok, "prerelease": True},
                    {**ok, "tag_name": "nightly"}, {**ok, "tag_name": "v9/../x"},
                    {**ok, "tag_name": None}, {"message": "API rate limit exceeded"}, [], "<html>"):
            with self.subTest(bad=bad):
                text = bad if isinstance(bad, str) else json.dumps(bad)
                self.assertIsNone(update.parse_release(text))

    def _pkexec(self, code=0):
        """pkexec and a trusted helper, with subprocess.run recorded instead of run."""
        import subprocess as sp
        from boreas import update
        self.seen = []
        self.run_kwargs = []
        self.code = code

        def fake_run(cmd, **kw):
            self.seen.append(cmd)
            self.run_kwargs.append(kw)
            return sp.CompletedProcess(cmd, self.code, "", "boom")
        no_proxy = {k: v for k, v in os.environ.items() if k.lower() != "https_proxy"}
        stack = contextlib.ExitStack()
        stack.enter_context(patch.dict(os.environ, no_proxy, clear=True))
        stack.enter_context(patch.object(update, "_root_tree", lambda folder: True))
        return stack, [patch.object(update.shutil, "which", lambda n: "/usr/bin/pkexec"),
                       patch.object(update, "_root_only", lambda path: True),
                       patch.object(update.subprocess, "run", fake_run)]

    def _patched(self, code=0):
        stack, patches = self._pkexec(code)
        for p in patches:
            stack.enter_context(p)
        return stack

    def test_run_update_hands_only_the_version_to_a_root_helper(self):
        # nothing the user can write runs as root: pkexec starts the installed helper, which
        # downloads the release into root's own folder
        from boreas import update
        with self._patched():
            self.assertEqual(update.run_update("9.0.0"), "9.0.0")
        self.assertEqual(self.seen, [["/usr/bin/pkexec", update.PYTHON, "-I", update.HELPER, "9.0.0"]])
        self.assertEqual(update.HELPER, "/usr/lib/boreas/boreas-update")

    def test_run_update_refuses_a_helper_the_user_could_change(self):
        from boreas import update
        stack, patches = self._pkexec()
        with stack:
            for p in (patches[0], patches[2]):
                stack.enter_context(p)
            with patch.object(update, "_root_only", lambda path: False):
                with self.assertRaises(RuntimeError):
                    update.run_update("9.0.0")
        self.assertEqual(self.seen, [])  # pkexec was never started

    def test_run_update_checks_the_code_the_helper_imports(self):
        from boreas import update
        stack, patches = self._pkexec()
        with stack:
            for p in patches:
                stack.enter_context(p)
            with patch.object(update, "_root_tree", lambda folder: folder != "/usr/lib/boreas/boreas"):
                with self.assertRaises(RuntimeError):
                    update.run_update("9.0.0")
        self.assertEqual(self.seen, [])

    def test_run_update_hands_the_https_proxy_over(self):
        # pkexec clears the environment; without this a proxy-only network could not update
        from boreas import update
        proxy = "http://proxyuser:proxypass@proxy.lan:3128"
        with self._patched():
            os.environ["https_proxy"] = proxy
            update.run_update("9.0.0")
        for secret in ("proxyuser", "proxypass", proxy):
            self.assertNotIn(secret, " ".join(self.seen[0]))
        self.assertEqual(self.seen[0][-2:], ["--proxy-stdin", "9.0.0"])
        self.assertEqual(self.run_kwargs[0]["input"], proxy + "\n")
        self.assertNotIn("stdin", self.run_kwargs[0])

    def test_run_update_normalizes_supported_proxies(self):
        from boreas import update
        for value, expected in (("proxy.lan:3128", "http://proxy.lan:3128"),
                                ("HTTP://proxy.lan:3128", "http://proxy.lan:3128"),
                                ("HTTPS://user:pass@proxy.lan:3128/", "https://user:pass@proxy.lan:3128/"),
                                ("http://[::1]:3128", "http://[::1]:3128"),
                                ("[2001:db8::1]:3128", "http://[2001:db8::1]:3128"),
                                ("http://user:pass@[::1]:3128", "http://user:pass@[::1]:3128"),
                                # RFC 3986 lets a user name or password use ~ ! $ & ' ( ) * + , ; =
                                ("http://ali~veli:p!a$s&w'o(r)d*+,;=@proxy.lan:3128",
                                 "http://ali~veli:p!a$s&w'o(r)d*+,;=@proxy.lan:3128")):
            with self.subTest(proxy=value), self._patched():
                os.environ["HTTPS_PROXY"] = value
                update.run_update("9.0.0")
                self.assertEqual(self.seen[0][-2:], ["--proxy-stdin", "9.0.0"])
                self.assertEqual(self.run_kwargs[0]["input"], expected + "\n")

    def test_run_update_rejects_invalid_proxy_before_pkexec(self):
        from boreas import update
        for bad in ("socks5://proxy.lan:1080", "file:///etc/passwd", "http://proxy.lan:3128 --x",
                    "http://proxy.lan:3128\nhttp://other:3128", "http://[1:2]:3128",
                    "http://proxy.lan:99999", "http://proxy.lan/path"):
            with self.subTest(proxy=bad), self._patched():
                os.environ["https_proxy"] = bad
                with self.assertRaisesRegex(RuntimeError, "(?i)proxy") as error:
                    update.run_update("9.0.0")
                self.assertNotIn(bad, str(error.exception))
                self.assertEqual(self.seen, [])

    def _helper(self):
        import importlib.machinery
        import importlib.util
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "boreas-update")
        loader = importlib.machinery.SourceFileLoader("boreas_update_helper", path)
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mod = importlib.util.module_from_spec(spec)
        old = os.umask(0o022)
        try:
            loader.exec_module(mod)
        finally:
            os.umask(old)
        return mod

    def test_helper_main_folds_every_failure_into_1(self):
        import io
        from boreas import update
        helper = self._helper()
        calls = []

        def install(v):
            calls.append((v, os.environ.get("https_proxy")))
            if self.fail_with:
                raise self.fail_with
        with patch.object(helper.os, "geteuid", lambda: 0), patch.object(update, "install_release", install), \
                patch.dict(os.environ, {}, clear=False):
            for self.fail_with, code in ((None, 0), (RuntimeError("exit code 126"), 1), (ValueError("x"), 1)):
                with self.subTest(fail=self.fail_with):
                    self.assertEqual(helper.main(["boreas-update", "9.0.0"]), code)
            self.fail_with = None
            with patch.object(helper.sys, "stdin", io.StringIO("http://p:3128\n")):
                self.assertEqual(helper.main(["boreas-update", "--proxy-stdin", "9.0.0"]), 0)
            self.assertEqual(calls[-1], ("9.0.0", "http://p:3128"))
            n = len(calls)
            for bad in (["--proxy", "file:///etc/passwd", "9.0.0"], ["--proxy", "9.0.0"], ["9.0.0", "9.0.1"]):
                with self.subTest(bad=bad):
                    self.assertEqual(helper.main(["boreas-update", *bad]), 1)
            self.assertEqual(len(calls), n)  # none of those reached the install

    def test_helper_refuses_a_release_that_is_not_newer(self):
        import io
        from boreas import update
        helper = self._helper()
        with patch.object(helper.os, "geteuid", return_value=0), \
                patch.object(update, "install_release") as install:
            for old in ("0.0.1", update.__version__):
                with self.subTest(version=old), \
                        patch.object(helper.sys, "stderr", io.StringIO()) as errors:
                    self.assertEqual(helper.main(["boreas-update", old]), 1)
                    self.assertIn("not newer", errors.getvalue())
            install.assert_not_called()

    def test_helper_reads_and_validates_proxy_from_stdin(self):
        import io
        from boreas import update
        helper = self._helper()
        proxy = "http://proxyuser:proxypass@proxy.lan:3128"
        with patch.object(helper.os, "geteuid", return_value=0), \
                patch.object(update, "install_release") as install, \
                patch.dict(os.environ, {}, clear=False), \
                patch.object(helper.sys, "stdin", io.StringIO(proxy + "\nignored\n")):
            self.assertEqual(helper.main(["boreas-update", "--proxy-stdin", "9.0.0"]), 0)
            self.assertEqual(os.environ["https_proxy"], proxy)
            install.assert_called_once_with("9.0.0")
            install.reset_mock()
            for bad in ("", "file:///etc/passwd\n", "http://proxy.lan:3128 --x\n", proxy + "\r\n"):
                with self.subTest(proxy=bad), patch.object(helper.sys, "stdin", io.StringIO(bad)), \
                        patch.object(helper.sys, "stderr", io.StringIO()) as errors:
                    self.assertEqual(helper.main(["boreas-update", "--proxy-stdin", "9.0.0"]), 1)
                    self.assertIn("proxy", errors.getvalue().lower())
            install.assert_not_called()

    def test_helper_subprocess_receives_proxy_on_stdin(self):
        import subprocess as sp
        repo = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
        proxy = "http://proxyuser:proxypass@proxy.lan:3128"
        with tempfile.TemporaryDirectory(prefix="boreas-proxy-helper-") as lib:
            helper = os.path.join(lib, "boreas-update")
            shutil.copy(os.path.join(repo, "data", "boreas-update"), helper)
            pkg = os.path.join(lib, "boreas")
            os.mkdir(pkg)
            shutil.copy(os.path.join(repo, "boreas", "update.py"), pkg)
            # Replace installation and the root check only in this disposable subprocess.
            with open(os.path.join(pkg, "__init__.py"), "w") as f:
                # an older installed copy: the helper installs only a newer release
                f.write('__version__ = "8.0.0"\n'
                        'import os\nfrom . import update\nos.geteuid = lambda: 0\n'
                        'def install(version):\n    print(version, os.environ.get("https_proxy"))\n'
                        'update.install_release = install\n')
            for value, expected in ((proxy, proxy), ("proxy.lan:3128", "http://proxy.lan:3128"),
                                    ("HTTP://proxy.lan:3128", "http://proxy.lan:3128"),
                                    ("http://[::1]:3128", "http://[::1]:3128"),
                                    ("socks5://proxy.lan:1080", None), ("file:///etc/passwd", None),
                                    ("http://proxy.lan:99999", None), ("", None)):
                with self.subTest(proxy=value):
                    r = sp.run([sys.executable, "-I", helper, "--proxy-stdin", "9.0.0"],
                               input=value + "\n", capture_output=True, text=True)
                    self.assertEqual(r.returncode, 0 if expected else 1, r.stderr)
                    if expected:
                        self.assertEqual(r.stdout.strip(), "9.0.0 " + expected)
                    else:
                        self.assertIn("proxy", r.stderr.lower())
                        self.assertEqual(r.stdout, "")

    def test_root_only_checks_the_file_and_every_folder_above_it(self):
        from boreas import update
        # a Nix build has no /usr/bin/python3: there only the made-up tree below is checked
        if os.path.exists("/usr/bin/python3"):
            self.assertTrue(update._root_only("/usr/bin/python3") or os.stat("/usr/bin/python3").st_uid != 0)
        # a made-up tree /a/b/c, so the walk up to / is checked on every system
        def tree(owners):
            def fake_stat(path):
                uid, mode = owners.get(path, (0, 0o755))
                return os.stat_result((mode, 0, 0, 1, uid, 0, 0, 0, 0, 0))
            return patch("boreas.update.os.stat", side_effect=fake_stat)
        with patch("boreas.update.os.path.realpath", side_effect=lambda p: p):
            with tree({}):
                self.assertTrue(update._root_only("/a/b/c"))
            with tree({"/a/b/c": (1000, 0o644)}):
                self.assertFalse(update._root_only("/a/b/c"))     # the file is the user's
            with tree({"/a": (0, 0o775)}):
                self.assertFalse(update._root_only("/a/b/c"))     # a folder above is group-writable
            with tree({"/": (0, 0o777)}):
                self.assertFalse(update._root_only("/a/b/c"))     # / itself is checked too
        mine = os.path.join(TMP, "boreas-update")
        with open(mine, "w") as f:
            f.write("")
        self.assertFalse(update._root_only(mine))           # owned by the user running the tests
        self.assertFalse(update._root_only(mine + ".missing"))
        self.assertFalse(update._root_tree(TMP))             # a folder of the user's
        self.assertFalse(update._root_tree(TMP + "/missing"))

    def test_run_update_rejects_bad_versions_before_pkexec(self):
        from boreas import update
        with self._patched():
            for bad in ("", "main", "9.0.0/../../heads/main", None, "9.0.0 --x", "\u0669.\u0660"):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    update.run_update(bad)
        self.assertEqual(self.seen, [])

    def test_run_update_handles_cancel_and_failure(self):
        from boreas import update
        with self._patched():
            self.code = 126
            with self.assertRaises(update.UpdateCancelled):
                update.run_update("9.0.0")
            self.code = 127
            with self.assertRaises(update.NoAuthorization):
                update.run_update("9.0.0")
            self.code = 1
            with self.assertRaises(RuntimeError) as e:
                update.run_update("9.0.0")
            self.assertEqual(str(e.exception), "boom")  # the helper's last line reaches the user

    def test_install_release_downloads_the_tag_and_runs_its_installer(self):
        import subprocess as sp
        from boreas import update
        good = self._tarball({"install.sh": b"#!/bin/sh\n", "boreas/__init__.py": b'__version__ = "9.0.0"\n'},
                             prefix="boreas-9.0.0/")
        ran = []

        def fake_run(cmd, **kw):
            ran.append((cmd, os.path.exists(cmd[-1])))
            return sp.CompletedProcess(cmd, self.code, "", "")
        self.code = 0
        with self._serve(good), patch.object(update.subprocess, "run", fake_run):
            update.install_release("9.0.0")
            self.assertEqual(self.requested, ["https://codeload.github.com/Yusuf-Yonturk/boreas/tar.gz/refs/tags/v9.0.0"])
            self.assertEqual(ran[-1][0][0], "/bin/sh")
            self.assertTrue(ran[-1][0][-1].endswith("/install.sh") and ran[-1][1])
            self.assertFalse(os.path.exists(ran[-1][0][-1]))  # the download folder is gone afterwards
            with self.assertRaises(ValueError):   # main moved on: a newer archive than the offered release
                update.install_release("8.9.0")
            with self.assertRaises(ValueError):   # an archive older than the offered release
                update.install_release("9.1.0")
            self.code = 3
            with self.assertRaises(RuntimeError):
                update.install_release("9.0.0")

    def test_install_release_keeps_the_download_folder_private(self):
        import stat
        import subprocess as sp
        from boreas import update
        good = self._tarball({"install.sh": b"#!/bin/sh\n", "boreas/__init__.py": b'__version__ = "9.0.0"\n'})
        modes = []

        def fake_run(cmd, **kw):
            folder = os.path.dirname(os.path.dirname(cmd[-1]))  # <tmp>/boreas-main/install.sh
            modes.append(stat.S_IMODE(os.stat(folder).st_mode))
            return sp.CompletedProcess(cmd, 0, "", "")
        old = os.umask(0)   # a lax umask must not matter
        try:
            with self._serve(good), patch.object(update.subprocess, "run", fake_run):
                update.install_release("9.0.0")
        finally:
            os.umask(old)
        self.assertEqual(modes, [0o700])

    def test_helper_script_exit_codes_are_not_mistaken_for_pkexec(self):
        # the helper folds every failure into 1, so 126/127 can only come from pkexec itself
        import subprocess as sp
        repo = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
        lib = tempfile.mkdtemp(prefix="boreas-lib-")   # the installed layout: helper next to the code
        shutil.copy(os.path.join(repo, "data", "boreas-update"), lib)
        os.symlink(os.path.join(repo, "boreas"), os.path.join(lib, "boreas"))
        helper = os.path.join(lib, "boreas-update")
        try:
            for args, reason in (([], "usage"), (["not-a-version"], "Not a release version"),
                                 (["9.0.0"], "must run as root" if os.geteuid() else "")):
                with self.subTest(args=args):
                    if not reason:
                        continue  # running the tests as root would really install
                    r = sp.run([sys.executable, "-I", helper, *args], capture_output=True, text=True)
                    self.assertEqual(r.returncode, 1)
                    self.assertIn(reason, r.stderr.strip().splitlines()[-1])
        finally:
            shutil.rmtree(lib)

    def test_download_extracts_project(self):
        from boreas import update
        good = self._tarball({"install.sh": b"#!/bin/sh\n", "boreas/__init__.py": b'__version__ = "9.0.0"\n'})
        d = tempfile.mkdtemp(prefix="boreas-upd-")
        with self._serve(good):
            root = update.download_source(d, "9.0.0")
        self.assertEqual(update.source_version(root), "9.0.0")
        self.assertTrue(os.access(os.path.join(root, "install.sh"), os.X_OK))
        shutil.rmtree(d)

    def test_unsafe_archive_is_rejected(self):
        from boreas import update
        for bad in ({"../evil.sh": b"x"}, {"/etc/evil": b"x"}):
            d = tempfile.mkdtemp(prefix="boreas-upd-")
            with self._serve(self._tarball({"install.sh": b"", **bad})):
                with self.assertRaises(ValueError):
                    update.download_source(d, "9.0.0")
            self.assertFalse(os.path.exists(os.path.join(os.path.dirname(d), "evil.sh")))
            shutil.rmtree(d)


class TestRobustness(Base):
    """A stored or received value must never keep the service from starting."""

    def _write_config(self, text):
        path = os.environ["BOREAS_CONFIG"]
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)
        return path

    def test_mux_only_device_boots_and_reaches_ultimate(self):
        # gpu_mux_mode without dgpu_disable: Standard is the only non-Ultimate state
        shutil.rmtree(ARM + "/dgpu_disable")
        d = daemon.Daemon(config.Config())
        self.assertEqual(d.cfg["gpu_target"], gpu.STANDARD)
        d.reapply(at_boot=True)
        self.assertEqual(d.handle({"cmd": "set_gpu", "target": gpu.ULTIMATE}), {"reboot": True})
        self.assertEqual(get(f"{ARM}/gpu_mux_mode/current_value"), "0")
        with self.assertRaises(ValueError):
            gpu.set_eco(True)

    def test_gpu_failure_at_boot_does_not_stop_the_service(self):
        d = daemon.Daemon(config.Config())
        d.cfg["gpu_target"] = gpu.ECO
        for exc in (ValueError("no eco"), daemon.subprocess.TimeoutExpired("systemctl", 5)):
            with patch.object(gpu, "set_eco", side_effect=exc):
                d.reapply(at_boot=True)
            self.assertIn("Could not change the GPU mode", d.notice)
            with patch.object(gpu, "set_eco", side_effect=exc), self.assertRaises(type(exc)):
                d.apply_gpu_target(gpu.ECO, explicit=True)

    def test_postponed_eco_failure_does_not_skip_the_tick(self):
        d = daemon.Daemon(config.Config())
        d.ticks = daemon.ECO_RETRY_TICKS - 1
        put(R + hw.PLATFORM_PROFILE, "performance")   # an external change the same tick must still see
        with patch.object(d, "eco_pending", return_value=True), \
                patch.object(gpu, "set_eco", side_effect=OSError(errno.EIO, "firmware")):
            d.tick()
        self.assertEqual(d.cfg["mode"], hw.TURBO)
        self.assertTrue(d.eco_stuck)
        self.assertIn("postponed Eco", d.notice)

    def test_malformed_config_shapes_load(self):
        shapes = (
            "[]",
            '{"modes": []}',
            '{"modes": {"3": 5}}',
            '{"modes": {"x": {"base": 0}}}',
            '{"modes": {"3": {"base": 7}}, "mode_ac": 3}',
            '{"modes": {"99": {"base": 1}}}',
            '{"mode_ac": "abc", "mode": null, "mode_battery": 42}',
            '{"aura": 5, "gpu_target": "warp", "gpu_backend": 3, "charge_limit": "x"}',
            '{"aura": {"mode": "static", "color": [1, 2]}}',
            '{"modes": {"0": {"base": 0, "name": 4, "fans_apply": true, "fan_cpu": "zz", "fan_gpu": [1, 2]}}}',
            '{"modes": {"0": {"base": 2, "power_apply": true, "ppt": {"ppt_pl1_spl": [1]}, "nv": {"nv_temp_target": "8"}}}}',
            '{"modes": {"3": {"base": [1]}}}',
            '{"modes": {"' + "9" * 5000 + '": {"base": 1}}}',
            '{"aura": {"mode": ["static"], "color": [1, 2, 3]}}',
            '{"aura": {"mode": "static", "color": [1, 2, 3], "speed": []}}',
            '{"aura": {"mode": {}, "color": [1, 2, 3]}, "gpu_target": [], "gpu_backend": {}}',
        )
        for text in shapes:
            with self.subTest(text=text):
                build_tree()
                self._write_config(text)
                d = daemon.Daemon(config.Config())
                d.reapply(at_boot=True)
                st = d.status()
                self.assertTrue(all(d.cfg.has_mode(d.cfg[k]) for k in ("mode", "mode_ac", "mode_battery")))
                self.assertEqual([m["id"] for m in st["modes"]][:3], config.MODE_ORDER)
                self.assertEqual(d.cfg.mode(0)["base"], hw.BALANCED)
                self.assertIsInstance(d.cfg.mode(0)["name"], str)
                json.dumps(st)

    def test_valid_stored_values_survive_the_load_checks(self):
        c = config.Config()
        new = c.add_mode(hw.TURBO)
        c.mode(new).update(name="Oyun", fans_apply=True, fan_cpu=fans.DEFAULTS[hw.TURBO]["cpu"],
                           power_apply=True, ppt={"ppt_pl1_spl": 90, "ppt_pl2_sppt": None},
                           nv={"nv_temp_target": 80}, cpu_temp=85, cpu_temp_floor_w=45)
        c["mode_ac"] = new
        c["aura"] = {"mode": "breathe", "color": [255, 0, 10], "color2": None, "speed": "fast"}
        c["gpu_target"], c["gpu_backend"], c["charge_limit"] = gpu.OPTIMIZED, "cardwire", 60
        c.save()
        c2 = config.Config()
        self.assertEqual(c2.data, c.data)
        self.assertEqual(c2.load_error, "")

    def test_unreadable_config_is_kept_and_reported(self):
        import glob
        for old in glob.glob(os.environ["BOREAS_CONFIG"] + ".corrupt*"):   # left by the other tests
            os.remove(old)
        path = self._write_config('{"charge_limit": 60, "mo')
        d = daemon.Daemon(config.Config())
        self.assertIn("Settings file unreadable", d.notice)
        self.assertEqual(get(path + ".corrupt"), '{"charge_limit": 60, "mo')
        # like a first start: the values the hardware holds are adopted, not reset
        self.assertEqual(d.cfg["charge_limit"], 80)
        self.assertEqual(config.Config().load_error, "")
        # a second unreadable file does not replace the copy kept from the first
        self._write_config("second{")
        config.Config()
        self.assertEqual((get(path + ".corrupt"), get(path + ".corrupt.2")), ('{"charge_limit": 60, "mo', "second{"))

    def test_update_mode_rejects_unknown_mode_and_bad_types(self):
        d = daemon.Daemon(config.Config())
        for cmd in ("update_mode", "get_mode"):
            with self.assertRaises(ValueError):
                d.handle({"cmd": cmd, "mode": 9, "data": {"name": "ghost"}})
        self.assertEqual(d.cfg.mode(hw.BALANCED)["name"], "Balanced")
        bad = ({"ppt": [1]}, {"ppt": {"ppt_pl1_spl": "9"}}, {"nv": {"nv_temp_target": [1]}}, {"name": 5},
               {"fans_apply": "yes"}, {"fan_cpu": "zz"}, {"power_apply": 1}, [1])
        for data in bad:
            with self.subTest(data=data), self.assertRaises(ValueError):
                d.handle({"cmd": "update_mode", "mode": 0, "data": data})
        self.assertEqual(d.cfg.mode(0), config.Config().mode(0))
        d.reapply(at_boot=True)
        ok = {"name": "Dengeli", "power_apply": True, "ppt": {"ppt_pl1_spl": 60, "ppt_pl2_sppt": None}, "fan_cpu": None}
        self.assertEqual(d.handle({"cmd": "update_mode", "mode": 0, "data": ok})["mode"]["ppt"]["ppt_pl1_spl"], 60)

    def test_default_curve_reads_the_firmware_curve_once(self):
        d = daemon.Daemon(config.Config())
        saved = fans.DEFAULTS[hw.TURBO]["gpu"]
        d.handle({"cmd": "update_mode", "mode": 0, "data": {"fans_apply": True, "fan_gpu": saved, "cpu_temp": 85}})
        c = R + "/sys/class/hwmon/hwmon9"
        factory = [45, 50, 55, 60, 65, 70, 75, 80] + [fans.pwm_to_pct(i * 12) for i in range(1, 9)]
        real_write = hw.write

        def firmware(path, value):   # asus-wmi: the read sends the throttle policy again
            real_write(path, value)
            if path.endswith("_enable") and value == 3:
                real_write(os.path.dirname(path) + "/pwm2_enable", 2)
                real_write(hw.ARMOURY + "/ppt_pl1_spl/current_value", 55)
        with patch.object(hw, "write", firmware):
            self.assertEqual(d.handle({"cmd": "default_curve", "fan": "cpu"})["curve"], factory)
        # the first read put the whole mode back: the other fan's curve and the target survive
        self.assertEqual((get(c + "/pwm2_enable"), fans.read_curve("gpu"), d.cpu.target), ("1", fans.fix_curve(saved), 85))
        with patch.object(d, "apply_mode", side_effect=AssertionError("the mode was applied again")), \
                patch.object(fans, "factory_curve", side_effect=AssertionError("the firmware curve was read again")):
            for _ in range(3):       # opening the page again asks for the same curve
                self.assertEqual(d.handle({"cmd": "default_curve", "fan": "cpu"})["curve"], factory)
            # a mode of another profile gets the built-in curve, and never a read of the wrong profile
            self.assertEqual(d.handle({"cmd": "default_curve", "fan": "cpu", "mode": hw.TURBO})["curve"],
                             fans.DEFAULTS[hw.TURBO]["cpu"])
        with self.assertRaises(ValueError):
            d.handle({"cmd": "default_curve", "fan": "turbine"})

    def test_clamped_values_are_stored_as_written(self):
        d = daemon.Daemon(config.Config())
        d.handle({"cmd": "set_charge_limit", "value": 20})
        d.handle({"cmd": "set_kbd", "brightness": 9})
        self.assertEqual((d.cfg["charge_limit"], d.cfg["kbd_brightness"]), (40, 3))

    def test_cli_rejects_non_numeric_arguments(self):
        with patch.object(client, "call", return_value={"mode": 0}), contextlib.redirect_stderr(open(os.devnull, "w")):
            for argv in (["charge", "abc"], ["kbd", "x"], ["cputemp", "hot"], ["cpufloor", "low"]):
                with self.subTest(argv=argv):
                    self.assertEqual(client.main(argv), 2)


class TestAuraKeys(Base):
    """Strix 17 direct colors: layout facts, wire bytes and saved-state boundaries."""

    def setUp(self):
        super().setUp()
        from boreas import keylayout
        self.layout = keylayout.LAYOUTS["strix17"]
        self.device = R + "/dev/hidraw1"
        open(self.device, "wb").close()
        self.d = TestDaemon.make(self)
        self.d.aura_probed = "perkey"

    def packets(self):
        with open(self.device, "rb") as f:
            data = f.read()
        open(self.device, "wb").close()
        self.assertEqual(len(data) % 64, 0)
        return [data[i:i + 64] for i in range(0, len(data), 64)]

    def set_keys(self, **kw):
        return self.d.handle({"cmd": "set_aura", "mode": "keys", **kw})

    def assert_fan_packets(self, fan, *, color=None, keys=None, initialize=True):
        colors = dict.fromkeys(self.layout["leds"], list(color)) if color is not None else (keys or {})
        expected = aura.direct_packets({**colors, "fan": list(fan)}, "strix17",
                                       fill=list(color) if color is not None else None)
        packets = self.packets()
        first_color = int(initialize)
        self.assertEqual(packets, [p.ljust(64, b"\0") for p in expected[1 - first_color:]])
        self.assertEqual(packets[first_color][24:27], bytes(fan))  # LED slot 5 is the Fan key

    def test_static_overlay_lights_slots_no_key_of_the_layout_maps_to(self):
        # ISO keyboards have keys the layout drawing does not (the one between Shift and Z is slot 106):
        # the firmware static lights them, so the overlay must too, with every slot but the Fan key
        self.d.handle({"cmd": "set_aura", "mode": "static", "color": [9, 8, 7]})
        packets = self.packets()
        rgb = bytearray()
        for packet in packets[1:]:               # [0] is the initialize packet
            count = packet[7] if packet[4] == 1 else 11
            rgb += packet[9:9 + count * 3]
        slots = [tuple(rgb[i:i + 3]) for i in range(0, 178 * 3, 3)]
        mapped = {s for leds in self.layout["leds"].values() for s in leds}
        self.assertNotIn(106, mapped)
        self.assertEqual(slots[106], (9, 8, 7))
        self.assertEqual(slots[96], (9, 8, 7))   # the ISO key left of Enter
        self.assertEqual(slots[5], (232, 232, 232))
        self.assertEqual([i for i, c in enumerate(slots) if c not in ((9, 8, 7), (232, 232, 232))], [])

    def test_static_fan_color_changes_once_per_mode_switch(self):
        d = self.d
        color = [9, 8, 7]
        d.handle({"cmd": "set_aura", "mode": "static", "color": color})
        self.assert_fan_packets((232, 232, 232), color=color)
        self.assertEqual(d.cfg["aura"]["color"], color)

        with patch.object(keys, "FAN_WAIT_SECONDS", 0):
            d.key_pressed("fan")
            d.poll_keys()
        self.assertEqual(d.cfg["mode"], hw.TURBO)
        with patch.object(aura, "send_direct", wraps=aura.send_direct) as send:
            d.tick()
            d.tick()
            send.assert_called_once()
        self.assert_fan_packets((255, 0, 0), color=color, initialize=False)

        put(R + hw.PLATFORM_PROFILE, "quiet")  # kernel Fn+F5
        d.tick()
        self.assertEqual(d.cfg["mode"], hw.SILENT)
        self.assert_fan_packets((90, 169, 230), color=color, initialize=False)
        d.handle({"cmd": "set_mode", "mode": hw.BALANCED})  # the window
        d.tick()
        self.assert_fan_packets((232, 232, 232), color=color, initialize=False)
        d.tick()
        self.assertEqual(self.packets(), [])

    def test_keys_overlay_uses_the_custom_base_and_preserves_user_colors(self):
        d = self.d
        d.cfg.data["modes"]["5"] = config._mode_entry(hw.TURBO, "Mine")
        d.handle({"cmd": "set_mode", "mode": 5})
        colors = {"fan": [1, 2, 3], "esc": [4, 5, 6], "lightbar": [7, 8, 9]}
        self.set_keys(keys=colors)
        self.assert_fan_packets((255, 0, 0), keys=colors)
        self.assertEqual(d.cfg["aura"]["keys"], colors)
        d.handle({"cmd": "set_mode", "mode": hw.TURBO})
        d.tick()
        self.assertEqual(self.packets(), [])  # same base color
        d.handle({"cmd": "set_fan_led", "value": "off"})
        self.assertEqual(self.packets(), [p.ljust(64, b"\0") for p in aura.direct_packets(colors, "strix17")[1:]])
        self.assertIsNone(d.aura_fan_shown)
        d.handle({"cmd": "set_mode", "mode": hw.SILENT})
        d.tick()
        self.assertEqual(self.packets(), [])

    def test_each_follow_mode_overlays_fan_and_colors_entire_layout(self):
        put(R + "/sys/class/hwmon/hwmon5/temp1_input", 60000)
        put(R + "/sys/class/power_supply/BAT0/capacity", 100)
        for i, (mode, color) in enumerate((("heatmap", aura.GREEN), ("gpu", aura.BLUE), ("battery", aura.GREEN))):
            with self.subTest(mode=mode):
                self.d.handle({"cmd": "set_aura", "mode": mode, "color": [1, 2, 3]})
                self.assert_fan_packets((232, 232, 232), color=color, initialize=i == 0)
                self.d.tick()
                self.assertEqual(self.packets(), [])

    def test_follow_overlay_keeps_base_color_guard_and_updates_fan(self):
        d = self.d
        temp = R + "/sys/class/hwmon/hwmon5/temp1_input"
        put(temp, 60000)
        d.handle({"cmd": "set_aura", "mode": "heatmap", "color": [1, 2, 3]})
        self.assert_fan_packets((232, 232, 232), color=aura.GREEN)
        put(temp, 60400)
        d.tick()
        self.assertEqual(self.packets(), [])
        d.handle({"cmd": "set_mode", "mode": hw.TURBO})
        d.tick()
        self.assert_fan_packets((255, 0, 0), color=aura.GREEN, initialize=False)
        d.tick()
        self.assertEqual(self.packets(), [])
        put(temp, 75000)
        d.tick()
        self.assert_fan_packets((255, 0, 0), color=aura.AMBER, initialize=False)
        os.remove(temp)
        d.handle({"cmd": "set_mode", "mode": hw.SILENT})
        d.tick()
        self.assert_fan_packets((90, 169, 230), color=aura.AMBER, initialize=False)
        d.handle({"cmd": "set_fan_led", "value": "off"})
        expected = (aura.message("static", aura.AMBER), aura.MSG_SET)
        self.assertEqual(self.packets(), [p.ljust(64, b"\0") for p in expected])
        self.assertFalse(d.aura_direct)
        self.assertIsNone(d.aura_fan_shown)

    def test_disabling_static_overlay_restores_firmware_and_enabling_initializes(self):
        d = self.d
        color = (7, 8, 9)
        request = {"cmd": "set_fan_led", "value": "off"}
        d.handle({"cmd": "set_aura", "mode": "static", "color": color, "speed": "fast"})
        self.assert_fan_packets((232, 232, 232), color=color)
        d.handle(request)
        expected = (aura.message("static", color, speed="fast"), aura.MSG_SET, aura.MSG_APPLY)
        self.assertEqual(self.packets(), [p.ljust(64, b"\0") for p in expected])
        self.assertFalse(d.aura_direct)
        self.assertIsNone(d.aura_fan_shown)
        d.handle(request)
        d.tick()
        self.assertEqual(self.packets(), [])
        d.handle({**request, "value": "mode"})
        self.assert_fan_packets((232, 232, 232), color=color)

    def test_firmware_effects_and_zones_keep_old_packets_and_reset_direct(self):
        d = self.d
        color = (7, 8, 9)
        static = {"cmd": "set_aura", "mode": "static", "color": color}
        d.handle(static)
        self.assert_fan_packets((232, 232, 232), color=color)
        for mode in aura.MODES:
            if mode == "static":
                continue
            with self.subTest(mode=mode):
                d.handle({**static, "mode": mode})
                d.tick()
                expected = (aura.message(mode, color), aura.MSG_SET, aura.MSG_APPLY)
                self.assertEqual(self.packets(), [p.ljust(64, b"\0") for p in expected])
                self.assertFalse(d.aura_direct)
                self.assertIsNone(d.aura_fan_shown)
        zones = [[1, 2, i] for i in range(4)]
        d.handle({**static, "mode": "zones", "zones": zones})
        d.tick()
        expected = [aura.message("static", c, zone=i) for i, c in enumerate(zones, 1)]
        self.assertEqual(self.packets(), [p.ljust(64, b"\0") for p in (*expected, aura.MSG_SET, aura.MSG_APPLY)])
        d.handle(static)
        self.assert_fan_packets((232, 232, 232), color=color)

    def test_missing_fan_or_nonperkey_controller_uses_original_lighting(self):
        d = self.d
        put(R + "/sys/class/hwmon/hwmon5/temp1_input", 60000)
        for kind in ("single", "zones", "perkey"):
            with self.subTest(kind=kind), patch.dict(self.layout, leds={
                    key: slots for key, slots in self.layout["leds"].items() if key != "fan"}):
                d.aura_probed = kind
                d.handle({"cmd": "set_aura", "mode": "static", "color": [1, 2, 3]})
                d.tick()
                expected = (aura.message("static", (1, 2, 3)), aura.MSG_SET, aura.MSG_APPLY)
                self.assertEqual(self.packets(), [p.ljust(64, b"\0") for p in expected])
                d.handle({"cmd": "set_aura", "mode": "heatmap", "color": [1, 2, 3]})
                d.tick()
                expected = (aura.message("static", aura.GREEN), aura.MSG_SET)
                self.assertEqual(self.packets(), [p.ljust(64, b"\0") for p in expected])
        with patch.object(aura, "find_device", return_value=None):
            d.aura_probed = aura.TUF
            put(R + aura.TUF_RGB, "")
            d.handle({"cmd": "set_aura", "mode": "static", "color": [1, 2, 3]})
            self.assertEqual(get(R + aura.TUF_RGB), "1 0 1 2 3 1")
            d.handle({"cmd": "set_aura", "mode": "heatmap", "color": [1, 2, 3]})
            self.assertEqual(get(R + aura.TUF_RGB), "0 0 0 200 80 1")
            self.assertEqual(self.packets(), [])

    def test_resume_reinitializes_static_overlay(self):
        d = self.d
        color = [7, 8, 9]
        d.handle({"cmd": "set_aura", "mode": "static", "color": color})
        self.assert_fan_packets((232, 232, 232), color=color)
        d.reapply()
        self.assert_fan_packets((232, 232, 232), color=color)
        d.tick()
        self.assertEqual(self.packets(), [])

    def test_fan_led_sanitize_validation_persistence_and_status(self):
        d = self.d
        self.assertEqual(d.status()["fan_led"], "mode")
        bad_values = (None, "", "MODE", "next_mode", 1, True, [], {})
        for value in bad_values:
            with self.subTest(value=value):
                d.cfg["fan_led"] = value
                d.cfg.save()
                self.assertEqual(config.Config()["fan_led"], "mode")
        d.cfg["fan_led"] = "mode"
        d.handle({"cmd": "set_fan_led", "value": "off"})
        for request in ({}, *({"value": value} for value in bad_values)):
            with self.subTest(request=request), self.assertRaisesRegex(ValueError, "^Invalid fan key color setting$"):
                d.handle({"cmd": "set_fan_led", **request})
        self.assertEqual(d.status()["fan_led"], "off")
        self.assertEqual(config.Config()["fan_led"], "off")

    def test_cli_fan_led_setting(self):
        with patch.object(client, "call", return_value={}) as call:
            for value in ("mode", "off"):
                self.assertEqual(client.main(["fan-led", value]), 0)
                call.assert_called_with("set_fan_led", value=value)
            call.reset_mock()
            with open(os.devnull, "w") as err, contextlib.redirect_stderr(err):
                for args in ([], ["on"], ["mode", "extra"]):
                    self.assertEqual(client.main(["fan-led", *args]), 2)
            call.assert_not_called()

    def test_strix17_layout_pairing_and_known_spots(self):
        leds = self.layout["leds"]
        numbers = [led for group in leds.values() for led in group]
        self.assertEqual(len(numbers), 120)
        self.assertEqual(len(set(numbers)), 120)
        self.assertTrue(all(0 <= n <= 177 for n in numbers))
        rows = self.layout["rows"]
        keys = [key for row in rows for key, _label, _width, _gap in row]
        self.assertEqual(len(keys), 104)
        self.assertEqual(len(set(keys)), 104)
        self.assertEqual(set(keys), set(leds))
        known = {"esc": [21], "f1": [23], "del": [38], "q": [64], "a": [85], "z": [107],
                 "space": [130, 131, 132, 133], "right_alt": [134, 135], "left": [159], "up": [139],
                 "down": [160], "right": [161], "lightbar": [174, 173, 172, 171, 170, 169]}
        for key, values in known.items():
            self.assertEqual(leds[key], values, key)
        self.assertEqual([len(leds[k]) for k in ("bksp", "enter", "right_shift", "space", "right_alt", "lightbar")],
                         [3, 3, 4, 4, 2, 6])
        self.assertEqual(rows[0][0], ("vol-", "Vol-", 1, 2))
        self.assertAlmostEqual(dict((k, w) for row in rows for k, _l, w, _g in row)["space"], 5.1666665)
        self.assertEqual(self.layout["row_heights"][:2], (0.5, 0.75))
        self.assertEqual(self.layout["key_geometry"]["num_plus"], (2, 0))

    def test_direct_packets_exact_bytes_unused_slots_and_waits(self):
        self.d.cfg["kbd_brightness"] = 1  # color channels are not scaled by brightness
        colors = {"esc": [255, 0, 0], "w": [1, 2, 3], "space": [4, 5, 6], "lightbar": [7, 8, 9]}
        with patch.object(aura.time, "sleep") as sleep:
            self.set_keys(keys=colors)
        packets = self.packets()
        self.assertEqual(len(packets), 13)
        self.assertEqual(packets[0], b"\x5d\xbc\x00" + bytes(61))
        rgb = bytearray(178 * 3)
        for indices, color in (([5], [232, 232, 232]), ([21], [255, 0, 0]), ([65], [1, 2, 3]),
                               (range(130, 134), [4, 5, 6]), (range(169, 175), [7, 8, 9])):
            for led in indices:
                rgb[led * 3:led * 3 + 3] = bytes(color)
        for packet, start in zip(packets[1:12], range(0, 167, 16)):
            count = 7 if start == 160 else 16
            expected = bytes([0x5D, 0xBC, 0, 1, 1, 1, start, count, 0]) + rgb[start * 3:(start + count) * 3]
            self.assertEqual(packet, expected.ljust(64, b"\x00"), start)
        self.assertEqual(packets[2][9 + 5 * 3:12 + 5 * 3], bytes([255, 0, 0]))
        last = bytes([0x5D, 0xBC, 0, 1, 4, 0, 0, 0, 0]) + rgb[167 * 3:]
        self.assertEqual(packets[-1], last.ljust(64, b"\x00"))
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [0.05] + [0.001] * 11)
        self.assertEqual(self.d.cfg["aura"]["keys"], colors)

    def test_keys_mode_requires_perkey_controller_and_matching_product(self):
        for kind in (None, "", "single", "zones", aura.TUF, "perkey"):
            for product in ("ROG Strix G713PV_G713PV", "ROG Strix G733PY", "ROG Strix G733", "GA402RJ", ""):
                with self.subTest(kind=kind, product=product):
                    put(R + hw.DMI_PRODUCT, product)
                    self.d.aura_probed = kind or ""
                    supported = kind == "perkey" and ("G713" in product or "G733P" in product)
                    status = self.d.status()
                    self.assertEqual("keys" in status["aura_modes"], supported)
                    self.assertEqual(status["aura_layout"], "strix17" if supported else None)
                    if not supported:
                        with patch.object(aura, "send_direct") as send, self.assertRaises(ValueError):
                            self.set_keys(keys={"esc": [1, 2, 3]})
                        send.assert_not_called()
        os.remove(R + hw.DMI_PRODUCT)
        self.assertIsNone(aura.layout_for("perkey"))

    def test_sanitize_key_colors_and_old_config(self):
        valid = {"mode": "keys", "color": [255, 0, 0], "color2": None, "speed": "normal"}
        bad = {"unknown": [1, 2, 3], "q": [256, 0, 0], "a": [-1, 0, 0], "z": [True, 0, 0],
               "w": [1, 2], "s": "red", "d": [1.0, 2, 3], "f": None}
        data = {"aura": {**valid, "keys": {"esc": [1, 2, 3], "space": [0, 0, 0], **bad}}}
        config.sanitize_aura(data)
        self.assertEqual(data["aura"]["keys"], {"esc": [1, 2, 3], "space": [0, 0, 0]})
        for shape in (None, [], "red", 1):
            data = {"aura": {**valid, "keys": shape}}
            config.sanitize_aura(data)
            self.assertEqual(data["aura"]["keys"], {})
        for mode in ("static", "keys"):
            self.d.cfg["aura"] = {**valid, "mode": mode}
            self.d.cfg.save()
            loaded = config.Config()["aura"]
            self.assertEqual(loaded["mode"], mode)
            self.assertEqual(loaded.get("keys", {}), {})
        self.set_keys(keys={"esc": [5, 6, 7]})
        self.assertEqual(config.Config()["aura"]["keys"], {"esc": [5, 6, 7]})

    def test_bad_key_updates_are_refused_without_saving_or_sending(self):
        self.set_keys(keys={"esc": [1, 2, 3]})
        self.packets()
        before = json.loads(json.dumps(self.d.cfg.data))
        for bad in (None, [], "red", 1, {"unknown": [1, 2, 3]}, {"q": [True, 0, 0]},
                    {"q": [0, 0, 256]}, {"q": [-1, 0, 0]}, {"q": [1, 2]},
                    {"q": [1.0, 2, 3]}, {"q": (1, 2, 3)}, {"q": "red"}):
            with self.subTest(bad=bad), patch.object(self.d.cfg, "save") as save:
                with self.assertRaises(ValueError):
                    self.set_keys(keys=bad)
                save.assert_not_called()
                self.assertEqual(self.d.cfg.data, before)
                self.assertEqual(self.packets(), [])

    def test_partial_updates_saved_colors_and_return_to_static(self):
        self.d.cfg["fan_led"] = "off"
        self.set_keys(keys={"esc": [255, 0, 0]})
        self.set_keys(keys={"w": [255, 255, 255]})
        self.assertEqual(self.d.cfg["aura"]["keys"], {"esc": [255, 0, 0], "w": [255, 255, 255]})
        self.packets()
        self.d.handle({"cmd": "set_aura", "mode": "static", "color": [9, 8, 7]})
        self.assertEqual([p[1] for p in self.packets()], [0xB3, 0xB5, 0xB4])
        self.set_keys()
        packets = self.packets()
        self.assertEqual(len(packets), 13)
        self.assertEqual(packets[2][24:27], bytes([255, 0, 0]))
        self.assertEqual(packets[5][12:15], bytes([255, 255, 255]))

    def test_keys_reapply_after_reload_and_follow_sends_nothing(self):
        self.set_keys(keys={"esc": [1, 2, 3]})
        expected = self.packets()
        restarted = daemon.Daemon(config.Config())
        restarted.aura_probed = "perkey"
        for at_boot in (True, False):
            restarted.reapply(at_boot=at_boot)
            self.assertEqual(self.packets(), expected)
        restarted.follow_aura()
        self.assertEqual(self.packets(), [])

    def test_failed_direct_write_preserves_config_in_memory_and_on_disk(self):
        self.set_keys(keys={"esc": [1, 2, 3]})
        before = json.loads(json.dumps(self.d.cfg.data))
        with open(self.d.cfg.path, "rb") as f:
            disk = f.read()
        for send in (Mock(side_effect=OSError("unplugged")), Mock(side_effect=[64] * 4 + [OSError("I/O error")])):
            with patch.object(aura, "_send", send), patch.object(self.d.cfg, "save") as save:
                with self.assertRaises(OSError):
                    self.set_keys(keys={"esc": [9, 8, 7]})
                save.assert_not_called()
                self.assertEqual(self.d.cfg.data, before)
                with open(self.d.cfg.path, "rb") as f:
                    self.assertEqual(f.read(), disk)
        with patch.object(aura.os, "write", return_value=12), self.assertRaises(OSError):
            self.set_keys(keys={"esc": [9, 8, 7]})
        self.assertEqual(self.d.cfg.data, before)

    def test_cli_keys_and_key_color_pairs(self):
        with patch.object(client, "call", return_value={}) as call:
            self.assertEqual(client.main(["aura", "keys"]), 0)
            call.assert_called_once_with("set_aura", mode="keys")
            call.reset_mock()
            self.assertEqual(client.main(["aura-key", "esc", "#FF0000", "w", "#ffffff", "space", "off"]), 0)
            call.assert_called_once_with("set_aura", mode="keys", keys={"esc": [255, 0, 0],
                                        "w": [255, 255, 255], "space": [0, 0, 0]})

    def test_cli_bad_key_words_are_usage_errors(self):
        bad = (["aura"], ["aura", "static"], ["aura", "keys", "extra"], ["aura-key"],
               ["aura-key", "esc"], ["aura-key", "unknown", "off"], ["aura-key", "esc", "red"],
               ["aura-key", "esc", "#ff000"], ["aura-key", "esc", "#gg0000"],
               ["aura-key", "esc", "ff0000"], ["aura-key", "esc", "off", "w"])
        with patch.object(client, "call") as call, open(os.devnull, "w") as out, contextlib.redirect_stderr(out):
            for argv in bad:
                with self.subTest(argv=argv):
                    self.assertEqual(client.main(argv), 2)
            call.assert_not_called()

    def test_non_keys_missing_color2_resets_optional_fields(self):
        zones = [[1, 2, 3]] * 4
        for mode in aura.ALL_MODES:
            if mode in (aura.KEYS, aura.GRADIENT):  # a gradient needs both colors (TestPaintModes)
                continue
            with self.subTest(mode=mode), patch.object(self.d, "apply_aura") as apply:
                self.d.cfg["aura"] = {"mode": "breathe", "color": [1, 2, 3],
                                      "color2": [4, 5, 6], "speed": "fast", "zones": zones}
                req = {"cmd": "set_aura", "mode": mode, "color": [7, 8, 9]}
                if mode == aura.ZONES:
                    req["zones"] = zones
                self.d.handle(req)
                expected = {"mode": mode, "color": [7, 8, 9], "color2": None,
                            "speed": "normal", "zones": zones if mode == aura.ZONES else None}
                self.assertEqual(self.d.cfg["aura"], expected)
                apply.assert_called_once_with(expected)

    def test_non_keys_without_color_is_refused(self):
        self.d.cfg["aura"] = {"mode": "static", "color": [1, 2, 3]}
        for mode in aura.ALL_MODES:
            if mode == aura.KEYS:
                continue
            with self.subTest(mode=mode), patch.object(self.d, "apply_aura") as apply, \
                    patch.object(self.d.cfg, "save") as save:
                with self.assertRaises(KeyError):
                    self.d.handle({"cmd": "set_aura", "mode": mode})
                apply.assert_not_called()
                save.assert_not_called()
                self.assertEqual(self.d.cfg["aura"], {"mode": "static", "color": [1, 2, 3]})

    def test_non_keys_empty_color2_is_none(self):
        self.d.cfg["aura"] = {"mode": "breathe", "color": [1, 2, 3], "color2": [4, 5, 6]}
        self.d.handle({"cmd": "set_aura", "mode": "breathe", "color": [7, 8, 9], "color2": []})
        self.assertIsNone(self.d.cfg["aura"]["color2"])
        self.assertEqual([p[1] for p in self.packets()], [0xB3, 0xB5, 0xB4])

    def test_keys_missing_fields_inherit_previous_settings(self):
        self.d.cfg["aura"] = {"mode": "breathe", "color": [1, 2, 3],
                              "color2": [4, 5, 6], "speed": "fast", "zones": None}
        self.set_keys(keys={"esc": [7, 8, 9]})
        self.assertEqual(self.d.cfg["aura"], {"mode": "keys", "color": [1, 2, 3],
                         "color2": [4, 5, 6], "speed": "fast", "zones": None, "keys": {"esc": [7, 8, 9]}})
        self.assertEqual(len(self.packets()), 13)

    def test_key_color_errors_have_all_ten_translations(self):
        from boreas.translations import ALL_LANGS, MESSAGES
        texts = ("per-key colors are not supported on this keyboard", "invalid key colors", "short Aura report write")
        for text in texts:
            self.assertEqual(set(MESSAGES[text]), set(ALL_LANGS))
            for language in ALL_LANGS:
                with patch.object(i18n, "current", language):
                    self.assertNotEqual(i18n.tr_msg(text), text, (text, language))

    def test_keys_reapply_retries_failed_startup_probe(self):
        self.d.aura_probed = None
        self.d.cfg["aura"] = {"mode": "keys", "color": [1, 2, 3], "keys": {"esc": [7, 8, 9]}}
        with patch.object(aura, "probe", side_effect=["", "perkey"]) as probe:
            self.d.reapply(at_boot=True)
            self.assertEqual(probe.call_count, 1)
            self.assertEqual(self.packets(), [])
            for _ in range(3):
                self.assertNotIn("keys", self.d.status()["aura_modes"])
                self.d.follow_aura()
            self.assertEqual(probe.call_count, 1)
            self.d.reapply()
            self.assertEqual(probe.call_count, 2)
            self.assertEqual(len(self.packets()), 13)
            self.assertIn("keys", self.d.status()["aura_modes"])

    def test_keys_request_retries_unknown_kind_once_per_apply(self):
        self.d.aura_probed = ""
        with patch.object(aura, "probe", side_effect=["", "perkey"]) as probe:
            with self.assertRaisesRegex(ValueError, "per-key colors are not supported"):
                self.set_keys(keys={"esc": [1, 2, 3]})
            self.assertEqual(probe.call_count, 1)
            self.assertEqual(self.packets(), [])
            self.set_keys(keys={"esc": [1, 2, 3]})
            self.assertEqual(probe.call_count, 2)
            self.assertEqual(len(self.packets()), 13)

    def test_cli_key_ids_are_case_insensitive(self):
        with patch.object(client, "call", return_value={}) as call:
            self.assertEqual(client.main(["aura-key", "ESC", "#FF0000", "W", "off", "Right_Shift", "#010203"]), 0)
            call.assert_called_once_with("set_aura", mode="keys", keys={"esc": [255, 0, 0],
                                        "w": [0, 0, 0], "right_shift": [1, 2, 3]})

    def test_cli_key_list_prints_one_id_per_line_without_daemon(self):
        import io
        out, err = io.StringIO(), io.StringIO()
        with patch.object(client, "call") as call, contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(client.main(["aura-key", "list"]), 0)
        self.assertEqual(out.getvalue().splitlines(), list(self.layout["leds"]))
        self.assertEqual(err.getvalue(), "")
        call.assert_not_called()

    def test_cli_unknown_key_lists_valid_ids_on_stderr(self):
        import io
        for args in (["unknown", "off"], ["UNKNOWN"], ["ESC", "off", "unknown", "off"]):
            out, err = io.StringIO(), io.StringIO()
            with self.subTest(args=args), patch.object(client, "call") as call, \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                self.assertEqual(client.main(["aura-key", *args]), 2)
                self.assertEqual(err.getvalue().splitlines(), ["Valid key ids:", *self.layout["leds"]])
                self.assertEqual(out.getvalue(), "")
                call.assert_not_called()

    def test_effect_paths_keep_ignoring_short_writes(self):
        with patch.object(aura.os, "write", return_value=12) as write:
            aura.apply("static", (1, 2, 3))
            aura.apply_zones([[1, 2, 3]] * 4)
            aura.show((1, 2, 3))
        self.assertEqual(write.call_count, 11)

    def test_short_direct_write_closes_device_and_keeps_config(self):
        before = json.loads(json.dumps(self.d.cfg.data))
        with patch.object(aura.os, "write", side_effect=[64] * 4 + [12]) as write, \
                patch.object(aura.os, "close", wraps=aura.os.close) as close, \
                patch.object(self.d.cfg, "save") as save:
            with self.assertRaisesRegex(OSError, "short Aura report write"):
                self.set_keys(keys={"esc": [1, 2, 3]})
            self.assertEqual(write.call_count, 5)
            close.assert_called_once()
            save.assert_not_called()
        self.assertEqual(self.d.cfg.data, before)
        self.assertFalse(self.d.aura_direct)

    def test_direct_init_only_on_entry_and_after_resume_or_effect(self):
        self.d.cfg["fan_led"] = "off"
        self.set_keys(keys={"esc": [1, 2, 3]})
        first = self.packets()
        self.assertEqual(len(first), 13)
        self.assertEqual(first[0][:3], b"\x5d\xbc\x00")
        with patch.object(aura.time, "sleep") as sleep:
            self.set_keys(keys={"esc": [4, 5, 6]})
        second = self.packets()
        self.assertEqual(len(second), 12)
        self.assertEqual(second[0][:9], bytes([0x5D, 0xBC, 0, 1, 1, 1, 0, 16, 0]))
        self.assertEqual(second[1][24:27], bytes([4, 5, 6]))
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [0.001] * 11)
        self.d.reapply()
        self.assertEqual(self.packets(), [first[0], *second])
        with patch.object(aura.time, "sleep") as sleep:
            self.set_keys()
        self.assertEqual(self.packets(), second)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [0.001] * 11)
        self.d.handle({"cmd": "set_aura", "mode": "static", "color": [7, 8, 9]})
        self.assertFalse(self.d.aura_direct)
        self.assertEqual([p[1] for p in self.packets()], [0xB3, 0xB5, 0xB4])
        with patch.object(aura.time, "sleep") as sleep:
            self.set_keys()
        self.assertEqual(self.packets(), [first[0], *second])
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [0.05] + [0.001] * 11)

    def test_apply_extras_resets_direct_mode_even_without_saved_aura(self):
        self.set_keys(keys={"esc": [1, 2, 3]})
        self.assertTrue(self.d.aura_direct)
        self.d.cfg["aura"] = None
        self.d.apply_extras()
        self.assertFalse(self.d.aura_direct)

    def test_profile_sanitizer_uses_same_cleaning_for_full_combined_aura(self):
        colors = {"space": [1, 2, 3], "right_alt": [4, 5, 6], "right_ctrl": [7, 8, 9],
                  "bad": [1, 2, 3], "esc": [256, 0, 0], "w": [True, 1, 2]}
        for mode in ("keys", "static", "zones", "heatmap"):
            with self.subTest(mode=mode):
                a = {"mode": mode, "color": [4, 5, 6], "color2": [7, 8, 9], "speed": "fast",
                     "zones": [[9, 8, 7]] * 4, "keys": copy.deepcopy(colors)}
                cleaned = {"aura": copy.deepcopy(a)}
                config.sanitize_aura(cleaned)
                self.d.cfg["kbd_profiles"] = {"1": {"name": "Full", "aura": a, "brightness": 2}}
                self.d.cfg.save()
                stored = config.Config()["kbd_profiles"]["1"]["aura"]
                self.assertEqual(stored, cleaned["aura"])
                self.assertEqual(stored["keys"], {k: colors[k] for k in ("space", "right_alt", "right_ctrl")})

    def test_profile_switches_replace_keys_and_keep_direct_initialization(self):
        d = self.d
        colors1 = {"space": [255, 0, 0], "right_alt": [0, 255, 0]}
        colors2 = {"right_ctrl": [0, 0, 255]}
        self.set_keys(keys=colors1)
        self.assertEqual(len(self.packets()), 13)
        first = d.handle({"cmd": "kbd_profile_save", "name": "First"})["id"]
        d.cfg["kbd_profiles"]["2"] = {"name": "Second", "aura": {"mode": "keys", "color": [1, 2, 3],
                                    "keys": colors2}, "brightness": 1}
        for key, colors in (("2", colors2), (first, colors1), ("2", colors2)):
            d.handle({"cmd": "kbd_profile_apply", "id": key})
            self.assertEqual(d.cfg["aura"]["keys"], colors)
            self.assertEqual(d.cfg["kbd_profiles"][key]["aura"]["keys"], colors)
            self.assert_fan_packets((232, 232, 232), keys=colors, initialize=False)
        d.apply_extras()
        self.assert_fan_packets((232, 232, 232), keys=colors2)

    def test_game_keys_restore_persistent_keys_and_resume_uses_effective_profile(self):
        d = self.d
        persistent = {"space": [1, 2, 3], "right_alt": [4, 5, 6]}
        game_colors = {"right_ctrl": [7, 8, 9]}
        self.set_keys(keys=persistent)
        self.packets()
        home = d.handle({"cmd": "kbd_profile_save", "name": "Home"})["id"]
        d.cfg["kbd_profiles"]["2"] = {"name": "Game", "aura": {"mode": "keys", "color": [1, 2, 3],
                                    "keys": game_colors}, "brightness": 1}
        d.handle({"cmd": "game_bind", "match": "game.exe", "profile": "2"})
        d.follow_game("game.exe")
        self.assertEqual(d.cfg["aura"]["keys"], persistent)
        self.assertEqual(d.effective_aura()["keys"], game_colors)
        self.assert_fan_packets((232, 232, 232), keys=game_colors, initialize=False)
        d.handle({"cmd": "set_mode", "mode": hw.TURBO})
        d.tick()
        self.assert_fan_packets((255, 0, 0), keys=game_colors, initialize=False)
        d.tick()
        self.assertEqual(self.packets(), [])
        d.apply_extras()
        self.assert_fan_packets((255, 0, 0), keys=game_colors)
        d.handle({"cmd": "set_fan_led", "value": "off"})
        self.assertEqual(self.packets(), [p.ljust(64, b"\0") for p in aura.direct_packets(game_colors, "strix17")[1:]])
        d.handle({"cmd": "set_fan_led", "value": "mode"})
        self.assert_fan_packets((255, 0, 0), keys=game_colors, initialize=False)
        d.handle({"cmd": "kbd_profile_apply", "id": home})
        # selecting a profile wins over the game: its keys are on the keyboard now
        self.assert_fan_packets((255, 0, 0), keys=persistent, initialize=False)
        d.follow_game(None)
        self.assertEqual(d.effective_aura()["keys"], persistent)
        self.assert_fan_packets((255, 0, 0), keys=persistent, initialize=False)

    def test_partial_keys_autosave_into_selected_profile_and_game_override(self):
        d = self.d
        self.set_keys(keys={"space": [1, 2, 3]})
        key = d.handle({"cmd": "kbd_profile_save", "name": "Home"})["id"]
        d.handle({"cmd": "game_bind", "match": "game.exe", "profile": key})
        d.follow_game("game.exe")
        self.set_keys(keys={"right_alt": [4, 5, 6]})
        expected = {"space": [1, 2, 3], "right_alt": [4, 5, 6]}
        self.assertEqual(d.cfg["kbd_profiles"][key]["aura"]["keys"], expected)
        self.assertEqual(config.Config()["kbd_profiles"][key]["aura"]["keys"], expected)
        self.assertEqual(d.effective_aura()["keys"], expected)
        d.handle({"cmd": "set_kbd", "brightness": 2})
        self.assertEqual(d.cfg["kbd_profiles"][key]["brightness"], 2)
        self.assertEqual(d.effective_brightness(), 2)
        d.apply_extras()
        self.assertEqual(d.effective_aura()["keys"], expected)
        d.follow_game(None)
        self.assertEqual(d.cfg["aura"]["keys"], expected)

    def test_profile_selection_replaces_explicit_game_edit_and_stays_after_the_game(self):
        d = self.d
        self.set_keys(keys={"space": [1, 2, 3]})
        key = d.handle({"cmd": "kbd_profile_save", "name": "Home"})["id"]
        d.cfg["kbd_profiles"]["2"] = {"name": "Other", "aura": {"mode": "keys", "color": [1, 2, 3],
                                    "keys": {"right_ctrl": [7, 8, 9]}}, "brightness": 1}
        d.handle({"cmd": "game_bind", "match": "game.exe", "profile": key})
        d.follow_game("game.exe")
        self.set_keys(keys={"right_alt": [4, 5, 6]})
        edited = copy.deepcopy(d.effective_aura())
        self.packets()
        d.handle({"cmd": "kbd_profile_apply", "id": "2"})
        self.assert_fan_packets((232, 232, 232), keys={"right_ctrl": [7, 8, 9]}, initialize=False)
        self.assertNotEqual(d.effective_aura(), edited)
        self.assertEqual(d.effective_aura()["keys"], {"right_ctrl": [7, 8, 9]})
        d.apply_extras()
        self.assert_fan_packets((232, 232, 232), keys={"right_ctrl": [7, 8, 9]})
        d.follow_game(None)
        self.assertEqual(d.effective_aura()["keys"], {"right_ctrl": [7, 8, 9]})


class TestGameRulesInService(GameDaemon):
    """Any game, Steam app ids and program paths through the service with a fake /proc."""

    def setUp(self):
        super().setUp()
        self.proc = tempfile.TemporaryDirectory()
        self.addCleanup(self.proc.cleanup)
        patcher = patch.object(games, "PROC", self.proc.name)
        patcher.start()
        self.addCleanup(patcher.stop)
        games._env_cache.clear()
        self.addCleanup(games._env_cache.clear)

    def process(self, pid, comm, environ=b""):
        path = os.path.join(self.proc.name, str(pid))
        put(path + "/comm", comm)
        put(path + "/status", f"Name:\t{comm}\nUid:\t1000\t1000\t1000\t1000")
        with open(path + "/cmdline", "wb") as f:
            f.write(comm.encode() + b"\0")
        with open(path + "/environ", "wb") as f:
            f.write(environ)
        return path

    def watch_once(self, d):
        now = [0.0]

        def sleep(seconds):
            now[0] += seconds
            if now[0] > 1:
                raise KeyboardInterrupt()

        with patch.object(games, "scan_bounded", side_effect=games.scan), \
                patch.object(d, "settle_sleep", side_effect=sleep), patch.object(d, "tick"), \
                patch.object(daemon.time, "monotonic", side_effect=lambda: now[0]):
            with self.assertRaises(KeyboardInterrupt):
                d.watch()

    def test_a_rule_for_one_game_wins_over_any_game(self):
        d = self.make(mode=None)
        d.cfg["game_profiles"] = []
        d.handle({"cmd": "game_bind", "match": "@any", "mode": hw.TURBO})
        d.handle({"cmd": "game_bind", "match": "game.exe", "mode": hw.SILENT})
        generic = self.process(20, "launched", b"SteamAppId=730\0")
        specific = self.process(10, "game.exe", b"SteamAppId=570\0")
        self.watch_once(d)
        self.assertEqual(d.game_active["match"], "game.exe")
        self.assertEqual(self.running(), "quiet")
        shutil.rmtree(specific)
        self.watch_once(d)
        self.assertEqual(d.game_active["match"], "@any")
        self.assertEqual(self.running(), "performance")
        shutil.rmtree(generic)
        self.watch_once(d)
        self.assertIsNone(d.game_active)
        self.assertEqual(self.running(), "balanced")

    def test_steam_rule_through_the_service(self):
        d = self.make(mode=None)
        d.cfg["game_profiles"] = []
        d.handle({"cmd": "game_bind", "match": " @steam:730 ", "mode": hw.TURBO})
        self.assertEqual(config.Config()["game_profiles"], [{"match": "@steam:730", "profile": None,
                                                              "mode": hw.TURBO}])
        self.process(10, "wine64-preload", b"STEAM_COMPAT_DATA_PATH=/s/steamapps/compatdata/730\0")
        self.watch_once(d)
        self.assertEqual(d.game_active["match"], "@steam:730")

    def test_bad_rules_are_refused_and_any_can_be_removed(self):
        d = self.make(mode=None)
        before = copy.deepcopy(d.cfg["game_profiles"])
        for match, error in (("@steam:abc", "Invalid Steam app ID"), ("@path:rel/x", "Invalid program path"),
                             ("@what", "Invalid game executable name")):
            for cmd in ("game_bind", "game_unbind"):
                with self.subTest(match=match, cmd=cmd), self.assertRaisesRegex(ValueError, f"^{error}$"):
                    d.handle({"cmd": cmd, "match": match})
        self.assertEqual(d.cfg["game_profiles"], before)
        d.handle({"cmd": "game_bind", "match": "@any", "mode": hw.TURBO})
        d.handle({"cmd": "game_bind", "match": "@path:/opt/Game/bin"})
        self.assertIn("@path:/opt/Game/bin", [b["match"] for b in config.Config()["game_profiles"]])
        d.handle({"cmd": "game_unbind", "match": "@any"})
        self.assertNotIn("@any", [b["match"] for b in config.Config()["game_profiles"]])


class TestClientUpdateMode(unittest.TestCase):
    def test_a_refused_write_is_an_error_for_the_shell(self):
        for reply, code in (({"mode": {}}, 0), ({"mode": {}, "error": "Could not write x"}, 1)):
            err = io.StringIO()
            with patch.object(client, "call", return_value=reply), patch("sys.stderr", err):
                self.assertEqual(client.update_mode(0, {"cpu_temp": 85}), code)
            self.assertEqual("Could not write x" in err.getvalue(), bool(code))


class TestClientGameCommands(unittest.TestCase):
    def test_game_add_list_and_remove(self):
        status = {"game_profiles": [{"match": "@any", "profile": "1", "mode": None}]}
        with patch.object(client, "call", side_effect=lambda cmd, **kw: status if cmd == "status" else {}) as call, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(client.main(["game", "add", "any", "--mode", "2"]), 0)
            self.assertEqual(client.main(["game", "add", "steam:730"]), 0)
            self.assertEqual(client.main(["game", "add", "path:/opt/g/bin", "--mode", "1"]), 0)
            self.assertEqual(client.main(["game", "add", "Game.EXE"]), 0)
            self.assertEqual(client.main(["game", "remove", "any"]), 0)
            self.assertEqual(client.main(["game", "list"]), 0)
        binds = [c for c in call.call_args_list if c.args[0] != "status"]
        self.assertEqual([(c.args[0], c.kwargs) for c in binds], [
            ("game_bind", {"match": "@any", "profile": "1", "mode": 2}),
            ("game_bind", {"match": "@steam:730", "profile": None, "mode": None}),
            ("game_bind", {"match": "@path:/opt/g/bin", "profile": None, "mode": 1}),
            ("game_bind", {"match": "game.exe", "profile": None, "mode": None}),
            ("game_unbind", {"match": "@any"})])
        self.assertIn("game add", client.USAGE)

    def test_bad_game_arguments_print_usage(self):
        with patch.object(client, "call") as call, contextlib.redirect_stderr(io.StringIO()):
            for args in (["game"], ["game", "add"], ["game", "add", "x", "--mode", "fast"],
                         ["game", "add", "x", "--mode"], ["game", "remove"], ["game", "drop", "x"]):
                with self.subTest(args=args):
                    self.assertEqual(client.main(args), 2)
        call.assert_not_called()


class TestDisplayPrefs(unittest.TestCase):
    """boreas/prefs.py: the window's temperature unit and tray choices. Display only: no hardware."""

    def setUp(self):
        from boreas import prefs
        self.p = prefs
        self.addCleanup(prefs.set_temp_unit, "c")

    def test_celsius_to_fahrenheit(self):
        self.assertEqual(self.p.c_to_f(0), 32)
        self.assertEqual(self.p.c_to_f(100), 212)
        self.assertEqual(self.p.c_to_f(67), 153)
        self.assertEqual(self.p.c_to_f(-40), -40)

    def test_unknown_unit_is_celsius(self):
        self.assertEqual(self.p.set_temp_unit("x"), "c")
        self.assertEqual(self.p.set_temp_unit(None), "c")
        self.assertEqual(self.p.set_temp_unit("F"), "f")
        self.assertEqual(self.p.TEMP_UNIT, "f")

    def test_format(self):
        self.p.set_temp_unit("c")
        self.assertEqual(self.p.fmt_temp(67), "67°C")
        self.assertEqual(self.p.fmt_temp(67, suffix=False), "67°")
        self.assertEqual(self.p.temp_number(95), 95)
        self.p.set_temp_unit("f")
        self.assertEqual(self.p.fmt_temp(67), "153°F")
        self.assertEqual(self.p.fmt_temp(67, suffix=False), "153°")
        self.assertEqual(self.p.temp_number(95), 203)
        self.assertEqual(self.p.temp_number(95, "c"), 95)       # an explicit unit wins
        self.assertEqual(self.p.temp_unit_symbol(), "°F")
        self.assertEqual(self.p.temp_unit_symbol("c"), "°C")

    def test_service_message_in_the_shown_unit(self):
        text = "CPU at 91 °C: this mode's 90 °C limit is not being held"
        self.assertEqual(self.p.localize_text(text), text)
        self.p.set_temp_unit("f")
        shown = self.p.localize_text(text)
        self.assertIn("196 °F", shown)
        self.assertIn("194 °F", shown)
        self.assertNotIn("°C", shown)
        self.assertEqual(self.p.localize_text("Hedef 85 °C"), "Hedef 185 °F")
        self.assertEqual(self.p.localize_text("CPU 91 °C'de"), "CPU 196 °F'de")
        self.assertEqual(self.p.localize_text(""), "")

    def test_settings_helpers(self):
        class Fake:
            def __init__(self, **v):
                self.v = v

            def value(self, key, default=None):
                return self.v.get(key, default)
        for raw, expected in (("true", True), (True, True), ("false", False), (False, False), (1, True),
                              ("garbage", True)):
            with self.subTest(raw=raw):
                self.assertIs(self.p.get_bool(Fake(k=raw), "k", True), expected)
        self.assertIs(self.p.get_bool(Fake(), "k", False), False)
        self.assertEqual(self.p.tray_style(Fake(tray_style="dark")), "dark")
        self.assertEqual(self.p.tray_style(Fake(tray_style="purple")), "color")
        self.assertEqual(self.p.tray_style(Fake()), "color")
        self.assertEqual(self.p.get_choice(Fake(k=3), "k", ("a",), "a"), "a")
        self.assertIsNone(self.p.tray_mono("color"))
        self.assertEqual(self.p.tray_mono("light"), "#ffffff")
        self.assertEqual(self.p.tray_mono("dark"), "#1c1c1c")

    def test_heat_band(self):
        self.assertEqual(self.p.heat_band(79), 0)
        self.assertEqual(self.p.heat_band(80), 1)
        self.assertEqual(self.p.heat_band(89), 1)
        self.assertEqual(self.p.heat_band(90), 2)
        self.assertEqual(self.p.heat_band(None), 0)


class TestAmbient(Base):
    """Screen colors: the window sends a few colors (aura_frame), the service only checks and writes them."""

    RED, BLUE = [255, 0, 0], [0, 0, 255]

    def setUp(self):
        super().setUp()
        self.device = R + "/dev/hidraw1"
        open(self.device, "wb").close()
        self.now = [1000.0]
        clock = patch.object(daemon.time, "monotonic", lambda: self.now[0])
        clock.start()
        self.addCleanup(clock.stop)
        self.d = daemon.Daemon(config.Config())

    def packets(self):
        with open(self.device, "rb") as f:
            data = f.read()
        open(self.device, "wb").close()
        return [data[i:i + 64] for i in range(0, len(data), 64)]

    @staticmethod
    def slots(packets):
        """The 178 direct colors of one write (without the initialize packet)."""
        rgb = bytearray()
        for packet in packets:
            if packet[:3] == bytes([0x5D, 0xBC, 0]) and packet[3:9] == bytes(6):
                continue                         # initialize
            count = packet[7] if packet[4] == 1 else 11
            rgb += packet[9:9 + count * 3]
        return [tuple(rgb[i:i + 3]) for i in range(0, 178 * 3, 3)]

    def key(self, slots, name):
        from boreas import keylayout
        return slots[keylayout.LAYOUTS["strix17"]["leds"][name][0]]

    def frame(self, cols, later=1.0):
        self.now[0] += later
        return self.d.handle({"cmd": "aura_frame", "cols": cols})

    def ambient(self, kind="perkey", color=(9, 8, 7)):
        self.d.aura_probed = kind
        self.d.handle({"cmd": "set_aura", "mode": "ambient", "color": list(color)})
        return self.packets()

    def test_offered_on_every_keyboard_and_saved(self):
        for kind in ("perkey", "zones", "single", aura.TUF, None):
            self.assertIn(aura.AMBIENT, aura.modes_for(kind), kind)
        self.assertNotIn(aura.AMBIENT, aura.FOLLOW_MODES)
        self.assertNotIn(aura.AMBIENT, aura.FAN_LED_MODES)   # follow_aura must not repaint it with the fallback
        data = {"aura": {"mode": "ambient", "color": [1, 2, 3]}}
        config.sanitize_aura(data)
        self.assertEqual(data["aura"], {"mode": "ambient", "color": [1, 2, 3]})

    def test_frame_is_refused_while_another_lighting_is_in_use(self):
        self.d.aura_probed = "perkey"
        self.assertEqual(self.frame([self.RED]), {"active": False})      # nothing set yet
        self.d.handle({"cmd": "set_aura", "mode": "static", "color": [1, 2, 3]})
        self.packets()
        self.assertEqual(self.frame([self.RED]), {"active": False})
        self.assertEqual(self.packets(), [])
        status = self.d.status()
        self.assertFalse(status["ambient_active"])
        self.assertIsNone(status["ambient_age"])

    def test_bad_payloads_are_refused(self):
        self.ambient()
        for bad in (None, [], [self.RED] * 33, [[256, 0, 0]], [[-1, 0, 0]], [[True, 0, 0]], [[1.0, 0, 0]],
                    [[1, 2]], [[1, 2, 3, 4]], [255, 0, 0], [[[255, 0, 0]]], "red", {"0": self.RED}):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(ValueError, "^invalid key colors$"):
                    self.frame(bad)
        self.assertEqual(self.packets(), [])
        self.assertEqual(self.frame([self.RED] * 32), {"active": True, "written": True})   # 32 columns is the most

    def test_fallback_color_first_then_columns_on_a_per_key_keyboard(self):
        sent = self.ambient()
        slots = self.slots(sent)
        self.assertEqual(self.key(slots, "esc"), (9, 8, 7))              # the saved color until a frame comes
        self.assertEqual(self.d.cfg["aura"]["mode"], "ambient")
        self.assertEqual(self.frame([self.RED, self.BLUE]), {"active": True, "written": True})
        sent = self.packets()
        self.assertNotEqual(sent[0][:9], bytes([0x5D, 0xBC, 0]) + bytes(6))  # already in direct mode
        self.assertNotIn(bytes([0x5D, 0xB4]), [p[:2] for p in sent])       # never stored in the keyboard
        slots = self.slots(sent)
        for left in ("esc", "grave", "tab", "caps", "shift", "ctrl"):
            self.assertEqual(self.key(slots, left), (255, 0, 0), left)
        for right in ("num_minus", "num_plus", "num_enter", "num_period", "home"):
            self.assertEqual(self.key(slots, right), (0, 0, 255), right)
        self.assertEqual(self.key(slots, "lightbar"), (128, 0, 128))       # the mean
        self.assertEqual(self.key(slots, "fan"), (232, 232, 232))          # the Fan key keeps the mode color
        self.assertEqual(slots[106], (128, 0, 128))                        # unmapped slots: the mean
        status = self.d.status()
        self.assertTrue(status["ambient_active"])
        self.assertEqual(status["ambient_age"], 0)
        self.now[0] += 12
        self.assertEqual(self.d.status()["ambient_age"], 12)

    def test_rate_limit_and_small_changes_write_nothing(self):
        self.ambient()
        self.frame([self.RED, self.BLUE])
        self.assertTrue(self.packets())
        self.assertEqual(self.frame([self.BLUE, self.RED], later=0.05),          # too soon: the window retries
                         {"active": True, "written": False, "retry": 0.03})
        self.assertEqual(self.packets(), [])
        self.assertEqual(self.frame([self.BLUE, self.RED], later=0.03), {"active": True, "written": True})  # the retry is written
        self.assertTrue(self.packets())
        self.frame([self.RED, self.BLUE])
        self.packets()
        self.assertEqual(self.frame([[250, 7, 0], [0, 0, 249]]), {"active": True, "written": True})  # under AURA_FOLLOW_STEP: shown
        self.assertEqual(self.packets(), [])
        self.frame([[247, 0, 0], self.BLUE])                                   # one channel moved 8
        self.assertTrue(self.packets())
        self.frame([self.RED])                                                 # fewer columns: written
        self.assertEqual(self.key(self.slots(self.packets()), "home"), (255, 0, 0))

    def test_fan_key_follows_a_mode_change_with_the_next_frame(self):
        self.ambient()
        self.frame([self.RED])
        self.packets()
        self.d.handle({"cmd": "set_mode", "mode": hw.TURBO})
        self.d.tick()
        self.assertEqual(self.packets(), [])        # follow_aura leaves screen colors alone
        self.frame([self.RED])                       # same colors, new Fan key color
        self.assertEqual(self.key(self.slots(self.packets()), "fan"), (255, 0, 0))

    def test_the_same_colors_are_written_again_after_the_saved_color_was_put_back(self):
        self.ambient()
        self.frame([self.RED])
        self.packets()
        self.assertEqual(self.frame([self.RED]), {"active": True, "written": True})
        self.assertEqual(self.packets(), [])                 # the keepalive of a still screen writes nothing
        self.d.handle({"cmd": "set_aura", "mode": "ambient", "color": [0, 255, 0]})   # a new color
        self.assertEqual(self.key(self.slots(self.packets()), "esc"), (0, 255, 0))
        self.frame([self.RED])                               # the next keepalive brings the screen back
        self.assertEqual(self.key(self.slots(self.packets()), "esc"), (255, 0, 0))

    def test_zone_keyboard_gets_the_mean_color(self):
        sent = self.ambient(kind="zones")
        self.assertEqual([p[:2] for p in sent], [bytes([0x5D, 0xB3]), bytes([0x5D, 0xB5])])
        self.assertEqual(tuple(sent[0][4:7]), (9, 8, 7))
        self.frame([self.RED, self.BLUE])
        sent = self.packets()
        self.assertEqual([p[:2] for p in sent], [bytes([0x5D, 0xB3]), bytes([0x5D, 0xB5])])
        self.assertEqual(tuple(sent[0][4:7]), (128, 0, 128))

    def test_tuf_firmware_path_writes_one_unstored_line_less_often(self):
        shutil.rmtree(R + "/sys/class/hidraw")
        put(R + aura.TUF_RGB, "")
        self.d.aura_probed = None
        self.d.handle({"cmd": "set_aura", "mode": "ambient", "color": [9, 8, 7]})
        self.assertEqual(get(R + aura.TUF_RGB), "0 0 9 8 7 1")
        self.frame([self.RED, self.BLUE])
        self.assertEqual(get(R + aura.TUF_RGB), "0 0 128 0 128 1")
        self.assertEqual(self.frame([self.BLUE], later=0.1),           # within the TUF gap
                         {"active": True, "written": False, "retry": 0.15})
        self.assertEqual(get(R + aura.TUF_RGB), "0 0 128 0 128 1")
        self.frame([self.BLUE], later=0.2)
        self.assertEqual(get(R + aura.TUF_RGB), "0 0 0 0 255 1")

    def test_a_battery_profile_takes_over_and_the_window_is_told_to_stop(self):
        d = self.d
        d.aura_probed = "zones"
        d.cfg["kbd_profiles"] = {"1": {"name": "Saver", "aura": {"mode": "static", "color": [10, 0, 0]},
                                       "brightness": 1}}
        d.cfg["battery_kbd_profile"] = "1"
        d.handle({"cmd": "set_aura", "mode": "ambient", "color": [9, 8, 7]})
        self.assertEqual(self.frame([self.RED]), {"active": True, "written": True})
        put(R + "/sys/class/power_supply/ADP0/online", 0)
        d.tick()
        self.packets()
        self.assertEqual(self.frame([self.BLUE]), {"active": False})
        self.assertEqual(self.packets(), [])
        self.assertFalse(d.status()["ambient_active"])
        put(R + "/sys/class/power_supply/ADP0/online", 1)
        d.tick()
        self.assertTrue(d.status()["ambient_active"])
        self.assertEqual(self.frame([self.BLUE]), {"active": True, "written": True})

    def test_a_game_profile_takes_over(self):
        d = self.d
        d.aura_probed = "zones"
        d.cfg["kbd_profiles"] = {"1": {"name": "Game", "aura": {"mode": "static", "color": [0, 0, 200]},
                                       "brightness": 2}}
        d.handle({"cmd": "set_aura", "mode": "ambient", "color": [9, 8, 7]})
        d.game_active = {"profile": "1"}
        self.assertEqual(self.frame([self.RED]), {"active": False})
        d.game_active = None
        self.assertEqual(self.frame([self.RED]), {"active": True, "written": True})

    def test_key_centers_run_left_to_right(self):
        centers = aura.key_centers("strix17")
        self.assertLess(centers["esc"], centers["f1"])
        self.assertLess(centers["q"], centers["p"])
        self.assertTrue(all(0 < c < 1 for c in centers.values()))
        self.assertAlmostEqual(centers["up"], centers["down"])
        self.assertEqual(aura.mean_color([[0, 0, 0], [255, 255, 255]]), (128, 128, 128))


class TestBootSound(Base):
    PATH = ARM + "/boot_sound/current_value"

    def make(self):
        d = daemon.Daemon(config.Config())
        self.addCleanup(d.key_listener.stop)
        return d

    def test_status_reports_the_attribute_with_its_choices(self):
        a = self.make().status()["attrs"]["boot_sound"]
        self.assertEqual((a["current"], a["choices"], a["default"]), (0, [0, 1], None))

    def test_set_writes_the_value_and_stores_nothing(self):
        d = self.make()
        self.assertEqual(d.handle({"cmd": "set_boot_sound", "value": 1}), {})
        self.assertEqual(get(self.PATH), "1")
        self.assertEqual(d.status()["attrs"]["boot_sound"]["current"], 1)
        d.handle({"cmd": "set_boot_sound", "value": 0})
        self.assertEqual(get(self.PATH), "0")
        self.assertNotIn("boot_sound", config.Config().data)  # the firmware keeps it

    def test_bad_values_are_refused_without_a_write(self):
        d = self.make()
        for bad in (2, -1, True, False, "1", None, 1.0, [1]):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "^Invalid boot sound setting$"):
                d.handle({"cmd": "set_boot_sound", "value": bad})
        self.assertEqual(get(self.PATH), "0")

    def test_a_value_the_firmware_does_not_keep_is_an_error(self):
        d = self.make()
        with patch.object(hw, "write"), \
                self.assertRaisesRegex(OSError, "^The firmware did not accept the boot sound setting$"):
            d.handle({"cmd": "set_boot_sound", "value": 1})

    def test_missing_attribute_hides_it_and_the_command_says_so(self):
        shutil.rmtree(ARM + "/boot_sound")
        d = self.make()
        self.assertNotIn("boot_sound", d.status()["attrs"])
        with self.assertRaisesRegex(ValueError, "^boot_sound is not available on this device$"):
            d.handle({"cmd": "set_boot_sound", "value": 1})

    def test_legacy_asus_nb_wmi_file_is_used_without_armoury(self):
        shutil.rmtree(ARM + "/boot_sound")
        put(R + hw.NB_WMI + "/boot_sound", 0)
        d = self.make()
        self.assertEqual(d.status()["attrs"]["boot_sound"]["current"], 0)
        d.handle({"cmd": "set_boot_sound", "value": 1})
        self.assertEqual(get(R + hw.NB_WMI + "/boot_sound"), "1")

    def test_cli(self):
        with patch.object(client, "call", return_value={}) as call:
            self.assertEqual(client.main(["boot-sound", "on"]), 0)
            call.assert_called_with("set_boot_sound", value=1)
            self.assertEqual(client.main(["boot-sound", "off"]), 0)
            call.assert_called_with("set_boot_sound", value=0)
        with patch.object(client, "call") as call, contextlib.redirect_stderr(io.StringIO()):
            for args in ([], ["1"], ["yes"], ["on", "off"]):
                self.assertEqual(client.main(["boot-sound", *args]), 2)
        call.assert_not_called()


class TestHardwareSwitches(Base):
    def make(self):
        d = daemon.Daemon(config.Config())
        self.addCleanup(d.key_listener.stop)
        return d

    def unplug_camera_interface(self, dev=CAM_DEV, interface="1.0"):
        """What a switched-off port leaves: the device and its video interface are gone from sysfs."""
        name = os.path.basename(dev)
        os.remove(f"{R}/sys/bus/usb/devices/{name}:{interface}")
        os.remove(f"{R}/sys/bus/usb/devices/{name}")
        shutil.rmtree(R + dev)

    def test_camera_ports_finds_the_internal_port_only(self):
        self.assertEqual(hw.camera_ports(), [CAM_PORT])
        self.assertTrue(hw.camera_enabled())

    def test_camera_off_writes_disable_remembers_the_port_and_survives_its_disappearance(self):
        d = self.make()
        d.handle({"cmd": "set_device", "name": "camera", "enabled": False})
        self.assertEqual(get(R + CAM_PORT + "/disable"), "1")
        self.assertEqual(get(R + EXT_PORT + "/disable"), "0")
        c = config.Config()
        self.assertEqual((c["camera_off"], c["camera_ports"]), (True, [CAM_PORT]))
        self.unplug_camera_interface()
        self.assertEqual(hw.camera_ports(), [])
        self.assertIs(d.status()["devices"]["camera"], False)
        # switching off again (a double click, a reapply) is not an error and keeps the port
        d.handle({"cmd": "set_device", "name": "camera", "enabled": False})
        self.assertEqual(config.Config()["camera_ports"], [CAM_PORT])
        d.handle({"cmd": "set_device", "name": "camera", "enabled": True})
        self.assertEqual(get(R + CAM_PORT + "/disable"), "0")
        c = config.Config()
        self.assertEqual((c["camera_off"], c["camera_ports"]), (False, []))

    def test_a_second_camera_already_off_is_kept_in_the_list(self):
        port2 = CAM_PORT.replace("port1", "port2")
        usb_camera(CAM_DEV.replace("3-1", "3-2"), port2, "not used")
        d = self.make()
        d.cfg["camera_ports"] = [port2]
        put(R + port2 + "/disable", 1)
        self.unplug_camera_interface(CAM_DEV.replace("3-1", "3-2"))
        d.handle({"cmd": "set_device", "name": "camera", "enabled": False})
        self.assertEqual(sorted(config.Config()["camera_ports"]), sorted([CAM_PORT, port2]))
        d.handle({"cmd": "set_device", "name": "camera", "enabled": True})
        self.assertEqual((get(R + CAM_PORT + "/disable"), get(R + port2 + "/disable")), ("0", "0"))

    def test_reapply_switches_the_camera_off_again_after_resume(self):
        d = self.make()
        d.handle({"cmd": "set_device", "name": "camera", "enabled": False})
        put(R + CAM_PORT + "/disable", 0)       # the port came back on with the resume
        with patch.object(daemon, "log"):
            d.apply_extras()
        self.assertEqual(get(R + CAM_PORT + "/disable"), "1")
        self.unplug_camera_interface()          # still off at the next resume: no error
        with patch.object(daemon, "log"):
            d.apply_extras()
        self.assertEqual(d.notice, "")
        self.assertEqual(get(R + CAM_PORT + "/disable"), "1")

    def test_camera_left_on_is_not_touched_at_reapply(self):
        d = self.make()
        with patch.object(hw, "set_camera") as set_camera, patch.object(daemon, "log"):
            d.apply_extras()
        set_camera.assert_not_called()
        self.assertEqual(d.notice, "")

    def test_no_camera(self):
        shutil.rmtree(R + "/sys/bus/usb")
        d = self.make()
        self.assertIsNone(d.status()["devices"]["camera"])
        self.assertNotIn("camera", d.status()["key_actions"])
        with self.assertRaisesRegex(ValueError, "^No camera found$"):
            d.handle({"cmd": "set_device", "name": "camera", "enabled": False})
        self.assertFalse(config.Config()["camera_off"])

    def test_stored_camera_ports_are_sanitized(self):
        hostile = ["../../etc/passwd", "/etc/boreas", "sys/devices/x/usb1-port1",
                   "/sys/devices/../../etc/usb1-port1", "/sys/devices/a//usb1-port1", "/sys/devices/a/usb1-port1/x",
                   "/sys/devices/a/usb1-port1\n", 5, None, ["x"], CAM_PORT, CAM_PORT]
        hostile += [f"/sys/devices/p/usb1-port{i}" for i in range(10)]
        with open(os.environ["BOREAS_CONFIG"], "w") as f:
            json.dump({"camera_ports": hostile, "camera_off": "yes", "status_led": 1,
                       "status_led_control": "true"}, f)
        c = config.Config()
        self.assertEqual(c["camera_ports"], [CAM_PORT] + [f"/sys/devices/p/usb1-port{i}" for i in range(7)])
        self.assertEqual((c["camera_off"], c["status_led"], c["status_led_control"]), (False, None, False))
        with open(os.environ["BOREAS_CONFIG"], "w") as f:
            json.dump({"camera_ports": "nope"}, f)
        self.assertEqual(config.Config()["camera_ports"], [])

    def test_a_remembered_port_is_checked_again_before_every_write(self):
        # matches the pattern but is a link that leads elsewhere, or has no disable file
        outside = TMP + "/outside"
        os.makedirs(outside, exist_ok=True)
        put(outside + "/disable", 0)
        link_port = "/sys/devices/pci0000:00/fake/usb9-port1"
        os.makedirs(os.path.dirname(R + link_port), exist_ok=True)
        os.symlink(outside, R + link_port)
        bare = "/sys/devices/pci0000:00/bare/usb8-port1"
        os.makedirs(R + bare)
        d = self.make()
        d.cfg["camera_ports"] = [link_port, bare]
        d.handle({"cmd": "set_device", "name": "camera", "enabled": False})
        self.assertEqual(get(outside + "/disable"), "0")
        self.assertFalse(os.path.exists(R + bare + "/disable"))
        self.assertEqual(config.Config()["camera_ports"], [CAM_PORT])

    def test_touchpad_off_and_on_switches_its_own_nodes_only_and_is_not_stored(self):
        d = self.make()
        self.assertIs(d.status()["devices"]["touchpad"], True)
        d.handle({"cmd": "set_device", "name": "touchpad", "enabled": False})
        inp = R + "/sys/class/input"
        self.assertEqual((get(inp + "/input17/inhibited"), get(inp + "/input16/inhibited"),
                          get(inp + "/input20/inhibited")), ("1", "1", "0"))
        self.assertIs(d.status()["devices"]["touchpad"], False)
        d.handle({"cmd": "set_device", "name": "touchpad", "enabled": True})
        self.assertEqual((get(inp + "/input17/inhibited"), get(inp + "/input16/inhibited")), ("0", "0"))
        stored = json.dumps(config.Config().data)
        self.assertNotIn("touchpad", stored)
        self.assertNotIn("touchscreen", stored)

    def test_a_mouse_of_another_device_is_never_a_companion(self):
        shutil.rmtree(R + "/sys/class/input")
        put(R + "/sys/class/input/input17/name", "Touchpad")   # no device behind it (a plain directory)
        put(R + "/sys/class/input/input17/inhibited", 0)
        put(R + "/sys/class/input/input18/name", "Mouse")
        put(R + "/sys/class/input/input18/inhibited", 0)
        hw.set_input_enabled("touchpad", False)
        self.assertEqual(get(R + "/sys/class/input/input18/inhibited"), "0")

    def test_touchscreen(self):
        d = self.make()
        self.assertIsNone(d.status()["devices"]["touchscreen"])
        with self.assertRaisesRegex(ValueError, "^No touchscreen found$"):
            d.handle({"cmd": "set_device", "name": "touchscreen", "enabled": False})
        input_node(31, "/sys/devices/x/0018:04F3:2C82.0003", "ELAN9008:00 04F3:2C82 Stylus", properties=2)
        input_node(32, "/sys/devices/x/0003:056A:0001.0004", "Wacom Pen", properties=2)
        self.assertIsNone(d.status()["devices"]["touchscreen"])
        input_node(30, "/sys/devices/x/0018:04F3:2C82.0003", "ELAN9008:00 04F3:2C82", properties=2)
        self.assertIs(d.status()["devices"]["touchscreen"], True)
        d.handle({"cmd": "set_device", "name": "touchscreen", "enabled": False})
        self.assertEqual(get(R + "/sys/class/input/input30/inhibited"), "1")
        self.assertEqual(get(R + "/sys/class/input/input31/inhibited"), "0")
        self.assertEqual(get(R + "/sys/class/input/input17/inhibited"), "0")
        self.assertIs(d.status()["devices"]["touchscreen"], False)

    def test_bad_requests(self):
        d = self.make()
        for name in ("Camera", "mouse", "", None, 1, ["camera"]):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "^Invalid device name$"):
                d.handle({"cmd": "set_device", "name": name, "enabled": False})
        for enabled in ("yes", 1, 0, None, "false"):
            with self.subTest(enabled=enabled), self.assertRaisesRegex(ValueError, "^Invalid device setting$"):
                d.handle({"cmd": "set_device", "name": "camera", "enabled": enabled})
        self.assertEqual(get(R + CAM_PORT + "/disable"), "0")

    def test_status_shape(self):
        self.assertEqual(self.make().status()["devices"], {"camera": True, "touchpad": True, "touchscreen": None})

    def test_cli(self):
        with patch.object(client, "call", return_value={}) as call:
            for device in ("camera", "touchpad", "touchscreen"):
                for word, on in (("on", True), ("off", False)):
                    self.assertEqual(client.main([device, word]), 0)
                    call.assert_called_with("set_device", name=device, enabled=on)
        with patch.object(client, "call") as call, contextlib.redirect_stderr(io.StringIO()):
            for args in (["camera"], ["camera", "1"], ["touchpad", "on", "now"], ["mouse", "on"]):
                self.assertEqual(client.main(args), 2)
        call.assert_not_called()


class TestStatusLed(Base):
    DBG = R + hw.DEBUGFS_WMI

    def setUp(self):
        super().setUp()
        self.answer("DSTS(0x600c2) = 0x10007")

    def answer(self, dsts):
        put(self.DBG + "/dsts", dsts)
        put(self.DBG + "/devs", "DEVS(0x600c2, 0x0) = 0x1")

    def make(self, control=True):
        d = daemon.Daemon(config.Config())
        self.addCleanup(d.key_listener.stop)
        d.cfg["status_led_control"] = control
        return d

    def test_presence_bit_and_state(self):
        for text, expected in (("DSTS(0x600c2) = 0x10007", True), ("DSTS(0x600c2) = 0x10000", False),
                               ("DSTS(0x600c2) = 0x7", None), ("DSTS(0x600c2) = 0", None),
                               ("DSTS(0x600c2) = 0xfffffffe", None), ("DSTS(0x600c2) = 0xffffffff", None),
                               ("garbage", None)):
            with self.subTest(text=text):
                self.answer(text)
                self.assertEqual(hw.status_led(), expected)
        with patch.object(hw, "write", side_effect=PermissionError(1, "Operation not permitted")):
            self.assertIsNone(hw.status_led())      # debugfs locked down (kernel lockdown): no row
        shutil.rmtree(self.DBG)
        self.assertIsNone(hw.status_led())

    def test_only_the_whitelisted_device_and_values(self):
        for devid in (0, 0x00120057, 0x000600C3, hw.STATUS_LED_DEVID + 1 << 4):
            with self.subTest(devid=devid), self.assertRaises(ValueError):
                hw.wmi_dsts(devid)
            with self.assertRaises(ValueError):
                hw.wmi_devs(devid, 0)
        with self.assertRaises(ValueError):
            hw.wmi_devs(hw.STATUS_LED_DEVID, 1)

    def test_set_writes_the_device_id_and_parameter_and_reads_back(self):
        real_devs = hw.wmi_devs

        def devs(devid, param):
            result = real_devs(devid, param)
            self.answer(f"DSTS(0x600c2) = {0x10000 | param:#x}")    # what the firmware would report now
            return result
        with patch.object(hw, "wmi_devs", side_effect=devs):
            hw.set_status_led(False)
        self.assertEqual(get(self.DBG + "/dev_id"), "0x000600c2")
        self.assertEqual(get(self.DBG + "/ctrl_param"), "0")
        self.assertIs(hw.status_led(), False)
        with self.assertRaisesRegex(OSError, "^The firmware did not change the status LEDs$"):
            hw.set_status_led(True)                 # the fake firmware ignores this one
        with self.assertRaisesRegex(ValueError, "^Invalid status LED setting$"):
            hw.set_status_led(1)
        self.answer("DSTS(0x600c2) = 0x7")
        with self.assertRaisesRegex(ValueError, "^Status LEDs are not available on this laptop$"):
            hw.set_status_led(True)

    def test_without_the_opt_in_nothing_touches_debugfs(self):
        d = self.make(control=False)
        d.cfg["status_led"] = False
        with patch.object(hw, "_wmi_call") as wmi, patch.object(daemon, "log"):
            self.assertIsNone(d.status()["status_led"])
            self.assertIs(d.status()["status_led_control"], False)
            d.apply_extras()
            with self.assertRaisesRegex(ValueError, "^Status LED control is not enabled$"):
                d.handle({"cmd": "set_status_led", "value": False})
        wmi.assert_not_called()
        self.assertFalse(os.path.exists(self.DBG + "/dev_id"))
        self.assertEqual(config.DEFAULT["status_led_control"], False)
        self.assertIsNone(config.DEFAULT["status_led"])

    def test_command_persists_and_reapply_writes_it_again(self):
        d = self.make()
        with patch.object(hw, "set_status_led") as led:
            d.handle({"cmd": "set_status_led", "value": False})
            led.assert_called_once_with(False)
            self.assertIs(config.Config()["status_led"], False)
            self.assertIs(d.status()["status_led"], False)
            led.reset_mock()
            d.apply_extras()
            led.assert_called_once_with(False)
        for bad in (1, 0, "on", None, [True]):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "^Invalid status LED setting$"):
                d.handle({"cmd": "set_status_led", "value": bad})

    def test_status_reads_the_firmware_once(self):
        d = self.make()
        with patch.object(hw, "status_led", return_value=True) as read:
            for _ in range(3):
                self.assertIs(d.status()["status_led"], True)
        read.assert_called_once()

    def test_opt_in_and_back_restores_the_leds(self):
        d = self.make(control=False)
        d.handle({"cmd": "set_status_led_control", "value": True})
        self.assertTrue(config.Config()["status_led_control"])
        self.assertIs(d.status()["status_led"], True)
        with patch.object(hw, "set_status_led") as led:
            d.handle({"cmd": "set_status_led", "value": False})
            led.reset_mock()
            d.handle({"cmd": "set_status_led_control", "value": False})
            led.assert_called_once_with(True)
        c = config.Config()
        self.assertEqual((c["status_led_control"], c["status_led"]), (False, None))
        self.assertIsNone(d.status()["status_led"])
        for bad in (1, "yes", None):
            with self.assertRaisesRegex(ValueError, "^Invalid status LED setting$"):
                d.handle({"cmd": "set_status_led_control", "value": bad})

    def test_cli(self):
        with patch.object(client, "call", return_value={}) as call:
            for args, expected in ((["enable"], ("set_status_led_control", True)),
                                   (["disable"], ("set_status_led_control", False)),
                                   (["on"], ("set_status_led", True)), (["off"], ("set_status_led", False))):
                self.assertEqual(client.main(["status-led", *args]), 0)
                call.assert_called_with(expected[0], value=expected[1])
        with patch.object(client, "call") as call, contextlib.redirect_stderr(io.StringIO()):
            for args in ([], ["1"], ["on", "off"]):
                self.assertEqual(client.main(["status-led", *args]), 2)
        call.assert_not_called()


class TestBacklight(Base):
    def make(self):
        d = daemon.Daemon(config.Config())
        self.addCleanup(d.key_listener.stop)
        return d

    def test_shape_and_firmware_first(self):
        put(R + "/sys/class/backlight/amdgpu_bl1/type", "raw")
        put(R + "/sys/class/backlight/amdgpu_bl1/brightness", 10)
        put(R + "/sys/class/backlight/amdgpu_bl1/max_brightness", 255)
        self.assertEqual(hw.backlight(), {"name": "nvidia_wmi_ec_backlight", "brightness": 100, "max": 100,
                                          "percent": 100})
        shutil.rmtree(R + BACKLIGHT)
        self.assertEqual(hw.backlight()["name"], "amdgpu_bl1")

    def test_percent_is_written_never_zero_and_bad_values_refused(self):
        d = self.make()
        d.handle({"cmd": "set_backlight", "percent": 50})
        self.assertEqual(get(R + BACKLIGHT + "/brightness"), "50")
        put(R + BACKLIGHT + "/max_brightness", 255)
        d.handle({"cmd": "set_backlight", "percent": 5})
        self.assertEqual(get(R + BACKLIGHT + "/brightness"), "13")
        put(R + BACKLIGHT + "/max_brightness", 3)
        d.handle({"cmd": "set_backlight", "percent": 5})
        self.assertEqual(get(R + BACKLIGHT + "/brightness"), "1")
        for bad in (0, 4, 101, -5, True, "50", None, 50.0):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "^Invalid brightness$"):
                d.handle({"cmd": "set_backlight", "percent": bad})
        self.assertEqual(get(R + BACKLIGHT + "/brightness"), "1")
        self.assertNotIn("backlight", json.dumps(config.Config().data))

    def test_no_backlight(self):
        shutil.rmtree(R + "/sys/class/backlight")
        d = self.make()
        self.assertIsNone(d.status()["backlight"])
        with self.assertRaisesRegex(ValueError, "^No display backlight found$"):
            d.handle({"cmd": "set_backlight", "percent": 50})

    def test_cli(self):
        with patch.object(client, "call", return_value={}) as call:
            self.assertEqual(client.main(["brightness", "40"]), 0)
            call.assert_called_with("set_backlight", percent=40)
        with patch.object(client, "call") as call, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(client.main(["brightness"]), 2)
            self.assertEqual(client.main(["brightness", "half"]), 2)
        call.assert_not_called()


class TestKeyActions(Base):
    def setUp(self):
        super().setUp()
        self.d = daemon.Daemon(config.Config())
        self.addCleanup(self.d.key_listener.stop)
        logger = patch.object(daemon, "log")
        self.log = logger.start()
        self.addCleanup(logger.stop)
        self.now = 100.0
        clock = patch.object(daemon.time, "monotonic", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def press(self, code, kind="nkey", value=1):
        self.now += 1   # past the debounce
        self.d.key_listener.dispatch(kind, struct.pack("llHHi", 0, 0, 1, code, value))

    def events(self):
        return [{k: v for k, v in e.items() if k != "seq"} for e in self.d.key_events]

    def test_code_table_per_device(self):
        seen = []
        listener = keys.Listener(seen.append, lambda: None, lambda m: None, lambda: None)
        for kind, code in (("nkey", 148), ("nkey", 203), ("nkey", 202), ("wmi", 202), ("wmi", 470),
                           ("wmi", 203), ("nkey", 470), ("wmi", 148), ("nkey", 465), ("wmi", 465), ("nkey", 999),
                           ("other", 148)):
            listener.dispatch(kind, struct.pack("llHHi", 0, 0, 1, code, 1))
        for value in (0, 2):
            listener.dispatch("nkey", struct.pack("llHHi", 0, 0, 1, 202, value))
        # 465 on the N-KEY device is Fn+Esc (the Fn lock lane); nothing else unmapped gets through
        self.assertEqual(seen, ["rog", "fan", "aura", "rog", "fan", "aura", "fnesc"])

    def test_config_defaults_choices_and_sanitizing(self):
        self.assertEqual(config.KEY_ACTIONS["rog_key"], config.KEY_ACTIONS["aura_key"])
        self.assertEqual(len(config.KEY_ACTIONS["aura_key"]), 11)
        self.assertEqual(config.KEY_ACTIONS["fan_key"], ("next_mode", "none"))
        self.assertEqual(self.d.cfg["aura_key"], "none")
        for bad in (None, [], {}, True, 4, "bad", "next"):
            self.d.cfg["aura_key"] = bad
            self.d.cfg.save()
            self.assertEqual(config.Config()["aura_key"], "none")
        for value in config.KEY_ACTIONS["aura_key"]:
            for key in ("rog_key", "aura_key"):
                self.d.cfg[key] = value
                self.d.cfg.save()
                self.assertEqual(config.Config()[key], value)

    def test_set_aura_key_command(self):
        for value in config.KEY_ACTIONS["aura_key"]:
            self.d.handle({"cmd": "set_aura_key", "value": value})
            self.assertEqual(config.Config()["aura_key"], value)
            self.assertEqual(self.d.status()["aura_key"], value)
        for bad in ("next", "bad", [], {}, None, True, 1):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "^Invalid value for aura_key$"):
                self.d.handle({"cmd": "set_aura_key", "value": bad})

    def test_aura_key_none_by_default_does_nothing(self):
        self.press(202)
        self.press(203, "wmi")
        self.assertEqual(self.d.key_seq, 0)
        self.assertEqual(self.d.key_last_press, {})

    def test_overdrive_toggles_and_reports(self):
        self.d.cfg["aura_key"] = "overdrive"
        path = ARM + "/panel_overdrive/current_value"
        self.press(202)
        self.assertEqual(get(path), "0")
        self.press(203, "wmi")
        self.assertEqual(get(path), "1")
        self.assertEqual(self.events(), [{"action": "overdrive", "value": 0}, {"action": "overdrive", "value": 1}])
        self.assertEqual(config.Config()["overdrive"], 1)

    def test_overdrive_missing_or_unreadable_does_nothing(self):
        self.d.cfg["rog_key"] = "overdrive"
        put(ARM + "/panel_overdrive/current_value", "")
        self.press(148)
        self.assertEqual(get(ARM + "/panel_overdrive/current_value"), "")
        shutil.rmtree(ARM + "/panel_overdrive")
        self.press(148)
        self.assertEqual(self.d.key_seq, 0)
        self.assertEqual(self.d.notice, "")

    def test_keyboard_brightness_cycles(self):
        self.d.cfg["aura_key"] = "kbd_brightness"
        levels = []
        for _ in range(5):
            self.press(202)
            levels.append(int(get(R + hw.KBD_LED + "/brightness")))
        self.assertEqual(levels, [0, 1, 2, 3, 0])
        self.assertEqual(self.events()[-1], {"action": "kbd_brightness", "value": 0, "max": 3})
        self.assertEqual(config.Config()["kbd_brightness"], 0)
        shutil.rmtree(R + hw.KBD_LED)
        self.press(202)
        self.assertEqual(len(self.events()), 5)

    def next_effects(self, kind, start, count):
        self.d.cfg["aura_key"] = "next_effect"
        self.d.cfg["aura"] = start
        seen = []
        with patch.object(self.d, "aura_kind", return_value=kind), \
                patch.object(aura, "available", return_value=True), patch.object(self.d, "apply_aura"):
            for _ in range(count):
                self.press(202)
                seen.append(self.d.cfg["aura"]["mode"])
        return seen

    def test_next_effect_cycles_the_effects_only(self):
        start = {"mode": "static", "color": [1, 2, 3], "color2": None, "speed": "fast"}
        seen = self.next_effects("perkey", start, 13)
        self.assertEqual(seen, ["breathe", "cycle", "rainbow", "star", "rain", "highlight", "laser", "ripple",
                                "strobe", "comet", "flash", "static", "breathe"])
        self.assertEqual((self.d.cfg["aura"]["color"], self.d.cfg["aura"]["speed"]), ([1, 2, 3], "fast"))
        self.assertEqual(self.events()[-1], {"action": "next_effect", "value": "breathe"})

    def test_next_effect_from_keys_none_and_other_kinds(self):
        keys_mode = {"mode": "keys", "color": [1, 2, 3], "keys": {}}
        self.assertEqual(self.next_effects("perkey", keys_mode, 1), ["static"])
        self.d.key_events.clear()
        self.assertEqual(self.next_effects("single", None, 5), ["static", "breathe", "cycle", "strobe", "static"])
        self.assertEqual(self.next_effects(aura.TUF, {"mode": "heatmap", "color": [0, 0, 0]}, 2),
                         ["static", "breathe"])

    def test_next_effect_without_a_keyboard_does_nothing(self):
        self.d.cfg["aura_key"] = "next_effect"
        with patch.object(aura, "available", return_value=False), patch.object(self.d, "apply_aura") as apply:
            self.press(202)
        apply.assert_not_called()
        self.assertEqual(self.d.key_seq, 0)

    def test_session_actions_only_send_an_event(self):
        for action in ("mic_mute", "speaker_mute", "refresh_rate"):
            self.d.cfg["rog_key"] = action
            with patch.object(hw, "write") as write:
                self.press(148)
            write.assert_not_called()
        self.assertEqual([e["action"] for e in self.events()], ["mic_mute", "speaker_mute", "refresh_rate"])
        self.assertEqual(self.d.open_counter, 0)

    def test_camera_and_touchpad_use_the_switches(self):
        self.d.cfg["aura_key"] = "camera"
        self.press(202)
        self.assertEqual(get(R + CAM_PORT + "/disable"), "1")
        self.assertTrue(config.Config()["camera_off"])
        self.d.cfg["aura_key"] = "touchpad"
        self.press(202)
        self.assertEqual(get(R + "/sys/class/input/input17/inhibited"), "1")
        self.press(202)
        self.assertEqual(get(R + "/sys/class/input/input17/inhibited"), "0")
        self.assertEqual(self.events(), [{"action": "camera", "value": False}, {"action": "touchpad", "value": False},
                                         {"action": "touchpad", "value": True}])

    def test_a_failing_action_is_a_notice_not_an_exception(self):
        self.d.cfg["rog_key"] = "kbd_brightness"
        with patch.object(hw, "write", side_effect=OSError("EIO")):
            self.press(148)
        self.assertIn("Could not apply kbd_brightness", self.d.notice)
        self.assertEqual(self.d.key_seq, 0)

    def test_debounce_and_a_key_without_a_setting(self):
        self.d.cfg["rog_key"] = "mic_mute"
        self.press(148)
        self.d.key_listener.dispatch("nkey", struct.pack("llHHi", 0, 0, 1, 148, 1))  # same instant
        self.assertEqual(self.d.key_seq, 1)
        self.d.key_pressed("fnesc")                   # no fnesc_key setting: ignored
        self.assertEqual(self.d.key_seq, 1)

    def test_fan_key_next_mode_keeps_the_delayed_path(self):
        self.press(203)
        self.assertEqual(len(self.d.fan_presses), 1)
        self.assertEqual(self.d.key_seq, 0)

    def test_wait_key_events(self):
        self.assertEqual(self.d.wait_key(0, 0), {"open": 0})
        self.assertEqual(self.d.wait_key(0, 0, 0), {"open": 0, "seq": 0, "events": []})
        self.d.emit_key_event("mic_mute")
        self.d.emit_key_event("overdrive", value=1)
        self.assertEqual(self.d.handle({"cmd": "wait_key", "since": 0, "since_seq": 1, "timeout": 0}),
                         {"open": 0, "seq": 2, "events": [{"seq": 2, "action": "overdrive", "value": 1}]})
        for _ in range(20):
            self.d.emit_key_event("mic_mute")
        reply = self.d.wait_key(0, 0, 0)
        self.assertEqual(len(reply["events"]), daemon.KEY_EVENTS_KEPT)
        self.assertEqual(reply["events"][0]["seq"], 22 - daemon.KEY_EVENTS_KEPT + 1)
        # a client that holds a newer number (the service restarted) gets an answer at once
        with patch.object(self.d.key_condition, "wait") as wait:
            self.assertEqual(self.d.wait_key(0, 25, 99)["seq"], 22)
        wait.assert_not_called()
        for bad in (-1, "x", True, 1.5):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.d.handle({"cmd": "wait_key", "since": 0, "since_seq": bad, "timeout": 0})

    def test_wait_key_wakes_on_a_new_event(self):
        result = []
        waiting = threading.Event()
        real_wait = self.d.key_condition.wait

        def wait(timeout=None):
            waiting.set()
            return real_wait(timeout)
        with patch.object(self.d.key_condition, "wait", side_effect=wait):
            thread = threading.Thread(target=lambda: result.append(self.d.wait_key(0, 2, 0)))
            thread.start()
            self.assertTrue(waiting.wait(1))
            self.d.cfg["rog_key"] = "speaker_mute"
            self.press(148)
            thread.join(1)
        self.assertEqual(result, [{"open": 0, "seq": 1, "events": [{"seq": 1, "action": "speaker_mute"}]}])

    def test_status_lists_the_service_actions_available(self):
        with patch.object(aura, "available", return_value=True):
            actions = self.d.status()["key_actions"]
        self.assertEqual(set(actions), {"open", "next_mode", "none", "overdrive", "kbd_brightness",
                                        "next_effect", "camera", "touchpad"})
        shutil.rmtree(ARM + "/panel_overdrive")
        shutil.rmtree(R + hw.KBD_LED)
        shutil.rmtree(R + "/sys/class/input")
        with patch.object(aura, "available", return_value=False):
            actions = self.d.status()["key_actions"]
        self.assertEqual(set(actions), {"open", "next_mode", "none", "camera"})

    def test_cli_key_command(self):
        with patch.object(client, "call", return_value={}) as call:
            for which in ("rog", "aura"):
                for word in ("open", "next", "none", "mic-mute", "speaker-mute", "camera", "touchpad", "overdrive",
                             "refresh-rate", "kbd-brightness", "next-effect"):
                    self.assertEqual(client.main(["key", which, word]), 0)
                    call.assert_called_with(f"set_{which}_key", value=keys_actions_cli(word))
            self.assertEqual(client.main(["key", "fan", "next"]), 0)
            call.assert_called_with("set_fan_key", value="next_mode")
        with patch.object(client, "call") as call, contextlib.redirect_stderr(io.StringIO()):
            for args in ([], ["rog"], ["rog", "next_mode"], ["fan", "mic-mute"], ["fnesc", "open"],
                         ["aura", "bad"], ["aura", "none", "x"]):
                self.assertEqual(client.main(["key", *args]), 2)
        call.assert_not_called()


def keys_actions_cli(word):
    return "next_mode" if word == "next" else word.replace("-", "_")


# ---- system information, diagnostics, BIOS list, system files, update channel ------------------

import subprocess as subprocess_mod  # noqa: E402

PCI_IDS_FIXTURE = ("# pci.ids\n"
                   "1002  Advanced Micro Devices, Inc. [AMD/ATI]\n"
                   "\t164e  Raphael\n"
                   "10de  NVIDIA Corporation\n"
                   "\t28e0  AD107M [GeForce RTX 4060 Max-Q / Mobile]\n"
                   "\t\t1043 1234  a subsystem line\n"
                   "C 03  Display controller\n"
                   "\t00  VGA compatible controller\n")


def sysinfo_tree():
    """What /sys, /proc and /etc show on a G713PV, plus a mouse battery and a serial number."""
    dmi = R + "/sys/class/dmi/id"
    for name, value in (("board_name", "G713PV"), ("sys_vendor", "ASUSTeK COMPUTER INC."),
                        ("bios_version", "G713PV.336"), ("bios_date", "10/01/2025"),
                        ("product_serial", "SERIAL-XYZ-123"), ("product_uuid", "11111111-2222-3333-4444-555555555555")):
        put(f"{dmi}/{name}", value)
    put(R + "/proc/sys/kernel/osrelease", "6.18.67-1-cachyos-lts")
    put(R + "/etc/os-release", 'NAME="CachyOS Linux"\nPRETTY_NAME="CachyOS"\nID=cachyos\n')
    cpu = ""
    for n, (phys, core) in enumerate(((0, 0), (0, 1), (0, 0), (0, 1))):
        cpu += (f"processor\t: {n}\nvendor_id\t: AuthenticAMD\nmodel name\t: AMD Ryzen 9 7845HX with Radeon Graphics\n"
                f"physical id\t: {phys}\ncore id\t\t: {core}\ncpu cores\t: 2\n\n")
    put(R + "/proc/cpuinfo", cpu)
    put(R + "/proc/meminfo", "MemTotal:       32000000 kB\nMemFree:  100 kB\nMemAvailable:   12000000 kB\n"
        "SwapTotal:       8388608 kB\nSwapFree:        4194304 kB\n")
    freq = R + "/sys/devices/system/cpu/cpu0/cpufreq"
    put(freq + "/cpuinfo_min_freq", 400000)
    put(freq + "/cpuinfo_max_freq", 5200000)
    put(freq + "/scaling_governor", "powersave")
    put(freq + "/energy_performance_preference", "balance_performance")
    # card0 the dGPU, card1 the iGPU, card1-eDP-1 a connector
    for card, dev, vendor, device, driver in (("card0", DGPU, "0x10de", "0x28e0", "nvidia"),
                                              ("card1", IGPU, "0x1002", "0x164e", "amdgpu")):
        put(R + dev + "/device", device)
        put(R + dev + "/power/runtime_status", "suspended" if driver == "nvidia" else "active")
        os.makedirs(R + f"/sys/bus/pci/drivers/{driver}", exist_ok=True)
        if not os.path.islink(R + dev + "/driver"):
            os.symlink(R + f"/sys/bus/pci/drivers/{driver}", R + dev + "/driver")
        os.makedirs(R + "/sys/class/drm/" + card, exist_ok=True)
        os.symlink(R + dev, R + f"/sys/class/drm/{card}/device")
    os.makedirs(R + "/sys/class/drm/card1-eDP-1", exist_ok=True)
    put(R + "/sys/module/nvidia/version", "620.85.02")
    put(R + "/usr/share/hwdata/pci.ids", PCI_IDS_FIXTURE)
    put(R + "/sys/block/nvme0n1/size", 2000409264)
    put(R + "/sys/block/nvme0n1/device/model", "WD PC SN560")
    put(R + "/sys/block/nvme0n1/queue/rotational", 0)
    put(R + "/sys/block/loop0/size", 100)
    # wlan0 is a real device, lxdbr0 and tailscale0 are virtual (no device link)
    os.makedirs(R + "/sys/bus/pci/drivers/mt7921e", exist_ok=True)
    put(R + "/sys/class/net/wlan0/operstate", "up")
    os.makedirs(R + "/sys/class/net/wlan0/wireless", exist_ok=True)
    put(R + "/sys/devices/pci0000:00/0000:04:00.0/vendor", "0x14c3")
    os.symlink(R + "/sys/devices/pci0000:00/0000:04:00.0", R + "/sys/class/net/wlan0/device")
    os.symlink(R + "/sys/bus/pci/drivers/mt7921e", R + "/sys/devices/pci0000:00/0000:04:00.0/driver")
    put(R + "/sys/class/net/wlan0/address", "aa:bb:cc:dd:ee:ff")
    for virtual in ("lo", "lxdbr0", "tailscale0"):
        put(R + f"/sys/class/net/{virtual}/operstate", "unknown")
    put(R + "/proc/asound/cards", " 0 [Generic        ]: HDA-Intel - HD-Audio Generic\n"
        "                      HD-Audio Generic at 0xdc1c8000 irq 101\n")
    bat = R + "/sys/class/power_supply/BAT0"
    put(bat + "/voltage_now", 16750000)
    put(bat + "/manufacturer", "AS3GWAF3KC")
    put(bat + "/model_name", "GA50358")
    put(bat + "/technology", "Li-ion")
    mouse = R + "/sys/class/power_supply/hidpp_battery_1"
    put(mouse + "/type", "Battery")
    put(mouse + "/scope", "Device")
    put(mouse + "/model_name", "MX Master 3")


class TestSysinfo(Base):
    def setUp(self):
        super().setUp()
        from boreas import sysinfo
        self.si = sysinfo
        sysinfo_tree()
        patcher = patch.object(sysinfo, "_pci_names", None)
        patcher.start()
        self.addCleanup(patcher.stop)
        env = patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "KDE", "XDG_SESSION_TYPE": "wayland"})
        env.start()
        self.addCleanup(env.stop)

    def rows(self, sections, key):
        return dict(next(s for s in sections if s["id"] == key)["rows"])

    def test_sections_in_order_and_values(self):
        with patch("subprocess.run", side_effect=AssertionError("no programs: lspci or nvidia-smi")) as run:
            sections = self.si.collect()
        run.assert_not_called()
        self.assertEqual([s["id"] for s in sections],
                         ["system", "cpu", "memory", "graphics", "storage", "network", "audio", "battery", "boreas"])
        text = self.si.to_text(sections)
        self.assertIn("Model: ROG Strix G713PV_G713PV", text)
        self.assertIn("BIOS: G713PV.336 (10/01/2025)", text)
        self.assertIn("Kernel: 6.18.67-1-cachyos-lts", text)
        self.assertIn("Distribution: CachyOS", text)
        self.assertIn("Desktop: KDE", text)
        cpu = self.rows(sections, "cpu")
        self.assertEqual((cpu["Cores"], cpu["Threads"]), ("2", "4"))
        self.assertEqual(cpu["Frequency"], "0.40-5.20 GHz")
        self.assertEqual(cpu["Governor"], "powersave (balance_performance)")
        mem = self.rows(sections, "memory")
        self.assertEqual((mem["Total"], mem["Available"]), ("30.5 GiB", "11.4 GiB"))
        self.assertEqual(mem["Swap"], "4.0 GiB / 8.0 GiB")
        graphics = next(s for s in sections if s["id"] == "graphics")["rows"]
        self.assertIn(("Model", "NVIDIA Corporation AD107M [GeForce RTX 4060 Max-Q / Mobile]"), graphics)
        self.assertIn(("Driver", "nvidia 620.85.02"), graphics)
        self.assertIn(("Model", "Advanced Micro Devices, Inc. [AMD/ATI] Raphael"), graphics)
        self.assertIn(("Power", "suspended"), graphics)
        self.assertEqual(len([r for r in graphics if r[0] == "Model"]), 2)  # the connector is no card
        self.assertEqual(self.rows(sections, "storage"), {"nvme0n1": "WD PC SN560 · 1.02 TB · NVMe SSD"})
        self.assertEqual(self.rows(sections, "network"), {"wlan0": "Wi-Fi · mt7921e · up"})
        self.assertEqual(self.rows(sections, "audio"), {"Generic": "HDA-Intel - HD-Audio Generic"})
        bat = self.rows(sections, "battery")
        self.assertEqual(bat["Voltage"], "16.75 V")
        self.assertEqual((bat["Manufacturer"], bat["Model"], bat["Technology"]), ("AS3GWAF3KC", "GA50358", "Li-ion"))
        self.assertEqual(bat["Health"], "83% (50.0 / 60.0 Wh)")

    def test_no_serials_ids_or_addresses(self):
        text = self.si.to_text(self.si.collect())
        for secret in ("SERIAL-XYZ-123", "11111111-2222", "aa:bb:cc:dd:ee:ff", "lxdbr0", "tailscale0", "lo:"):
            self.assertNotIn(secret, text)

    def test_mouse_battery_is_not_the_laptop_battery(self):
        shutil.rmtree(R + "/sys/class/power_supply/BAT0")
        self.assertIsNone(self.si.battery_dir())
        text = self.si.to_text(self.si.collect())
        self.assertNotIn("MX Master", text)
        self.assertNotIn("== Battery ==", text)

    def test_missing_files_drop_rows(self):
        shutil.rmtree(R + "/sys/class/dmi")
        os.remove(R + "/proc/meminfo")
        shutil.rmtree(R + "/sys/class/drm")
        sections = self.si.collect()
        self.assertNotIn("BIOS", self.rows(sections, "system"))
        self.assertEqual(self.rows(sections, "memory"), {})
        self.assertEqual(self.rows(sections, "graphics"), {})
        self.assertIn("Kernel", self.rows(sections, "system"))

    def test_a_failing_reader_drops_only_its_section(self):
        with patch.dict(self.si.COLLECTORS, cpu=Mock(side_effect=OSError("boom"))):
            sections = self.si.collect()
        self.assertEqual(self.rows(sections, "cpu"), {})
        self.assertIn("Kernel", self.rows(sections, "system"))
        with patch.object(hw, "read", side_effect=OSError("all reads fail")):
            sections = self.si.collect()
        self.assertEqual(len(sections), 9)

    def test_pci_ids(self):
        table = self.si.parse_pci_ids(PCI_IDS_FIXTURE)
        self.assertEqual(self.si.pci_name("0x10de", "0x28e0", table),
                         "NVIDIA Corporation AD107M [GeForce RTX 4060 Max-Q / Mobile]")
        self.assertEqual(self.si.pci_name("10DE", "28E0", table),
                         "NVIDIA Corporation AD107M [GeForce RTX 4060 Max-Q / Mobile]")
        self.assertEqual(self.si.pci_name("0x10de", "0x1234", table), "10de:1234")
        self.assertEqual(self.si.pci_name("0x10de", "0x28e0", {}), "10de:28e0")
        self.assertIsNone(self.si.pci_name("bad", "0x28e0", table))
        self.assertNotIn(("03", None), table)  # the class section is not read as vendors
        os.remove(R + "/usr/share/hwdata/pci.ids")
        put(R + "/usr/share/misc/pci.ids", PCI_IDS_FIXTURE)   # the other place
        self.si._pci_names = None
        self.assertIn("AD107M", self.si.pci_name("0x10de", "0x28e0"))

    def test_boreas_section_from_status(self):
        d = daemon.Daemon(config.Config())
        status = d.status()
        rows = self.rows(self.si.collect(status), "boreas")
        from boreas import __version__
        self.assertEqual(rows["Boreas version"], __version__)
        self.assertEqual(rows["Service version"], __version__)
        self.assertEqual(rows["Installed as"], "install.sh")
        self.assertNotIn("True", rows["Keyboard lighting"])
        self.assertEqual(rows["Mode"], status["modes"][[m["id"] for m in status["modes"]].index(status["mode"])]["name"])
        self.assertNotIn("Service version", self.rows(self.si.collect(None), "boreas"))

    def test_status_version(self):
        from boreas import __version__
        self.assertEqual(daemon.Daemon(config.Config()).status()["version"], __version__)


class TestScrub(unittest.TestCase):
    def setUp(self):
        from boreas import sysinfo
        self.si = sysinfo

    def test_user_home_and_host(self):
        text = ("Ara 12 19:44:34 Nazarick systemd[1]: Started\n/home/ainz/.config/boreas user ainz, trainz stays, "
                "NAZARICK.local\n")
        out = self.si.scrub(text, home="/home/ainz", user="ainz", host="Nazarick")
        self.assertNotIn("Nazarick", out)
        self.assertNotIn("NAZARICK", out)
        self.assertIn("<host> systemd[1]", out)
        self.assertIn("~/.config/boreas", out)
        self.assertIn("user <user>,", out)
        self.assertIn("trainz stays", out)
        self.assertIn("19:44:34", out)

    def test_ids(self):
        text = ("root=UUID=6868a9f0-1111-4222-8333-944455556666 mac 0a:1b:2c:3d:4e:5f ip 192.168.1.20 "
                "lo 127.0.0.1 v6 fe80::1c2b:3a4d:5e6f:7a8b ::1 pci 0000:01:00.0 time 19:44:34 "
                "serial: ABC123 machine 0123456789abcdef0123456789abcdef")
        out = self.si.scrub_ids(text, host="", machine_id="0123456789abcdef0123456789abcdef")
        for gone in ("6868a9f0", "0a:1b:2c", "192.168.1.20", "fe80::", "ABC123", "0123456789abcdef"):
            self.assertNotIn(gone, out)
        for kept in ("127.0.0.1", "::1", "0000:01:00.0", "19:44:34", "<uuid>", "<mac>", "<ip>", "<serial>",
                     "<machine-id>"):
            self.assertIn(kept, out)

    def test_mac_based_interface_names(self):
        text = ("enx00e04c680123: Ethernet · r8152 · up\nwlx7cdd90a1b2c3: Wi-Fi\n"
                "[3.1] r8152 4-1:1.0 enx00e04c680123: renamed from eth0\nusb0enx00e04c680123x\n"
                "enp3s0: Ethernet\nwlan0: Wi-Fi\nwlp4s0f0: Wi-Fi\n")
        out = self.si.scrub_ids(text, host="", machine_id="")
        for gone in ("00e04c680123", "7cdd90a1b2c3"):
            self.assertNotIn(gone, out)
        for kept in ("enx<mac>: Ethernet", "wlx<mac>: Wi-Fi", "enx<mac>: renamed from eth0", "enp3s0", "wlan0",
                     "wlp4s0f0"):
            self.assertIn(kept, out)

    def test_common_words_are_not_names(self):
        out = self.si.scrub("boreas root linux", home="/root", user="root", host="boreas")
        self.assertEqual(out, "boreas root linux")


class TestScrubPublicNames(Base):
    """A host named after the distribution or the model is no secret: the dump keeps those names."""

    def setUp(self):
        super().setUp()
        from boreas import sysinfo
        self.si = sysinfo
        sysinfo_tree()

    def test_distribution_and_model_names_survive(self):
        put(R + "/etc/os-release", 'NAME="Fedora Linux"\nPRETTY_NAME="Fedora Linux 41"\nID=fedora\n')
        put(R + "/sys/class/dmi/id/product_name", "ROG Zephyrus G14 GA402XV")
        text = "Distribution: Fedora Linux 41\nModel: ROG Zephyrus G14 GA402XV\n"
        self.assertEqual(self.si.scrub_ids(text, host="fedora", machine_id=""), text)
        self.assertEqual(self.si.scrub_ids(text, host="zephyrus", machine_id=""), text)
        out = self.si.scrub_ids("Started on Nazarick\n", host="Nazarick", machine_id="")
        self.assertEqual(out, "Started on <host>\n")

    def test_code_and_versions_are_not_addresses(self):
        text = "std::vector<int> crashed, fwupd 1.0.30.0, net 192.168.1.0, ip 192.168.1.20 fe80::1c2b:3a4d:5e6f:7a8b"
        out = self.si.scrub_ids(text, host="", machine_id="")
        for kept in ("std::vector<int>", "1.0.30.0", "192.168.1.0"):
            self.assertIn(kept, out)
        for gone in ("192.168.1.20", "fe80::"):
            self.assertNotIn(gone, out)


class TestDiagnostics(Base):
    def setUp(self):
        super().setUp()
        from boreas import diagnostics
        self.dg = diagnostics
        sysinfo_tree()
        put(R + "/proc/cmdline", "BOOT_IMAGE=/vmlinuz root=UUID=6868a9f0-1111-4222-8333-944455556666 rw "
            "resume=PARTUUID=abcd quiet")
        put(R + "/proc/modules", "asus_nb_wmi 1 0 - Live 0x0\nasus_armoury 1 0 - Live 0x0\n"
            "boreas_smu 1 0 - Live 0x0\next4 1 0 - Live 0x0\n")
        self.journal = ("2026-12-12T19:44:34+0300 Nazarick boreasd[17334]: one-time full charge started\n"
                        "mac 0a:1b:2c:3d:4e:5f ip 10.0.0.7 id 6868a9f0-1111-4222-8333-944455556666\n")

    def fake_run(self, journal=None, fail=None):
        calls = []

        def run(args, **kw):
            calls.append(list(args))
            if fail and args[0] == fail:
                raise subprocess_mod.TimeoutExpired(args, kw.get("timeout", 1))
            if args[0] == "journalctl":
                out = self.journal if journal is None else journal
            elif args[0] == "dmesg":
                out = "[Sat Dec 12] asus_wmi: Nazarick fan\n[Sat Dec 12] usb 1-1: Serial Number: XYZ999\nunrelated\n"
            elif args[0] == "systemctl":
                out = "\n".join("enabled" if args[1] == "is-enabled" else "active" for _ in args[2:]) + "\n"
            else:
                raise AssertionError(f"unexpected program {args}")
            return subprocess_mod.CompletedProcess(args, 0, out, "")
        return patch.object(self.dg.subprocess, "run", side_effect=run), calls

    def build(self, **kw):
        d = daemon.Daemon(config.Config())
        d.cfg["game_profiles"] = [{"match": "Cyberpunk2077.exe", "profile": None, "mode": None}]
        d.cfg.save()
        patcher, calls = self.fake_run(**kw)
        with patcher, patch.object(self.dg.sysinfo.socket, "gethostname", return_value="Nazarick"):
            text = self.dg.build(d.status())
        return text, calls

    def test_headers_in_order_and_scrubbed(self):
        text, calls = self.build()
        heads = [line for line in text.splitlines() if line.startswith("== ")]
        self.assertEqual(heads, ["== Boreas ==", "== Machine ==", "== Service status ==", "== Config ==",
                                 "== asus-armoury attributes ==", "== Platform ==", "== hwmon ==",
                                 "== Kernel modules ==", "== Kernel command line ==", "== Services ==",
                                 "== GPU power ==", "== Service log ==", "== Kernel log =="])
        for gone in ("Nazarick", "6868a9f0", "0a:1b:2c", "10.0.0.7", "Cyberpunk2077", "XYZ999", "SERIAL-XYZ",
                     "abcd quiet"):
            self.assertNotIn(gone, text)
        self.assertIn("root=<hidden>", text)
        self.assertIn("one-time full charge started", text)
        self.assertIn("boreas_smu", text)
        self.assertNotIn("ext4", text)
        self.assertNotIn("unrelated", text)
        self.assertIn("ppt_pl1_spl: 55 (min 30, max 130)", text)
        self.assertTrue(all(c[0] in ("journalctl", "dmesg", "systemctl") for c in calls))
        self.assertFalse(any("nvidia-smi" in c or "lspci" in c for c in calls))

    def test_game_names_leave_the_service_log(self):
        journal = ("2026-12-12T19:44:34+0300 Nazarick boreasd[1]: game: Cyberpunk2077.exe (keyboard profile 2, mode 1)\n"
                   "2026-12-12T19:50:00+0300 Nazarick boreasd[1]: game: ended, restored persistent settings\n"
                   "2026-12-12T19:51:00+0300 Nazarick boreasd[1]: game: hl2_linux (keyboard profile 1, mode 0)\n"
                   "2026-12-12T19:52:00+0300 Nazarick boreasd[1]: note about cyberpunk2077.exe\n")
        text, _calls = self.build(journal=journal)
        log = text.split("== Service log ==", 1)[1]
        for gone in ("Cyberpunk2077", "cyberpunk2077", "hl2_linux"):
            self.assertNotIn(gone, text)
        self.assertIn("game: <game> (keyboard profile 2, mode 1)", log)
        self.assertIn("game: <game> (keyboard profile 1, mode 0)", log)
        self.assertIn("game: ended, restored persistent settings", log)
        self.assertIn("note about <game>", log)
        self.assertEqual(self.dg.redact_journal("x game: Some Game\n", names=[]), "x game: <game>\n")

    def test_the_service_does_not_keep_the_pci_table(self):
        self.build()
        self.assertIsNone(self.dg.sysinfo._pci_names)

    def test_status_dump_hides_names(self):
        status = {"game_profiles": [{"match": "hl2.exe"}], "game_active": {"match": "hl2.exe"},
                  "kbd_profiles": [{"id": "1", "name": "Half Life"}],
                  "gpu": {"mode": "standard", "engine": {"users": ["steam(7248)"], "policy": "x",
                                                         "deep": {"processes": ["ChatGPT(1)"]}}}}
        out = json.dumps(self.dg.redact_status(status))
        for gone in ("hl2", "Half Life", "steam", "ChatGPT"):
            self.assertNotIn(gone, out)
        self.assertEqual(status["game_profiles"], [{"match": "hl2.exe"}])  # the original is untouched

    def test_cap_and_failed_block(self):
        text, _calls = self.build(journal="x" * 1_000_000)
        self.assertLessEqual(len(text), self.dg.MAX_TEXT)
        self.assertTrue(text.endswith(self.dg.TRUNCATED))
        text, _calls = self.build(fail="journalctl")
        self.assertIn("== Service log ==\n(failed: timed out after 8 s)", text)
        self.assertIn("== Kernel log ==", text)
        self.assertIn("== Services ==\nboreasd.service: enabled, active", text)

    def test_issue_text_fits_an_issue(self):
        long = "y" * 200_000
        self.assertLessEqual(len(self.dg.for_issue(long)), self.dg.ISSUE_LIMIT)
        self.assertIn("Save", self.dg.for_issue(long))
        self.assertEqual(self.dg.for_issue("short"), "short")

    def test_local_fallback(self):
        text = self.dg.build_local()
        self.assertTrue(text.startswith(self.dg.SERVICE_DOWN))
        self.assertIn("== Machine ==", text)
        self.assertNotIn("== Service log ==", text)

    def test_handle_runs_outside_the_lock(self):
        d = daemon.Daemon(config.Config())
        held = []

        def build(status, journal=True):
            result = []
            def probe():
                got = d.lock.acquire(blocking=False)  # RLock.locked() is 3.14 only
                result.append(got)
                if got:
                    d.lock.release()
            t = threading.Thread(target=probe)
            t.start()
            t.join()
            held.append((not result[0], journal))
            return "TEXT"
        with patch.object(self.dg, "build", build):
            self.assertEqual(d.handle({"cmd": "diagnostics"}), {"text": "TEXT"})
            d.handle({"cmd": "diagnostics", "journal": False, "path": "/etc/shadow"})
            d.handle({"cmd": "diagnostics", "journal": "no"})
        self.assertEqual(held, [(False, True), (False, False), (False, True)])


class TestInfoClient(Base):
    def run_client(self, argv, call=None):
        import io
        out, err = io.StringIO(), io.StringIO()
        target = patch.object(client, "call", call) if call else contextlib.nullcontext()
        with target, contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = client.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_sysinfo_without_the_service(self):
        sysinfo_tree()
        rc, out, _err = self.run_client(["sysinfo"])
        self.assertEqual(rc, 0)
        self.assertIn("== System ==", out)
        self.assertIn("Model: ROG Strix G713PV_G713PV", out)
        self.assertNotIn("Service version", out)

    def test_diagnostics(self):
        seen = []

        def call(cmd, timeout=30, **kw):
            seen.append((cmd, timeout, kw))
            return {"text": "== Boreas ==\nhome " + os.path.expanduser("~") + "/x\n"}
        rc, out, _err = self.run_client(["diagnostics", "--no-journal"], call)
        self.assertEqual(rc, 0)
        self.assertEqual(seen, [("diagnostics", 40, {"journal": False})])
        self.assertIn("home ~/x", out)
        rc, out, err = self.run_client(["diagnostics"])  # no socket here
        self.assertEqual(rc, 1)
        self.assertIn("service not running", out)
        self.assertIn("error:", err)
        self.assertEqual(self.run_client(["diagnostics", "--path"])[0], 2)

    def test_diagnostics_from_an_older_service(self):
        def call(cmd, timeout=30, **kw):
            raise client.DaemonError("Unknown command: diagnostics")
        rc, out, err = self.run_client(["diagnostics"], call)
        self.assertEqual(rc, 1)
        self.assertIn("(the running service is older", out)
        self.assertNotIn("service not running", out)
        self.assertIn("Unknown command", err)

    def test_bios(self):
        sysinfo_tree()
        from boreas import firmware
        entries = firmware.parse(BIOS_ANSWER)
        with patch.object(firmware, "fetch_bios", return_value=entries) as fetch:
            rc, out, _err = self.run_client(["bios"])
            self.assertEqual(rc, 0)
            fetch.assert_called_once_with("G713PV")
            self.assertIn("G713PV, installed build 336", out)
            self.assertIn("336", out)
            self.assertNotIn("BIOS_Update.exe", out)   # the Windows installer is not offered here
            self.assertNotIn(".exe", out)              # nor are firmware tools that run on Windows only
            self.assertNotIn("Keyboard Firmware", out)
            self.assertIn("*      336", out)                # the newest of the group is marked
            self.assertIn("       334", out)
            self.assertIn("* newest of its group", out)
            rc, out, _err = self.run_client(["bios", "--json"])
            self.assertEqual(json.loads(out)["installed"], 336)
        with patch.object(firmware, "fetch_bios", side_effect=OSError("offline")):
            rc, _out, err = self.run_client(["bios"])
        self.assertEqual(rc, 1)
        self.assertIn("Could not reach ASUS", err)


def _bios_file(version, date, url, sha="a" * 64, title="BIOS for ASUS EZ Flash Utility"):
    return {"Title": title, "Version": version, "ReleaseDate": date, "FileSize": "12.03 MB",
            "DownloadUrl": {"Global": url, "China": None}, "sha256": sha,
            "Description": "<p>Improve <b>stability</b> &amp; fix</p><script>x</script>"}


BIOS_ANSWER = {"Result": {"Count": 3, "Obj": [
    {"Name": "BIOS Update(Windows)", "Files": [
        _bios_file("336", "2025/10/07", "https://dlcdnets.asus.com/pub/ASUS/x/ASUS_G713PV_336_BIOS_Update.exe",
                   title="BIOS Update for Windows")]},
    {"Name": "BIOS", "Files": [
        _bios_file("331", "2025/03/01", "https://dlcdnets.asus.com/pub/ASUS/x/G713PVAS331.zip"),
        _bios_file("336", "2025/10/07", "https://dlcdnets.asus.com/pub/ASUS/x/G713PVAS336.zip", sha="A" * 64),
        _bios_file("334", "2025/06/01", "https://dlcdnets.asus.com/pub/ASUS/x/G713PVAS334.zip", sha="nothex"),
        _bios_file("330", "2025/01/01", "http://evil.example/x.exe"),
        _bios_file("329", "2025/01/01", "https://asus.com.evil.net/x.zip")]},
    {"Name": "Firmware", "Files": [
        _bios_file("V3.8.3.007", "2024/01/01", "https://dlcdnets.asus.com/pub/ASUS/x/kbd.exe",
                   title="ROG Keyboard Firmware Update tool")]},
    {"Name": "Driver", "Files": [_bios_file("1", "2024/01/01", "https://dlcdnets.asus.com/d.exe")]}]}}


class TestFirmware(Base):
    def setUp(self):
        super().setUp()
        from boreas import firmware
        self.fw = firmware
        sysinfo_tree()

    def test_identity(self):
        self.assertEqual(self.fw.identity(), ("G713PV", 336))
        put(R + "/sys/class/dmi/id/bios_version", "GA402XV.313")
        self.assertEqual(self.fw.identity(), ("GA402XV", 313))
        put(R + "/sys/class/dmi/id/bios_version", "weird")
        self.assertEqual(self.fw.identity(), ("G713PV", None))
        put(R + "/sys/class/dmi/id/board_name", "G713 PV/x")
        self.assertEqual(self.fw.identity(), (None, None))
        for bad in ("G713 PV", "../x", "a/b", "", "x" * 20):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.fw.bios_url(bad, True)

    def test_windows_programs_are_marked_in_every_group(self):
        base = "https://dlcdnets.asus.com/pub/ASUS/x/"
        entries = self.fw.parse({"Result": {"Obj": [{"Name": "Firmware", "Files": [
            _bios_file("1", "2024/01/03", base + "Touchpad.exe?model=FA617NS"),
            _bios_file("2", "2024/01/02", base + "PD_FW_Update.EXE"),
            _bios_file("3", "2024/01/01", base + "dock.zip?model=FA617NS")]}]}})
        self.assertEqual({e["version"]: e["windows"] for e in entries}, {"1": True, "2": True, "3": False})

    def test_parse_sort_and_safety(self):
        entries = self.fw.parse(BIOS_ANSWER)
        groups = [e["group"] for e in entries]
        self.assertNotIn("Driver", groups)
        self.assertEqual([e["version"] for e in entries if e["group"] == "BIOS"], ["336", "334", "331"])
        self.assertEqual(groups[0], "BIOS")
        self.assertTrue(entries[0]["latest"])
        self.assertEqual(sum(e["latest"] for e in entries), 3)
        urls = [e["url"] for e in entries]
        self.assertFalse(any("evil" in u for u in urls))
        bios = {e["version"]: e for e in entries if e["group"] == "BIOS"}
        self.assertEqual(bios["336"]["sha256"], "a" * 64)
        self.assertEqual(bios["334"]["sha256"], "")
        self.assertEqual(bios["336"]["notes"], "Improve stability & fix\nx")
        windows = next(e for e in entries if e["windows"])
        self.assertEqual(windows["build"], 336)
        firmware_tool = next(e for e in entries if e["firmware"])
        self.assertIsNone(firmware_tool["build"])
        self.assertEqual(self.fw.state(firmware_tool, 336), self.fw.UNKNOWN)
        for installed, want in ((336, self.fw.UP_TO_DATE), (331, self.fw.UPDATE), (400, self.fw.OLDER),
                                (None, self.fw.UNKNOWN)):
            self.assertEqual(self.fw.state(bios["336"], installed), want)
        for url, ok in (("https://dlcdnets.asus.com/x.zip", True), ("https://asus.com/x", True),
                        ("http://dlcdnets.asus.com/x", False), ("https://asus.com.evil.net/x", False),
                        ("https://evilasus.com/x", False), ("javascript:alert(1)", False), (None, False)):
            self.assertEqual(self.fw.safe_url(url) is not None, ok, url)
        self.assertEqual(self.fw.parse({"Result": None}), [])
        self.assertEqual(self.fw.parse([]), [])

    def _serve(self, *answers):
        import io
        self.requested = []
        answers = list(answers)

        class Answer(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def urlopen(req, timeout=None):
            self.requested.append(req.full_url)
            a = answers.pop(0)
            if isinstance(a, Exception):
                raise a
            return Answer(a if isinstance(a, bytes) else json.dumps(a).encode())
        return patch.object(self.fw.urllib.request, "urlopen", urlopen)

    def test_fetch_retries_once_on_an_empty_answer(self):
        empty = {"Result": {"Count": 0, "Obj": []}}
        with self._serve(empty, BIOS_ANSWER):
            self.assertTrue(self.fw.fetch_bios("G713PV", True))
        self.assertEqual(len(self.requested), 2)
        self.assertIn("&tag=", self.requested[1])
        self.assertNotIn("&tag=", self.requested[0])
        with self._serve(empty, empty):
            self.assertEqual(self.fw.fetch_bios("G713PV", True), [])
        self.assertEqual(len(self.requested), 2)

    def test_errors_and_rog_parameter(self):
        import urllib.error
        with self._serve(urllib.error.URLError("offline")), self.assertRaises(OSError):
            self.fw.fetch_bios("G713PV", True)
        with self._serve(b"<html>"), self.assertRaises(ValueError):
            self.fw.fetch_bios("G713PV", True)
        with self._serve(BIOS_ANSWER):
            self.fw.fetch_bios("G713PV")
        self.assertEqual(self.requested[0], "https://rog.asus.com/support/webapi/product/GetPDBIOS?website=global"
                                            "&model=G713PV&cpu=G713PV&systemCode=rog")
        self.assertTrue(self.fw.is_rog("ROG Strix G713PV_G713PV"))
        self.assertFalse(self.fw.is_rog("ASUS TUF Gaming A15 FA506QM"))
        self.assertNotIn("systemCode", self.fw.bios_url("FA506QM", False))
        self.assertEqual(self.fw.support_page(False), "https://www.asus.com/support/")


class TestSysfiles(unittest.TestCase):
    def setUp(self):
        from boreas import __version__, setup, sysfiles, update
        self.sf, self.update, self.setup = sysfiles, update, setup
        self.version = __version__
        self.root = tempfile.mkdtemp(prefix="boreas-sysfiles-")
        self.addCleanup(shutil.rmtree, self.root, True)
        r = self.root
        put(r + "/usr/lib/boreas/boreas/__init__.py", f'__version__ = "{__version__}"\n')
        put(r + "/usr/lib/boreas/boreas-update", "#!/usr/bin/python3\n")
        for c in sysfiles.COMMANDS:
            put(f"{r}/usr/bin/{c}", "#!/bin/sh\n")
            os.chmod(f"{r}/usr/bin/{c}", 0o755)
        for path in ("/usr/lib/systemd/system/boreasd.service", "/usr/lib/systemd/system-sleep/boreas",
                     "/usr/share/applications/boreas.desktop", "/usr/share/icons/hicolor/scalable/apps/boreas.svg",
                     "/etc/boreas/config.json"):
            put(r + path, "x")
        self.active = {"boreasd.service": ("enabled", "active")}
        for obj, name, value in ((update, "_root_tree", lambda path: True), (update, "_root_only", lambda path: True),
                                 (update, "packaged", lambda: None), (setup, "needed", lambda: False),
                                 (setup, "MASKED", "/etc/boreas/masked-units")):
            p = patch.object(obj, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(sysfiles.subprocess, "run", side_effect=self.systemctl)
        self.run = p.start()
        self.addCleanup(p.stop)

    def systemctl(self, args, **kw):
        assert args[0] == "systemctl"
        enabled, active = self.active.get(args[2], ("disabled", "inactive"))
        return subprocess_mod.CompletedProcess(args, 0, (enabled if args[1] == "is-enabled" else active) + "\n", "")

    def check(self, status="default"):
        if status == "default":
            status = {"version": self.version}
        return {r["id"]: r for r in self.sf.check(status, root=self.root)}

    def test_all_ok(self):
        rows = self.check()
        self.assertEqual({k: r["state"] for k, r in rows.items() if r["state"] != "info"},
                         {k: "ok" for k, r in rows.items() if r["state"] != "info"})
        self.assertEqual(self.sf.problems(list(rows.values())), [])
        self.assertEqual(rows["kind"]["label"], "Installed with install.sh")

    def test_problems(self):
        os.remove(self.root + "/usr/bin/boreasd")
        put(self.root + "/usr/lib/boreas/boreas/__init__.py", '__version__ = "0.0.1"\n')
        self.active["boreasd.service"] = ("disabled", "inactive")
        self.active["asusd.service"] = ("enabled", "active")
        os.makedirs(self.root + "/etc/boreas/preserved-gpu-engines")
        put(self.root + "/etc/boreas/masked-units", "asusd.service static\nsupergfxd.service enabled\n")
        rows = self.check()
        self.assertEqual(rows["commands"]["state"], "missing")
        self.assertIn("boreasd", rows["commands"]["detail"])
        self.assertEqual(rows["program"]["state"], "differs")
        self.assertEqual(rows["service"]["state"], "warning")
        self.assertEqual(rows["service"]["detail"], "disabled, inactive")
        self.assertEqual(rows["running"]["detail"], "Restart the service to use the new version")
        self.assertEqual(rows["handover"]["state"], "warning")
        self.assertIn("asusd.service", rows["handover"]["detail"])
        self.assertEqual(rows["masked"]["state"], "info")
        self.assertIn("supergfxd.service enabled", rows["masked"]["detail"])
        self.assertEqual(rows["leftover"]["detail"], "Not used any more, can be removed")

    def test_writable_files_and_unreachable_service(self):
        with patch.object(self.update, "_root_tree", lambda path: False):
            rows = self.check(None)
        self.assertEqual(rows["program"]["detail"], "Files can be changed by a normal user")
        self.assertEqual(rows["running"]["detail"], "The service is not reachable")

    def test_handover_needed_and_package(self):
        with patch.object(self.setup, "needed", lambda: True), patch.object(self.update, "packaged", lambda: "pacman"):
            rows = self.check()
        self.assertEqual((rows["handover"]["state"], rows["handover"]["detail"]), ("warning", "Enable Boreas"))
        self.assertEqual((rows["kind"]["label"], rows["kind"]["path"]), ("Installed by a package: {owner}", "pacman"))

    def test_prefix_install_moves_every_path(self):
        r = self.root
        for path in ("/opt/boreas/lib/boreas/boreas/__init__.py",):
            put(r + path, f'__version__ = "{self.version}"\n')
        put(r + "/opt/boreas/lib/boreas/boreas-update", "x")
        for c in self.sf.COMMANDS:
            put(f"{r}/opt/boreas/bin/{c}", "x")
            os.chmod(f"{r}/opt/boreas/bin/{c}", 0o755)
        for path in ("/etc/systemd/system/boreasd.service", "/etc/systemd/system/boreas-resume.service",
                     "/opt/boreas/share/applications/boreas.desktop"):
            put(r + path, "x")
        with patch.object(self.update, "HELPER", "/opt/boreas/lib/boreas/boreas-update"), \
                patch.object(self.setup, "SETUP", "/opt/boreas/bin/boreas-setup"):
            rows = self.check()
            self.assertEqual(self.sf.paths()["unit"], "/etc/systemd/system/boreasd.service")
        self.assertEqual(rows["program"]["path"], "/opt/boreas/lib/boreas/boreas")
        self.assertEqual(rows["commands"]["state"], "ok")
        self.assertEqual(rows["service"]["path"], "/etc/systemd/system/boreasd.service")
        self.assertEqual(rows["sleep"]["state"], "ok")
        self.assertEqual(rows["desktop"]["state"], "missing")  # the icon is not under /opt/boreas/share
        self.assertIn("/opt/boreas/share/icons", rows["desktop"]["path"])

    def test_smu_module(self):
        self.assertNotIn("smu", self.check())
        put(self.root + "/etc/boreas/smu", "on")
        self.assertEqual(self.check()["smu"]["state"], "warning")
        os.makedirs(self.root + "/sys/module/boreas_smu")
        put(self.root + "/etc/modules-load.d/boreas-smu.conf", "boreas_smu")
        self.assertEqual(self.check()["smu"]["state"], "ok")


class TestChannels(unittest.TestCase):
    def setUp(self):
        from boreas import update
        self.u = update

    def test_beta_ordering(self):
        newer = self.u.is_newer
        self.assertTrue(newer("0.1.18-beta.2", "0.1.18-beta.1"))
        self.assertTrue(newer("0.1.18", "0.1.18-beta.9"))
        self.assertFalse(newer("0.1.18-beta.1", "0.1.18"))
        self.assertTrue(newer("0.1.18-beta.1", "0.1.17"))
        self.assertFalse(newer("0.1.17", "0.1.18-beta.1"))
        self.assertFalse(newer("0.1.18-beta.2", "0.1.18-beta.2"))
        self.assertTrue(newer("0.2.0", "0.1.0"))
        self.assertFalse(newer("0.1", "0.1.0"))
        self.assertEqual(self.u.version_key("v0.10.0"), self.u.version_key("0.10"))

    def test_tarball_url(self):
        self.assertTrue(self.u.tarball_url("0.1.18-beta.2").endswith("/refs/tags/v0.1.18-beta.2"))
        for bad in ("0.1.18-rc1", "0.1.18-beta", "../x", "", "0.1.18-beta.2/../x", "0.1.18-beta.x"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.u.tarball_url(bad)

    def test_parse_releases(self):
        releases = [{"tag_name": "v0.1.18-beta.2", "prerelease": True, "draft": False},
                    {"tag_name": "v0.1.17", "prerelease": False, "draft": False},
                    {"tag_name": "v0.1.19", "prerelease": False, "draft": True},
                    {"tag_name": "nightly", "prerelease": True, "draft": False},
                    {"tag_name": "v0.1.20-beta.1", "prerelease": False, "draft": False},
                    {"tag_name": "v0.1.21", "prerelease": True, "draft": False},
                    "junk"]
        text = json.dumps(releases)
        self.assertEqual(self.u.parse_releases(text, beta=False), "0.1.17")
        self.assertEqual(self.u.parse_releases(text, beta=True), "0.1.18-beta.2")
        self.assertIsNone(self.u.parse_releases("{bad"))
        self.assertIsNone(self.u.parse_releases(json.dumps({"message": "rate limit"})))
        self.assertIsNone(self.u.parse_release(json.dumps(releases[0])))  # /releases/latest: never a beta
        final = releases + [{"tag_name": "v0.1.18", "prerelease": False, "draft": False}]
        self.assertEqual(self.u.parse_releases(json.dumps(final), beta=True), "0.1.18")

    def test_fetch_latest_channels(self):
        import io
        seen = []

        class Answer(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def urlopen(req, timeout=None):
            seen.append(req.full_url)
            return Answer(json.dumps([{"tag_name": "v9.0.0-beta.1", "prerelease": True}]).encode())
        with patch.object(self.u.urllib.request, "urlopen", urlopen):
            self.assertEqual(self.u.fetch_latest(beta=True), "9.0.0-beta.1")
        self.assertEqual(seen, ["https://api.github.com/repos/Yusuf-Yonturk/boreas/releases?per_page=10"])
        self.assertEqual(self.u.release_page("0.1.18-beta.2"),
                         "https://github.com/Yusuf-Yonturk/boreas/releases/tag/v0.1.18-beta.2")
        self.assertEqual(self.u.release_page("0.1.18"), self.u.CHANGELOG_URL)

    def test_helper_accepts_a_newer_beta_only(self):
        import importlib.machinery
        import importlib.util
        path = os.path.join(os.path.dirname(__file__), "..", "data", "boreas-update")
        loader = importlib.machinery.SourceFileLoader("boreas_update_helper", path)
        spec = importlib.util.spec_from_loader(loader.name, loader)
        helper = importlib.util.module_from_spec(spec)
        loader.exec_module(helper)
        installed = []
        with patch.object(self.u, "install_release", lambda v: installed.append(v)), \
                patch.object(helper.os, "geteuid", lambda: 0), \
                patch.object(sys, "stderr", new_callable=__import__("io").StringIO):
            # the installed version is pinned so the test does not depend on __version__
            with patch.object(self.u, "is_newer", lambda v, local="0.1.17": self.u.version_key(v) >
                              self.u.version_key(local)):
                self.assertEqual(helper.main(["boreas-update", "0.1.18-beta.1"]), 0)
            with patch.object(self.u, "is_newer", lambda v, local="0.1.19": self.u.version_key(v) >
                              self.u.version_key(local)):
                self.assertEqual(helper.main(["boreas-update", "0.1.18-beta.1"]), 1)
            self.assertEqual(helper.main(["boreas-update", "0.1.18-rc1"]), 1)
        self.assertEqual(installed, ["0.1.18-beta.1"])
