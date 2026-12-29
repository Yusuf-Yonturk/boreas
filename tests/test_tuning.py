"""CPU tuning: the Tuner's write order, boot guard, re-sends and the stored values (fake bridge)."""
import json
import os
import subprocess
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

    def reset_co(self, value=0):
        # the offset back through the PSMU: an MP1 latch (available() False) does not stop it
        self._note()
        self.calls.append(("co", value))
        for key in ("reset", "co"):
            if key in self.fail:
                raise self.fail[key]
        self.co = value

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
        self.slept = [50.0]
        p = patch.object(tuning.time, "clock_gettime", side_effect=lambda _clock: self.now[0] + self.slept[0])
        p.start()
        self.addCleanup(p.stop)
        self.boot = ["boot-a"]
        p2 = patch.object(tuning.Tuner, "boot_id", side_effect=lambda: self.boot[0])
        p2.start()
        self.addCleanup(p2.stop)
        p = patch.object(tuning.KernelLog, "open", return_value=False)  # never the host's log
        p.start()
        self.addCleanup(p.stop)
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

    def test_the_firmware_offset_comes_back(self):
        for how in ("mode", "off", "stop", "restarted service"):
            with self.subTest(how=how):
                self.bridge.co = -5  # set in the BIOS
                self.t = self.tuner()
                self.t.apply({}, -20, True)
                self.assertEqual(self.t.status(True)["co"]["before"], -5)
                if how == "restarted service":
                    self.t = self.tuner()
                self.bridge.calls.clear()
                if how == "off":
                    self.t.release()
                elif how == "stop":
                    self.t.shutdown()
                else:
                    self.t.apply({}, None, True)
                self.assertEqual(self.bridge.writes(), [("co", -5)])
                self.assertEqual(self.t.error, "")
                self.assertFalse(os.path.exists(os.path.join(self.dir, tuning.HELD)))

    def test_the_firmware_offset_is_on_the_disk_before_it_is_overwritten(self):
        self.bridge.co = -5
        seen = []

        def write(value):
            with open(os.path.join(self.dir, tuning.HELD)) as f:
                seen.append(json.load(f)["before"])
        self.bridge.set_co_all = write
        self.t.apply({}, -20, True)
        self.assertEqual(seen, [-5])

    def test_firmware_offsets_that_cannot_be_put_back_are_left_alone(self):
        for answers in ({(0, 0): -5, (1, 0): -8}, {(0, 0): 7, (1, 0): 7}):  # per CCD; outside the range
            with self.subTest(answers=answers):
                self.t = self.tuner()
                self.bridge.readback = answers
                self.bridge.calls.clear()
                self.t.apply({"stapm_w": 70}, -20, True)
                self.now[0] += tuning.RESEND_AFTER[0]
                self.t.tick()
                self.assertEqual(self.bridge.writes(), [("limit", "stapm_w", 70)] * 2)  # the limits still count
                self.assertEqual(self.t.error, tuning.CO_PER_CORE)
                self.assertIsNone(self.t.co_before)
                self.assertTrue(any("before the first write" in e for e in self.t.drain_events()))
                self.t.release()
                self.assertNotIn("co", [c[0] for c in self.bridge.writes()])

    def test_a_failed_read_of_the_firmware_offset_never_loses_it(self):
        real = self.bridge.get_co
        for fails, first in ((1, [("co", -20)]), (99, [])):  # a short lock of the BIOS; a longer one
            with self.subTest(fails=fails):
                self.t = self.tuner()
                self.bridge.co = -5
                self.bridge.calls.clear()
                left = [fails]

                def get_co(ccd, core):
                    if (ccd, core) == (1, 0) and left[0]:
                        left[0] -= 1
                        raise ryzen.SmuBusy("busy")
                    return real(ccd, core)
                self.bridge.get_co = get_co
                self.t.apply({}, -20, True)
                self.assertEqual(self.bridge.writes(), first)
                self.assertEqual("busy" in self.t.error, not first)
                left[0] = 0
                self.now[0] += tuning.RESEND_AFTER[0]
                self.t.tick()  # tries again
                self.assertEqual((self.t.error, self.t.co_applied, self.t.co_before), ("", -20, -5))
                self.t.release()
                self.assertEqual(self.bridge.co, -5)

    def test_an_offset_nothing_is_known_about_goes_back_to_zero(self):
        self.bridge.get_co = lambda ccd, core: None
        self.t.apply({}, -20, True)
        self.bridge.calls.clear()
        self.t.release()
        self.assertEqual(self.bridge.writes(), [("co", 0)])

    def test_an_offset_that_stays_keeps_the_firmware_value(self):
        self.bridge.co = -5
        self.t.apply({}, -20, True)
        self.bridge.readback = {(0, 0): -20, (1, 0): -20}  # the reset does nothing
        self.t.apply({}, None, True)
        self.assertEqual((self.t.error, self.t.co_applied, self.t.co_before), (tuning.CO_NOT_TAKEN, -20, -5))
        self.bridge.readback = {}
        self.t.apply({}, None, True)
        self.assertEqual((self.t.error, self.t.co_applied, self.bridge.co), ("", None, -5))

    def test_a_resend_does_not_forget_an_offset_that_stayed(self):
        self.bridge.co = -5
        self.t.apply({"stapm_w": 70}, -20, True)
        self.bridge.readback = {(0, 0): -20, (1, 0): -20}  # the reset does nothing
        self.t.apply({"stapm_w": 70}, None, True)
        self.now[0] += tuning.RESEND_AFTER[0]
        self.t.tick()  # the limit keeps the re-sends going
        self.assertEqual((self.t.error, self.t.co_applied, self.t.co_before), (tuning.CO_NOT_TAKEN, -20, -5))
        self.bridge.readback = {}
        self.t.apply({"stapm_w": 70}, None, True)
        self.assertEqual((self.t.error, self.t.co_applied, self.bridge.co), ("", None, -5))

    def test_a_mailbox_that_stopped_answering_is_not_asked_again(self):
        gone = ryzen.SmuUnsupported("The CPU did not take the Curve Optimizer offset")
        with patch.object(self.bridge, "get_co", side_effect=gone) as get:
            self.t.apply({}, -20, True)
        get.assert_called_once()
        self.assertEqual(self.t.error, f"Could not apply CPU tuning: {gone}")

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


