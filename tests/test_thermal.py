"""Feedback behavior, capability selection and failure handling."""
import os
import struct
import tempfile
import unittest
from unittest.mock import patch

import os as _os  # noqa: E402
import sys as _sys  # noqa: E402
_sys.path.insert(0, _os.path.join(_os.path.dirname(__file__), ".."))  # run from tests/ too
from boreas import hw, ryzen, thermal


class TestController(unittest.TestCase):
    PL1 = thermal.POWER_ATTRS[0]

    def setUp(self):
        self.attrs = {n: hw.Attr(n, w, 10, 100) for n, w in zip(thermal.POWER_ATTRS, (50, 60, 70))}
        self.temp = 86  # one degree over the 85 °C target used below: the cut band
        self.now = 0.0
        self.writes = []
        self.cpufreq = {"epp": [], "boost": [], "gov": []}  # empty: no ladder unless enabled
        self.policy = {"governor": "default", "boost": True, "epp": "performance"}
        self.policy_writes = []
        for target, kwargs in (
            ("boreas.thermal.hw.get_attr", {"side_effect": self.attrs.get}),
            ("boreas.thermal.hw.set_attr", {"side_effect": self.write}),
            ("boreas.thermal.hw.temps", {"side_effect": lambda: {"cpu": self.temp}}),
            ("boreas.thermal.time.monotonic", {"side_effect": lambda: self.now}),
            ("boreas.thermal.hw.cpu_epp_files", {"side_effect": lambda: self.cpufreq["epp"]}),
            ("boreas.thermal.hw.cpu_boost_paths", {"side_effect": lambda: self.cpufreq["boost"]}),
            ("boreas.thermal.hw.cpu_governor_choices", {"side_effect": lambda: self.cpufreq["gov"]}),
            ("boreas.thermal.hw.set_cpu_governor", {"side_effect": lambda v: self.write_policy("governor", v)}),
            ("boreas.thermal.hw.set_boost_enabled", {"side_effect": lambda v: self.write_policy("boost", v)}),
            ("boreas.thermal.hw.set_epp", {"side_effect": lambda v: self.write_policy("epp", v)}),
        ):
            p = patch(target, **kwargs)
            p.start()
            self.addCleanup(p.stop)
        self.c = thermal.Controller()

    def write(self, name, value):
        self.writes.append((name, value))
        self.attrs[name].current = value

    def write_policy(self, key, value):
        self.policy_writes.append((key, value))
        self.policy[key] = value

    def enable_ladder(self, boost_mode="max", governor="default"):
        self.cpufreq = {"epp": ["/epp0"], "boost": ["/boost"], "gov": ["default", "powersave", "performance"]}
        self.c.set_baseline(thermal.Baseline(boost_mode, governor, hw.BALANCED))
        self.policy = self.c.baseline.policy()

    def step(self, temp, count=1):
        self.temp = temp
        for _ in range(count):
            self.now += 1
            self.c.tick()

    def caps(self):
        return [a.current for a in self.attrs.values()]

    # ---- bands, slew, floor ----

    def test_hot_reduces_all_caps_and_respects_floor(self):
        self.c.start(85)
        self.assertEqual(self.caps(), [48, 58, 68])  # e = 1: 2 W
        self.step(95, 20)  # e = 10: 6 W per second
        self.assertEqual(self.caps(), [10, 10, 10])
        self.assertEqual(self.c.state, "limited")
        self.assertFalse(self.c.status()["hard_limit"])

    def test_cut_is_proportional_and_capped(self):
        self.c.start(85)
        self.step(87)  # e = 2: 4 W
        self.assertEqual(self.attrs[self.PL1].current, 44)
        self.step(90)  # e = 5: capped at 6 W
        self.assertEqual(self.attrs[self.PL1].current, 38)

    def test_hold_band_and_recovery_rate(self):
        self.c.start(85)
        self.step(95, 5)
        self.assertEqual(self.attrs[self.PL1].current, 18)
        n = len(self.writes)
        self.step(85, 5)  # e = 0 .. -2: hold
        self.step(83, 5)
        self.assertEqual(len(self.writes), n)
        self.assertEqual(self.c.state, "active")
        self.step(82)  # e = -3: recovery, +2 W every 2 s
        self.assertEqual(self.attrs[self.PL1].current, 20)
        self.step(82, 2)
        self.assertEqual(self.attrs[self.PL1].current, 22)
        self.step(70, 100)
        self.assertEqual(self.caps(), [50, 60, 70])

    def test_limited_and_cut_start_at_the_same_temperature(self):
        self.temp = 85
        self.c.start(85)
        self.assertEqual(self.writes, [])
        self.assertEqual(self.c.state, "active")
        self.step(86, 30)
        self.assertEqual(self.c.state, "limited")

    def test_hot_never_raises_a_cap_that_sits_below_the_floor(self):
        self.c.start(85, floor_w=40)
        self.attrs[self.PL1].current = 25  # the firmware (or another tool) lowered PL1 under the floor
        self.step(90, 5)
        self.assertEqual(self.attrs[self.PL1].current, 25)
        self.assertNotIn((self.PL1, 40), self.writes)
        self.assertEqual(self.c.error, "")

    def test_unreadable_limit_stops_the_controller_instead_of_escaping(self):
        self.c.start(85)

        def unreadable(name, value):
            self.writes.append((name, value))
            self.attrs[name].current = None  # the readback after the write fails
        with patch("boreas.thermal.hw.set_attr", side_effect=unreadable):
            self.step(90)  # must not raise
        self.assertEqual(self.c.state, "error")
        self.assertTrue(self.c.error)

    def test_pl1_floor_clamps_requests_and_marks_limited(self):
        self.c.start(85, floor_w=40)
        self.step(95, 20)
        self.assertEqual(self.caps(), [40, 10, 10])
        self.assertEqual(self.c.state, "limited")
        self.assertEqual(self.c.status()["floor_w"], 40)
        self.step(70, 100)
        self.assertEqual(self.caps(), [50, 60, 70])

    def test_floor_above_ceiling_is_clamped_to_ceiling(self):
        self.c.start(85, floor_w=80)
        self.step(95, 5)
        self.assertEqual(self.attrs[self.PL1].current, 50)
        self.assertEqual(self.c.status()["floor_w"], 50)
        self.assertEqual(self.c.state, "active")  # the other rails still have room

    def test_new_floor_applies_without_restart(self):
        self.c.start(85)
        self.step(95, 10)
        self.assertEqual(self.attrs[self.PL1].current, 10)
        self.c.start(85, floor_w=30)  # same target, edited floor
        self.step(84)  # hold band: the floor is only a bound for the next moves
        self.step(82, 20)  # recovery raises PL1 above the floor normally
        self.assertGreaterEqual(self.attrs[self.PL1].current, 30)

    # ---- lifecycle ----

    def test_off_restores_original_caps(self):
        self.c.start(85)
        self.c.start(None)
        self.assertEqual(self.caps(), [50, 60, 70])
        n = len(self.writes)
        self.step(100, 10)
        self.assertEqual(len(self.writes), n)

    def test_sensor_loss_latches_without_raising_power(self):
        self.c.start(85)
        n = len(self.writes)
        self.step(None)
        self.step(60, 30)
        self.assertEqual(len(self.writes), n)
        self.assertIn("sensor", self.c.error)

    def test_start_after_latched_error_retries(self):
        self.c.start(85)
        self.step(None)
        self.assertEqual(self.c.state, "error")
        self.temp = 86
        self.c.start(85)
        self.assertEqual(self.c.error, "")
        self.assertEqual(self.c.state, "active")
        self.assertTrue(any("retrying" in e for e in self.c.drain_events()))

    def test_missing_ranges_prevent_any_write(self):
        self.attrs[thermal.POWER_ATTRS[1]].min = None
        self.c.start(85)
        self.assertTrue(self.c.error)
        self.assertEqual(self.writes, [])

    def test_partial_failure_is_latched_and_successful_writes_restored(self):
        def fail(name, value):
            if name == thermal.POWER_ATTRS[1]:
                raise OSError("firmware rejected")
            self.write(name, value)
        with patch.object(hw, "set_attr", side_effect=fail):
            self.c.start(85)
        self.assertEqual(self.c.state, "error")
        self.assertEqual(self.attrs[self.PL1].current, 48)
        self.step(70, 20)
        self.assertEqual(self.attrs[self.PL1].current, 48)
        self.c.stop()
        self.assertEqual(self.attrs[self.PL1].current, 50)

    def test_ignored_write_is_reported(self):
        with patch.object(hw, "set_attr"):
            self.c.start(85)
        self.assertIn("readback", self.c.error)

    def test_rounded_readback_is_followed(self):
        def rounding(name, value):
            self.write(name, value + 1)  # firmware rounds up by one
        with patch.object(hw, "set_attr", side_effect=rounding):
            self.c.start(85)
        self.assertEqual(self.c.error, "")
        self.assertEqual(self.c.written[self.PL1], 49)

    def test_restore_failure_preserves_recovery_information(self):
        self.c.start(85)
        with patch.object(hw, "set_attr", side_effect=OSError("unavailable")):
            self.c.stop()
        self.assertTrue(self.c.error)
        self.assertTrue(self.c.written)
        self.c.stop()
        self.assertFalse(self.c.error)
        self.assertEqual(self.caps(), [50, 60, 70])

    def test_stop_logs_rail_left_to_external_writer(self):
        self.c.start(85)
        self.attrs[self.PL1].current = 20
        self.c.stop()
        self.assertEqual(self.attrs[self.PL1].current, 20)
        self.assertEqual(self.attrs[thermal.POWER_ATTRS[1]].current, 60)
        self.assertTrue(any("left ppt_pl1_spl at 20 W" in e for e in self.c.drain_events()))
        self.assertEqual(self.c.written, {})

    # ---- re-sync instead of latching ----

    def test_external_change_inside_band_is_adopted(self):
        self.c.start(85)
        self.attrs[self.PL1].current = 30
        self.step(95)
        self.assertEqual(self.c.error, "")
        self.assertEqual(self.attrs[self.PL1].current, 24)  # adopted 30, then cut 6
        self.assertTrue(any("re-synced" in e for e in self.c.drain_events()))
        self.c.stop()
        self.assertEqual(self.attrs[self.PL1].current, 50)  # owned again, restored

    def test_external_raise_above_user_cap_is_reasserted_then_latches(self):
        self.c.start(85, user_caps={self.PL1: 50})
        for i in range(3):
            self.attrs[self.PL1].current = 90  # the firmware undid the user's cap
            self.step(85)
            self.assertEqual(self.c.error, "", i)
            self.assertEqual(self.attrs[self.PL1].current, 48)
        self.assertEqual(sum("re-asserted" in e for e in self.c.drain_events()), 3)
        self.attrs[self.PL1].current = 90
        self.step(85)
        self.assertIn("externally", self.c.error)
        self.c.stop()
        self.assertEqual(self.attrs[self.PL1].current, 90)  # not ours any more: left alone

    def test_reassert_budget_recovers_after_the_window(self):
        self.c.start(85, user_caps={self.PL1: 50})
        for _ in range(3):
            self.attrs[self.PL1].current = 90
            self.step(85)
        self.step(85, 61)
        self.attrs[self.PL1].current = 90
        self.step(85)
        self.assertEqual(self.c.error, "")

    def test_ceiling_recaptured_when_firmware_raises_without_user_cap(self):
        self.c.start(85)
        self.attrs[self.PL1].current = 90
        self.step(85)
        self.assertEqual(self.c.error, "")
        self.assertEqual(self.c.ceilings[self.PL1], 90)
        self.assertTrue(any("re-captured" in e for e in self.c.drain_events()))
        self.step(70, 100)
        self.assertEqual(self.attrs[self.PL1].current, 90)

    # ---- escalation ladder ----

    def test_ladder_is_built_below_the_baseline(self):
        self.enable_ladder("max", "default")
        self.assertEqual(self.c.ladder, [("epp", "balance_performance"), ("epp", "balance_power"),
                                         ("epp", "power"), ("boost", False)])
        self.enable_ladder("balanced", "default")
        self.assertEqual(self.c.ladder, [("epp", "power"), ("boost", False)])
        self.enable_ladder("disabled", "default")
        self.assertEqual(self.c.ladder, [])
        self.enable_ladder("max", "performance")
        self.assertEqual(self.c.ladder, [("boost", False), ("governor", "default"),
                                         ("epp", "balance_power"), ("epp", "power")])
        self.cpufreq["boost"] = []
        self.c.set_baseline(thermal.Baseline("max", "default"))
        self.assertEqual(self.c.ladder[-1], ("epp", "power"))

    def test_ladder_never_exceeds_baseline(self):
        order = thermal.EPP_LADDER
        for boost_mode in hw.CPU_BOOST_MODES:
            for governor in hw.CPU_GOVERNORS:
                self.enable_ladder(boost_mode, governor)
                base = self.c.baseline.policy()
                self.assertEqual(self.c.policy_for_stage(0), base)
                for k in range(1, len(self.c.ladder) + 1):
                    pol = self.c.policy_for_stage(k)
                    self.assertFalse(pol["boost"] and not base["boost"], (boost_mode, governor, k))
                    self.assertIn(pol["governor"], {base["governor"], "default"})
                    if base["governor"] != "performance":
                        self.assertGreaterEqual(order.index(pol["epp"]), order.index(base["epp"]))

    def test_ladder_engages_after_grace_and_dwell(self):
        self.enable_ladder("max", "default")
        self.c.start(85)
        self.step(88, 19)  # all three rails reach the floor at t=10; grace ends at t=20
        self.assertEqual((self.c.stage, self.c.state), (0, "limited"))
        self.step(88)
        self.assertEqual(self.c.stage, 1)
        self.assertEqual(self.policy, {"governor": "default", "boost": True, "epp": "balance_performance"})
        self.step(88, 14)
        self.assertEqual(self.c.stage, 1)  # dwell
        self.step(88)
        self.assertEqual((self.c.stage, self.policy["epp"]), (2, "balance_power"))
        self.step(88, 30)
        self.assertEqual((self.c.stage, self.policy["epp"], self.policy["boost"]), (4, "power", False))
        self.assertEqual(self.c.status()["stage_max"], 4)
        self.assertTrue(any("stage 4/4 (boost off)" in e for e in self.c.drain_events()))

    def test_ladder_waits_for_the_floor(self):
        self.enable_ladder("max", "default")
        self.c.start(85)
        self.step(86, 29)  # PL1 reaches 10 W at t=19, but the last rail only at t=29
        self.assertEqual(self.caps(), [10, 10, 10])
        self.assertEqual(self.c.stage, 0)
        self.step(86, 9)
        self.assertEqual(self.c.stage, 0)
        self.step(86)
        self.assertEqual(self.c.stage, 1)  # ten continuous seconds with every cap at its floor
        self.assertEqual(len(self.policy_writes), 1)

    def test_ladder_restarts_floor_grace_after_a_cap_rises(self):
        self.enable_ladder()
        self.c.start(85)
        self.step(86, 38)
        self.attrs[thermal.POWER_ATTRS[-1]].current = 14
        self.step(86)  # t=39: still above the floor after the cut
        self.step(86)  # t=40: all caps reach the floor again
        self.step(86, 9)
        self.assertEqual(self.c.stage, 0)
        self.step(86)
        self.assertEqual(self.c.stage, 1)

    def test_ladder_restarts_floor_grace_after_a_nonhot_tick(self):
        for temp in (85, 82):
            with self.subTest(temp=temp):
                self.c = thermal.Controller()
                self.now = 0.0
                for a, watts in zip(self.attrs.values(), (50, 60, 70)):
                    a.current = watts
                self.enable_ladder()
                self.c.start(85)
                self.step(86, 38)
                self.step(temp)  # t=39: hold or cool breaks the hot interval
                self.step(86, 10)  # hot again since t=40
                self.assertEqual(self.c.stage, 0)
                self.step(86)
                self.assertEqual(self.c.stage, 1)

    def test_ladder_releases_in_reverse_before_caps_recover(self):
        self.enable_ladder("max", "default")
        self.c.start(85)
        self.step(88, 35)
        self.assertEqual(self.c.stage, 2)
        self.step(70, 20)  # cool since t=36: 20 s of dwell before the first release
        self.assertEqual(self.c.stage, 2)
        self.assertEqual(self.attrs[self.PL1].current, 10)  # caps stay down while escalated
        self.step(70)
        self.assertEqual((self.c.stage, self.policy["epp"]), (1, "balance_performance"))
        self.step(70, 15)
        self.assertEqual((self.c.stage, self.policy["epp"]), (0, "performance"))
        self.assertEqual(self.attrs[self.PL1].current, 10)
        self.step(70, 70)  # +1 W/s on average: the 60 W rail needs 60 s
        self.assertEqual(self.caps(), [50, 60, 70])

    def test_performance_governor_ladder_skips_epp_until_governor_rung(self):
        self.enable_ladder("max", "performance")
        self.c.start(85)
        self.step(95, 15)
        self.assertEqual(self.policy_writes, [("boost", False)])
        self.step(95, 15)
        self.assertEqual(self.policy_writes[1:], [("governor", "default"), ("epp", "balance_performance")])

    def test_stop_restores_epp_boost_governor_to_baseline(self):
        self.enable_ladder("max", "performance")
        self.c.start(85)
        self.step(95, 60)
        self.assertEqual(self.c.stage, 4)
        self.c.stop()
        self.assertEqual(self.policy, {"governor": "performance", "boost": True, "epp": "performance"})
        self.assertEqual(self.c.stage, 0)
        self.assertEqual(self.caps(), [50, 60, 70])

    def test_stop_without_restore_writes_nothing(self):
        self.enable_ladder("max", "default")
        self.c.start(85)
        self.step(95, 30)
        n = len(self.policy_writes)
        self.c.stop(restore=False)
        self.assertEqual(len(self.policy_writes), n)
        self.assertEqual((self.c.stage, self.c.written), (0, {}))

    def test_set_baseline_resets_stage_without_touching_caps(self):
        self.enable_ladder("max", "default")
        self.c.start(85)
        self.step(88, 35)
        self.assertEqual(self.c.stage, 2)
        n = len(self.writes)
        self.c.set_baseline(thermal.Baseline("balanced", "default"))
        self.assertEqual((self.c.stage, self.c.ladder), (0, [("epp", "power"), ("boost", False)]))
        self.assertEqual(len(self.writes), n)
        self.assertEqual(self.attrs[self.PL1].current, 10)

    def test_rung_write_failure_disables_rung_and_keeps_caps_loop(self):
        self.enable_ladder("max", "default")
        self.c.start(85)
        with patch("boreas.thermal.hw.set_epp", side_effect=OSError("EPP rejected")):
            self.step(95, 60)
        self.assertEqual(self.c.error, "")
        self.assertEqual(self.c.state, "limited")
        self.assertEqual(self.c.ladder, [("boost", False)])  # the EPP rungs were dropped one by one
        self.assertEqual((self.c.stage, self.policy["boost"]), (1, False))
        self.assertTrue(any("rung skipped" in e for e in self.c.drain_events()))

    # ---- fast path and relapse hold (G713PV: 30 W requested, 50-60 W drawn, 93 °C) ----

    def pin_caps_at_floor(self):
        for a in self.attrs.values():
            a.min = a.current

    def test_fast_path_switches_boost_off_when_the_floor_does_not_help(self):
        self.enable_ladder("balanced", "default")
        self.pin_caps_at_floor()
        self.temp = 91  # e = 6
        self.c.start(85)
        self.step(91, 2)
        self.assertEqual((self.c.stage, self.policy["boost"]), (0, True))  # 2 s over: not yet
        self.step(91)
        self.assertEqual((self.c.stage, self.policy), (2, {"governor": "default", "boost": False, "epp": "power"}))
        events = self.c.drain_events()
        self.assertTrue(any("stage 2/2 (boost off, fast)" in e for e in events), events)

    def test_fast_path_waits_for_the_floor(self):
        self.enable_ladder("balanced", "default")
        self.temp = 91
        self.c.start(85)  # 50 W, floor 10 W: 6 W/s reaches it at t=6
        self.step(91, 9)  # the last rail reaches its floor at t=9
        self.assertEqual((self.caps(), self.c.state, self.c.stage), ([10, 10, 10], "limited", 0))
        self.step(91, 2)
        self.assertEqual(self.c.stage, 0)  # the grace counts at the floor, not during the descent
        self.step(91)
        self.assertEqual((self.c.stage, self.policy["boost"]), (2, False))

    def test_fast_path_ignores_short_bursts_and_small_overshoot(self):
        self.enable_ladder("balanced", "default")
        self.pin_caps_at_floor()
        self.temp = 80
        self.c.start(85)
        for _ in range(4):  # 2 s bursts, each followed by a second below the threshold
            self.step(93, 2)
            self.step(89)
        self.assertEqual(self.c.stage, 0)
        self.step(80)
        self.step(89, 9)  # e = 4: under the fast threshold, the grace still applies
        self.assertEqual(self.c.stage, 0)

    def test_fast_path_without_a_boost_rung_keeps_the_gradual_ladder(self):
        self.enable_ladder("max", "default")
        self.cpufreq["boost"] = []
        self.c.set_baseline(thermal.Baseline("max", "default"))
        self.pin_caps_at_floor()
        self.temp = 95
        self.c.start(85)
        self.step(95, 14)
        self.assertEqual(self.c.stage, 0)
        self.step(95)
        self.assertEqual(self.c.stage, 1)

    def test_fast_path_boost_write_failure_drops_the_rung(self):
        self.enable_ladder("balanced", "default")
        self.pin_caps_at_floor()
        self.temp = 91
        self.c.start(85)
        with patch("boreas.thermal.hw.set_boost_enabled", side_effect=OSError("boost rejected")):
            self.step(91, 3)
        self.assertEqual((self.c.error, self.c.ladder, self.c.stage), ("", [("epp", "power")], 1))
        self.assertTrue(self.policy["boost"])

    def test_relapse_after_release_doubles_the_hold_and_calm_resets_it(self):
        self.enable_ladder("balanced", "default")
        self.pin_caps_at_floor()
        self.temp = 91
        self.c.start(85)
        self.step(91, 3)
        self.assertEqual(self.c.stage, 2)
        self.step(70, 20)
        self.assertEqual(self.c.stage, 2)
        self.step(70)  # 20 s cool: the boost rung is released
        self.assertEqual((self.c.stage, self.policy["boost"]), (1, True))
        self.step(91, 4)  # hot again at once (seen at the first tick, 3 s later): released too early
        self.assertEqual((self.c.stage, self.c.status()["release_dwell_s"]), (2, 40))
        self.step(70, 39)
        self.assertEqual(self.c.stage, 2)
        self.step(70)  # 40 s after the escalation
        self.assertEqual(self.c.stage, 1)
        self.step(70, 100)  # fully released and calm for longer than the relapse window
        self.assertEqual(self.c.stage, 0)
        self.step(91, 4)
        self.assertEqual((self.c.stage, self.c.status()["release_dwell_s"]), (2, 20))

    def test_release_hold_is_capped_and_reset_by_a_new_baseline(self):
        self.enable_ladder("balanced", "default")
        self.pin_caps_at_floor()
        self.temp = 91
        self.c.start(85)
        for _ in range(8):
            self.step(91, 4)
            self.step(70, self.c.status()["release_dwell_s"] + 1)
        self.assertEqual(self.c.status()["release_dwell_s"], thermal.RELEASE_DWELL_MAX)
        self.c.set_baseline(thermal.Baseline("balanced", "default"))
        self.assertEqual(self.c.status()["release_dwell_s"], thermal.RELEASE_DWELL)

    def relapse_until(self, dwell):
        self.step(91, 4)
        while self.c.status()["release_dwell_s"] < dwell:
            self.step(70, self.c.status()["release_dwell_s"] + 1)
            self.step(91, 4)
        self.assertEqual((self.c.stage, self.c.status()["release_dwell_s"]), (2, dwell))

    def test_long_hold_is_not_restarted_by_jitter_at_the_band_edge(self):
        self.enable_ladder("balanced", "default")
        self.pin_caps_at_floor()
        self.temp = 91
        self.c.start(85)
        self.relapse_until(320)
        for _ in range(6):  # 82 °C with one 83 °C sample a minute: never 320 s of unbroken cool
            self.step(82, 60)
            self.step(83)
        self.assertLess(self.c.stage, 2)

    def test_relapse_through_two_rungs_counts_once(self):
        self.enable_ladder("balanced", "default")
        self.pin_caps_at_floor()
        self.temp = 91
        self.c.start(85)
        self.step(91, 3)
        self.step(70, 21 + 15)  # both rungs released, the second a rung dwell after the first
        self.assertEqual(self.c.stage, 0)
        self.step(91, 4)  # two rungs in one tick are one relapse
        self.assertEqual((self.c.stage, self.c.status()["release_dwell_s"]), (2, 40))

    def test_new_target_or_floor_forgets_the_relapse_hold(self):
        self.enable_ladder("balanced", "default")
        self.pin_caps_at_floor()
        self.temp = 91
        self.c.start(85)
        self.relapse_until(80)
        self.c.start(85)  # the same values again: the mode was only saved
        self.assertEqual(self.c.status()["release_dwell_s"], 80)
        self.c.start(86)
        self.assertEqual(self.c.status()["release_dwell_s"], 20)

    def test_new_baseline_needs_fresh_evidence_for_the_fast_path(self):
        self.enable_ladder("balanced", "default")
        self.pin_caps_at_floor()
        self.temp = 91
        self.c.start(85)
        self.step(91, 3)
        self.assertEqual(self.c.stage, 2)
        self.c.set_baseline(thermal.Baseline("balanced", "default"))
        self.policy = self.c.baseline.policy()
        self.step(91, 3)
        self.assertEqual(self.c.stage, 0)
        self.step(91)
        self.assertEqual(self.c.stage, 2)

    def test_plant_where_only_boost_off_cools(self):
        # The measured G713PV shape: the power rails and the EPP do not move the temperature,
        # boost does. Synthetic, like the plants below: it checks the control flow, not a laptop.
        self.attrs[self.PL1].min = 30
        self.enable_ladder("balanced", "default")
        self.temp = 60
        self.c.start(82)
        actual, over = 60.0, 0
        for _ in range(900):
            actual += 0.6 * ((93 if self.policy["boost"] else 65) - actual)
            self.step(round(actual))
            over += self.temp >= 87
        self.assertLess(over, 90, f"{over} of 900 s at 87 °C or more")  # was about half the time
        self.assertFalse(self.c.error)

    # ---- plants ----

    def test_simple_thermal_plant_settles_near_target(self):
        # Synthetic plant validates feedback only, not a claim about a real laptop.
        self.temp = 60
        self.c.start(85)
        actual = 60.0
        for _ in range(300):
            actual += 0.08 * (40 + 1.2 * self.attrs[self.PL1].current - actual)
            self.step(round(actual))
        self.assertGreater(actual, 81)
        self.assertLess(actual, 86)
        self.assertFalse(self.c.error)

    def test_plant_ladder_engages_and_releases(self):
        EPP_HEAT = {"performance": 12, "balance_performance": 8, "balance_power": 4, "power": 0}
        self.attrs[self.PL1].min = 30
        self.enable_ladder("max", "default")
        actual = 60.0
        self.temp = 60

        def run(base, seconds):
            nonlocal actual
            for _ in range(seconds):
                heat = base + 1.2 * self.attrs[self.PL1].current + EPP_HEAT[self.policy["epp"]] + (6 if self.policy["boost"] else 0)
                actual += 0.08 * (heat - actual)
                self.step(round(actual))
        self.c.start(85)
        run(41, 300)  # at the floor: stage 2 settles at 87, stage 3 at 83
        self.assertEqual((self.c.stage, self.policy["epp"], self.policy["boost"]), (3, "power", True))
        self.assertTrue(82 <= actual <= 86)
        self.assertEqual(self.attrs[self.PL1].current, 30)
        run(0, 120)  # cool: rungs released in reverse, then caps recover
        self.assertEqual((self.c.stage, self.policy), (0, {"governor": "default", "boost": True, "epp": "performance"}))
        self.assertEqual(self.attrs[self.PL1].current, 50)
        run(47, 200)  # hotter: the boost rung is needed
        self.assertEqual((self.c.stage, self.policy["boost"]), (4, False))
        self.assertTrue(82 <= actual <= 86)
        self.assertFalse(self.c.error)


