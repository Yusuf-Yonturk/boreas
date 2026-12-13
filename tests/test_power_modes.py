"""Per-mode firmware profile, energy preference and CPU threads; the periodic limit check.
Fake sysfs tree like test_boreas: python3 -m unittest discover -s tests"""

import json
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

try:
    from . import test_boreas as TB
except ImportError:
    import test_boreas as TB

from boreas import client, config, daemon, fans, hw, thermal  # noqa: E402

R, ARM, put, get = TB.R, TB.ARM, TB.put, TB.get
CPU = R + hw.CPU_DIR
CURVE = R + "/sys/class/hwmon/hwmon9"


class PowerBase(TB.Base):
    def setUp(self):
        super().setUp()
        hw._cpu_secondary.clear()
        self.addCleanup(hw._cpu_secondary.clear)

    def clock(self, start=100.0):
        clock = [start]
        timer = patch.object(daemon.time, "monotonic", side_effect=lambda: clock[0])
        timer.start()
        self.addCleanup(timer.stop)
        return clock

    def cpus(self, n=8, offline=(), smt=True):
        """n logical CPUs as on AMD: cpuN pairs with cpuN+n/2; cpu0 has no online file."""
        half = n // 2
        for i in range(n):
            d = f"{CPU}/cpu{i}"
            os.makedirs(d, exist_ok=True)
            if i:
                put(d + "/online", 0 if i in offline else 1)
            if i not in offline:
                siblings = f"{i % half},{i % half + half}" if smt else str(i)
                put(d + "/topology/thread_siblings_list", siblings)
                cf = d + "/cpufreq"
                put(cf + "/scaling_governor", "powersave")
                put(cf + "/scaling_available_governors", "performance powersave")
                put(cf + "/energy_performance_preference", "performance")
                put(cf + "/energy_performance_available_preferences",
                    "default performance balance_performance balance_power power")
        put(CPU + "/smt/control", "on" if smt else "notsupported")
        put(R + hw.CPU_BOOST_PATH, 1)

    def online(self, n=8):
        return [i for i in range(1, n) if get(f"{CPU}/cpu{i}/online") == "1"]


# ---- item 2: rewrite power limits and fan curves at an interval ---------------------------

