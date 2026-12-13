"""CPU tuning: the Tuner's write order, boot guard, re-sends and the stored values (fake bridge)."""
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from boreas import config, ryzen, tuning  # noqa: E402

ALL = ryzen.CAP_LIMITS | ryzen.CAP_CO | ryzen.CAP_CO_READ | ryzen.CAP_PROBED


class FakeBridge:
    """Records the tuning calls; checks that the boot guard is on the disk before each write."""

    def __init__(self, test, caps=ALL):
        self.test = test
        self.capbits = caps
        self.calls = []
        self.fail = {}      # kind or "co" -> exception
        self.readback = {}  # (ccd, core) -> value; missing = slot does not answer
        self.f = ryzen.FAMILIES[(0x19, 0x61)]
        self.module_old = False
        self.guard_seen = []
        self.up = True

    def available(self):
        return self.up

    def caps(self, probe=False):
        if probe:
            self.calls.append(("probe",))
        return self.capbits if self.up else 0

    def _note(self):
        self.guard_seen.append(os.path.exists(os.path.join(self.test.dir, tuning.PENDING)))

    def set_limit(self, kind, value):
        self._note()
        self.calls.append(("limit", kind, value))
        if kind in self.fail:
            raise self.fail[kind]

    def set_co_all(self, value):
        self._note()
        self.calls.append(("co", value))
        if "co" in self.fail:
            raise self.fail["co"]
        self.co = value

    def reset_co(self):
        # the offset back to 0 through the PSMU: an MP1 latch (available() False) does not stop it
        self._note()
        self.calls.append(("co", 0))
        for key in ("reset", "co"):
            if key in self.fail:
                raise self.fail[key]
        self.co = 0

    def get_co(self, ccd, core):
        self.calls.append(("get", ccd, core))
        if (ccd, core) in self.readback:
            return self.readback[(ccd, core)]
        return getattr(self, "co", 0) if (ccd, core) in ((0, 0), (1, 0)) else None

    def writes(self):
        return [c for c in self.calls if c[0] in ("limit", "co")]


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.now = [1000.0]
        p = patch.object(tuning.time, "monotonic", side_effect=lambda: self.now[0])
        p.start()
        self.addCleanup(p.stop)
        self.boot = ["boot-a"]
        p2 = patch.object(tuning.Tuner, "boot_id", side_effect=lambda: self.boot[0])
        p2.start()
        self.addCleanup(p2.stop)
        self.bridge = FakeBridge(self)
        self.t = self.tuner()

    def tuner(self):
        t = tuning.Tuner(self.bridge, state_dir=self.dir)
        t.start()
        return t

    def pending(self):
        return os.path.join(self.dir, tuning.PENDING)


class TestApply(Base):
    def test_limits_go_in_the_fixed_order_after_the_guard(self):
        self.t.apply({"tdc_a": 100, "ppt_fast_w": 90, "stapm_w": 70, "ppt_slow_w": 80,
                      "slow_time_s": 5, "stapm_time_s": 200}, None, True)
        self.assertEqual([c[1] for c in self.bridge.writes()], list(ryzen.LIMIT_ORDER))
        self.assertTrue(all(self.bridge.guard_seen))  # the file was there before every write
        with open(self.pending()) as f:
            self.assertEqual(json.load(f)["boot_id"], "boot-a")
        self.assertEqual(self.t.applied["stapm_w"], 70)
        self.assertEqual(self.t.error, "")

    def test_a_failed_write_stops_the_batch_and_never_raises(self):
        self.bridge.fail["stapm_w"] = ryzen.SmuRejected("The SMU rejected stapm_w (failed)")
        self.t.apply({"stapm_w": 70, "ppt_slow_w": 80, "stapm_time_s": 100}, -10, True)
        self.assertEqual(self.bridge.writes(), [("limit", "stapm_time_s", 100), ("limit", "stapm_w", 70)])
        self.assertTrue(self.t.error.startswith("Could not apply CPU tuning: "))
        self.assertEqual(self.t.applied, {"stapm_time_s": 100})
        self.assertEqual([e for e in self.t.drain_events() if "STAPM 70" in e],
                         ["tuning: STAPM 70: The SMU rejected stapm_w (failed)"])  # the log names it
        self.t._write_all()
        self.assertEqual(self.t.drain_events(), [])  # the same failure is logged once

    def test_removed_limit_asks_for_a_profile_write_and_is_reported(self):
        self.t.apply({"stapm_w": 70, "tdc_a": 100}, None, True)
        self.assertTrue(self.t.apply({"stapm_w": 70}, None, True))
        self.assertEqual(self.t.unrestored, {"tdc_a": 100})
        self.assertFalse(self.t.apply({"stapm_w": 70}, None, True))  # reported once
        self.assertEqual(self.t.status(True)["unrestored"], {"tdc_a": 100})
        self.t.apply({"stapm_w": 70, "tdc_a": 90}, None, True)
        self.assertEqual(self.t.unrestored, {})

    def test_off_means_no_bridge_call_and_no_state_file(self):
        self.assertFalse(self.t.apply({"stapm_w": 70}, -10, False))
        self.assertEqual(self.bridge.calls, [])
        self.assertEqual(os.listdir(self.dir), [])

    def test_unsupported_cpu_writes_nothing(self):
        self.bridge.capbits = 0
        self.t.apply({"stapm_w": 70}, -10, True)
        self.assertEqual(self.bridge.writes(), [])
        self.assertFalse(os.path.exists(self.pending()))

    def test_no_values_no_guard(self):
        self.t.apply({}, None, True)
        self.assertEqual(self.bridge.writes(), [])
        self.assertFalse(os.path.exists(self.pending()))

    def test_switching_on_probes_the_offset_even_without_values(self):
        # otherwise the card would never learn that the offset slider can be shown
        self.t.apply({}, None, True)
        self.assertEqual(self.bridge.calls, [("probe",)])