class TestSmuBridgeBackend(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dev = os.path.join(self.tmp.name, "boreas-smu")
        self.opt_in = os.path.join(self.tmp.name, "smu")
        open(self.dev, "wb").close()
        open(self.opt_in, "w").close()
        self.family = ryzen.FAMILIES[(0x19, 0x61)]
        self.calls = []
        self.responses = {ryzen.OP_VERSION: (ryzen.OK, 0x546900), ryzen.OP_SET_TCTL: (ryzen.OK, 0)}
        self.ioctl_err = None
        self.now = 10.0

        def fake_ioctl(fd, buf):
            abi, op, arg, st, res, r0, r1, r2 = struct.unpack("<8I", buf)
            self.assertEqual((abi, st, res, r0, r1, r2), (ryzen.ABI, 0, 0, 0, 0, 0))
            self.calls.append((op, arg))
            if self.ioctl_err is not None:
                raise self.ioctl_err
            status, result = self.responses.get(op, (ryzen.OK, 0))
            buf[:] = struct.pack("<8I", abi, op, arg, status, result, 0, 0, 0)

        self.bridge = ryzen.BridgeSmu(family=self.family, path=self.dev, opt_in_path=self.opt_in)
        self.bridge._ioctl = fake_ioctl
        p = patch("boreas.thermal.time.monotonic", side_effect=lambda: self.now)
        p.start()
        self.addCleanup(p.stop)
        self.attrs = {}
        # the hardware power-feedback falls back to: a cool CPU, so no limit has to move
        for target, kwargs in (
            ("boreas.thermal.hw.get_attr", {"side_effect": lambda n: self.attrs.get(n)}),
            ("boreas.thermal.hw.set_attr", {"side_effect": lambda n, v: None}),
            ("boreas.thermal.hw.temps", {"side_effect": lambda: {"cpu": 70}}),
            ("boreas.thermal.hw.cpu_epp_files", {"return_value": []}),
            ("boreas.thermal.hw.cpu_boost_paths", {"return_value": []}),
            ("boreas.thermal.hw.cpu_governor_choices", {"return_value": []}),
        ):
            p2 = patch(target, **kwargs)
            p2.start()
            self.addCleanup(p2.stop)
        self.c = thermal.Controller(bridge=self.bridge)
        self.c.guard_step = None  # the guard thread has its own test below

    def _power_limits(self):
        # the ASUS limits power-feedback falls back to
        self.attrs = {"ppt_pl1_spl": hw.Attr("ppt_pl1_spl", 55, 30, 130, None, None)}

    def test_smu_bridge_selected_and_reapplied_every_second_for_10s(self):
        # the firmware puts its own ceiling back 3.5-4.2 s after a mode apply (G713PV): one
        # write per second for 10 s keeps the CPU from running uncapped for more than a second
        self.assertEqual(self.c.status()["control"], "smu-bridge")
        self.assertFalse(self.c.status()["hard_limit"])
        self.c.start(83)
        V, T = ryzen.OP_VERSION, ryzen.OP_SET_TCTL
        self.assertEqual(self.calls, [(V, 0), (T, 83)])
        self.assertEqual(self.c.applied, 83)
        steps = int(thermal.REAPPLY_WINDOW / thermal.REAPPLY_STEP)
        for _ in range(steps):
            self.now += thermal.REAPPLY_STEP
            self.c.tick()
        self.assertEqual(self.calls, [(V, 0)] + [(T, 83)] * (1 + steps))
        for _ in range(60):
            self.now += 1.0
            self.c.tick()
        self.assertEqual(len(self.calls), 2 + steps)  # Dragon Range keeps it after that: no periodic write
        self.c.stop(restore=True)
        self.assertEqual(self.calls[-1], (T, 96))
        self.assertEqual(self.c.state, "off")

    def test_families_that_drop_the_ceiling_get_it_every_30s(self):
        self.bridge.f = ryzen.FAMILIES[(0x19, 0x74)]  # Phoenix
        self.assertTrue(self.bridge.f.reapply)
        self.c.start(80)
        for _ in range(int(thermal.REAPPLY_WINDOW / thermal.REAPPLY_STEP)):
            self.now += thermal.REAPPLY_STEP
            self.c.tick()
        n = len(self.calls)
        for _ in range(3):
            self.now += thermal.REAPPLY_PERIOD - 1
            self.c.tick()
            self.now += 1
            self.c.tick()
        self.assertEqual(len(self.calls), n + 3)
        self.assertEqual(self.calls[-1], (ryzen.OP_SET_TCTL, 80))

    def test_guard_rewrites_every_step_then_stops(self):
        import threading
        T = ryzen.OP_SET_TCTL
        self.c.guard_step, self.c.guard_window = 0.02, 0.3
        self.c.start(82)
        deadline = threading.Event()
        deadline.wait(0.6)
        writes = [c for c in self.calls if c == (T, 82)]
        self.assertGreaterEqual(len(writes), 6)  # the start, then the guard every step
        n = len(self.calls)
        deadline.wait(0.2)
        self.assertEqual(len(self.calls), n)  # the window is over

    def test_stop_ends_the_guard_before_the_default_is_written(self):
        import threading
        T = ryzen.OP_SET_TCTL
        self.c.guard_step, self.c.guard_window = 0.01, 5.0
        self.c.start(82)
        threading.Event().wait(0.05)
        self.c.stop(restore=True)
        n = len(self.calls)
        threading.Event().wait(0.1)
        self.assertEqual(self.calls[n - 1], (T, 96))  # nothing of the guard came after it
        self.assertEqual(len(self.calls), n)

    def test_mode_change_hands_the_ceiling_over_without_a_gap(self):
        # measured on a G713PV: writing 96 between two modes let the CPU jump from 82 to 92 °C
        T = ryzen.OP_SET_TCTL
        self.c.start(82)
        self.c.stop(restore=True, handover=True)
        self.assertNotIn((T, 96), self.calls)
        self.c.start(80)  # the next mode's target, written directly
        self.assertEqual(self.calls[-1], (T, 80))
        self.assertNotIn((T, 96), self.calls)
        self.assertEqual(self.c.status()["control"], "smu-bridge")

    def test_next_mode_without_a_target_gets_the_default_back(self):
        T = ryzen.OP_SET_TCTL
        self.c.start(82)
        self.c.stop(restore=True, handover=True)
        self.c.start(None)
        self.assertEqual(self.calls[-1], (T, 96))
        self.assertIsNone(self.c.applied)
        # a mode change that fails before its target starts gives it back as well
        self.c.start(82)
        self.c.stop(restore=True, handover=True)
        self.c.release_handover()
        self.assertEqual(self.calls[-1], (T, 96))
        n = len(self.calls)
        self.c.release_handover()  # nothing left to give back
        self.c.stop(restore=True)
        self.assertEqual(len(self.calls), n)

    def test_smu_bridge_external_profile_stop_skips_restore_write(self):
        self.c.start(83)
        n = len(self.calls)
        self.c.stop(restore=False)
        self.assertEqual(len(self.calls), n)

    def test_rejected_command_falls_back_to_power_feedback(self):
        # the target keeps working: power-feedback takes over and the SMU is not asked again
        self._power_limits()
        self.responses[ryzen.OP_SET_TCTL] = (ryzen.UNKNOWN_CMD, 0)
        self.c.start(83)
        self.assertEqual(self.c.status()["control"], "power-feedback")
        self.assertEqual(self.c.state, "active")
        self.assertEqual(self.c.target, 83)
        self.assertIsNone(self.c.applied)
        self.assertTrue(any("using power-feedback" in e for e in self.c.drain_events()))
        n = len(self.calls)
        self.c.stop(restore=True)
        self.c.start(80)
        self.assertEqual(len(self.calls), n)
        self.assertEqual(self.c.status()["control"], "power-feedback")

    def test_fault_on_reapply_falls_back_too(self):
        self._power_limits()
        self.c.start(83)
        self.ioctl_err = OSError(110, "Connection timed out")
        self.now += thermal.REAPPLY_STEP
        self.c.tick()
        self.assertEqual(self.c.status()["control"], "power-feedback")
        self.assertEqual(self.c.state, "active")
        self.assertIn("timed out", self.bridge.error)

    def test_failed_restore_is_reported_once_then_power_feedback(self):
        # a mode change after the SMU stopped answering: one error, then the target works again
        self._power_limits()
        self.c.start(83)
        self.ioctl_err = OSError(110, "Connection timed out")
        self.c.stop(restore=True)
        self.assertEqual(self.c.state, "error")
        self.assertEqual(self.c.status()["smu_left"], 83)
        self.c.stop(restore=True)
        self.assertEqual(self.c.state, "off")  # not re-reported on every later stop
        self.c.start(80)
        self.assertEqual(self.c.status()["control"], "power-feedback")
        self.assertEqual(self.c.state, "active")
        self.assertEqual(self.c.error, "")

    def test_fallback_shows_the_ceiling_left_in_the_firmware(self):
        self._power_limits()
        self.c.start(83)
        self.assertIsNone(self.c.status()["smu_left"])
        self.ioctl_err = OSError(110, "Connection timed out")
        self.now += thermal.REAPPLY_STEP
        self.c.tick()
        st = self.c.status()
        self.assertEqual((st["control"], st["state"], st["smu_left"]), ("power-feedback", "active", 83))
        self.assertTrue(any("stays in the firmware" in e for e in self.c.drain_events()))
        self.c.stop(restore=True)
        self.assertEqual(self.c.status()["smu_left"], 83)  # off is not "no ceiling"

    def test_a_busy_bios_at_start_is_tried_again(self):
        # both tries of a write were refused: the bridge stays the backend and the write is repeated
        self._power_limits()
        self.ioctl_err = OSError(16, "Device or resource busy")
        self.c.start(83)
        st = self.c.status()
        self.assertEqual((st["control"], st["state"], st["target"], st["applied"]), ("smu-bridge", "active", 83, None))
        self.assertEqual(self.c.written, {})  # power-feedback did not take the power limits
        self.ioctl_err = None
        self.now += thermal.BUSY_RETRY
        self.c.tick()
        st = self.c.status()
        self.assertEqual((st["control"], st["applied"], st["error"]), ("smu-bridge", 83, ""))

    def test_a_busy_bios_during_a_rewrite_keeps_the_ceiling(self):
        self._power_limits()
        self.c.start(83)
        self.ioctl_err = OSError(16, "Device or resource busy")
        self.now += thermal.REAPPLY_STEP
        self.c.tick()
        st = self.c.status()
        self.assertEqual((st["control"], st["applied"], st["smu_left"]), ("smu-bridge", 83, None))
        self.ioctl_err = None
        self.calls.clear()
        self.now += thermal.BUSY_RETRY
        self.c.tick()
        self.assertIn((ryzen.OP_SET_TCTL, 83), self.calls)
        self.assertEqual(self.c.status()["control"], "smu-bridge")

    def test_a_bios_that_stays_busy_ends_in_power_feedback(self):
        self._power_limits()
        self.ioctl_err = OSError(16, "Device or resource busy")
        self.c.start(83)
        for _ in range(thermal.BUSY_TRIES - 2):
            self.now += thermal.BUSY_RETRY
            self.c.tick()
            self.assertEqual(self.c.status()["control"], "smu-bridge")
        self.now += thermal.BUSY_RETRY
        self.c.tick()
        st = self.c.status()
        self.assertEqual((st["control"], st["state"]), ("power-feedback", "active"))
        self.assertEqual(self.bridge.error, "")

    def test_a_ceiling_written_again_is_no_longer_reported_as_left(self):
        self._power_limits()
        self.c.start(83)
        self.ioctl_err = OSError(110, "Connection timed out")
        self.now += thermal.REAPPLY_STEP
        self.c.tick()
        self.assertEqual(self.c.status()["smu_left"], 83)
        self.c.stop(restore=True)
        self.ioctl_err = None
        self.bridge.error = ""          # a restart of the service: the bridge is tried again
        self.c.active_backend = None
        self.c.start(83)
        st = self.c.status()
        self.assertEqual((st["control"], st["applied"], st["smu_left"]), ("smu-bridge", 83, None))

    def test_one_busy_refusal_is_retried(self):
        # EBUSY: the BIOS held its mailbox lock and the module wrote nothing; the next try goes through
        inner, refusals = self.bridge._ioctl, [OSError(16, "Device or resource busy")]

        def busy_once(fd, buf):
            if refusals:
                self.calls.append("busy")
                raise refusals.pop()
            inner(fd, buf)

        self.bridge._ioctl = busy_once
        self.bridge.set(83)
        self.assertEqual(self.calls, ["busy", (ryzen.OP_VERSION, 0), (ryzen.OP_SET_TCTL, 83)])
        self.assertEqual(self.bridge.error, "")

    def test_a_busy_bios_does_not_latch_the_bridge_off(self):
        self.ioctl_err = OSError(16, "Device or resource busy")
        with self.assertRaises(ryzen.SmuError) as raised:
            self.bridge.set(83)
        self.assertNotIsInstance(raised.exception, ryzen.SmuAccessError)
        self.assertEqual(len(self.calls), 2)  # the call and one retry, not a loop
        self.assertEqual(self.bridge.error, "")
        self.ioctl_err = None
        self.bridge.set(83)  # the bridge works again once the BIOS lets go
        self.assertEqual(self.calls[-1], (ryzen.OP_SET_TCTL, 83))

    def test_other_module_errors_still_latch(self):
        self.ioctl_err = OSError(110, "Connection timed out")
        with self.assertRaises(ryzen.SmuAccessError):
            self.bridge.set(83)
        self.assertEqual(len(self.calls), 1)  # no retry after a command may have been sent
        self.assertIn("timed out", self.bridge.error)

    def test_no_power_limits_either_reports_the_error(self):
        self.responses[ryzen.OP_VERSION] = (ryzen.FAILED, 0)
        self.c.start(83)
        self.assertEqual(self.c.state, "error")
        self.assertFalse(self.c.supported())

    def test_without_opt_in_or_module_the_bridge_is_not_used(self):
        os.unlink(self.opt_in)
        self.assertFalse(self.bridge.available())
        with self.assertRaises(ryzen.SmuAccessError):
            self.bridge.set(83)
        self.assertEqual(self.calls, [])
        open(self.opt_in, "w").close()
        os.unlink(self.dev)
        self.assertFalse(self.bridge.available())
        self.assertEqual(self.c.status()["control"], "power-feedback")

    def test_unsupported_cpu_is_never_asked(self):
        with patch.object(ryzen, "detect", return_value=None):
            bridge = ryzen.BridgeSmu(path=self.dev, opt_in_path=self.opt_in)
            self.assertFalse(bridge.available())
            with self.assertRaises(ryzen.SmuError):
                bridge.set(83)


class TestBridgeOptInWarning(unittest.TestCase):
    ATTRS = {"ppt_pl1_spl": hw.Attr("ppt_pl1_spl", 55, 30, 130, None, None)}

    def test_requested_but_unusable_bridge_is_reported(self):
        c = thermal.Controller()
        with patch.object(c.bridge, "requested", return_value=True), \
                patch.object(c.bridge, "available", return_value=False), \
                patch.object(c, "attributes", return_value=self.ATTRS), \
                patch.object(ryzen, "detect", return_value=None):
            msg = c.opt_in_warning()
        self.assertIn("not in the supported list", msg)
        self.assertIn("power-feedback", msg)
        with patch.object(c.bridge, "requested", return_value=True), \
                patch.object(c.bridge, "available", return_value=False), \
                patch.object(ryzen, "detect", return_value=ryzen.FAMILIES[(0x19, 0x61)]):
            self.assertIn("not loaded", c.opt_in_warning())

    def test_no_fallback_is_promised_without_power_limits(self):
        c = thermal.Controller()                                # a TUF A15 FA506QM: no AM00, no ppt_*
        with patch.object(c.bridge, "requested", return_value=True), \
                patch.object(c.bridge, "available", return_value=False), \
                patch.object(c, "attributes", return_value={}), \
                patch.object(ryzen, "detect", return_value=ryzen.FAMILIES[(0x19, 0x61)]):
            msg = c.opt_in_warning()
        self.assertIn("not loaded", msg)
        self.assertNotIn("using power-feedback", msg)
        self.assertIn("no CPU temperature target", msg)

    def test_no_warning_without_opt_in_or_when_usable(self):
        c = thermal.Controller()
        with patch.object(c.bridge, "requested", return_value=False), \
                patch.object(c.bridge, "available", return_value=False):
            self.assertIsNone(c.opt_in_warning())
        with patch.object(c.bridge, "requested", return_value=True), \
                patch.object(c.bridge, "available", return_value=True):
            self.assertIsNone(c.opt_in_warning())


class TestSmuTuningBridge(unittest.TestCase):
    """The tuning ops (limits, Curve Optimizer) on a fake module; the Tctl ceiling must survive them."""

    def setUp(self):
        import errno as _errno
        self.errno = _errno
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dev = os.path.join(self.tmp.name, "boreas-smu")
        self.opt_in = os.path.join(self.tmp.name, "smu")
        open(self.dev, "wb").close()
        open(self.opt_in, "w").close()
        self.calls = []
        self.errors = {}  # op -> OSError raised for it
        self.responses = {ryzen.OP_VERSION: (ryzen.OK, 0x546900),
                          ryzen.OP_CAPS: (ryzen.OK, ryzen.CAP_LIMITS | ryzen.CAP_CO | ryzen.CAP_CO_READ
                                          | ryzen.CAP_PROBED)}

        def fake_ioctl(fd, buf):
            abi, op, arg, st, res, r0, r1, r2 = struct.unpack("<8I", buf)
            self.assertEqual((abi, st, res, r1, r2), (ryzen.ABI, 0, 0, 0, 0))
            if op != ryzen.OP_SET_LIMIT:
                self.assertEqual(r0, 0)  # the kind travels in reserved[0] for SET_LIMIT only
            self.calls.append((op, arg, r0))
            if op in self.errors:
                raise self.errors[op]
            status, result = self.responses.get(op, (ryzen.OK, 0))
            buf[:] = struct.pack("<8I", abi, op, arg, status, result, 0, 0, 0)

        self.bridge = ryzen.BridgeSmu(family=ryzen.FAMILIES[(0x19, 0x61)], path=self.dev,
                                      opt_in_path=self.opt_in)
        self.bridge._ioctl = fake_ioctl

    def test_set_limit_sends_kind_and_module_unit(self):
        self.bridge.set_limit("stapm_w", 70)
        self.assertEqual(self.calls, [(ryzen.OP_SET_LIMIT, 70000, 1)])
        expected = {"ppt_fast_w": (90, 90000, 2), "ppt_slow_w": (80, 80000, 3),
                    "stapm_time_s": (200, 200, 4), "slow_time_s": (5, 5, 5), "tdc_a": (100, 100000, 6)}
        for kind, (value, arg, code) in expected.items():
            self.calls.clear()
            self.bridge.set_limit(kind, value)
            self.assertEqual(self.calls, [(ryzen.OP_SET_LIMIT, arg, code)], kind)
        self.assertEqual(set(expected) | {"stapm_w"}, set(ryzen.LIMIT_KINDS))

    def test_out_of_range_values_never_reach_the_module(self):
        self.calls.clear()
        for kind, value in (("stapm_w", 131), ("stapm_w", 29), ("ppt_fast_w", 64), ("tdc_a", 151), ("slow_time_s", 0),
                            ("stapm_w", True), ("stapm_w", "70"), ("stapm_w", 70.0), ("nope", 50)):
            with self.subTest(kind=kind, value=value), self.assertRaises(ValueError):
                self.bridge.set_limit(kind, value)
        for value in (-31, 1, True, "x", -5.0):
            with self.subTest(co=value), self.assertRaises(ValueError):
                self.bridge.set_co_all(value)
        for ccd, core in ((2, 0), (0, 8), (-1, 0), (True, 0)):
            with self.subTest(ccd=ccd, core=core), self.assertRaises(ValueError):
                self.bridge.get_co(ccd, core)
        self.assertEqual(self.calls, [])

    def test_co_all_is_twos_complement_and_get_co_sign_extends(self):
        self.bridge.set_co_all(-20)
        self.assertEqual(self.calls[-1], (ryzen.OP_SET_CO_ALL, 0xFFFFFFEC, 0))
        self.responses[ryzen.OP_GET_CO] = (ryzen.OK, 0xFFFFFFEC)
        self.assertEqual(self.bridge.get_co(1, 3), -20)
        self.assertEqual(self.calls[-1], (ryzen.OP_GET_CO, (1 << 28) | (3 << 20), 0))
        self.responses[ryzen.OP_GET_CO] = (ryzen.FAILED, 0)
        self.assertIsNone(self.bridge.get_co(0, 7))  # a fused-off slot answers "failed"
        self.responses[ryzen.OP_GET_CO] = (ryzen.BUSY, 0)
        with self.assertRaises(ryzen.SmuError):
            self.bridge.get_co(0, 7)  # says nothing about the slot
        self.assertEqual(self.bridge.error, "")

    def test_old_module_does_not_latch_the_ceiling(self):
        for op in (ryzen.OP_CAPS, ryzen.OP_SET_LIMIT, ryzen.OP_SET_CO_ALL, ryzen.OP_GET_CO):
            self.errors[op] = OSError(self.errno.EINVAL, "Invalid argument")
        self.assertEqual(self.bridge.caps(probe=True), 0)
        self.assertTrue(self.bridge.module_old)
        with self.assertRaises(ryzen.SmuUnsupported):
            self.bridge.set_limit("stapm_w", 70)
        self.assertEqual(self.bridge.error, "")
        self.bridge.set(83)  # the Tctl ceiling still works
        self.assertEqual(self.calls[-1], (ryzen.OP_SET_TCTL, 83, 0))

    def test_unsupported_cpu_and_refused_value_do_not_latch(self):
        self.errors[ryzen.OP_SET_LIMIT] = OSError(self.errno.EOPNOTSUPP, "Operation not supported")
        with self.assertRaises(ryzen.SmuUnsupported) as cm:
            self.bridge.set_limit("stapm_w", 70)
        self.assertFalse(cm.exception.old)
        self.errors[ryzen.OP_SET_LIMIT] = OSError(self.errno.ERANGE, "Numerical result out of range")
        with self.assertRaises(ryzen.SmuError):
            self.bridge.set_limit("stapm_w", 70)
        self.assertEqual(self.bridge.error, "")

    def test_rejected_status_does_not_latch(self):
        self.responses[ryzen.OP_SET_LIMIT] = (ryzen.UNKNOWN_CMD, 0)
        with self.assertRaises(ryzen.SmuRejected):
            self.bridge.set_limit("tdc_a", 100)
        self.assertEqual(self.bridge.error, "")
        self.bridge.set(83)
        self.assertEqual(self.calls[-1], (ryzen.OP_SET_TCTL, 83, 0))

    def test_psmu_timeout_drops_only_the_offset(self):
        # the Curve Optimizer has a mailbox of its own: when it stops answering, the Tctl ceiling
        # (MP1) keeps working and the offset is no longer offered
        self.assertTrue(self.bridge.caps(probe=True) & ryzen.CAP_CO)
        full = self.responses[ryzen.OP_CAPS][1]
        for err in (self.errno.ETIMEDOUT, self.errno.EIO):
            for op, call in ((ryzen.OP_SET_CO_ALL, lambda: self.bridge.set_co_all(-5)),
                             (ryzen.OP_GET_CO, lambda: self.bridge.get_co(0, 0))):
                with self.subTest(err=err, op=op):
                    self.bridge._caps = None
                    self.responses[ryzen.OP_CAPS] = (ryzen.OK, full)
                    self.bridge.caps(probe=True)
                    self.errors.clear()
                    self.errors[op] = OSError(err, os.strerror(err))
                    # the module marked the PSMU wedged: GET_CAPS no longer offers the offset
                    self.responses[ryzen.OP_CAPS] = (ryzen.OK, ryzen.CAP_LIMITS | ryzen.CAP_PROBED)
                    with self.assertRaises(ryzen.SmuError) as cm:
                        call()
                    self.assertNotIsInstance(cm.exception, ryzen.SmuAccessError)
                    self.assertEqual(self.bridge.error, "")
                    self.assertFalse(self.bridge.caps() & (ryzen.CAP_CO | ryzen.CAP_CO_READ))
                    self.assertTrue(self.bridge.caps() & ryzen.CAP_LIMITS)
                    self.bridge.set(83)
                    self.assertEqual(self.calls[-1], (ryzen.OP_SET_TCTL, 83, 0))

    def test_an_unready_psmu_keeps_the_offset_the_module_still_offers(self):
        # -ETIMEDOUT before anything was written does not wedge the PSMU: the module still offers
        # the offset, so the service keeps it (and can put a held offset back)
        self.assertTrue(self.bridge.caps(probe=True) & ryzen.CAP_CO)
        self.errors[ryzen.OP_SET_CO_ALL] = OSError(self.errno.ETIMEDOUT, "Connection timed out")
        with self.assertRaises(ryzen.SmuError):
            self.bridge.set_co_all(-5)
        self.assertEqual(self.bridge.error, "")
        self.assertTrue(self.bridge.caps() & ryzen.CAP_CO)
        self.assertIn((ryzen.OP_CAPS, 0, 0), self.calls)  # the module was asked again

    def test_an_mp1_latch_does_not_stop_the_offset_reset(self):
        # the module keeps the PSMU apart from MP1: a latched ceiling must not leave an undervolt
        self.bridge.set_co_all(-20)
        self.errors[ryzen.OP_SET_TCTL] = OSError(self.errno.ETIMEDOUT, "Connection timed out")
        with self.assertRaises(ryzen.SmuAccessError):
            self.bridge.set(83)
        self.assertFalse(self.bridge.available())
        with self.assertRaises(ryzen.SmuAccessError):
            self.bridge.set_co_all(-20)  # a new offset is still refused
        self.bridge.reset_co()
        self.assertEqual(self.calls[-1], (ryzen.OP_SET_CO_ALL, 0, 0))
        self.bridge.reset_co(-5)  # the firmware's own offset
        self.assertEqual(self.calls[-1], (ryzen.OP_SET_CO_ALL, 0xFFFFFFFB, 0))
        n = len(self.calls)
        for value in (1, -31, True):
            with self.assertRaises(ValueError):
                self.bridge.reset_co(value)
        self.assertEqual(len(self.calls), n)
        self.assertIn("timed out", self.bridge.error)  # still latched for everything else
        os.unlink(self.opt_in)
        with self.assertRaises(ryzen.SmuError):
            self.bridge.reset_co()  # never without the opt-in

    def test_mp1_timeout_on_a_limit_latches_like_the_ceiling(self):
        # the limits share the MP1 mailbox with the ceiling: a mailbox that stopped answering is
        # not used again for anything
        self.errors[ryzen.OP_SET_LIMIT] = OSError(self.errno.ETIMEDOUT, "Connection timed out")
        with self.assertRaises(ryzen.SmuAccessError):
            self.bridge.set_limit("stapm_w", 70)
        self.assertIn("timed out", self.bridge.error)
        with self.assertRaises(ryzen.SmuAccessError):
            self.bridge.set(83)

    def test_unknown_status_fails_a_tuning_write_only(self):
        self.responses[ryzen.OP_SET_LIMIT] = (0x42, 0)
        with self.assertRaises(ryzen.SmuRejected) as cm:
            self.bridge.set_limit("stapm_w", 70)
        self.assertEqual(str(cm.exception), "The SMU rejected the command (0x42)")
        self.assertEqual(self.bridge.error, "")
        self.bridge.set(83)
        self.assertEqual(self.calls[-1], (ryzen.OP_SET_TCTL, 83, 0))
        self.responses[ryzen.OP_SET_TCTL] = (0x42, 0)  # on the ceiling it still latches
        with self.assertRaises(ryzen.SmuAccessError):
            self.bridge.set(83)

    def test_tuning_messages_are_catalog_messages(self):
        self.responses[ryzen.OP_SET_LIMIT] = (ryzen.FAILED, 0)
        with self.assertRaises(ryzen.SmuRejected) as cm:
            self.bridge.set_limit("tdc_a", 100)
        self.assertEqual(str(cm.exception), "The SMU rejected the command (failed)")
        self.responses.pop(ryzen.OP_SET_LIMIT)
        self.errors[ryzen.OP_SET_LIMIT] = OSError(self.errno.ERANGE, "Numerical result out of range")
        with self.assertRaises(ryzen.SmuError) as cm:
            self.bridge.set_limit("ppt_slow_w", 80)
        self.assertEqual(str(cm.exception), "Invalid value for Slow boost power (slow PPT)")
        with self.assertRaises(ValueError) as cm:
            self.bridge.set_limit("tdc_a", 151)
        self.assertEqual(str(cm.exception), "Current limit (TDC) must be 20..150 A")

    def test_caps_probe_once_and_cached(self):
        self.responses[ryzen.OP_CAPS] = (ryzen.OK, ryzen.CAP_LIMITS)
        self.assertEqual(self.bridge.caps(), ryzen.CAP_LIMITS)
        self.assertEqual(self.bridge.caps(), ryzen.CAP_LIMITS)
        self.assertEqual(self.calls, [(ryzen.OP_CAPS, 0, 0)])
        self.responses[ryzen.OP_CAPS] = (ryzen.OK, ryzen.CAP_LIMITS | ryzen.CAP_PROBED)
        self.assertEqual(self.bridge.caps(probe=True), ryzen.CAP_LIMITS | ryzen.CAP_PROBED)
        self.bridge.caps(probe=True)
        self.assertEqual(self.calls, [(ryzen.OP_CAPS, 0, 0), (ryzen.OP_CAPS, 1, 0)])

    def test_no_tuning_without_the_opt_in_or_on_other_families(self):
        os.unlink(self.opt_in)
        self.assertEqual(self.bridge.caps(), 0)
        open(self.opt_in, "w").close()
        other = ryzen.BridgeSmu(family=ryzen.FAMILIES[(0x1A, 0x44)], path=self.dev, opt_in_path=self.opt_in)
        other._ioctl = self.bridge._ioctl
        self.assertEqual(other.caps(), 0)  # Fire Range: not run with this module yet
        self.assertEqual(self.calls, [])