class TestReapplyLimits(PowerBase):
    def _daemon(self, **mode):
        d = daemon.Daemon(config.Config())
        d.cfg.mode(hw.BALANCED).update(**mode)
        d.apply_mode(hw.BALANCED)
        return d

    def test_off_by_default_writes_nothing(self):
        self.assertEqual(config.Config()["reapply_seconds"], 0)
        clock = self.clock()
        d = self._daemon(power_apply=True, ppt={"ppt_pl1_spl": 45})
        put(f"{ARM}/ppt_pl1_spl/current_value", 80)
        with patch.object(hw, "set_attr") as write:
            for _ in range(30):
                clock[0] += 60
                d.tick()
        write.assert_not_called()
        self.assertEqual(get(f"{ARM}/ppt_pl1_spl/current_value"), "80")

    def test_changed_limit_is_written_back_at_the_interval(self):
        clock = self.clock()
        d = self._daemon(power_apply=True, ppt={"ppt_pl1_spl": 45})
        self.assertEqual(get(f"{ARM}/ppt_pl1_spl/current_value"), "45")
        d.handle({"cmd": "set_reapply", "value": 10})
        put(f"{ARM}/ppt_pl1_spl/current_value", 80)  # the BIOS put its own limit back
        lines = []
        with patch.object(hw, "set_profile") as profile, patch.object(daemon, "log", side_effect=lines.append):
            clock[0] += 1
            d.tick()
            self.assertEqual(get(f"{ARM}/ppt_pl1_spl/current_value"), "45")
            self.assertEqual(d.limits_rewrites, 1)
            self.assertTrue(any("limits rewritten: 1" in line for line in lines), lines)
            put(f"{ARM}/ppt_pl1_spl/current_value", 80)
            clock[0] += 5                       # not due yet
            d.tick()
            self.assertEqual(get(f"{ARM}/ppt_pl1_spl/current_value"), "80")
            clock[0] += 5
            d.tick()
            self.assertEqual(get(f"{ARM}/ppt_pl1_spl/current_value"), "45")
        profile.assert_not_called()  # the profile write itself resets the limits: never here
        self.assertEqual(d.status()["limits_rewrites"], 2)
        self.assertEqual(d.status()["reapply_seconds"], 10)

    def test_unchanged_values_are_not_written(self):
        clock = self.clock()
        d = self._daemon(power_apply=True, ppt={"ppt_pl1_spl": 45}, nv={"nv_temp_target": 80},
                         fans_apply=True, fan_cpu=fans.DEFAULTS[hw.BALANCED]["cpu"])
        d.cfg["reapply_seconds"] = 5
        with patch.object(hw, "set_attr") as write, patch.object(fans, "write_curve") as curve:
            for _ in range(5):
                clock[0] += 5
                d.tick()
        write.assert_not_called()
        curve.assert_not_called()
        self.assertEqual(d.limits_rewrites, 0)

    def test_value_outside_the_current_range_does_not_loop(self):
        clock = self.clock()
        d = self._daemon(nv={"nv_temp_target": 95})  # above the max of 87: written as 87
        self.assertEqual(get(f"{ARM}/nv_temp_target/current_value"), "87")
        d.cfg["reapply_seconds"] = 5
        with patch.object(hw, "set_attr", wraps=hw.set_attr) as write:
            for _ in range(3):
                clock[0] += 5
                d.tick()
            write.assert_not_called()
            put(f"{ARM}/nv_temp_target/current_value", 75)
            clock[0] += 5
            d.tick()
        self.assertEqual([c.args for c in write.call_args_list], [("nv_temp_target", 87)])

    def test_fixed_range_attribute_is_skipped(self):
        clock = self.clock()
        d = self._daemon(power_apply=True, nv={"nv_dynamic_boost": 20})
        for f, v in (("min_value", 0), ("max_value", 0), ("current_value", 0)):
            put(f"{ARM}/nv_dynamic_boost/{f}", v)  # on battery the firmware offers no range
        d.cfg["reapply_seconds"] = 5
        with patch.object(hw, "set_attr") as write:
            clock[0] += 5
            d.tick()
        write.assert_not_called()

    def test_controller_owned_limits_are_skipped_until_it_fails(self):
        clock = self.clock()
        d = daemon.Daemon(config.Config())
        d.cfg.mode(hw.BALANCED).update(cpu_temp=85, power_apply=True, ppt={"ppt_pl1_spl": 45},
                                       nv={"nv_temp_target": 80})
        d.apply_mode(hw.BALANCED)
        self.assertEqual(d.cpu.state, "active")
        d.cfg["reapply_seconds"] = 5
        put(f"{ARM}/nv_temp_target/current_value", 87)
        put(f"{ARM}/ppt_pl2_sppt/current_value", 70)  # not one of the mode's limits: left alone
        with patch.object(hw, "set_attr", wraps=hw.set_attr) as write, \
                patch.object(d.cpu, "tick"):  # the controller itself stays out of this test
            clock[0] += 5
            d.maintain_limits()
            self.assertEqual([c.args for c in write.call_args_list], [("nv_temp_target", 80)])
            write.reset_mock()
            put(f"{ARM}/ppt_pl1_spl/current_value", 90)
            d.cpu.fail("Power limits changed externally; controller stopped")
            clock[0] += 5
            d.maintain_limits()
        self.assertEqual([c.args for c in write.call_args_list], [("ppt_pl1_spl", 45)])

    def test_fan_curve_drift_is_rewritten_once(self):
        clock = self.clock()
        curve = [40, 50, 60, 65, 70, 75, 80, 90, 10, 20, 30, 40, 50, 60, 70, 80]
        d = self._daemon(fans_apply=True, fan_cpu=curve)
        d.cfg["reapply_seconds"] = 5
        self.assertEqual(get(CURVE + "/pwm1_enable"), "1")
        put(CURVE + "/pwm1_enable", 2)                 # the firmware went back to its own curve
        with patch.object(fans, "write_curve", wraps=fans.write_curve) as write:
            clock[0] += 5
            d.tick()
            self.assertEqual(write.call_count, 1)
            self.assertEqual(fans.read_curve("cpu"), curve)
            put(CURVE + "/pwm1_auto_point3_pwm", 200)  # one point changed
            clock[0] += 5
            d.tick()
            self.assertEqual(write.call_count, 2)
            for _ in range(3):                          # pct --> pwm --> pct rounding never looks like a change
                clock[0] += 5
                d.tick()
            self.assertEqual(write.call_count, 2)
        self.assertEqual(d.limits_rewrites, 2)

    def test_firmware_curve_mode_is_not_touched(self):
        clock = self.clock()
        put(R + hw.DMI_PRODUCT, "ROG Zephyrus G14")  # not a fan-required model
        d = self._daemon()
        d.cfg["reapply_seconds"] = 5
        put(CURVE + "/pwm1_enable", 1)
        with patch.object(fans, "write_curve") as write:
            clock[0] += 5
            d.tick()
        write.assert_not_called()

    def test_forced_factory_curve_is_restored(self):
        clock = self.clock()
        d = self._daemon(power_apply=True, ppt={"ppt_pl1_spl": 45})  # G713PV: the limits need a curve
        self.assertEqual(get(CURVE + "/pwm1_enable"), "1")
        d.cfg["reapply_seconds"] = 5
        put(CURVE + "/pwm1_enable", 2)
        with patch.object(fans, "factory_curve") as factory:
            clock[0] += 5
            d.tick()
        factory.assert_not_called()  # reading it would reset every curve: the one written is kept
        self.assertEqual(get(CURVE + "/pwm1_enable"), "1")

    def test_unreadable_factory_curve_drops_the_old_modes_curve(self):
        clock = self.clock()
        curve = [40, 50, 60, 65, 70, 75, 80, 90, 10, 20, 30, 40, 50, 60, 70, 80]
        d = self._daemon(fans_apply=True, fan_cpu=curve)
        self.assertEqual(d.written_curves["cpu"], fans.fix_curve(curve))
        d.cfg.mode(hw.SILENT).update(cpu_temp=85, power_apply=True, ppt={"ppt_pl1_spl": 30})
        with patch.object(fans, "factory_curve", side_effect=OSError("busy")), patch("sys.stderr"):
            try:
                d.apply_mode(hw.SILENT)
            except (OSError, ValueError):
                pass                                   # how the failure surfaces is not the point here
        self.assertNotIn("cpu", d.written_curves)
        d.cfg["reapply_seconds"] = 5
        put(CURVE + "/pwm1_enable", 2)
        with patch.object(fans, "write_curve") as write:
            clock[0] += 5
            d.maintain_limits()
        self.assertFalse([c for c in write.call_args_list if c.args[0] == "cpu"])  # Balanced's curve stays out

    def test_pending_source_switch_and_stopping_skip(self):
        clock = self.clock()
        d = self._daemon(power_apply=True, ppt={"ppt_pl1_spl": 45})
        d.cfg["reapply_seconds"] = 5
        put(f"{ARM}/ppt_pl1_spl/current_value", 80)
        with patch.object(d, "reapply_limits") as check:
            d.source_mode_pending = True
            clock[0] += 5
            d.maintain_limits()
            d.source_mode_pending = False
            d.stopping = True
            clock[0] += 5
            d.maintain_limits()
        check.assert_not_called()

    def test_set_reapply_validation(self):
        d = daemon.Daemon(config.Config())
        for bad in (-1, 4, 3601, "10", True, 10.0, None, [10]):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "Invalid reapply interval"):
                d.handle({"cmd": "set_reapply", "value": bad})
        self.assertEqual(d.cfg["reapply_seconds"], 0)
        for good in (0, 5, 300, 3600):
            d.handle({"cmd": "set_reapply", "value": good})
            self.assertEqual(config.Config()["reapply_seconds"], good)

    def test_config_drops_bad_stored_interval(self):
        path = os.environ["BOREAS_CONFIG"]
        os.makedirs(os.path.dirname(path), exist_ok=True)
        for bad in (-1, 4, 9999, "30", True, 30.5, None):
            with self.subTest(bad=bad):
                with open(path, "w") as f:
                    json.dump({"reapply_seconds": bad}, f)
                self.assertEqual(config.Config()["reapply_seconds"], 0)
        with open(path, "w") as f:
            json.dump({"reapply_seconds": 60}, f)
        self.assertEqual(config.Config()["reapply_seconds"], 60)

    def test_wanted_power_is_what_apply_mode_writes(self):
        d = daemon.Daemon(config.Config())
        m = d.cfg.mode(hw.TURBO)
        m.update(power_apply=True, ppt={"ppt_pl1_spl": 80, "ppt_pl2_sppt": 90}, nv={"nv_temp_target": 80})
        with patch.object(hw, "set_attr", return_value=True) as write:
            d.apply_mode(hw.TURBO)
        written = {c.args[0]: c.args[1] for c in write.call_args_list}
        self.assertEqual(d.wanted_power(m)[0], written)

    def test_cli(self):
        sent = []
        with patch.object(client, "call", side_effect=lambda cmd, **kw: sent.append((cmd, kw)) or {}):
            self.assertEqual(client.main(["reapply-every", "30"]), 0)
            self.assertEqual(client.main(["reapply-every", "0"]), 0)
            with patch("sys.stderr"):
                for bad in (["reapply-every"], ["reapply-every", "4"], ["reapply-every", "3601"],
                            ["reapply-every", "x"], ["reapply-every", "-5"], ["reapply-every", "10", "20"]):
                    self.assertEqual(client.main(bad), 2, bad)
        self.assertEqual(sent, [("set_reapply", {"value": 30}), ("set_reapply", {"value": 0})])