class TestCurveOptimizer(Base):
    def test_offset_is_probed_written_and_read_back(self):
        self.t.apply({}, -15, True)
        self.assertIn(("probe",), self.bridge.calls)
        self.assertEqual(self.bridge.writes(), [("co", -15)])
        self.assertEqual(self.t.co_readback, {"ccd0": -15, "ccd1": -15})
        self.assertEqual(self.t.error, "")
        st = self.t.status(True)["co"]
        self.assertEqual((st["supported"], st["applied"], st["min"], st["max"]), (True, -15, -30, 0))
        self.assertEqual(st["pending_seconds"], int(tuning.STABLE_SECONDS))

    def test_fused_slot_zero_is_skipped(self):
        answers = {(0, 1): -10, (1, 2): -10}  # slot 0 fused off on both CCDs
        self.bridge.get_co = lambda ccd, core: answers.get((ccd, core))
        self.t.apply({}, -10, True)
        self.assertEqual(self.t.co_readback, {"ccd0": -10, "ccd1": -10})
        self.assertEqual(self.t.error, "")

    def test_readback_mismatch_sets_error_without_raising_or_repeating(self):
        self.bridge.readback = {(0, 0): 0, (1, 0): 0}
        self.t.apply({}, -20, True)
        self.assertEqual(self.t.error, tuning.CO_NOT_TAKEN)
        self.assertEqual(self.bridge.writes(), [("co", -20)])

    def test_none_after_an_offset_writes_one_zero(self):
        self.t.apply({}, -20, True)
        self.bridge.calls.clear()
        self.t.apply({}, None, True)
        self.assertEqual(self.bridge.writes(), [("co", 0)])
        self.bridge.calls.clear()
        self.t.apply({}, None, True)
        self.assertEqual(self.bridge.writes(), [])

    def test_a_restarted_service_still_puts_the_offset_back(self):
        self.t.apply({}, -20, True)
        restarted = self.tuner()  # same boot: what the SMU holds is read from the state file
        self.bridge.calls.clear()
        restarted.apply({}, None, True)
        self.assertEqual(self.bridge.writes(), [("co", 0)])

    def test_held_values_of_an_earlier_boot_are_forgotten(self):
        self.t.apply({}, -20, True)
        self.t.tick()
        self.now[0] += tuning.STABLE_SECONDS
        self.t.tick()  # stable: a reboot after this is not a crash
        self.boot[0] = "boot-b"
        later = self.tuner()
        self.assertIsNone(later.co_applied)
        self.assertEqual(later.suspended, "")

    def test_a_dropped_co_cap_still_puts_the_held_offset_back(self):
        self.t.apply({}, -20, True)
        self.bridge.capbits = ryzen.CAP_LIMITS | ryzen.CAP_PROBED  # PSMU offer gone after a timeout
        self.bridge.calls.clear()
        self.t.apply({}, None, True)  # a mode without an offset
        self.assertEqual(self.bridge.writes(), [("co", 0)])
        self.assertIsNone(self.t.co_applied)
        self.assertEqual(self.t.error, "")

    def test_a_held_offset_that_cannot_be_reset_is_reported(self):
        self.t.apply({}, -20, True)
        self.bridge.capbits = ryzen.CAP_LIMITS | ryzen.CAP_PROBED
        self.bridge.fail["reset"] = ryzen.SmuUnsupported("CPU tuning is not supported on this device")
        self.t.apply({}, None, True)
        self.assertEqual(self.t.co_applied, -20)
        self.assertTrue(self.t.error.startswith("Could not apply CPU tuning: "))
        self.assertTrue(any("-20" in e for e in self.t.drain_events()))

    def test_offset_without_co_support_is_an_error_not_a_write(self):
        self.bridge.capbits = ryzen.CAP_LIMITS | ryzen.CAP_PROBED
        self.t.apply({}, -10, True)
        self.assertEqual(self.bridge.writes(), [])
        self.assertIn("did not take", self.t.error)