HW = "[Hardware Error]: "
# as drivers/edac/mce_amd.c prints them, and as mce/core.c does without that driver
DECODED = [HW + "Corrected error, no action required.",
           HW + "CPU:5 (19:61:2) MC5_STATUS[-|CE|MiscV|AddrV|-|-|SyndV|-|-|-]: 0x982000000002080b",
           HW + "Error Addr: 0x0000000000000000",
           HW + "IPID: 0x000500b000000000, Syndrome: 0x000000004d000000",
           HW + "Execution Unit Ext. Error Code: 0"]
RAW = ["mce: " + HW + "CPU 7: Machine Check: 0 Bank 1: bea0000000000108",
       "mce: " + HW + "TSC 0 ADDR 1ffffc0 SYND 4d000000 IPID 100b000000000 "]


class TestCoreErrors(Base):
    def test_only_core_units_count(self):
        def found(lines):
            return tuning.CoreErrors().feed(lines)
        self.assertEqual(found(DECODED + RAW), ["5", "7"])
        for ipid in ("0x0000009600050f00",   # memory controller
                     "0x0002002e00000000",   # data fabric
                     "0x0001000100000000",   # SMU
                     "0x000700b000000000"):  # L3
            self.assertEqual(found([DECODED[1], HW + f"IPID: {ipid}, Syndrome: 0x0"]), [], ipid)
        self.assertEqual(found(DECODED[:3]), [])  # no unit named: not blamed on the core
        self.assertEqual(found(["usb 1-1: CPU:5 IPID: 0x000500b000000000"]), [])

    def test_a_record_may_arrive_in_two_reads(self):
        c = tuning.CoreErrors()
        self.assertEqual((c.feed(DECODED[:2]), c.feed(DECODED[2:])), ([], ["5"]))

    def test_the_log_gives_only_kernel_messages(self):
        records = [b"3,10,500,-;first\n SUBSYSTEM=x\n", BrokenPipeError(), b"11,11,501,-;from a program\n",
                   b"4,12,502,c;second; with a semicolon\n", BlockingIOError(), OSError(5, "io")]

        def read(_fd, _n):
            r = records.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        log = tuning.KernelLog()
        self.assertIsNone(log.read())  # not open
        log.fd = os.open(os.devnull, os.O_RDONLY)
        with patch.object(tuning.os, "read", read):
            self.assertEqual(log.read(), ["first", "second; with a semicolon"])
            self.assertIsNone(log.read())
        self.assertIsNone(log.fd)

    def watch(self, *reads):
        """The kernel log answers one entry per tick."""
        self.t.log.open = lambda end=True: setattr(self.t.log, "fd", 1) or True
        self.t.log.close = lambda: None
        self.t.log.read = iter(reads).__next__

    def test_an_error_with_an_offset_warns_and_changes_nothing(self):
        self.watch([], DECODED, [])
        self.t.apply({"stapm_w": 70}, -20, True)
        self.t.tick()
        self.assertEqual(self.t.status(True)["warning"], "")
        self.bridge.calls.clear()
        self.t.tick()
        self.t.tick()
        st = self.t.status(True)
        self.assertEqual((st["warning"], st["error"], st["co"]["errors"], st["co"]["applied"]),
                         (tuning.CORE_ERROR, "", 1, -20))
        self.assertEqual(self.bridge.writes(), [])
        self.assertTrue(any("CPU 5" in e for e in self.t.drain_events()))
        self.t.apply({"stapm_w": 70}, -20, True)
        self.assertEqual(self.t.status(True)["warning"], tuning.CORE_ERROR)  # the same offset
        self.t.apply({"stapm_w": 70}, None, True)
        self.assertEqual(self.t.status(True)["warning"], tuning.CORE_ERROR)  # another mode; the daemon says when it is over
        self.t.release()
        self.assertEqual(self.t.status(True)["warning"], "")

    def test_without_an_offset_the_log_is_not_read(self):
        self.t.log.open = self.t.log.read = lambda **k: self.fail("read")
        self.t.apply({"stapm_w": 70}, None, True)
        self.t.tick()
        self.assertFalse(self.t.status(True)["co"]["log_unreadable"])

    def test_an_unreadable_log_is_said(self):
        for reads in ((), (None,)):  # it cannot be opened; it stops answering
            with self.subTest(reads=reads):
                self.t = self.tuner()
                if reads:
                    self.watch(*reads)
                else:
                    self.t.log.open = lambda end=True: False
                self.t.apply({}, -20, True)
                self.t.tick()
                self.assertTrue(self.t.status(True)["co"]["log_unreadable"])
                self.assertEqual(self.t.status(True)["warning"], "")
                self.t.log.open = lambda end=True: False
                self.t.log.fd = None  # a log that fails is closed
                for _ in range(5):
                    self.now[0] += tuning.RESEND_PERIOD
                    self.t.tick()
                self.assertEqual(len([e for e in self.t.drain_events() if "kernel log" in e]), 1)  # once

    def test_the_log_is_read_from_its_end_or_its_start(self):
        path = os.path.join(self.dir, "kmsg")
        with open(path, "w") as f:
            f.write("3,1,5,-;old\n")
        patch.stopall()
        with patch.object(tuning.hw, "p", return_value=path):
            log = tuning.KernelLog()
            self.addCleanup(log.close)
            self.assertTrue(log.open())
            self.assertEqual(log.read(), [])
            self.assertTrue(log.open(end=False))
            self.assertEqual(log.read(), ["old"])
            with open(path, "w") as f:
                f.write("3,1,5,-;" + DECODED[1] + "\n")
            with patch.object(tuning.CoreErrors, "feed", side_effect=list):
                self.assertEqual(tuning.last_boot_errors("ab", None), [DECODED[1]])  # what this boot logged

    def test_a_crash_with_an_offset_is_remembered_a_clean_stop_is_not(self):
        self.now[0] = 777.0
        self.t.apply({}, -20, True)
        self.now[0] += 5
        self.t.apply({}, -20, True)  # the same offset: the time stays
        self.now[0] += tuning.STABLE_SECONDS
        self.t.tick()  # past the guard: only the held file knows
        self.assertIsNone(self.tuner().crashed)  # the same boot
        self.boot[0] = "boot-b"
        self.assertEqual(self.tuner().crashed, ("boot-a", -20, 777.0))
        self.assertIsNone(self.tuner().crashed)
        self.t = self.tuner()
        self.t.apply({}, -20, True)
        self.t.shutdown()
        self.boot[0] = "boot-c"
        self.assertIsNone(self.tuner().crashed)

    def test_the_last_boot_is_read_from_the_journal(self):
        def journal(at, cpu):
            return [f"[{at:12.6f}] host kernel: {line}".replace("CPU:5", f"CPU:{cpu}") for line in DECODED]
        text = "\n".join(journal(0.9, 3) + journal(777.4, 5) + journal(12345.6, 7))  # 3: the crash before
        out = subprocess.CompletedProcess([], 0, stdout=text, stderr="")
        with patch.object(tuning.KernelLog, "open", return_value=False), \
                patch.object(tuning.subprocess, "run", return_value=out) as run:
            self.assertEqual(tuning.last_boot_errors("ab-cd", 777.5), ["5", "7"])
            self.assertEqual(run.call_args.args[0][-4:], ["-o", "short-monotonic", "-b", "abcd"])
            run.reset_mock()
            self.assertEqual(tuning.last_boot_errors("ab-cd", None), [])  # may be from the crash before
            run.assert_not_called()
        with patch.object(tuning.KernelLog, "open", return_value=False), \
                patch.object(tuning.subprocess, "run", side_effect=FileNotFoundError):
            self.assertEqual(tuning.last_boot_errors("ab-cd", 777.5), [])