# ---- item 3: the firmware profile of a mode -----------------------------------------------

class TestFirmwareProfile(PowerBase):
    def test_config_sanitizes_the_field(self):
        path = os.environ["BOREAS_CONFIG"]
        os.makedirs(os.path.dirname(path), exist_ok=True)
        for stored, expected in (("turbo", None), (5, None), ([], None), ("low-power", "quiet"),
                                 ("balanced", "balanced"), (None, None)):
            with self.subTest(stored=stored):
                with open(path, "w") as f:
                    json.dump({"modes": {"2": {"fw_profile": stored}}}, f)
                self.assertEqual(config.Config().mode(hw.SILENT)["fw_profile"], expected)
        self.assertIsNone(config.Config().mode(hw.TURBO)["fw_profile"])

    def test_apply_writes_the_chosen_profile(self):
        d = daemon.Daemon(config.Config())
        d.cfg.mode(hw.SILENT)["fw_profile"] = "performance"
        d.apply_mode(hw.SILENT)
        self.assertEqual(get(R + hw.PLATFORM_PROFILE), "performance")
        d.cfg.mode(hw.TURBO)["fw_profile"] = "quiet"
        put(R + hw.PLATFORM_PROFILE + "_choices", "low-power balanced performance")
        d.apply_mode(hw.TURBO)
        self.assertEqual(get(R + hw.PLATFORM_PROFILE), "low-power")

    def test_profile_the_kernel_does_not_offer_falls_back_to_the_base(self):
        d = daemon.Daemon(config.Config())
        d.cfg.mode(hw.SILENT)["fw_profile"] = "performance"
        put(R + hw.PLATFORM_PROFILE + "_choices", "quiet balanced")
        d.apply_mode(hw.SILENT)
        self.assertEqual(get(R + hw.PLATFORM_PROFILE), "quiet")

    def test_status(self):
        put(R + hw.PLATFORM_PROFILE + "_choices", "low-power balanced performance")
        d = daemon.Daemon(config.Config())
        d.cfg.mode(hw.SILENT)["fw_profile"] = "balanced"
        s = d.status()
        self.assertEqual(s["profile_choices"], ["quiet", "balanced", "performance"])
        self.assertEqual({m["id"]: m["fw_profile"] for m in s["modes"]}, {0: None, 1: None, 2: "balanced"})

    def _external(self, d, profile):
        put(R + hw.PLATFORM_PROFILE, profile)
        d.tick()
        return d.cfg["mode"]

    def test_external_change_without_remaps_is_unchanged(self):
        d = daemon.Daemon(config.Config())
        d.apply_mode(hw.BALANCED)
        self.assertEqual(self._external(d, "performance"), hw.TURBO)
        self.assertEqual(self._external(d, "quiet"), hw.SILENT)
        self.assertEqual(self._external(d, "balanced"), hw.BALANCED)

    def test_external_change_with_a_remap(self):
        d = daemon.Daemon(config.Config())
        d.cfg.mode(hw.SILENT)["fw_profile"] = "balanced"
        d.apply_mode(hw.SILENT)
        self.assertEqual(get(R + hw.PLATFORM_PROFILE), "balanced")
        d.tick()                                     # Boreas's own write is no external change
        self.assertEqual(d.cfg["mode"], hw.SILENT)
        self.assertEqual(self._external(d, "performance"), hw.TURBO)
        # balanced: the first mode on it, Silent before Balanced
        self.assertEqual(self._external(d, "balanced"), hw.SILENT)
        # quiet: no mode uses it any more; the next profile in the Fn+F5 order (balanced) is written
        with patch.object(hw, "set_profile", wraps=hw.set_profile) as write:
            self.assertEqual(self._external(d, "quiet"), hw.SILENT)
        write.assert_called_once_with("balanced")
        self.assertEqual(get(R + hw.PLATFORM_PROFILE), "balanced")
        d.tick()
        self.assertEqual(d.cfg["mode"], hw.SILENT)

    def test_fn_f5_to_performance_lands_on_the_first_mode_using_it(self):
        d = daemon.Daemon(config.Config())
        d.cfg.mode(hw.SILENT)["fw_profile"] = "performance"
        d.apply_mode(hw.BALANCED)
        self.assertEqual(self._external(d, "performance"), hw.SILENT)
        d.apply_mode(hw.TURBO)                       # Turbo uses performance too: it stays
        d.tick()
        self.assertEqual(self._external(d, "balanced"), hw.BALANCED)
        self.assertEqual(self._external(d, "performance"), hw.SILENT)

    def test_mode_for_profile(self):
        c = config.Config()
        self.assertEqual(c.mode_for_profile("performance", hw.BALANCED), (hw.TURBO, True))
        self.assertEqual(c.mode_for_profile("low-power", hw.BALANCED), (hw.SILENT, True))
        new = c.add_mode(hw.TURBO)
        self.assertEqual(c.mode_for_profile("performance", new), (new, True))  # the running mode first
        c.mode(hw.TURBO)["fw_profile"] = "balanced"
        c.mode(new)["fw_profile"] = "balanced"
        # performance: no mode; the next in the Fn+F5 order is quiet (Silent)
        self.assertEqual(c.mode_for_profile("performance", hw.BALANCED), (hw.SILENT, False))

    def test_factory_curve_cache_follows_the_written_profile(self):
        d = daemon.Daemon(config.Config())
        d.factory_curves[(hw.TURBO, "cpu")] = fans.DEFAULTS[hw.TURBO]["cpu"]
        d.factory_curves[(hw.TURBO, "gpu")] = fans.DEFAULTS[hw.TURBO]["gpu"]
        d.cfg.mode(hw.SILENT).update(fw_profile="performance", power_apply=True, ppt={"ppt_pl1_spl": 45})
        with patch.object(fans, "factory_curve") as read:
            d.apply_mode(hw.SILENT)
        read.assert_not_called()  # the firmware curve of performance was known already
        r = d.handle({"cmd": "default_curve", "fan": "cpu", "mode": hw.SILENT})
        self.assertEqual(r["curve"], fans.DEFAULTS[hw.TURBO]["cpu"])

    def test_update_mode_validation(self):
        d = daemon.Daemon(config.Config())
        d.apply_mode(hw.BALANCED)
        for bad in ("cool", 3, True, "low-power", []):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "Invalid firmware profile"):
                d.handle({"cmd": "update_mode", "mode": hw.SILENT, "data": {"fw_profile": bad}})
        self.assertIsNone(d.cfg.mode(hw.SILENT)["fw_profile"])
        put(R + hw.PLATFORM_PROFILE + "_choices", "quiet balanced")
        with self.assertRaisesRegex(ValueError, "Invalid firmware profile"):
            d.handle({"cmd": "update_mode", "mode": hw.SILENT, "data": {"fw_profile": "performance"}})
        d.handle({"cmd": "update_mode", "mode": hw.SILENT, "data": {"fw_profile": "balanced"}})
        self.assertEqual(config.Config().mode(hw.SILENT)["fw_profile"], "balanced")
        d.handle({"cmd": "update_mode", "mode": hw.SILENT, "data": {"fw_profile": None}})
        self.assertIsNone(d.cfg.mode(hw.SILENT)["fw_profile"])

    def test_changing_the_running_mode_applies_it_in_full(self):
        d = daemon.Daemon(config.Config())
        d.apply_mode(hw.BALANCED)
        with patch.object(d, "apply_mode", wraps=d.apply_mode) as apply:
            d.handle({"cmd": "update_mode", "mode": hw.BALANCED, "data": {"fw_profile": "quiet"}})
        apply.assert_called_once_with(hw.BALANCED)
        self.assertEqual(get(R + hw.PLATFORM_PROFILE), "quiet")