class TestBootGuard(Base):
    def test_stable_after_120_seconds(self):
        self.t.apply({"stapm_w": 70}, -10, True)
        self.assertTrue(os.path.exists(self.pending()))
        self.now[0] += tuning.STABLE_SECONDS - 1
        self.t.tick()
        self.assertTrue(os.path.exists(self.pending()))
        self.now[0] += 1
        self.t.tick()
        self.assertFalse(os.path.exists(self.pending()))
        self.assertTrue(self.t.status(True)["co"]["stable"])

    def test_clean_stop_removes_the_guard_and_the_offset(self):
        self.t.apply({"stapm_w": 70}, -10, True)
        self.bridge.calls.clear()
        self.t.shutdown()
        self.assertFalse(os.path.exists(self.pending()))
        self.assertEqual(self.bridge.writes(), [("co", 0)])

    def test_unfinished_boot_suspends_and_writes_nothing(self):
        self.t.apply({"stapm_w": 70}, -25, True)  # then the machine froze
        self.boot[0] = "boot-b"
        self.bridge.calls.clear()
        t = self.tuner()
        self.assertEqual(t.suspended, tuning.SUSPENDED)
        self.assertFalse(os.path.exists(self.pending()))
        t.apply({"stapm_w": 70}, -25, True)
        self.assertEqual(self.bridge.calls, [])
        self.assertEqual(t.status(True)["suspended"], tuning.SUSPENDED)

    def test_same_boot_restart_applies_normally(self):
        self.t.apply({"stapm_w": 70}, None, True)
        self.bridge.calls.clear()
        t = self.tuner()
        self.assertEqual(t.suspended, "")
        t.apply({"stapm_w": 70}, None, True)
        self.assertEqual(self.bridge.writes(), [("limit", "stapm_w", 70)])

    def test_the_pause_survives_restarts_and_reboots_until_resumed(self):
        self.t.apply({"stapm_w": 70}, -30, True)  # then the machine froze
        self.boot[0] = "boot-b"
        self.bridge.calls.clear()
        t = self.tuner()
        self.assertEqual(t.suspended, tuning.SUSPENDED)
        t.apply({"stapm_w": 70}, -30, True)
        restarted = self.tuner()  # Restart=on-failure, an update, systemctl restart
        self.assertEqual(restarted.suspended, tuning.SUSPENDED)
        restarted.apply({"stapm_w": 70}, -30, True)
        restarted.shutdown()
        self.boot[0] = "boot-c"  # a clean reboot
        later = self.tuner()
        self.assertEqual(later.suspended, tuning.SUSPENDED)
        later.apply({"stapm_w": 70}, -30, True)
        self.assertEqual(self.bridge.writes(), [])
        later.resume()
        later.apply({"stapm_w": 70}, -30, True)
        self.assertEqual(self.bridge.writes(), [("limit", "stapm_w", 70), ("co", -30)])
        self.assertEqual(self.tuner().suspended, "")  # resumed: a restart in this boot writes again

    def test_resume_applies_and_arms_again(self):
        self.t.apply({}, -25, True)
        self.boot[0] = "boot-b"
        t = self.tuner()
        t.resume()
        self.bridge.calls.clear()
        t.apply({}, -25, True)
        self.assertEqual(self.bridge.writes(), [("co", -25)])
        with open(self.pending()) as f:
            self.assertEqual(json.load(f)["boot_id"], "boot-b")

    def test_a_new_offset_arms_the_guard_again(self):
        self.t.apply({}, -10, True)
        self.now[0] += tuning.STABLE_SECONDS
        self.t.tick()
        self.assertFalse(os.path.exists(self.pending()))
        self.t.apply({}, -10, True)  # same values, already stable: no new guard
        self.assertFalse(os.path.exists(self.pending()))
        self.t.apply({}, -20, True)
        self.assertTrue(os.path.exists(self.pending()))

    def test_guard_that_cannot_be_written_blocks_the_writes(self):
        with patch.object(self.t, "_write", side_effect=OSError(28, "No space left on device")):
            self.t.apply({"stapm_w": 70}, -10, True)
        self.assertEqual(self.bridge.writes(), [])
        self.assertIn("No space left", self.t.error)


