"""GPU state, recovery, TGP limits and GPU tuning, on the fake sysfs tree. The NVML helper never runs
for real here: gpu_tune.run_helper is replaced, and the helper itself is tested with a fake library."""

import ctypes
import json
import os
import shutil
import unittest
from unittest.mock import Mock, patch

try:
    from .test_boreas import ARM, DGPU, R, TMP, Base, pci_bridge, put, remember_dgpu
except ImportError:
    from test_boreas import ARM, DGPU, R, TMP, Base, pci_bridge, put, remember_dgpu

from boreas import client, config, daemon, gpu, gpu_tune, hw, i18n, nvml  # noqa: E402

QUERY = {
    "ok": True, "name": "NVIDIA GeForce RTX 4060 Laptop GPU", "driver": "620.85.02",
    "core_offset": {"min": -1000, "max": 1000, "current": 0},
    "mem_offset": {"min": -2000, "max": 6000, "current": 0},
    "core_lock": {"min": 210, "max": 3105}, "mem_lock": {"min": 405, "max": 8001},
    "power": {"supported": False, "current_mw": None, "min_mw": 5000, "max_mw": 140000,
              "default_mw": 100000, "enforced_mw": 115000},
}
POWER_OK = {"supported": True, "current_mw": 115000, "min_mw": 5000, "max_mw": 140000,
            "default_mw": 100000, "enforced_mw": 115000}


class FakeHelper:
    """Stands in for boreas/nvml.py: records the requests, answers like the driver on a G713PV."""

    def __init__(self, query=None):
        self.query = json.loads(json.dumps(query or QUERY))
        self.requests = []
        self.apply_reply = None

    def __call__(self, request, timeout=None):
        self.requests.append(json.loads(json.dumps(request)))
        if request["op"] == "query":
            return self.query
        if request["op"] == "live":
            return {"ok": True, "core_mhz": 210, "core_max": 3105, "mem_mhz": 405, "mem_max": 8001,
                    "power_w": 2.4, "enforced_w": 115, "temp": 45, "util": 0, "vram_used_mib": 242,
                    "vram_total_mib": 8188, "pstate": 8, "throttle": ["idle"], "pcie_gen": 1, "pcie_width": 8}
        if self.apply_reply is not None:
            return self.apply_reply
        return {"ok": True, "core_offset": request.get("core_offset", 0), "mem_offset": request.get("mem_offset", 0)}

    def ops(self, op="apply"):
        return [r for r in self.requests if r["op"] == op]