# ---- item 4: the energy preference of a mode ----------------------------------------------

class TestEnergyPreference(PowerBase):
    def _policy(self, i=0):
        cf = f"{CPU}/cpu{i}/cpufreq"
        return get(cf + "/energy_performance_preference"), get(R + hw.CPU_BOOST_PATH)

    def test_chosen_epp_is_independent_of_boost(self):
        self.cpus(4)
        d = daemon.Daemon(config.Config())
        d.cfg.mode(hw.BALANCED).update(cpu_boost="disabled", cpu_epp="balance_power")
        d.apply_mode(hw.BALANCED)
        self.assertEqual(self._policy(), ("balance_power", "0"))
        self.assertEqual(self._policy(3), ("balance_power", "0"))
        self.assertEqual(d.cpu.baseline.epp, "balance_power")
        d.cfg.mode(hw.BALANCED)["cpu_epp"] = "auto"
        d.apply_mode(hw.BALANCED)
        self.assertEqual(self._policy(), ("power", "0"))  # follows CPU Boost: disabled stands for power

    def test_not_offered_epp_falls_back_and_is_logged_once(self):
        self.cpus(4)
        for i in range(4):
            put(f"{CPU}/cpu{i}/cpufreq/energy_performance_available_preferences", "performance balance_power power")
        d = daemon.Daemon(config.Config())
        d.cfg.mode(hw.BALANCED)["cpu_epp"] = "default"
        lines = []
        with patch.object(daemon, "log", side_effect=lines.append):
            d.apply_mode(hw.BALANCED)
            d.apply_mode(hw.BALANCED)
        self.assertEqual(self._policy()[0], "balance_power")
        self.assertEqual(sum("EPP default not offered, wrote balance_power" in line for line in lines), 1, lines)
        self.assertEqual(d.notice, "")

    def test_performance_governor_skips_the_write(self):
        self.cpus(4)
        d = daemon.Daemon(config.Config())
        d.cfg.mode(hw.BALANCED).update(cpu_governor="performance", cpu_epp="power")
        d.apply_mode(hw.BALANCED)
        self.assertEqual(self._policy()[0], "performance")

    def test_status_lists_the_offered_names(self):
        self.assertEqual(daemon.Daemon(config.Config()).status()["cpu_epp_choices"], [])
        self.cpus(4)
        put(f"{CPU}/cpu0/cpufreq/energy_performance_available_preferences",
            "default performance balance_performance balance_power power custom")
        self.assertEqual(daemon.Daemon(config.Config()).status()["cpu_epp_choices"],
                         ["default", "performance", "balance_performance", "balance_power", "power"])

    def test_update_mode_validation_and_light_edit(self):
        self.cpus(4)
        d = daemon.Daemon(config.Config())
        d.apply_mode(hw.BALANCED)
        for bad in ("turbo", 3, True, None, "custom"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "Invalid CPU energy preference"):
                d.handle({"cmd": "update_mode", "mode": hw.BALANCED, "data": {"cpu_epp": bad}})
        self.assertEqual(d.cfg.mode(hw.BALANCED)["cpu_epp"], "auto")
        for good in ("auto", *hw.EPP_NAMES):
            d.handle({"cmd": "update_mode", "mode": hw.SILENT, "data": {"cpu_epp": good}})
        with patch.object(hw, "set_profile") as profile, patch.object(d, "apply_mode") as full:
            d.handle({"cmd": "update_mode", "mode": hw.BALANCED, "data": {"cpu_epp": "balance_power"}})
        profile.assert_not_called()
        full.assert_not_called()
        self.assertEqual(self._policy()[0], "balance_power")

    def test_ladder_below_an_explicit_epp(self):
        with patch.object(hw, "cpu_epp_files", return_value=["x"]), \
                patch.object(hw, "cpu_boost_paths", return_value=["y"]), \
                patch.object(hw, "cpu_governor_choices", return_value=[]):
            self.assertEqual(thermal.build_ladder(thermal.Baseline("max", "default", hw.BALANCED, "balance_power")),
                             [("epp", "power"), ("boost", False)])
            self.assertEqual(thermal.build_ladder(thermal.Baseline("max", "default", hw.BALANCED, "default")),
                             [("boost", False)])
            self.assertEqual(thermal.Baseline("max").epp, "performance")  # auto: what the boost mode stands for

    def test_config_sanitizes_the_field(self):
        path = os.environ["BOREAS_CONFIG"]
        os.makedirs(os.path.dirname(path), exist_ok=True)
        for stored, expected in (("turbo", "auto"), (1, "auto"), (None, "auto"), ("custom", "auto"),
                                 ("balance_power", "balance_power"), ("default", "default")):
            with self.subTest(stored=stored):
                with open(path, "w") as f:
                    json.dump({"modes": {"0": {"cpu_epp": stored}}}, f)
                self.assertEqual(config.Config().mode(hw.BALANCED)["cpu_epp"], expected)

    def test_set_cpu_boost_epp_argument(self):
        self.cpus(4)
        hw.set_cpu_boost("max", hw.BALANCED, epp="power")
        self.assertEqual(self._policy(), ("power", "1"))
        hw.set_cpu_boost("max", hw.BALANCED, epp="auto")
        self.assertEqual(self._policy(), ("performance", "1"))