class TestResend(Base):
    def test_resend_after_the_profile_reset_then_periodically(self):
        self.t.apply({"stapm_w": 70}, None, True)
        self.bridge.calls.clear()
        times = []
        for step in range(130):
            self.now[0] += 1
            n = len(self.bridge.writes())
            self.t.tick()
            if len(self.bridge.writes()) > n:
                times.append(step + 1)
        self.assertEqual(times, [5, 12, 72])
        self.assertNotIn(("get", 0, 0), self.bridge.calls)  # no read-back on a re-send

    def test_resends_do_not_rewrite_the_held_file_when_nothing_changed(self):
        self.t.apply({"stapm_w": 70}, -10, True)
        held = os.path.join(self.dir, tuning.HELD)
        self.assertTrue(os.path.exists(held))
        with patch.object(self.t, "_write", wraps=self.t._write) as write:
            for _ in range(200):
                self.now[0] += 1
                self.t.tick()
            self.assertGreaterEqual(len(self.bridge.writes()), 3)  # the re-sends went out
            self.assertNotIn(tuning.HELD, [c.args[0] for c in write.call_args_list])
            self.t.apply({"stapm_w": 75}, -10, True)  # a new value: written once
            self.assertEqual([c.args[0] for c in write.call_args_list].count(tuning.HELD), 1)

    def test_unrestored_limits_survive_a_service_restart(self):
        self.t.apply({"stapm_w": 70, "tdc_a": 100}, None, True)
        self.assertTrue(self.t.release())
        self.assertEqual(self.t.unrestored, {"stapm_w": 70, "tdc_a": 100})
        restarted = self.tuner()  # same boot
        self.assertEqual(restarted.unrestored, {"stapm_w": 70, "tdc_a": 100})
        self.assertEqual(restarted.status(False)["unrestored"], {"stapm_w": 70, "tdc_a": 100})
        self.boot[0] = "boot-b"  # a restart gave the firmware's values back
        self.assertEqual(self.tuner().unrestored, {})

    def test_a_busy_limit_on_a_mode_switch_still_removes_the_offset(self):
        self.t.apply({"stapm_w": 60}, -20, True)
        self.bridge.fail["stapm_w"] = ryzen.SmuBusy("The BIOS is using the SMU mailbox (busy)")
        self.bridge.calls.clear()
        self.t.apply({"stapm_w": 60}, None, True)  # mode B: no offset
        self.assertIn(("co", 0), self.bridge.writes())
        self.assertIsNone(self.t.co_applied)
        self.assertIn("busy", self.t.error)

    def test_a_transient_failure_does_not_stick_in_the_resends(self):
        self.bridge.fail["stapm_w"] = ryzen.SmuBusy("The BIOS is using the SMU mailbox (busy)")
        self.t.apply({"stapm_w": 60}, -20, True)
        self.assertEqual(self.bridge.writes(), [("limit", "stapm_w", 60)])  # no undervolt after a failed limit
        del self.bridge.fail["stapm_w"]
        self.bridge.calls.clear()
        self.now[0] += tuning.RESEND_AFTER[0]
        self.t.tick()
        self.assertEqual(self.bridge.writes(), [("limit", "stapm_w", 60), ("co", -20)])
        self.assertEqual(self.t.co_applied, -20)
        self.assertEqual(self.t.error, "")

    def test_a_refused_offset_is_not_rewritten_by_the_resends(self):
        self.bridge.readback = {(0, 0): 0, (1, 0): 0}
        self.t.apply({"stapm_w": 60}, -20, True)
        self.bridge.calls.clear()
        self.now[0] += tuning.RESEND_AFTER[0]
        self.t.tick()
        self.assertEqual(self.bridge.writes(), [("limit", "stapm_w", 60)])
        self.assertEqual(self.t.error, tuning.CO_NOT_TAKEN)

    def test_release_resets_the_offset_past_an_mp1_latch(self):
        self.t.apply({}, -20, True)
        self.bridge.up = False  # an MP1 fault latched the bridge: available() is False
        self.bridge.calls.clear()
        self.t.release()
        self.assertEqual(self.bridge.writes(), [("co", 0)])
        self.assertIsNone(self.t.co_applied)

    def test_shutdown_resets_the_offset_past_an_mp1_latch(self):
        self.t.apply({}, -20, True)
        self.bridge.up = False
        self.bridge.calls.clear()
        self.t.shutdown()
        self.assertEqual(self.bridge.writes(), [("co", 0)])

    def test_an_offset_release_cannot_reset_is_reported_not_skipped(self):
        self.t.apply({}, -20, True)
        self.bridge.up = False
        self.bridge.fail["reset"] = ryzen.SmuAccessError("SMU bridge disabled: SMU opt-in is gone")
        self.t.drain_events()
        self.t.release()
        self.assertEqual(self.t.co_applied, -20)
        self.assertTrue(self.t.error.startswith("Could not apply CPU tuning: "))
        self.assertTrue(any("-20" in e for e in self.t.drain_events()))
        self.t.shutdown()
        self.assertTrue(any("-20" in e for e in self.t.drain_events()))

    def test_release_stops_the_resend_and_resets_the_offset(self):
        self.t.apply({"stapm_w": 70}, -10, True)
        self.bridge.calls.clear()
        self.assertTrue(self.t.release())  # limits were held: the caller rewrites the profile
        self.assertEqual(self.bridge.writes(), [("co", 0)])
        self.assertFalse(os.path.exists(self.pending()))
        self.bridge.calls.clear()
        for _ in range(100):
            self.now[0] += 1
            self.t.tick()
        self.assertEqual(self.bridge.calls, [])