class GpuBase(Base):
    def setUp(self):
        super().setUp()
        self.helper = FakeHelper()
        for obj, name, value in ((gpu_tune, "run_helper", self.helper), (gpu, "_driver_cache", None)):
            patcher = patch.object(obj, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.runtime("suspended")

    def runtime(self, state):
        put(R + DGPU + "/power/runtime_status", state)

    def make(self):
        d = daemon.Daemon(config.Config())
        d._background = lambda fn: fn()  # the worker thread runs in line
        return d

    def update(self, d, **data):
        return d.handle({"cmd": "update_mode", "mode": d.cfg["mode"], "data": data})


class TestDgpuPower(GpuBase):
    def test_active_and_asleep_from_runtime_status(self):
        self.runtime("active")
        put(R + DGPU + "/power_state", "D0")
        self.assertEqual(gpu.dgpu_power()["state"], "active")
        self.runtime("suspended")
        put(R + DGPU + "/power_state", "D3cold")
        st = gpu.dgpu_power()
        self.assertEqual((st["state"], st["pci_power"], st["missing"]), ("asleep", "D3cold", False))

    def test_audio_function_does_not_count(self):
        audio = R + "/sys/bus/pci/devices/0000:01:00.1"
        put(audio + "/vendor", "0x10de")
        put(audio + "/class", "0x040300")
        put(audio + "/power/runtime_status", "suspended")
        self.runtime("active")
        self.assertEqual(gpu.dgpu_power()["state"], "active")

    def test_off_in_eco(self):
        shutil.rmtree(R + DGPU)
        remember_dgpu()
        self.assertEqual(gpu.dgpu_power(None, 1)["state"], "off")

    def test_missing_when_a_dgpu_was_seen_and_the_driver_is_installed(self):
        shutil.rmtree(R + DGPU)
        with patch.object(gpu, "nvidia_driver_installed", return_value=True) as installed:
            self.assertIsNone(gpu.dgpu_power(None, 0))  # never taken off the bus by Boreas: nothing to say
            installed.assert_not_called()               # the file check comes before modinfo
            remember_dgpu()
            st = gpu.dgpu_power(None, 0)
            self.assertEqual((st["state"], st["missing"], st["recoverable"]), ("missing", True, True))
            gpu.dgpu_power(None, 0)
        self.assertEqual(installed.call_count, 1)  # cached: status asks every second

    def test_off_not_missing_in_pci_eco(self):
        shutil.rmtree(R + DGPU)
        remember_dgpu()                       # _detach_dgpu leaves it for the PCI backend too
        put(R + gpu.PCI_ECO_MARK, "x")
        with patch.object(gpu, "nvidia_driver_installed", return_value=True):
            st = gpu.dgpu_power(None, None)
        self.assertEqual((st["state"], st["missing"], st["recoverable"]), ("off", False, False))

    def test_cardwire_uses_its_own_status(self):
        with patch.object(gpu.gpu_engine, "selected", return_value=True):
            st = gpu.dgpu_power({"policy": "eco", "power_state": "D3cold", "runtime_status": "suspended"})
            self.assertEqual(st["state"], "off")
            self.assertFalse(st["recoverable"])
            st = gpu.dgpu_power({"policy": "standard", "power_state": "D0", "runtime_status": "active"})
            self.assertEqual(st["state"], "active")

    def test_status_carries_the_state(self):
        self.runtime("active")
        d = self.make()
        self.assertEqual(d.handle({"cmd": "status"})["gpu"]["dgpu"]["state"], "active")


class TestRecover(GpuBase):
    def _fake_dgpu(self):
        put(R + DGPU + "/vendor", "0x10de")
        put(R + DGPU + "/class", "0x030000")

    def _missing(self):
        remember_dgpu()
        shutil.rmtree(R + DGPU)
        pci_bridge("0000:00:01.1")
        for p in (patch.object(gpu, "nvidia_driver_installed", return_value=True),
                  patch.object(gpu, "_run", return_value=True),
                  patch.object(gpu.subprocess, "run", return_value=Mock(returncode=1))):
            p.start()
            self.addCleanup(p.stop)

    def test_present_dgpu_is_refused(self):
        d = self.make()
        with self.assertRaisesRegex(ValueError, "^Nothing to recover: the dGPU is present$"):
            d.handle({"cmd": "gpu_recover"})

    def test_cardwire_is_refused(self):
        d = self.make()
        with patch.object(gpu.gpu_engine, "selected", return_value=True), \
                self.assertRaisesRegex(ValueError, "firmware GPU engine"):
            d.handle({"cmd": "gpu_recover"})

    def test_pci_eco_is_refused(self):
        self._missing()
        put(R + gpu.PCI_ECO_MARK, "x")
        d = self.make()
        with self.assertRaises(ValueError):
            d.handle({"cmd": "gpu_recover"})
        self.assertFalse(os.path.exists(R + "/sys/bus/pci/rescan"))  # Eco is left alone
        self.assertTrue(os.path.exists(R + gpu.PCI_ECO_MARK))

    def test_still_missing_is_an_answer_not_an_error(self):
        self._missing()
        d = self.make()
        r = d.handle({"cmd": "gpu_recover"})
        self.assertFalse(r["recovered"])
        self.assertEqual(r["state"]["state"], "missing")
        self.assertTrue(os.path.exists(R + "/sys/bus/pci/rescan"))  # the attach path ran

    def test_the_dgpu_comes_back(self):
        self._missing()
        d = self.make()
        real_write = hw.write

        def write(path, value):
            real_write(path, value)
            if path.endswith("/sys/bus/pci/rescan"):
                self._fake_dgpu()
        with patch.object(gpu.hw, "write", write):
            r = d.handle({"cmd": "gpu_recover"})
        self.assertTrue(r["recovered"])
        self.assertTrue(r["state"]["present"])


def tgp_tree():
    for name, (cur, lo, hi) in {"nv_tgp": (100, 80, 140)}.items():
        put(f"{ARM}/{name}/current_value", cur)
        put(f"{ARM}/{name}/min_value", lo)
        put(f"{ARM}/{name}/max_value", hi)
    put(f"{ARM}/nv_base_tgp/current_value", 115)


class TestTgp(GpuBase):
    def setUp(self):
        super().setUp()
        tgp_tree()
        self.systemctl = []
        p = patch.object(gpu.subprocess, "run", side_effect=lambda cmd, **kw: (
            self.systemctl.append(cmd), Mock(returncode=0))[1])
        p.start()
        self.addCleanup(p.stop)

    def test_nv_tgp_is_stored_and_written(self):
        d = self.make()
        self.update(d, power_apply=True, nv={"nv_tgp": 120})
        self.assertEqual(config.Config().mode(d.cfg["mode"])["nv"]["nv_tgp"], 120)
        self.assertEqual(hw.get_attr("nv_tgp").current, 120)

    def test_base_tgp_is_never_a_mode_value(self):
        d = self.make()
        with self.assertRaisesRegex(ValueError, "^Invalid value for nv$"):
            self.update(d, nv={"nv_base_tgp": 100})
        self.assertNotIn("nv_base_tgp", config.sanitize_mode({"nv": {"nv_base_tgp": 1}})["nv"])
        self.assertEqual(d.handle({"cmd": "status"})["attrs"]["nv_base_tgp"]["current"], 115)

    def test_battery_override_covers_nv_tgp(self):
        d = self.make()
        mode = d.cfg["mode"]
        d.cfg["mode_battery"] = mode
        d.cfg.mode(mode).update(power_apply=True, nv={"nv_tgp": 130}, battery={"nv": {"nv_tgp": 90}})
        put(R + "/sys/class/power_supply/ADP0/online", 0)
        d.tick()
        self.assertEqual(hw.get_attr("nv_tgp").current, 90)

    def restarts(self):
        return [c for c in self.systemctl if c[:2] == ["systemctl", "try-restart"]]

    def test_powerd_restarts_once_after_a_real_change_while_awake(self):
        self.runtime("active")
        d = self.make()
        self.update(d, power_apply=True, nv={"nv_tgp": 120})
        self.assertEqual(self.restarts(), [["systemctl", "try-restart", "nvidia-powerd.service"]])
        self.assertIn(["systemctl", "is-active", "--quiet", "nvidia-powerd.service"], self.systemctl)
        self.systemctl.clear()
        d.apply_mode(d.cfg["mode"])           # same values again: nothing changed
        self.assertEqual(self.restarts(), [])

    def test_out_of_range_value_is_no_change(self):
        self.runtime("active")
        put(f"{ARM}/nv_tgp/current_value", 140)
        d = self.make()
        d.cfg.mode(d.cfg["mode"]).update(power_apply=True, nv={"nv_tgp": 500})  # clamped to 140
        d.apply_mode(d.cfg["mode"])
        self.assertEqual(self.restarts(), [])

    def test_dynamic_boost_change_also_restarts(self):
        self.runtime("active")
        d = self.make()
        self.update(d, power_apply=True, nv={"nv_dynamic_boost": 10})
        self.assertEqual(len(self.restarts()), 1)

    def test_asleep_waits_for_the_wake(self):
        d = self.make()
        self.update(d, power_apply=True, nv={"nv_tgp": 120})
        self.assertEqual(self.restarts(), [])
        self.assertTrue(d.powerd_pending)
        d.tick()
        self.assertEqual(self.restarts(), [])
        self.runtime("active")
        d.tick()
        self.assertEqual(len(self.restarts()), 1)
        self.assertFalse(d.powerd_pending)
        d.tick()
        self.assertEqual(len(self.restarts()), 1)

    def test_not_while_cardwire_holds_the_dgpu(self):
        self.runtime("active")
        d = self.make()
        engine = Mock(request=Mock(return_value={"policy": "eco", "runtime_status": "suspended"}))
        with patch.object(gpu.gpu_engine, "selected", return_value=True), \
                patch.object(gpu.gpu_engine, "get", return_value=engine):
            d.cfg.mode(d.cfg["mode"]).update(power_apply=True, nv={"nv_tgp": 120})
            d.apply_mode(d.cfg["mode"], write_profile=False)
        self.assertEqual(self.restarts(), [])
        self.assertTrue(d.powerd_pending)

    def test_powerd_not_running_is_not_restarted(self):
        self.systemctl.clear()
        with patch.object(gpu.subprocess, "run", side_effect=lambda cmd, **kw: (
                self.systemctl.append(cmd), Mock(returncode=3))[1]):
            self.assertFalse(gpu.refresh_powerd())
        self.assertEqual(self.restarts(), [])


class TestTuneConfig(unittest.TestCase):
    def test_new_modes_start_off(self):
        entry = config._mode_entry(0, "x")
        self.assertIs(entry["gpu_apply"], False)
        self.assertEqual(entry["gpu_tune"], {})

    def test_sanitize_keeps_only_known_ints_in_range(self):
        entry = config.sanitize_mode({"gpu_apply": "yes", "gpu_tune": {
            "core_offset": -100, "mem_offset": 9000, "core_lock": 1.5, "mem_lock": None,
            "power_limit_w": True, "evil": 1, "pci": "x"}})
        self.assertIs(entry["gpu_apply"], False)
        self.assertEqual(entry["gpu_tune"], {"core_offset": -100, "mem_lock": None})
        self.assertEqual(config.sanitize_mode({"gpu_tune": []})["gpu_tune"], {})

    def test_socket_types(self):
        for data in ({"gpu_apply": 1}, {"gpu_tune": []}, {"gpu_tune": {"evil": 1}}, {"gpu_tune": {"core_offset": 1.5}},
                     {"gpu_tune": {"core_lock": 100}}, {"gpu_tune": {"mem_lock": 99999}},
                     {"gpu_tune": {"core_offset": "1"}}):
            with self.subTest(data=data), self.assertRaisesRegex(ValueError, "^Invalid value for gpu_"):
                config.check_mode_fields(data)
        config.check_mode_fields({"gpu_apply": True, "gpu_tune": {"core_offset": 9999, "core_lock": 1500}})


class TestTune(GpuBase):
    def test_caps_and_ranges_are_checked_before_anything_is_stored(self):
        d = self.make()
        for tune, message in (({"core_offset": 300}, "GPU core clock offset must be -250..250 MHz"),
                              ({"mem_offset": -600}, "GPU memory clock offset must be -500..500 MHz"),
                              ({"power_limit_w": 2000}, "GPU power limit must be 1..1000 W")):
            with self.subTest(tune=tune):
                with self.assertRaisesRegex(ValueError, "^" + message.replace(".", r"\.") + "$"):
                    self.update(d, gpu_apply=True, gpu_tune=tune)
                self.assertEqual(config.Config().mode(d.cfg["mode"])["gpu_tune"], {})
                self.assertFalse(config.Config().mode(d.cfg["mode"])["gpu_apply"])
        self.update(d, gpu_tune={"power_limit_w": 900})  # not asked yet: the fixed range only

    def test_the_probed_range_narrows_the_caps(self):
        self.helper.query["core_offset"] = {"min": -100, "max": 100, "current": 0}
        self.runtime("active")
        d = self.make()
        d.tick()  # the dGPU is awake: its ranges are asked once
        with self.assertRaisesRegex(ValueError, r"^GPU core clock offset must be -100\.\.100 MHz$"):
            self.update(d, gpu_tune={"core_offset": 150})
        self.assertEqual(d.handle({"cmd": "status"})["gpu_tune"]["mem_offset"], {"min": -500, "max": 500, "current": 0})

    def test_status_is_none_until_the_driver_was_asked(self):
        d = self.make()
        self.assertIsNone(d.handle({"cmd": "status"})["gpu_tune"])
        for _ in range(3):
            d.tick()
        self.assertEqual(self.helper.requests, [])  # asleep: never asked
        self.runtime("active")
        d.tick()
        st = d.handle({"cmd": "status"})["gpu_tune"]
        self.assertTrue(st["supported"])
        self.assertEqual(st["caps"], {"core": 250, "mem": 500})
        self.assertEqual(st["core_lock"], {"min": 210, "max": 3105})
        self.assertEqual(st["power_limit"]["supported"], False)
        self.assertEqual(st["power_limit"]["enforced"], 115)
        d.handle({"cmd": "status"})
        self.assertEqual(len(self.helper.requests), 1)  # status polling never asks the driver

    def test_on_battery_the_ranges_wait_for_ac(self):
        put(R + "/sys/class/power_supply/ADP0/online", 0)
        d = self.make()
        self.runtime("active")
        d.tick()
        self.assertEqual(self.helper.requests, [])
        self.update(d, gpu_apply=True, gpu_tune={"core_offset": -50})  # turned on: asked and written
        self.assertEqual([r["op"] for r in self.helper.requests], ["query", "apply"])

    def test_applied_once_when_the_dgpu_wakes(self):
        d = self.make()
        self.update(d, gpu_apply=True, gpu_tune={"core_offset": -100, "core_lock": 1500})
        self.assertEqual(self.helper.requests, [])  # asleep: not woken for this
        d.tick()
        self.assertEqual(self.helper.requests, [])
        self.runtime("active")
        d.tick()
        self.assertEqual([r["op"] for r in self.helper.requests], ["query", "apply"])
        req = self.helper.ops()[0]
        self.assertEqual({k: req[k] for k in req if k not in ("op", "pci")},
                         {"core_offset": -100, "core_lock": 1500, "core_lock_min": 210})
        self.assertEqual(req["pci"], "0000:01:00.0")
        d.tick()
        self.assertEqual(len(self.helper.ops()), 1)
        self.runtime("suspended")
        d.tick()
        self.runtime("active")
        d.tick()
        self.assertEqual(len(self.helper.ops()), 2)  # every wake writes it again

    def test_off_by_default_nothing_is_written(self):
        self.runtime("active")
        d = self.make()
        self.update(d, gpu_tune={"core_offset": -100})
        d.tick()
        self.assertEqual(self.helper.ops(), [])

    def test_turning_it_off_puts_the_driver_values_back_once(self):
        self.runtime("active")
        d = self.make()
        self.update(d, gpu_apply=True, gpu_tune={"core_offset": -100, "mem_lock": 6001})
        self.update(d, gpu_apply=False)
        reset = self.helper.ops()[-1]
        self.assertEqual({k: reset[k] for k in reset if k not in ("op", "pci", "mem_lock_min")},
                         {"core_offset": 0, "mem_lock": None})
        self.update(d, gpu_apply=False, gpu_tune={})
        self.assertEqual(len(self.helper.ops()), 2)

    def test_only_the_five_names_reach_the_helper_as_ints(self):
        self.runtime("active")
        d = self.make()
        d.tick()
        req = d.gpu_tuner.request({"core_offset": 40, "mem_offset": 9999, "core_lock": 99999, "extra": "rm -rf /",
                               "pci": "../../x", "power_limit_w": "5"})
        self.assertEqual(set(req), {"op", "pci", "core_offset", "mem_offset", "core_lock", "core_lock_min"})
        self.assertEqual((req["mem_offset"], req["core_lock"]), (500, 3105))  # clamped to cap and range
        self.assertEqual(req["pci"], "0000:01:00.0")
        self.assertTrue(all(type(req[k]) is int for k in req if k not in ("op", "pci")))

    def test_reset_required_turns_tuning_off_for_the_mode(self):
        self.runtime("active")
        d = self.make()
        self.helper.apply_reply = {"ok": False, "rc": 16, "error": "reset required"}
        self.update(d, gpu_apply=True, gpu_tune={"mem_offset": 500})
        self.assertFalse(config.Config().mode(d.cfg["mode"])["gpu_apply"])
        self.assertEqual(d.notice, gpu_tune.RESET_NOTICE)
        self.assertFalse(os.path.exists(R + gpu_tune.CRASH_FILE))

    def test_reset_required_keeps_track_of_what_was_written_before(self):
        self.runtime("active")
        d = self.make()
        self.helper.apply_reply = {"ok": False, "rc": 16, "error": "reset required", "done": ["core_offset"]}
        status = d.handle({"cmd": "status"})["gpu_tune"]
        resets = status["resets"] if status else 0
        self.update(d, gpu_apply=True, gpu_tune={"core_offset": 100, "mem_offset": 500})
        self.assertEqual(d.gpu_tuner.written, {"core_offset", "mem_offset"})
        self.assertEqual(d.handle({"cmd": "status"})["gpu_tune"]["resets"], resets + 1)
        self.helper.apply_reply = None
        d.apply_mode(d.cfg["mode"])  # gpu_apply is off now: the values go back
        reset = self.helper.ops()[-1]
        self.assertEqual((reset["core_offset"], reset["mem_offset"]), (0, 0))
        self.assertEqual(d.gpu_tuner.written, set())

    def test_a_half_done_apply_is_put_back_when_turned_off(self):
        self.runtime("active")
        d = self.make()
        # the core offset went in, then the memory offset failed
        self.helper.apply_reply = {"ok": False, "rc": 4, "error": "nvmlDeviceSetClockOffsets failed (NVML error 4)",
                                   "done": ["core_offset"]}
        self.update(d, gpu_apply=True, gpu_tune={"core_offset": 100, "mem_offset": 200})
        self.assertIn("core_offset", d.gpu_tuner.written)
        self.helper.apply_reply = None
        self.update(d, gpu_apply=False)
        reset = self.helper.ops()[-1]
        self.assertEqual(reset["core_offset"], 0)
        self.assertEqual(d.gpu_tuner.written, set())

    def test_no_answer_marks_every_value_for_putting_back(self):
        self.runtime("active")
        d = self.make()
        d.tick()

        def stuck(request, timeout=None):
            raise gpu_tune.HelperTimeout("the NVIDIA driver did not answer within 8 s")
        with patch.object(gpu_tune, "run_helper", stuck):
            self.update(d, gpu_apply=True, gpu_tune={"core_offset": 100, "mem_lock": 6001})
        self.assertEqual(d.gpu_tuner.written, {"core_offset", "mem_lock"})

    def test_a_failed_put_back_stays_tracked(self):
        self.runtime("active")
        d = self.make()
        self.update(d, gpu_apply=True, gpu_tune={"core_offset": 100, "mem_offset": 200})
        self.helper.apply_reply = {"ok": False, "rc": 4, "error": "x", "done": ["core_offset"]}
        self.update(d, gpu_apply=False)
        self.assertEqual(d.gpu_tuner.written, {"mem_offset"})

    def test_crash_notice_outlives_other_notices_until_dismissed_or_applied(self):
        d = self.make()
        self.update(d, gpu_apply=True, gpu_tune={"core_offset": 50})
        put(R + gpu_tune.CRASH_FILE, "x")
        d = self.make()
        d.set_notice("Could not write CPU boost: x")
        self.assertIn(gpu_tune.CRASH_NOTICE, d.handle({"cmd": "status"})["notice"])
        d.handle({"cmd": "clear_notice"})
        self.assertEqual(d.shown_notice(), "")
        put(R + gpu_tune.CRASH_FILE, "x")
        d = self.make()
        self.runtime("active")
        self.update(d, gpu_apply=True, gpu_tune={"core_offset": 50})  # the user applies it again
        self.assertEqual(d.gpu_crash_notice, "")

    def test_other_errors_become_a_notice(self):
        self.runtime("active")
        d = self.make()
        self.helper.apply_reply = {"ok": False, "rc": 4, "error": "nvmlDeviceSetClockOffsets failed (NVML error 4)"}
        self.update(d, gpu_apply=True, gpu_tune={"core_offset": 50})
        self.assertEqual(d.notice, "Could not apply the GPU tuning: nvmlDeviceSetClockOffsets failed (NVML error 4)")
        self.assertTrue(config.Config().mode(d.cfg["mode"])["gpu_apply"])

    def test_crash_guard_file_lives_for_a_while_after_a_write(self):
        self.runtime("active")
        d = self.make()
        clock = [1000.0]
        with patch.object(gpu_tune.time, "monotonic", lambda: clock[0]):
            self.update(d, gpu_apply=True, gpu_tune={"core_offset": 50})
            self.assertTrue(os.path.exists(R + gpu_tune.CRASH_FILE))
            clock[0] += gpu_tune.CRASH_WINDOW - 1
            d.tick()
            self.assertTrue(os.path.exists(R + gpu_tune.CRASH_FILE))
            clock[0] += 2
            d.tick()
            self.assertFalse(os.path.exists(R + gpu_tune.CRASH_FILE))

    def test_clean_stop_is_not_a_crash(self):
        self.runtime("active")
        d = self.make()
        self.update(d, gpu_apply=True, gpu_tune={"core_offset": 50})
        d.shutdown()
        self.assertFalse(os.path.exists(R + gpu_tune.CRASH_FILE))

    def test_after_a_crash_nothing_is_applied_until_the_user_applies(self):
        d = self.make()
        self.update(d, gpu_apply=True, gpu_tune={"core_offset": 50})
        put(R + gpu_tune.CRASH_FILE, "x")
        d = self.make()  # the service starts again after the crash
        self.assertEqual(d.shown_notice(), gpu_tune.CRASH_NOTICE)
        self.assertFalse(os.path.exists(R + gpu_tune.CRASH_FILE))
        self.runtime("active")
        d.tick()
        d.apply_mode(d.cfg["mode"])
        self.assertEqual(self.helper.ops(), [])
        self.update(d, gpu_apply=True, gpu_tune={"core_offset": 50})  # Apply on the page, values unchanged
        self.assertEqual(len(self.helper.ops()), 1)
        self.assertFalse(d.gpu_tuner.blocked)

    def test_the_crash_block_survives_restarts_until_the_user_applies(self):
        d = self.make()
        self.update(d, gpu_apply=True, gpu_tune={"core_offset": 50})
        put(R + gpu_tune.CRASH_FILE, "x")
        self.make()               # the start after the crash
        d = self.make()           # and a reboot after that, without Apply
        self.assertTrue(d.gpu_tuner.blocked)
        self.assertEqual(d.shown_notice(), gpu_tune.CRASH_NOTICE)
        self.runtime("active")
        d.tick()
        d.apply_mode(d.cfg["mode"])
        d.shutdown()
        d = self.make()
        self.assertTrue(d.gpu_tuner.blocked)
        d.tick()
        self.assertEqual(self.helper.ops(), [])
        self.update(d, gpu_apply=True, gpu_tune={"core_offset": 50})  # Apply on the page
        self.assertEqual(len(self.helper.ops()), 1)
        d.shutdown()
        self.assertFalse(self.make().gpu_tuner.blocked)

    def test_no_answer_keeps_the_crash_guard(self):
        self.runtime("active")
        d = self.make()
        d.tick()

        def stuck(request, timeout=None):
            raise gpu_tune.HelperTimeout("the NVIDIA driver did not answer within 8 s")
        with patch.object(gpu_tune, "run_helper", stuck):
            self.update(d, gpu_apply=True, gpu_tune={"core_offset": 100})
        self.assertTrue(os.path.exists(R + gpu_tune.CRASH_FILE))  # the value may be in the driver
        self.assertIsNotNone(d.gpu_tuner.applied_at)                # gone after CRASH_WINDOW

    def test_a_half_done_apply_keeps_the_crash_guard(self):
        self.runtime("active")
        d = self.make()
        self.helper.apply_reply = {"ok": False, "rc": 4, "error": "x", "done": ["core_offset"]}
        self.update(d, gpu_apply=True, gpu_tune={"core_offset": 100, "mem_offset": 200})
        self.assertTrue(os.path.exists(R + gpu_tune.CRASH_FILE))

    def test_nothing_is_written_without_the_crash_guard_on_the_disk(self):
        self.runtime("active")
        d = self.make()
        d.tick()
        os.makedirs(R + gpu_tune.CRASH_FILE)  # the file cannot be written
        self.update(d, gpu_apply=True, gpu_tune={"core_offset": 100})
        self.assertEqual(self.helper.ops(), [])
        self.assertIn("Could not apply the GPU tuning", d.notice)

    def test_a_restarted_service_still_puts_the_tuning_back(self):
        self.helper.query["power"] = dict(POWER_OK)
        self.runtime("active")
        d = self.make()
        d.tick()
        self.update(d, gpu_apply=True, gpu_tune={"core_offset": 200, "power_limit_w": 90})
        d.shutdown()  # systemctl restart, an update: the driver keeps the values
        self.helper.query["power"]["current_mw"] = 90000
        self.helper.query["core_offset"]["current"] = 200
        d = self.make()
        self.update(d, gpu_apply=False)
        reset = self.helper.ops()[-1]
        self.assertEqual((reset.get("core_offset"), reset.get("power_limit_mw")), (0, 115000))
        self.assertEqual(d.gpu_tuner.written, set())
        self.assertEqual(self.make().gpu_tuner.written, set())

    def test_nothing_is_applied_after_shutdown(self):
        self.runtime("active")
        d = self.make()
        d.tick()
        self.update(d, gpu_apply=True, gpu_tune={"core_offset": 100})
        mode = d.cfg["mode"]
        d.shutdown()
        n = len(self.helper.ops())
        # the watch thread lives until the process exits: Fn+F5 lands in one more tick
        put(R + hw.PLATFORM_PROFILE, "performance")
        d.tick()
        d.apply_mode(mode)
        d.tune_gpu(d.cfg.mode(mode), explicit=True)
        d.on_dgpu_wake()
        d.gpu_tuner.apply(d.cfg.mode(mode))
        self.assertEqual(self.helper.ops()[n:], [])
        self.assertEqual(d.cfg["mode"], mode)
        self.assertFalse(os.path.exists(R + gpu_tune.CRASH_FILE))

    def test_cpu_threads_are_not_taken_offline_after_shutdown(self):
        d = self.make()
        d.shutdown()
        with patch.object(hw, "cpu_threads_info", return_value={"online": 8}), \
                patch.object(d, "set_cpu_threads") as threads:
            d.apply_cpu_cores({"cpu_cores": 4})
        threads.assert_not_called()

    def test_what_was_written_is_forgotten_after_a_reboot(self):
        self.runtime("active")
        put(R + gpu_tune.BOOT_ID, "boot-a")
        d = self.make()
        self.update(d, gpu_apply=True, gpu_tune={"core_offset": 200})
        self.assertEqual(self.make().gpu_tuner.written, {"core_offset"})
        put(R + gpu_tune.BOOT_ID, "boot-b")  # the driver started from its own values
        self.assertEqual(self.make().gpu_tuner.written, set())

    def test_ultimate_is_never_tuned_on_its_own(self):
        put(f"{ARM}/gpu_mux_mode/current_value", 0)
        d = self.make()
        d.cfg.mode(d.cfg["mode"]).update(gpu_apply=True, gpu_tune={"core_offset": 50})
        self.runtime("active")
        d.tick()
        d.apply_mode(d.cfg["mode"])
        self.assertEqual(self.helper.ops(), [])
        self.update(d, gpu_tune={"core_offset": 40})
        self.assertEqual(self.helper.ops()[0]["core_offset"], 40)

    def test_power_limit_hidden_and_refused_when_the_driver_does_not_allow_it(self):
        self.runtime("active")
        d = self.make()
        d.tick()
        with self.assertRaisesRegex(ValueError, "^GPU power limit is not supported on this device$"):
            self.update(d, gpu_tune={"power_limit_w": 100})

    def test_a_saved_power_limit_does_not_block_apply_where_unsupported(self):
        d = self.make()
        self.update(d, gpu_tune={"power_limit_w": 100})  # saved before the driver was asked
        self.runtime("active")
        d.tick()
        self.assertFalse(d.handle({"cmd": "status"})["gpu_tune"]["power_limit"]["supported"])
        # the stored tuning sent back with another change: accepted, and the limit is never written
        self.update(d, power_apply=True, gpu_apply=True, gpu_tune={"power_limit_w": 100, "core_offset": 20})
        self.assertNotIn("power_limit_mw", self.helper.ops()[-1])
        with self.assertRaisesRegex(ValueError, "^GPU power limit is not supported on this device$"):
            self.update(d, gpu_tune={"power_limit_w": 90})

    def test_power_limit_clamped_written_and_restored(self):
        self.helper.query["power"] = dict(POWER_OK)
        self.runtime("active")
        d = self.make()
        d.tick()
        pl = d.handle({"cmd": "status"})["gpu_tune"]["power_limit"]
        self.assertEqual((pl["supported"], pl["min"], pl["max"], pl["default"]), (True, 5, 140, 100))
        with self.assertRaisesRegex(ValueError, r"^GPU power limit must be 5\.\.140 W$"):
            self.update(d, gpu_tune={"power_limit_w": 150})
        self.update(d, gpu_apply=True, gpu_tune={"power_limit_w": 90})
        self.assertEqual(self.helper.ops()[-1]["power_limit_mw"], 90000)
        self.update(d, gpu_apply=False)
        # back to what the driver held before (115 W), not the 100 W default
        self.assertEqual(self.helper.ops()[-1]["power_limit_mw"], 115000)

    def test_two_timeouts_pause_the_helper(self):
        self.runtime("active")
        d = self.make()
        calls = []

        def stuck(request, timeout=None):
            calls.append(request)
            raise gpu_tune.HelperTimeout("the NVIDIA driver did not answer within 8 s")
        clock = [500.0]
        with patch.object(gpu_tune, "run_helper", stuck), patch.object(gpu_tune.time, "monotonic", lambda: clock[0]):
            for _ in range(3):
                self.assertTrue(d.handle({"cmd": "gpu_live"}).get("error"))
            self.assertEqual(len(calls), 2)
            clock[0] += gpu_tune.BLOCK_SECONDS + 1
            d.handle({"cmd": "gpu_live"})
            self.assertEqual(len(calls), 3)

    def test_live_never_wakes_the_dgpu(self):
        d = self.make()
        self.assertEqual(d.handle({"cmd": "gpu_live"}), {"awake": False})
        self.runtime("active")
        put(R + "/sys/class/power_supply/ADP0/online", 0)
        self.assertEqual(d.handle({"cmd": "gpu_live"}), {"awake": False, "battery": True})
        self.assertEqual(self.helper.requests, [])
        put(R + "/sys/class/power_supply/ADP0/online", 1)
        r = d.handle({"cmd": "gpu_live"})
        self.assertTrue(r["awake"])
        self.assertEqual((r["core_mhz"], r["pstate"], r["throttle"]), (210, 8, ["idle"]))

    def test_live_is_not_under_the_service_lock(self):
        self.runtime("active")
        d = self.make()
        held = []
        real = self.helper.__call__

        def helper(request, timeout=None):
            held.append(d.lock._is_owned())
            return real(request)
        with patch.object(gpu_tune, "run_helper", helper):
            d.handle({"cmd": "gpu_live"})
        self.assertEqual(held, [False])


class TestRunHelper(unittest.TestCase):
    def script(self, body):
        path = os.path.join(TMP, "fake-nvml.py")
        with open(path, "w") as f:
            f.write(body)
        return path

    def test_one_line_in_one_line_out(self):
        path = self.script("import sys, json\nreq = json.loads(sys.stdin.readline())\n"
                           "print(json.dumps({'ok': True, 'echo': req}))\n")
        with patch.object(gpu_tune, "HELPER", path):
            self.assertEqual(gpu_tune.run_helper({"op": "query"}), {"ok": True, "echo": {"op": "query"}})

    def test_a_hung_helper_is_killed(self):
        path = self.script("import time\ntime.sleep(30)\n")
        with patch.object(gpu_tune, "HELPER", path), self.assertRaises(gpu_tune.HelperTimeout):
            gpu_tune.run_helper({"op": "query"}, timeout=0.5)

    def test_garbage_is_an_error(self):
        path = self.script("print('hello')\n")
        with patch.object(gpu_tune, "HELPER", path), self.assertRaises(OSError):
            gpu_tune.run_helper({"op": "query"})

    def test_helper_runs_isolated_by_absolute_path(self):
        popen = Mock()
        popen.return_value.communicate.return_value = ('{"ok": true}\n', None)
        with patch.object(gpu_tune.subprocess, "Popen", popen):
            gpu_tune.run_helper({"op": "query"})
        args = popen.call_args.args[0]
        self.assertEqual(args[1:], ["-I", gpu_tune.HELPER])
        self.assertTrue(os.path.isabs(gpu_tune.HELPER))
        self.assertTrue(os.path.exists(gpu_tune.HELPER))


class FakeNvml:
    """Enough of libnvidia-ml for boreas/nvml.py: records the setters in order."""

    def __init__(self, offsets_api=True, power_ok=False, fail=None):
        self.calls = []
        self.offsets_api = offsets_api
        self.power_ok = power_ok
        self.fail = fail or {}
        self.offset = {0: 0, 2: 0}

    def __getattr__(self, name):
        if not name.startswith("nvml"):
            raise AttributeError(name)

        def fn(*args):
            self.calls.append(name)
            if name in self.fail:
                return self.fail[name]
            return getattr(self, "_" + name, lambda *a: 0)(*args)
        return fn

    @staticmethod
    def _set(ref, value):
        ref._obj.value = value

    def _nvmlDeviceGetClockOffsets(self, dev, ref):
        if not self.offsets_api:
            return 3
        info = ref._obj
        info.minClockOffsetMHz, info.maxClockOffsetMHz = (-1000, 1000) if info.type == 0 else (-2000, 6000)
        info.clockOffsetMHz = self.offset[info.type]
        return 0

    def _nvmlDeviceSetClockOffsets(self, dev, ref):
        if not self.offsets_api:
            return 3
        self.offset[ref._obj.type] = ref._obj.clockOffsetMHz
        return 0

    def _nvmlDeviceSetGpcClkVfOffset(self, dev, mhz):
        self.offset[0] = mhz.value
        return 0

    def _nvmlDeviceGetPowerManagementLimit(self, dev, ref):
        if not self.power_ok:
            return 3
        self._set(ref, 115000)
        return 0

    def _nvmlDeviceGetPowerManagementLimitConstraints(self, dev, lo, hi):
        self._set(lo, 5000)
        self._set(hi, 140000)
        return 0

    def _nvmlDeviceGetEnforcedPowerLimit(self, dev, ref):
        self._set(ref, 115000)
        return 0

    def _nvmlDeviceGetSupportedMemoryClocks(self, dev, count, arr):
        for i, v in enumerate((8001, 405)):
            arr[i] = v
        count._obj.value = 2
        return 0

    def _nvmlDeviceGetSupportedGraphicsClocks(self, dev, mem, count, arr):
        for i, v in enumerate((3105, 210)):
            arr[i] = v
        count._obj.value = 2
        return 0


class TestNvmlHelper(unittest.TestCase):
    def serve(self, lib, **req):
        return nvml.serve(json.dumps(req), lib=lib)

    def test_query(self):
        lib = FakeNvml()
        r = self.serve(lib, op="query", pci="0000:01:00.0")
        self.assertEqual(r["core_offset"], {"min": -1000, "max": 1000, "current": 0})
        self.assertEqual(r["mem_offset"], {"min": -2000, "max": 6000, "current": 0})
        self.assertEqual((r["core_lock"], r["mem_lock"]), ({"min": 210, "max": 3105}, {"min": 405, "max": 8001}))
        self.assertFalse(r["power"]["supported"])
        self.assertEqual(r["power"]["enforced_mw"], 115000)
        self.assertEqual((lib.calls[0], lib.calls[-1]), ("nvmlInit_v2", "nvmlShutdown"))
        self.assertNotIn("Set", "".join(lib.calls))  # a query never writes

    def test_apply_order_offsets_then_locks_then_power(self):
        lib = FakeNvml(power_ok=True)
        r = self.serve(lib, op="apply", pci="0000:01:00.0", core_offset=-100, mem_offset=200,
                       core_lock=1500, core_lock_min=210, mem_lock=None, power_limit_mw=90000)
        self.assertTrue(r["ok"])
        writes = [c for c in lib.calls if "Set" in c or "Reset" in c]
        self.assertEqual(writes, ["nvmlDeviceSetClockOffsets", "nvmlDeviceSetClockOffsets",
                                  "nvmlDeviceSetGpuLockedClocks", "nvmlDeviceResetMemoryLockedClocks",
                                  "nvmlDeviceSetPowerManagementLimit"])
        self.assertEqual((r["core_offset"], r["mem_offset"]), (-100, 200))

    def test_old_driver_uses_the_vf_offset(self):
        lib = FakeNvml(offsets_api=False)
        r = self.serve(lib, op="apply", core_offset=-50)
        self.assertTrue(r["ok"])
        self.assertIn("nvmlDeviceSetGpcClkVfOffset", lib.calls)
        self.assertEqual(lib.offset[0], -50)

    def test_reset_required_is_reported(self):
        lib = FakeNvml(fail={"nvmlDeviceSetClockOffsets": 16})
        r = self.serve(lib, op="apply", mem_offset=500)
        self.assertEqual((r["ok"], r["rc"]), (False, 16))
        self.assertEqual(lib.calls[-1], "nvmlShutdown")

    def test_a_failure_halfway_reports_what_was_written(self):
        class MemFails(FakeNvml):
            def _nvmlDeviceSetClockOffsets(self, dev, ref):
                if ref._obj.type == nvml.CLOCK_MEM:
                    return 4
                return super()._nvmlDeviceSetClockOffsets(dev, ref)
        lib = MemFails()
        r = self.serve(lib, op="apply", core_offset=100, mem_offset=200)
        self.assertEqual((r["ok"], r["rc"], r["done"]), (False, 4, ["core_offset"]))
        self.assertEqual(lib.calls[-1], "nvmlShutdown")

    def test_bad_requests(self):
        for line in ("nope", "[]", json.dumps({"op": "rm"})):
            with self.subTest(line=line):
                self.assertEqual(nvml.serve(line, lib=FakeNvml())["ok"], False)

    def test_non_int_values_are_ignored(self):
        lib = FakeNvml()
        self.serve(lib, op="apply", core_offset="100", mem_offset=1.5)
        self.assertNotIn("nvmlDeviceSetClockOffsets", lib.calls)

    def test_offset_struct_version(self):
        self.assertEqual(nvml.CLOCK_OFFSET_V1, ctypes.sizeof(nvml.ClockOffset) | (1 << 24))
        self.assertEqual(ctypes.sizeof(nvml.ClockOffset), 24)

    def test_helper_has_no_package_imports(self):
        with open(nvml.__file__) as f:
            src = f.read()
        self.assertNotIn("from .", src)
        self.assertNotIn("import boreas", src)


class TestCli(unittest.TestCase):
    def run_cli(self, argv, entry=None):
        sent = []

        def call(cmd, timeout=30, **kw):
            sent.append((cmd, kw))
            if cmd == "status":
                return {"mode": 1, "gpu_tune": None}
            if cmd == "get_mode":
                return {"mode": entry or {"gpu_apply": False, "gpu_tune": {"core_offset": -50}}}
            if cmd == "gpu_recover":
                return {"recovered": False}
            return {}
        with patch.object(client, "call", call), patch("sys.stdout"), patch("sys.stderr"):
            rc = client.main(argv)
        return rc, [s for s in sent if s[0] not in ("status", "get_mode")]

    def test_gpu_tune_edits_the_active_mode(self):
        rc, sent = self.run_cli(["gpu-tune", "mem-offset", "200"])
        self.assertEqual(rc, 0)
        self.assertEqual(sent, [("update_mode", {"mode": 1, "data": {"gpu_tune": {"core_offset": -50, "mem_offset": 200}}})])
        self.assertEqual(self.run_cli(["gpu-tune", "core-lock", "off"])[1][0][1]["data"]["gpu_tune"]["core_lock"], None)
        self.assertEqual(self.run_cli(["gpu-tune", "power-limit", "default"])[1][0][1]["data"]["gpu_tune"]["power_limit_w"], None)
        self.assertEqual(self.run_cli(["gpu-tune", "on"])[1], [("update_mode", {"mode": 1, "data": {"gpu_apply": True}})])
        self.assertEqual(self.run_cli(["gpu-tune", "reset"])[1][0][1]["data"], {"gpu_apply": False, "gpu_tune": {}})

    def test_gpu_tune_bad_input(self):
        self.assertEqual(self.run_cli(["gpu-tune", "core-offset", "x"]), (2, []))
        self.assertEqual(self.run_cli(["gpu-tune", "fan", "1"]), (2, []))

    def test_gpu_recover(self):
        rc, sent = self.run_cli(["gpu", "recover"])
        self.assertEqual((rc, sent), (1, [("gpu_recover", {})]))


class TestStrings(unittest.TestCase):
    def setUp(self):
        self.addCleanup(i18n.set_language, i18n.current)  # the GUI modules expect their language back

    def test_service_messages_are_translated(self):
        i18n.set_language("tr")
        for text, want in (
                ("GPU core clock offset must be -250..250 MHz", "GPU çekirdek saat ofseti -250..250 MHz olmalı"),
                ("GPU power limit must be 5..140 W", "GPU güç sınırı 5..140 W olmalı"),
                ("Could not apply the GPU tuning: x", "GPU ayarı uygulanamadı: x"),
                (gpu_tune.RESET_NOTICE, "Bu saat ayarından sonra GPU'nun sıfırlanması gerekiyor. Bu mod için GPU ayarı kapatıldı."),
                (gpu_tune.CRASH_NOTICE, "Son çökmeden sonra GPU ayarı uygulanmadı. Değerleri kontrol edip yeniden uygulayın."),
                ("Nothing to recover: the dGPU is present", "Kurtarılacak bir şey yok: dGPU yerinde"),
                (gpu_tune.POWER_UNSUPPORTED, "GPU güç sınırı bu cihazda desteklenmiyor"),
                ("dGPU recovery needs the firmware GPU engine", "dGPU kurtarma için Firmware GPU motoru gerekir")):
            with self.subTest(text=text):
                self.assertEqual(i18n.tr_msg(text), want)

    def test_tray_and_card_states_are_translated(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from boreas.gui import app as A, gpu_panel
        texts = set(A.DGPU_TEXT.values()) | {label for _key, label in gpu_panel.THROTTLE} | set(gpu_panel.LIVE_ROWS)
        from boreas.translations import MESSAGES
        self.assertEqual(sorted(texts - set(MESSAGES)), [])


if __name__ == "__main__":
    unittest.main()