# ---- item 5: the number of CPU threads online ----------------------------------------------

class TestCpuThreads(PowerBase):
    def test_info(self):
        self.assertIsNone(hw.cpu_threads_info())        # the G713PV tree has no CPU directories
        os.makedirs(f"{CPU}/cpu0", exist_ok=True)
        put(f"{CPU}/cpu1/online", 1)
        self.assertIsNone(hw.cpu_threads_info())        # one CPU that can go: nothing to offer
        self.assertIsNone(daemon.Daemon(config.Config()).status()["cpu_threads"])
        self.cpus(8, offline=(7,))
        self.assertEqual(hw.cpu_threads_info(), {"total": 8, "online": 7, "min": 2})

    def test_siblings_go_first_highest_first(self):
        self.cpus(8)  # cores 0-3, siblings 4-7
        order = []
        real = hw.write
        with patch.object(hw, "write", side_effect=lambda path, v: order.append((path, v)) or real(path, v)):
            hw.set_online_cpus(4)
        self.assertEqual([(p.rsplit("/", 2)[-2], v) for p, v in order],
                         [("cpu7", 0), ("cpu6", 0), ("cpu5", 0), ("cpu4", 0)])
        self.assertEqual(self.online(), [1, 2, 3])
        hw.set_online_cpus(3)
        self.assertEqual(self.online(), [1, 2])
        self.assertFalse(any("cpu0/" in p for p, _v in order))

    def test_intel_style_neighbour_siblings(self):
        for i in range(6):
            d = f"{CPU}/cpu{i}"
            os.makedirs(d, exist_ok=True)
            if i:
                put(d + "/online", 1)
            # two P-cores with SMT (0-1, 2-3), two E-cores (4, 5)
            put(d + "/topology/thread_siblings_list", {0: "0-1", 1: "0-1", 2: "2-3", 3: "2-3"}.get(i, str(i)))
        hw.set_online_cpus(4)
        self.assertEqual([i for i in range(1, 6) if get(f"{CPU}/cpu{i}/online") == "1"], [2, 4, 5])
        hw.set_online_cpus(None)
        self.assertEqual([i for i in range(1, 6) if get(f"{CPU}/cpu{i}/online") == "1"], [1, 2, 3, 4, 5])

    def test_clamped(self):
        self.cpus(8)
        hw.set_online_cpus(1)
        self.assertEqual(self.online(), [1])            # CORES_MIN = 2: cpu0 and cpu1
        hw.set_online_cpus(99)
        self.assertEqual(self.online(), list(range(1, 8)))

    def test_none_brings_back_offline_cpus_without_topology(self):
        self.cpus(8, offline=(5, 6, 7))
        hw.set_online_cpus(None)
        self.assertEqual(self.online(), list(range(1, 8)))

    def test_smt_off_skips_only_the_siblings(self):
        self.cpus(8)
        hw.set_online_cpus(2)
        self.assertEqual(self.online(), [1])
        put(CPU + "/smt/control", "off")
        hw.set_online_cpus(None)                         # siblings 4-7 cannot come back: no error
        self.assertEqual(self.online(), [1, 2, 3])

    def test_no_smt_cores_come_back(self):
        self.cpus(8, smt=False)
        hw.set_online_cpus(4)
        self.assertEqual(self.online(), [1, 2, 3])
        hw.set_online_cpus(None)
        self.assertEqual(self.online(), list(range(1, 8)))

    def test_write_errors_are_collected_and_the_mode_still_applies(self):
        self.cpus(8)
        d = daemon.Daemon(config.Config())
        d.cfg.mode(hw.BALANCED).update(cpu_cores=4, cpu_boost="disabled")
        real = hw.write

        def write(path, value):
            if path.endswith("cpu6/online"):
                raise OSError("Device or resource busy")
            return real(path, value)
        with patch.object(hw, "write", side_effect=write):
            d.apply_mode(hw.BALANCED)
        self.assertIn("Could not change the number of CPU threads", d.notice)
        self.assertIn("cpu6", d.notice)
        self.assertEqual(self.online(), [1, 2, 3, 6])
        self.assertEqual(get(R + hw.CPU_BOOST_PATH), "0")  # the rest of the CPU policy still landed

    def test_mode_without_a_limit_restores_and_rewrites_the_policy(self):
        self.cpus(8)
        d = daemon.Daemon(config.Config())
        d.cfg.mode(hw.SILENT).update(cpu_cores=4)
        d.cfg.mode(hw.TURBO).update(cpu_epp="balance_power")
        d.apply_mode(hw.SILENT)
        self.assertEqual(self.online(), [1, 2, 3])
        for i in range(4, 8):                     # an offline CPU's cpufreq link goes away
            for f in ("energy_performance_preference", "scaling_governor"):
                os.remove(f"{CPU}/cpu{i}/cpufreq/{f}")
        real = hw.write

        def online(path, value):                  # it comes back with a fresh policy
            real(path, value)
            if path.endswith("/online") and value == 1:
                cf = path.rsplit("/", 1)[0] + "/cpufreq"
                put(R + cf + "/energy_performance_preference", "performance")
                put(R + cf + "/scaling_governor", "powersave")
        with patch.object(hw, "write", side_effect=online):
            d.apply_mode(hw.TURBO)
        self.assertEqual(self.online(), list(range(1, 8)))
        for i in range(8):
            self.assertEqual(get(f"{CPU}/cpu{i}/cpufreq/energy_performance_preference"), "balance_power", i)

    def test_update_mode_validation_and_light_edit(self):
        self.cpus(8)
        d = daemon.Daemon(config.Config())
        d.apply_mode(hw.BALANCED)
        for bad in (True, "4", 1, 9, 2.0, []):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, r"CPU threads must be 2\.\.8"):
                d.handle({"cmd": "update_mode", "mode": hw.BALANCED, "data": {"cpu_cores": bad}})
        self.assertIsNone(d.cfg.mode(hw.BALANCED)["cpu_cores"])
        with patch.object(hw, "set_profile") as profile:
            d.handle({"cmd": "update_mode", "mode": hw.BALANCED, "data": {"cpu_cores": 2}})
            profile.assert_not_called()
        self.assertEqual(self.online(), [1])
        for good in (None, 2, 8):
            d.handle({"cmd": "update_mode", "mode": hw.SILENT, "data": {"cpu_cores": good}})
        d.handle({"cmd": "update_mode", "mode": hw.BALANCED, "data": {"cpu_cores": None}})
        self.assertEqual(self.online(), list(range(1, 8)))

    def test_rejected_without_hotplug(self):
        d = daemon.Daemon(config.Config())
        with self.assertRaisesRegex(ValueError, "CPU threads must be"):
            d.handle({"cmd": "update_mode", "mode": hw.BALANCED, "data": {"cpu_cores": 4}})
        d.handle({"cmd": "update_mode", "mode": hw.BALANCED, "data": {"cpu_cores": None}})

    def test_no_writes_without_hotplug(self):
        d = daemon.Daemon(config.Config())
        d.cfg.mode(hw.BALANCED)["cpu_cores"] = 4
        with patch.object(hw, "set_online_cpus") as set_online:
            d.apply_mode(hw.BALANCED)
            d.shutdown()
        set_online.assert_not_called()

    def test_cpus_switched_off_elsewhere_are_left_alone(self):
        self.cpus(8, offline=(5, 6, 7))               # maxcpus=, a script or by hand: not Boreas
        d = daemon.Daemon(config.Config())
        with patch.object(hw, "write", wraps=hw.write) as write:
            d.reapply(at_boot=True)
            d.apply_mode(hw.SILENT)
            d.shutdown()
        self.assertFalse([c for c in write.call_args_list if c.args[0].endswith("/online")])
        self.assertEqual(self.online(), [1, 2, 3, 4])

    def test_only_the_cpus_boreas_took_offline_come_back(self):
        self.cpus(8, offline=(7,))                    # cpu7 was off before Boreas
        d = daemon.Daemon(config.Config())
        d.cfg.mode(hw.SILENT).update(cpu_cores=4)
        d.apply_mode(hw.SILENT)
        self.assertEqual(self.online(), [1, 2, 3])
        self.assertEqual(d.cpus_offlined, {4, 5, 6})
        d.apply_mode(hw.BALANCED)                     # no limit: Boreas's own three come back
        self.assertEqual(self.online(), [1, 2, 3, 4, 5, 6])
        self.assertEqual(d.cpus_offlined, set())
        d.apply_mode(hw.SILENT)
        d.shutdown()
        self.assertEqual(self.online(), [1, 2, 3, 4, 5, 6])

    def test_a_cpu_that_failed_to_come_back_is_tried_again(self):
        self.cpus(8)
        d = daemon.Daemon(config.Config())
        d.cfg.mode(hw.SILENT).update(cpu_cores=4)
        d.apply_mode(hw.SILENT)
        real = hw.write

        def write(path, value):
            if path.endswith("cpu5/online") and value == 1:
                raise OSError("Device or resource busy")
            return real(path, value)
        with patch.object(hw, "write", side_effect=write):
            d.apply_mode(hw.BALANCED)
        self.assertIn("cpu5", d.notice)
        self.assertEqual(d.cpus_offlined, {5})
        d.shutdown()
        self.assertEqual(self.online(), list(range(1, 8)))

    def test_cpus_offlined_survive_an_unclean_stop(self):
        self.cpus(8)
        d = daemon.Daemon(config.Config())
        d.cfg.mode(hw.SILENT).update(cpu_cores=4)
        d.apply_mode(hw.SILENT)
        self.assertEqual(self.online(), [1, 2, 3])
        # SIGKILL / OOM: no shutdown, systemd starts a new service in the same boot
        d2 = daemon.Daemon(config.Config())
        self.assertEqual(d2.cpus_offlined, {4, 5, 6, 7})
        d2.cfg.mode(hw.SILENT).update(cpu_cores=4)
        d2.apply_mode(hw.SILENT)
        self.assertEqual(d2.cpus_offlined, {4, 5, 6, 7})
        d2.apply_mode(hw.BALANCED)                    # no limit: Boreas's own CPUs come back
        self.assertEqual(self.online(), list(range(1, 8)))
        self.assertEqual(daemon.Daemon(config.Config()).cpus_offlined, set())

    def test_a_cpu_back_online_is_not_kept_from_the_saved_list(self):
        self.cpus(8)
        d = daemon.Daemon(config.Config())
        d.cfg.mode(hw.SILENT).update(cpu_cores=4)
        d.apply_mode(hw.SILENT)
        put(f"{CPU}/cpu4/online", 1)                  # brought back by hand
        self.assertEqual(daemon.Daemon(config.Config()).cpus_offlined, {5, 6, 7})

    def test_shutdown_brings_every_cpu_back(self):
        self.cpus(8)
        d = daemon.Daemon(config.Config())
        d.cfg.mode(hw.BALANCED)["cpu_cores"] = 2
        d.apply_mode(hw.BALANCED)
        self.assertEqual(self.online(), [1])
        d.shutdown()
        self.assertEqual(self.online(), list(range(1, 8)))

    def test_config_sanitizes_the_field(self):
        path = os.environ["BOREAS_CONFIG"]
        os.makedirs(os.path.dirname(path), exist_ok=True)
        for stored, expected in ((0, None), (-2, None), ("4", None), (True, None), (4.0, None),
                                 (5000, None), (4, 4), (None, None)):
            with self.subTest(stored=stored):
                with open(path, "w") as f:
                    json.dump({"modes": {"0": {"cpu_cores": stored}}}, f)
                self.assertEqual(config.Config().mode(hw.BALANCED)["cpu_cores"], expected)

    def test_new_fields_are_copied_to_a_new_mode(self):
        c = config.Config()
        c.mode(hw.TURBO).update(fw_profile="quiet", cpu_epp="power", cpu_cores=4)
        new = c.mode(c.add_mode(hw.TURBO))
        self.assertEqual((new["fw_profile"], new["cpu_epp"], new["cpu_cores"]), ("quiet", "power", 4))