class TestChecks(unittest.TestCase):
    def test_check_limits(self):
        self.assertEqual(tuning.check_limits({"stapm_w": 70, "ppt_slow_w": 80}), {"stapm_w": 70, "ppt_slow_w": 80})
        for bad in ([], {"edc_a": 100}, {"stapm_w": True}, {"stapm_w": "70"}, {"stapm_w": 200},
                    {"tdc_a": 10}, {"stapm_w": 90, "ppt_fast_w": 80}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                tuning.check_limits(bad)

    def test_check_co(self):
        self.assertEqual(tuning.check_co(-30), -30)
        self.assertIsNone(tuning.check_co(0))
        self.assertIsNone(tuning.check_co(None))
        for bad in (-31, 1, True, "5", -5.0):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                tuning.check_co(bad)


class TestConfig(unittest.TestCase):
    def test_sanitize_mode_keeps_only_valid_tuning_values(self):
        entry = config._mode_entry(0, "Balanced")
        self.assertEqual((entry["smu_limits"], entry["co_all"]), ({}, None))
        entry.update(smu_limits={"stapm_w": 70, "tdc_a": 999, "edc_a": 100, "ppt_fast_w": True,
                                 "slow_time_s": "5"}, co_all=-12)
        config.sanitize_mode(entry)
        self.assertEqual(entry["smu_limits"], {"stapm_w": 70})
        self.assertEqual(entry["co_all"], -12)
        for bad in (-31, 3, True, "x", 0):
            entry["co_all"] = bad
            config.sanitize_mode(entry)
            self.assertIsNone(entry["co_all"], bad)
        entry["smu_limits"] = ["x"]
        config.sanitize_mode(entry)
        self.assertEqual(entry["smu_limits"], {})

    def test_cpu_tuning_is_off_by_default_and_must_be_a_bool(self):
        self.assertIs(config.DEFAULT["cpu_tuning"], False)
        for value, expected in ((True, True), (1, False), ("yes", False), (None, False)):
            data = {"modes": {"0": config._mode_entry(0, "Balanced")}, "cpu_tuning": value}
            config.sanitize_settings(data)
            self.assertIs(data["cpu_tuning"], expected)

    def test_mode_fields_type_check(self):
        config.check_mode_fields({"smu_limits": {"stapm_w": 70}, "co_all": -5})
        config.check_mode_fields({"co_all": None})
        for bad in ({"smu_limits": {"stapm_w": True}}, {"smu_limits": {"x": 1}}, {"smu_limits": []},
                    {"co_all": "5"}, {"co_all": False}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                config.check_mode_fields(bad)


if __name__ == "__main__":
    unittest.main()