class TestBootGuard(Base):
    def test_an_offset_written_late_is_guarded_from_then_on(self):
        busy = [True]
        real = self.bridge.get_co

        def get_co(ccd, core):
            if busy[0]:
                raise ryzen.SmuBusy("busy")
            return real(ccd, core)
        self.bridge.get_co = get_co
        self.t.apply({"stapm_w": 70}, -20, True)
        while self.now[0] < 1000 + 2 * tuning.STABLE_SECONDS:
            self.now[0] += 5
            self.t.tick()
        self.assertTrue(self.t.stable)  # the limit alone
        busy[0] = False
        self.now[0] += tuning.RESEND_PERIOD
        self.t.tick()
        self.assertEqual((self.bridge.writes()[-1], self.bridge.guard_seen[-1]), (("co", -20), True))
        self.assertEqual((self.t.stable, self.t.co_readback), (False, {"ccd0": -20, "ccd1": -20}))
        self.boot[0] = "boot-b"
        self.assertTrue(self.tuner().suspended)

    def test_values_that_were_away_have_to_prove_themselves_again(self):
        for limits, co in (({}, -20), ({"stapm_w": 70}, None), ({"stapm_w": 70}, -20)):
            with self.subTest(limits=limits, co=co):
                self.boot[0] += "x"
                self.t = self.tuner()
                self.t.resume()
                self.t.apply(limits, co, True)
                self.now[0] += 10
                self.t.apply({}, None, True)
                self.now[0] += tuning.STABLE_SECONDS
                self.t.tick()  # the time ran out without the values
                self.bridge.guard_seen.clear()
                self.t.apply(limits, co, True)
                self.assertEqual((set(self.bridge.guard_seen), self.t.stable), ({True}, False))
                self.boot[0] += "y"
                self.assertTrue(self.tuner().suspended)

    def test_a_refused_value_is_not_stable(self):
        for key, limits, co in (("co", {}, -20), ("stapm_w", {"stapm_w": 70}, None)):
            with self.subTest(key=key):
                self.boot[0] += "x"
                self.t = self.tuner()
                self.bridge.fail[key] = ryzen.SmuBusy("busy")
                self.t.apply(limits, co, True)
                for _ in range(300):
                    self.now[0] += 1
                    self.t.tick()
                self.assertFalse(self.t.stable)
                self.bridge.fail.clear()
                self.bridge.guard_seen.clear()
                self.now[0] += tuning.RESEND_PERIOD
                self.t.tick()
                self.assertEqual((self.bridge.guard_seen, self.t.stable, self.t.error), ([True], False, ""))
                self.t.shutdown()

    def test_a_value_refused_for_good_does_not_keep_the_guard(self):
        for key, limits, co in (("co", {"stapm_w": 60}, -20), ("tdc_a", {"stapm_w": 60, "tdc_a": 90}, None),
                                ("co", {}, -20), ("stapm_w", {"stapm_w": 60}, None)):
            with self.subTest(key=key, limits=limits):
                self.boot[0] += "x"
                self.t = self.tuner()
                self.bridge.fail = {key: ryzen.SmuRejected("no")}
                self.t.apply(limits, co, True)
                self.assertEqual(os.path.exists(self.pending()), len(limits) + (co is not None) > 1)
                for _ in range(400):
                    self.now[0] += 1
                    self.t.tick()
                self.assertFalse(os.path.exists(self.pending()))
                self.assertIn("no", self.t.error)
                self.assertTrue(all(self.bridge.guard_seen[-1:]))  # each try was guarded
                self.boot[0] += "y"
                self.assertFalse(self.tuner().suspended)

    def test_a_refusal_after_a_restart_keeps_the_guard_of_what_is_held(self):
        self.t.apply({"stapm_w": 60}, -20, True)
        self.bridge.fail["reset"] = ryzen.SmuBusy("busy")
        self.t.shutdown()  # the offset stays on the CPU
        self.t = self.tuner()
        self.bridge.fail = {"stapm_w": ryzen.SmuBusy("busy")}
        self.t.apply({"stapm_w": 60}, -20, True)
        self.assertTrue(os.path.exists(self.pending()))
        for _ in range(int(tuning.STABLE_SECONDS) + 60):
            self.now[0] += 1
            self.t.tick()
        self.assertFalse(os.path.exists(self.pending()))  # and still not for ever

    def test_a_mode_without_an_undervolt_gets_none_when_the_bridge_is_off(self):
        self.t.apply({"stapm_w": 60}, -20, True)
        self.bridge.up = False  # the ceiling's mailbox stopped answering
        self.t.apply({}, None, True)
        self.assertEqual((self.bridge.co, self.t.co_applied, self.t.active), (0, None, False))

    def test_tuning_off_says_when_the_offset_stayed(self):
        self.t.apply({}, -20, True)
        self.bridge.readback = {(0, 0): -20, (1, 0): -20}  # the reset does nothing
        self.t.release()
        self.assertEqual((self.t.error, self.t.co_applied), (tuning.CO_NOT_TAKEN, -20))
        self.assertTrue(os.path.exists(self.pending()))

    def test_a_failed_reset_is_tried_again(self):
        for enabled in (True, False):  # a mode without tuning; tuning switched off
            with self.subTest(enabled=enabled):
                self.t.apply({}, -20, True)
                self.bridge.fail["reset"] = ryzen.SmuBusy("busy")
                self.t.apply({}, None, enabled)
                self.assertEqual((self.bridge.co, self.t.active), (-20, True))
                self.assertTrue(os.path.exists(self.pending()))  # still on: a freeze pauses the next start
                self.bridge.fail.clear()
                self.now[0] += tuning.RESEND_AFTER[0]
                self.t.tick()
                self.assertEqual((self.bridge.co, self.t.co_applied, self.t.error), (0, None, ""))
                self.assertEqual((self.t.active, self.t.resend_at), (False, []))
                self.assertFalse(os.path.exists(self.pending()))

    def test_an_offset_that_is_not_written_is_not_in_the_guard(self):
        self.bridge.readback = {(0, 0): -5, (1, 0): -8}  # CO_PER_CORE
        self.t.apply({}, -20, True)
        self.assertFalse(os.path.exists(self.pending()))
        self.t.apply({"stapm_w": 70}, -20, True)
        with open(self.pending()) as f:
            self.assertIsNone(json.load(f)["co"])
        self.boot[0] = "boot-b"
        self.assertIsNone(self.tuner().crashed)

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

    def stable_then_sleep(self):
        self.t.apply({"stapm_w": 70}, -10, True)
        self.now[0] += tuning.STABLE_SECONDS
        self.t.tick()
        self.assertFalse(os.path.exists(self.pending()))
        self.slept[0] += 3600
        self.bridge.guard_seen.clear()

    def test_the_first_write_after_a_sleep_is_guarded_again(self):
        for path in ("resend", "reapply"):
            with self.subTest(path=path):
                self.t = self.tuner()
                self.stable_then_sleep()
                if path == "resend":
                    self.now[0] += tuning.RESEND_PERIOD
                    self.t.tick()
                else:
                    self.t.apply({"stapm_w": 70}, -10, True)
                self.assertTrue(self.bridge.guard_seen and all(self.bridge.guard_seen))
                self.assertFalse(self.t.stable)
                self.now[0] += tuning.STABLE_SECONDS
                self.t.tick()
                self.assertFalse(os.path.exists(self.pending()))

    def test_a_freeze_after_a_sleep_pauses_the_next_boot(self):
        self.stable_then_sleep()
        self.t.apply({"stapm_w": 70}, -10, True)
        self.boot[0] = "boot-b"
        self.assertEqual(self.tuner().suspended, tuning.SUSPENDED)

    def test_without_a_guard_file_nothing_is_written_after_a_sleep(self):
        self.stable_then_sleep()
        self.now[0] += tuning.RESEND_PERIOD
        with patch.object(self.t, "_write", side_effect=OSError("disk full")):
            self.t.tick()
        self.assertEqual(self.bridge.guard_seen, [])
        self.assertIn("disk full", self.t.error)
        self.now[0] += tuning.RESEND_PERIOD
        self.t.tick()
        self.assertEqual((self.t.error, all(self.bridge.guard_seen)), ("", True))

    def test_resends_without_a_sleep_do_not_arm_again(self):
        self.stable_then_sleep()
        self.slept[0] -= 3600
        self.now[0] += tuning.RESEND_PERIOD
        self.t.tick()
        self.assertEqual(set(self.bridge.guard_seen), {False})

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