class TestOverTheSocket(PowerBase):
    """The new commands and fields arrive as JSON: wrong types are refused without a change."""

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = config.Config(os.path.join(tmp.name, "config.json"))
        cfg.fresh = False
        self.service = daemon.Daemon(cfg)

    def exchange(self, requests):
        try:
            from .test_security_hardening import ScriptedSocket
        except ImportError:
            from test_security_hardening import ScriptedSocket
        wire = b"".join((json.dumps(req) + "\n").encode() for req in requests)
        sock = ScriptedSocket([(0, wire)])
        with patch.object(daemon, "log"):
            daemon.Handler(sock, None, SimpleNamespace(daemon_obj=self.service))
        return [json.loads(line) for line in sock.written.splitlines()]

    def test_round_trip_and_refusals(self):
        before = json.dumps(self.service.cfg.data, sort_keys=True)
        replies = self.exchange([{"cmd": "set_reapply", "value": "10"}, {"cmd": "set_reapply"},
                                 {"cmd": "update_mode", "mode": 2, "data": {"fw_profile": 1}},
                                 {"cmd": "update_mode", "mode": 2, "data": {"cpu_epp": ["power"]}},
                                 {"cmd": "update_mode", "mode": 2, "data": {"cpu_cores": "all"}}])
        self.assertEqual([r["ok"] for r in replies], [False] * 5)
        self.assertEqual(json.dumps(self.service.cfg.data, sort_keys=True), before)
        replies = self.exchange([{"cmd": "set_reapply", "value": 30}])
        self.assertEqual(replies, [{"ok": True}])
        self.assertEqual(config.Config(self.service.cfg.path)["reapply_seconds"], 30)


if __name__ == "__main__":
    unittest.main()
