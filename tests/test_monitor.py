"""Live monitor samples on the fake sysfs tree: python3 -m unittest tests.test_monitor"""

import io
import json
import os
import shutil
import subprocess
import threading
import time
import unittest
from contextlib import redirect_stdout
from unittest.mock import Mock, patch

try:
    from .test_boreas import ARM, DGPU, R, Base, enter_eco, put
except ImportError:
    from test_boreas import ARM, DGPU, R, Base, enter_eco, put

from boreas import client, config, daemon, gpu, hw, monitor  # noqa: E402

RAPL = R + "/sys/class/powercap/intel-rapl:0"
AMDGPU = R + "/sys/class/hwmon/hwmon3"
KEYS = {"t", "cpu_temp", "ccd_temps", "igpu_temp", "gpu_temp", "fans", "cpu_w", "cpu_w_src", "battery_w", "ram_used_kb",
        "ram_total_kb", "cpu_load", "cpu_mhz", "core_mhz", "igpu_mhz", "gpu_w", "gpu"}
GPU_KEYS = {"state", "load", "mem_used_mb", "mem_total_mb", "clock_mhz", "pstate"}


def stat_line(user, nice, system, idle, iowait, irq=0, softirq=0, steal=0, guest=0, guest_nice=0):
    return (f"cpu  {user} {nice} {system} {idle} {iowait} {irq} {softirq} {steal} {guest} {guest_nice}\n"
            f"cpu0 {user} {nice} {system} {idle} {iowait} 0 0 0 0 0\nintr 1 2 3\n")


def smi(text="2.50, 2.55, 140.00, 3, 512, 8188, 210, 44, P8", rc=0, err=""):
    return lambda *a, **k: subprocess.CompletedProcess(a, rc, stdout=text, stderr=err)


class MonitorBase(Base):
    def setUp(self):
        super().setUp()
        put(RAPL + "/name", "package-0")
        put(RAPL + "/energy_uj", 1_000_000_000)
        put(RAPL + "/max_energy_range_uj", 65_532_610_987)
        put(R + "/sys/class/powercap/intel-rapl:0:0/name", "core")
        put(R + "/sys/class/powercap/intel-rapl:0:0/energy_uj", 5)
        put(R + monitor.PROC_STAT, stat_line(1000, 0, 500, 8000, 500))
        put(R + monitor.PROC_MEMINFO, "MemTotal:       32035704 kB\nMemFree:  1000 kB\n"
                                      "MemAvailable:   24035704 kB\n")
        for n, khz in ((0, 2_000_000), (1, 3_000_000)):
            put(f"{R}/sys/devices/system/cpu/cpu{n}/cpufreq/scaling_cur_freq", khz)
        put(R + "/sys/devices/system/cpu/cpufreq/policy0/scaling_cur_freq", 9_000_000)  # not a CPU
        os.makedirs(R + "/sys/devices/system/cpu/cpuidle", exist_ok=True)
        put(AMDGPU + "/name", "amdgpu")
        put(AMDGPU + "/temp1_input", 47000)
        put(AMDGPU + "/power1_input", 20_237_000)
        put(AMDGPU + "/freq1_input", 600_000_000)
        put(AMDGPU + "/device/power/runtime_status", "active")
        put(AMDGPU + "/device/boot_vga", 1)
        self.now = 100.0
        self.ran = []

    def sampler(self, sleep=None):
        return monitor.Sampler(clock=lambda: self.now, wall=lambda: 1_700_000_000.0 + self.now,
                               sleep=sleep or (lambda s: None))

    def record(self, fake):
        def run(*a, **k):
            self.ran.append(a[0])
            return fake(*a, **k)
        p = patch.object(monitor.subprocess, "run", run)
        p.start()
        self.addCleanup(p.stop)


class TestHostSample(MonitorBase):
    def test_first_sample_has_every_key_and_no_deltas(self):
        s = self.sampler().sample("skipped")
        self.assertEqual(set(s), KEYS)
        self.assertEqual(set(s["gpu"]), GPU_KEYS)
        self.assertEqual(s["gpu"]["state"], "skipped")
        self.assertIsNone(s["cpu_w"])
        self.assertIsNone(s["cpu_load"])
        self.assertEqual(s["cpu_w_src"], "rapl")
        self.assertEqual(s["cpu_temp"], 54)
        self.assertEqual(s["igpu_temp"], 47)
        self.assertEqual(s["fans"], {"cpu": 4000, "gpu": 4300})
        self.assertEqual(s["ram_total_kb"], 32035704)
        self.assertEqual(s["ram_used_kb"], 8_000_000)
        self.assertEqual(s["cpu_mhz"], 2500)  # cpu0 and cpu1 only, not cpufreq/policy0
        self.assertEqual(s["igpu_mhz"], 600)
        self.assertIsNone(s["battery_w"])     # charging
        json.dumps(s)

    def test_core_clocks_without_topology_list_every_cpu(self):
        self.assertEqual(self.sampler().host()["core_mhz"], [[0, 2000], [1, 3000]])

    def test_core_clocks_join_the_threads_of_a_core(self):
        cpu = R + "/sys/devices/system/cpu/cpu"
        # cpu0 + cpu2 are one core, cpu1 + cpu10 another; cpu3 has core_id 0 in a second package
        for n, khz, package, core in ((0, 2_000_000, 0, 0), (1, 3_000_000, 0, 1), (2, 4_100_400, 0, 0),
                                      (10, 1_000_000, 0, 1), (3, 1_500_000, 1, 0)):
            put(f"{cpu}{n}/cpufreq/scaling_cur_freq", khz)
            put(f"{cpu}{n}/topology/physical_package_id", package)
            put(f"{cpu}{n}/topology/core_id", core)
        put(cpu + "4/topology/core_id", 4)  # switched off: no cpufreq reading
        s = self.sampler().host()
        self.assertEqual(s["core_mhz"], [[0, 4100], [1, 3000], [3, 1500]])
        self.assertEqual(s["cpu_mhz"], 2320)  # still the mean over every thread

    def test_no_cpufreq_gives_no_clocks(self):
        for n in (0, 1):
            os.remove(f"{R}/sys/devices/system/cpu/cpu{n}/cpufreq/scaling_cur_freq")
        s = self.sampler().host()
        self.assertEqual((s["cpu_mhz"], s["core_mhz"]), (None, []))

    def test_package_power_and_load_from_the_previous_reading(self):
        smp = self.sampler()
        smp.host()
        self.now += 2
        put(RAPL + "/energy_uj", 1_000_000_000 + 50_000_000)     # 50 J in 2 s
        # guest and guest_nice are already in user and nice: they must not count twice
        put(R + monitor.PROC_STAT, stat_line(1300, 0, 600, 8500, 600, guest=300, guest_nice=0))
        s = smp.host()
        self.assertEqual(s["cpu_w"], 25.0)
        self.assertEqual(s["cpu_load"], 40.0)  # busy 400 of 1000 jiffies

    def test_counter_wrap_uses_the_range(self):
        put(RAPL + "/energy_uj", 65_532_610_987 - 10_000_000)
        smp = self.sampler()
        smp.host()
        self.now += 1
        put(RAPL + "/energy_uj", 20_000_000)
        self.assertEqual(smp.host()["cpu_w"], 30.0)

    def test_a_long_gap_gives_no_average(self):
        smp = self.sampler()
        smp.host()
        self.now += 60
        put(RAPL + "/energy_uj", 2_000_000_000)
        put(R + monitor.PROC_STAT, stat_line(2000, 0, 900, 9000, 600))
        s = smp.host()
        self.assertIsNone(s["cpu_w"])
        self.assertIsNone(s["cpu_load"])
        self.now += 1
        put(RAPL + "/energy_uj", 2_010_000_000)
        self.assertEqual(smp.host()["cpu_w"], 10.0)  # live again from the next reading

    def test_requests_inside_half_a_second_share_one_sample(self):
        smp = self.sampler()
        first = smp.host()
        self.now += 0.3
        put(RAPL + "/energy_uj", 9_000_000_000)
        self.assertEqual(smp.host(), first)
        self.now += 0.3
        self.assertNotEqual(smp.host()["t"], first["t"])

    def test_gpu_flag_does_not_share_the_gpu_block(self):
        smp = self.sampler()
        self.record(smi())
        smp.gpu("ok")  # the wake sample is thrown away
        self.now += 1.5
        with_gpu = smp.sample("ok")
        without = smp.sample("skipped")
        self.assertEqual(with_gpu["gpu"]["state"], "ok")
        self.assertEqual(without["gpu"]["state"], "skipped")
        self.assertIsNone(without["gpu_w"])

    def test_amdgpu_ppt_when_rapl_is_missing(self):
        shutil.rmtree(R + "/sys/class/powercap")
        s = self.sampler().host()
        self.assertEqual(s["cpu_w"], 20.2)
        self.assertEqual(s["cpu_w_src"], "amdgpu")

    def test_unreadable_rapl_falls_back_too(self):
        os.remove(RAPL + "/energy_uj")
        s = self.sampler().host()
        self.assertEqual(s["cpu_w_src"], "amdgpu")

    def test_a_sleeping_amdgpu_device_is_not_read(self):
        shutil.rmtree(R + "/sys/class/powercap")
        put(AMDGPU + "/device/power/runtime_status", "suspended")
        with patch.object(monitor.hw, "read_int", wraps=monitor.hw.read_int) as read_int:
            s = self.sampler().host()
        self.assertIsNone(s["cpu_w"])
        self.assertIsNone(s["cpu_w_src"])
        self.assertIsNone(s["igpu_mhz"])
        self.assertFalse(any("hwmon3/power1" in c.args[0] or "hwmon3/freq1" in c.args[0]
                             for c in read_int.call_args_list))

    def test_the_boot_vga_amdgpu_is_preferred(self):
        put(R + "/sys/class/hwmon/hwmon1/name", "amdgpu")  # a Radeon dGPU listed first
        put(R + "/sys/class/hwmon/hwmon1/freq1_input", 2_000_000_000)
        put(R + "/sys/class/hwmon/hwmon1/device/power/runtime_status", "active")
        put(R + "/sys/class/hwmon/hwmon1/device/boot_vga", 0)
        self.assertEqual(monitor.amdgpu_hwmon(), "/sys/class/hwmon/hwmon3")

    def test_igpu_temperature_comes_from_the_same_hwmon(self):
        # review B5: a Radeon dGPU listed first gives neither the iGPU temperature nor a read while asleep
        put(R + "/sys/class/hwmon/hwmon1/name", "amdgpu")
        put(R + "/sys/class/hwmon/hwmon1/temp1_input", 88000)
        put(R + "/sys/class/hwmon/hwmon1/device/power/runtime_status", "suspended")
        with patch.object(monitor.hw, "read_int", wraps=monitor.hw.read_int) as read_int:
            s = self.sampler().host()
        self.assertEqual(s["igpu_temp"], 47)
        self.assertEqual(s["cpu_temp"], 54)
        self.assertFalse(any("hwmon1/" in c.args[0] for c in read_int.call_args_list))
        put(R + "/sys/class/hwmon/hwmon1/device/power/runtime_status", "active")
        put(R + "/sys/class/hwmon/hwmon1/device/boot_vga", 0)
        self.assertEqual(self.sampler().host()["igpu_temp"], 47)
        os.remove(R + "/sys/class/hwmon/hwmon5/temp1_input")
        put(R + "/sys/class/hwmon/hwmon4/name", "coretemp")
        put(R + "/sys/class/hwmon/hwmon4/temp1_input", 71000)
        self.assertEqual(monitor.cpu_temp(), 71)

    def test_battery_watts_only_while_discharging(self):
        b = R + "/sys/class/power_supply/BAT0"
        put(b + "/power_now", 15_300_000)
        self.assertIsNone(monitor.battery_watts())
        put(b + "/status", "Discharging")
        self.assertEqual(monitor.battery_watts(), 15.3)
        os.remove(b + "/power_now")
        put(b + "/current_now", 1_000_000)     # 1 A
        put(b + "/voltage_now", 16_000_000)    # 16 V
        self.assertEqual(monitor.battery_watts(), 16.0)
        put(b + "/status", "Not charging")
        self.assertIsNone(monitor.battery_watts())

    def test_settle_takes_two_readings_for_a_one_shot_client(self):
        def sleep(s):
            self.assertEqual(s, monitor.SETTLE_S)
            self.now += s
            put(RAPL + "/energy_uj", 1_000_000_000 + 10_000_000)
            put(R + monitor.PROC_STAT, stat_line(1050, 0, 500, 8050, 500))
        smp = self.sampler(sleep)
        s = smp.sample("skipped", fresh=True)
        self.assertEqual(s["cpu_w"], 20.0)
        self.assertEqual(s["cpu_load"], 50.0)

    def test_ccd_temperatures_are_found_by_their_labels(self):
        self.assertEqual(monitor.ccd_temps(), [])
        d = R + hw.hwmon_by_name("k10temp")
        for n, label, v in ((1, "Tctl", 93600), (3, "Tccd1", 88600), (4, "Tccd2", 89100), (5, "Tccd3", None)):
            put(f"{d}/temp{n}_label", label)
            self.addCleanup(os.remove, f"{d}/temp{n}_label")
            if v is not None:
                put(f"{d}/temp{n}_input", v)
        self.assertEqual(self.sampler().host()["ccd_temps"], [[1, 88], [2, 89]])
        self.assertEqual(monitor.cpu_temp(), 93)

    def test_settle_does_not_wait_with_a_recent_reading(self):
        slept = []
        smp = self.sampler(slept.append)
        smp.host()
        self.now += 1
        smp.sample("skipped", fresh=True)
        self.assertEqual(slept, [])

    def test_missing_proc_files_give_none(self):
        os.remove(R + monitor.PROC_STAT)
        os.remove(R + monitor.PROC_MEMINFO)
        s = self.sampler().host()
        self.assertIsNone(s["cpu_load"])
        self.assertIsNone(s["ram_used_kb"])
        self.assertIsNone(s["ram_total_kb"])


class TestNvidiaSmi(MonitorBase):
    def test_parse_prefers_the_average_and_rejects_impossible_power(self):
        f = monitor.NVSMI_FIELDS
        self.assertEqual(monitor.parse_nvsmi("2.50, 3.00, 140.00, 3, 512, 8188, 210, 44, P8", f)["power_w"], 2.5)
        self.assertEqual(monitor.parse_nvsmi("[N/A], 3.00, 140.00, 3, 512, 8188, 210, 44, P8", f)["power_w"], 3.0)
        bogus = monitor.parse_nvsmi("588.21, 588.21, 140.00, 0, 512, 8188, 210, 44, P8", f)
        self.assertIsNone(bogus["power_w"])
        self.assertEqual(bogus["temp"], 44)
        # no max limit: the cap is 100 W x 1.25
        self.assertIsNone(monitor.parse_nvsmi("130, 130, [N/A], 0, 1, 2, 3, 4, P0", f)["power_w"])
        self.assertEqual(monitor.parse_nvsmi("120, 130, [N/A], 0, 1, 2, 3, 4, P0", f)["power_w"], 120.0)
        odd = monitor.parse_nvsmi("N/A, Not Supported, N/A, N/A, N/A, N/A, N/A, N/A, junk", f)
        self.assertTrue(all(odd[k] is None for k in odd))
        self.assertIsNone(monitor.parse_nvsmi("1, 2, 3", f))  # wrong field count

    def test_states_other_than_ok_never_run_nvidia_smi(self):
        self.record(smi())
        smp = self.sampler()
        for state in ("asleep", "off", "battery", "missing", "skipped", "unknown", "nonsense"):
            block = smp.gpu(state)
            self.assertEqual(block["state"], "unknown" if state == "nonsense" else state)
            self.assertIsNone(block["power_w"])
        self.assertEqual(self.ran, [])

    def test_wake_sample_is_thrown_away_then_cached(self):
        self.record(smi())
        smp = self.sampler()
        first = smp.gpu("ok")
        self.assertEqual(first["state"], "ok")
        self.assertIsNone(first["power_w"])
        self.assertIsNone(first["temp"])
        self.now += 1
        block = smp.gpu("ok")
        self.assertEqual(block["power_w"], 2.5)
        self.assertEqual(block["load"], 3)
        self.assertEqual(block["mem_used_mb"], 512)
        self.assertEqual(block["clock_mhz"], 210)
        self.assertEqual(block["pstate"], "P8")
        self.assertEqual(block["temp"], 44)
        self.assertEqual(len(self.ran), 2)
        self.now += 1
        self.assertEqual(smp.gpu("ok"), block)  # one call per 2 s
        self.assertEqual(len(self.ran), 2)
        self.now += 1.5
        smp.gpu("ok")
        self.assertEqual(len(self.ran), 3)

    def test_first_sample_after_a_pause_is_thrown_away_too(self):
        self.record(smi())
        smp = self.sampler()
        smp.gpu("ok")
        self.now += 1
        self.assertEqual(smp.gpu("ok")["power_w"], 2.5)
        self.now += 60  # the window was hidden; the dGPU stayed awake for another program
        self.assertIsNone(smp.gpu("ok")["power_w"])
        self.now += 1
        self.assertEqual(smp.gpu("ok")["power_w"], 2.5)

    def test_sleep_and_wake_throws_the_first_sample_away(self):
        self.record(smi())
        smp = self.sampler()
        smp.gpu("ok")
        self.now += 1
        smp.gpu("ok")
        self.now += 1
        smp.gpu("asleep")
        self.now += 1
        self.assertIsNone(smp.gpu("ok")["power_w"])

    def test_old_driver_falls_back_to_power_draw_once(self):
        def run(*a, **k):
            if "power.draw.average" in a[0][1]:
                return subprocess.CompletedProcess(a, 2, stdout="",
                                                   stderr='Field "power.draw.average" is not a valid field to query.')
            return subprocess.CompletedProcess(a, 0, stdout="30.00, 115.00, 50, 2048, 6144, 1500, 61, P2\n")
        self.record(run)
        smp = self.sampler()
        smp.gpu("ok")
        self.now += 1
        block = smp.gpu("ok")
        self.assertEqual(block["power_w"], 30.0)
        self.assertEqual(block["temp"], 61)
        self.assertIs(smp.fields, monitor.NVSMI_LEGACY)
        self.assertEqual(len(self.ran), 3)  # the rejected query is not asked again

    def test_first_good_sample_after_an_error_is_thrown_away(self):
        # review B3: ok, ok, error, then a reading that may be left over from the transition
        smp = self.sampler()
        with patch.object(monitor.subprocess, "run", smi()):
            smp.gpu("ok")
            self.now += 1
            self.assertEqual(smp.gpu("ok")["power_w"], 2.5)
        self.now += 2
        with patch.object(monitor.subprocess, "run", smi(rc=9, text="", err="NVIDIA-SMI has failed")):
            self.assertEqual(smp.gpu("ok")["state"], "error")
        self.now += 2
        with patch.object(monitor.subprocess, "run", smi("150, 150, 140, 3, 512, 8188, 210, 44, P8")):
            self.assertIsNone(smp.gpu("ok")["power_w"])
            self.now += 1
            self.assertEqual(smp.gpu("ok")["power_w"], 150.0)

    def test_one_shot_client_gets_dgpu_values(self):
        # review B2: boreasctl monitor asks once; the thrown away reading is taken before the wait
        self.record(smi())
        slept = []

        def sleep(s):
            slept.append(s)
            self.now += s
        smp = self.sampler(sleep)
        s = smp.sample("ok", fresh=True)
        self.assertEqual(s["gpu_w"], 2.5)
        self.assertEqual(s["gpu_temp"], 44)
        self.assertEqual(s["gpu"]["load"], 3)
        self.assertEqual(s["gpu"]["mem_total_mb"], 8188)
        self.assertEqual(len(self.ran), 2)
        self.assertEqual(slept, [monitor.SETTLE_S])
        # a second one-shot request soon after uses the cache: no new query and no wait
        self.now += 1
        s = smp.sample("ok", fresh=True)
        self.assertEqual(s["gpu_w"], 2.5)
        self.assertEqual(len(self.ran), 2)
        self.assertEqual(slept, [monitor.SETTLE_S])

    def test_one_shot_client_with_a_sleeping_dgpu_runs_nothing(self):
        self.record(smi())
        smp = self.sampler()
        self.assertEqual(smp.sample("asleep", fresh=True)["gpu"]["state"], "asleep")
        self.assertEqual(self.ran, [])

    def test_failures_give_the_error_state(self):
        smp = self.sampler()
        for fake in (smi(rc=9, text="", err="NVIDIA-SMI has failed"), smi(text="garbage"),
                     Mock(side_effect=subprocess.TimeoutExpired("nvidia-smi", 3)),
                     Mock(side_effect=FileNotFoundError("nvidia-smi"))):
            with self.subTest(fake=fake), patch.object(monitor.subprocess, "run", fake):
                self.now += 10
                self.assertEqual(smp.gpu("ok")["state"], "error")


class TestSlowNvidiaSmi(MonitorBase):
    """nvidia-smi hangs until the test lets it go."""

    def setUp(self):
        super().setUp()
        self.gate = threading.Event()
        self.addCleanup(self.gate.set)
        answer = smi()

        def slow(*a, **k):
            self.gate.wait(20)
            return answer(*a, **k)
        self.record(slow)
        p = patch.object(monitor, "GPU_WAIT_S", 0.05)
        p.start()
        self.addCleanup(p.stop)

    def finish(self, call):
        self.gate.set()
        self.assertTrue(call.done.wait(5))

    def test_the_host_values_do_not_wait(self):
        s = self.sampler()
        t = time.monotonic()
        out = s.sample("ok")
        self.assertLess(time.monotonic() - t, 2)
        self.assertEqual(out["cpu_temp"], monitor.cpu_temp())
        self.assertEqual((out["gpu"]["state"], out["gpu_w"]), ("ok", None))  # asked, no answer yet
        for _ in range(5):
            self.now += 1
            s.sample("ok")
        self.assertEqual(len(self.ran), 1)  # never a second process next to the slow one
        self.finish(s.smi)

    def test_a_sleeping_dgpu_or_gpu_false_never_waits_for_it(self):
        s = self.sampler()
        s.sample("ok")
        for state in ("asleep", "skipped"):
            with patch.object(monitor.SlowCall, "run", side_effect=AssertionError("waited")):
                self.assertEqual(s.sample(state)["gpu"]["state"], state)
        self.finish(s.smi)

    def test_a_query_from_before_a_pause_is_not_shown_after_it(self):
        s = self.sampler()
        s.sample("ok")
        s.sample("asleep")
        self.now += 1
        self.gate.set()
        for _ in range(2):  # joins the old query, then its own first reading: both thrown away
            self.assertIsNone(s.gpu("ok", wait=5)["power_w"])
        self.now += 2
        self.assertEqual(s.gpu("ok", wait=5)["power_w"], 2.5)
        self.assertEqual(len(self.ran), 3)

    def test_one_that_cannot_be_killed_is_an_error_and_recovers(self):
        s = self.sampler()
        s.sample("ok")
        with patch.object(monitor, "NVSMI_STUCK_S", 0):
            self.now += 10
            self.assertEqual(s.sample("ok")["gpu"]["state"], "error")
            self.assertEqual(len(self.ran), 1)
        self.finish(s.smi)
        for _ in range(3):  # the readings after a pause are thrown away first
            self.now += 2
            out = s.sample("ok")
        self.assertEqual(out["gpu_w"], 2.5)

    def test_an_error_is_cached_from_its_end(self):
        s = self.sampler()

        def timeout(*a, **k):
            self.now += 3
            raise monitor.subprocess.TimeoutExpired(a[0], 3)
        self.record(timeout)
        self.assertEqual(s.gpu("ok", wait=5)["state"], "error")
        ran = len(self.ran)
        self.now += 1
        self.assertEqual(s.gpu("ok", wait=5)["state"], "error")
        self.assertEqual(len(self.ran), ran)

    def test_status_shows_the_last_temperature_while_a_slow_query_runs(self):
        d = daemon.Daemon(config.Config())
        d.gpu_temp_cache = (time.monotonic() - 6, 44)
        with patch.object(d, "dgpu_awake", return_value=(True, "ok")), \
                patch.object(daemon.hw, "ac_online", return_value=True):
            t = time.monotonic()
            self.assertEqual([d.gpu_temp(), d.gpu_temp()], [44, 44])
            self.assertLess(time.monotonic() - t, 1)
            self.assertEqual(len(self.ran), 1)
            self.finish(d.gpu_temp_call)

    def test_status_does_not_wait_for_one_that_cannot_be_killed(self):
        d = daemon.Daemon(config.Config())
        d.gpu_temp_cache = (float("-inf"), None)
        with patch.object(d, "dgpu_awake", return_value=(True, "ok")), \
                patch.object(daemon.hw, "ac_online", return_value=True), \
                patch.object(monitor, "NVSMI_STUCK_S", 0.2):
            t = time.monotonic()
            self.assertEqual([d.gpu_temp() for _ in range(3)], [None] * 3)
            self.assertLess(time.monotonic() - t, 2)
            self.assertEqual(len(self.ran), 1)
            self.finish(d.gpu_temp_call)

    def status_daemon(self, cached):
        d = daemon.Daemon(config.Config())
        d.gpu_temp_cache = cached
        self.awake = (True, "ok")
        full = subprocess.run

        def run(cmd, **k):  # status() asks for the temperature alone
            out = full(cmd, **k)
            return Mock(stdout="77\n") if "--query-gpu=temperature.gpu" in cmd else out
        for p in (patch.object(subprocess, "run", run), patch.object(d, "dgpu_awake", lambda *a: self.awake),
                  patch.object(daemon.hw, "ac_online", return_value=True)):
            p.start()
            self.addCleanup(p.stop)
        return d

    def test_status_does_not_show_a_query_from_before_the_dgpu_slept(self):
        d = self.status_daemon((time.monotonic() - 6, 44))
        self.assertEqual(d.gpu_temp(), 44)  # starts the slow query
        self.awake = (False, "asleep")
        self.assertIsNone(d.gpu_temp())
        self.finish(d.gpu_temp_call)
        self.assertIsNone(d.gpu_temp())

    def test_status_after_a_wake_waits_for_the_first_value(self):
        d = self.status_daemon((float("-inf"), None))
        self.awake = (False, "asleep")
        self.assertIsNone(d.gpu_temp())
        d.gpu_temp_cache = (time.monotonic() - 6, None)
        self.awake = (True, "ok")
        self.gate.set()
        self.assertEqual(d.gpu_temp(), 77)

    def test_status_does_not_wait_again_after_a_failed_query(self):
        d = self.status_daemon((time.monotonic() - 6, None))
        t = time.monotonic()
        self.assertIsNone(d.gpu_temp())
        self.assertLess(time.monotonic() - t, 1)
        self.finish(d.gpu_temp_call)

    def test_the_last_values_stay_until_a_slow_query_answers(self):
        s = self.sampler()
        self.gate.set()
        for _ in range(2):  # the first reading is thrown away
            s.gpu("ok", wait=5)
            self.now += 2
        self.gate.clear()
        s._last_smi = self.now + 1  # that query itself took 3 s
        self.now += 4  # 6 s after its start, 3 s after its answer
        self.assertEqual(s.gpu("ok", wait=0)["power_w"], 2.5)
        self.now += 3
        self.assertIsNone(s.gpu("ok", wait=0)["power_w"])
        self.finish(s.smi)

    def test_a_one_shot_client_that_joins_an_old_query_still_gets_values(self):
        s = self.sampler()
        s.sample("ok")
        s.sample("asleep")
        self.now += 1
        self.gate.set()
        self.assertEqual(s.sample("ok", fresh=True)["gpu_w"], 2.5)

    def test_the_monitor_starts_no_query_during_the_switch_to_eco(self):
        d = self.status_daemon((float("-inf"), None))
        self.gate.set()
        seen = []

        def set_eco(on):
            before = len(self.ran)
            d.monitor_sample()  # the open monitor window asks meanwhile
            seen.append(len(self.ran) - before)
        with patch.object(gpu, "set_eco", set_eco), patch.object(d, "monitor_gpu_state", lambda: "ok"):
            d.apply_gpu_target(gpu.ECO, explicit=True)
            self.assertEqual(seen, [0])
            d.monitor_sample()
            self.assertTrue(d.monitor_sampler.smi.done.wait(5))
        self.assertEqual(len(self.ran), 1)  # and asks again afterwards

    def test_eco_waits_for_boreas_own_nvidia_smi(self):
        d = daemon.Daemon(config.Config())
        d.gpu_temp_call.run(d.read_gpu_temp, 0)
        running = []
        with patch.object(gpu, "set_eco", lambda on: running.append(d.gpu_temp_call.done.is_set())):
            threading.Timer(0.1, self.gate.set).start()
            d.apply_gpu_target(gpu.ECO, explicit=True)
        self.assertEqual(running, [True])


class TestDaemonMonitor(MonitorBase):
    def make(self):
        d = daemon.Daemon(config.Config())
        d.monitor_sampler = self.sampler()
        return d

    def awake(self):
        put(R + DGPU + "/power/runtime_status", "active")

    def test_handle_answers_without_init(self):
        # tests (and the B12 review) build a Daemon without __init__: the sampler is made on first use
        d = daemon.Daemon.__new__(daemon.Daemon)
        d.cfg = config.Config()
        r = d.handle({"cmd": "monitor", "gpu": False})
        self.assertEqual(set(r), KEYS)
        self.assertIsInstance(d.monitor_sampler, monitor.Sampler)
        self.assertEqual(r["gpu"]["state"], "skipped")

    def test_monitor_does_not_wait_for_the_service_lock(self):
        d = self.make()
        held, release = threading.Event(), threading.Event()

        def hold():
            with d.lock:
                held.set()
                release.wait(5)
        t = threading.Thread(target=hold)
        t.start()
        held.wait(5)
        try:
            r = d.handle({"cmd": "monitor"})
        finally:
            release.set()
            t.join()
        self.assertEqual(r["cpu_temp"], 54)

    def test_sleeping_dgpu_is_not_queried(self):
        self.record(smi())
        put(R + DGPU + "/power/runtime_status", "suspended")
        d = self.make()
        self.assertEqual(d.handle({"cmd": "monitor"})["gpu"]["state"], "asleep")
        self.assertEqual(self.ran, [])

    def test_eco_reports_off(self):
        self.record(smi())
        enter_eco()
        d = self.make()
        self.assertEqual(d.handle({"cmd": "monitor"})["gpu"]["state"], "off")
        self.assertEqual(self.ran, [])

    def test_no_nvidia_dgpu_is_missing(self):
        self.record(smi())
        shutil.rmtree(R + DGPU)
        d = self.make()
        self.assertEqual(d.handle({"cmd": "monitor"})["gpu"]["state"], "missing")
        self.assertEqual(self.ran, [])

    def test_hybrid_on_battery_is_not_queried(self):
        self.record(smi())
        self.awake()
        put(R + "/sys/class/power_supply/ADP0/online", 0)
        d = self.make()
        self.assertEqual(d.handle({"cmd": "monitor"})["gpu"]["state"], "battery")
        self.assertEqual(self.ran, [])

    def test_ultimate_on_battery_is_queried(self):
        self.record(smi())
        self.awake()
        put(R + "/sys/class/power_supply/ADP0/online", 0)
        put(f"{ARM}/gpu_mux_mode/current_value", 0)
        d = self.make()
        self.assertEqual(d.handle({"cmd": "monitor"})["gpu"]["state"], "ok")
        self.assertEqual(len(self.ran), 1)

    def test_gpu_false_does_no_gpu_work(self):
        self.record(smi())
        self.awake()
        d = self.make()
        with patch.object(d, "monitor_gpu_state") as state:
            r = d.handle({"cmd": "monitor", "gpu": False})
        state.assert_not_called()
        self.assertEqual(r["gpu"]["state"], "skipped")
        self.assertEqual(self.ran, [])

    def test_awake_dgpu_values_and_shared_temperature(self):
        self.record(smi())
        self.awake()
        d = self.make()
        d.handle({"cmd": "monitor"})
        self.now += 1
        r = d.handle({"cmd": "monitor"})
        self.assertEqual(r["gpu"]["state"], "ok")
        self.assertEqual(r["gpu_w"], 2.5)
        self.assertEqual(r["gpu_temp"], 44)
        self.assertEqual(r["gpu"]["mem_total_mb"], 8188)
        # status() reuses the reading instead of starting its own nvidia-smi
        with patch.object(daemon.subprocess, "run", side_effect=AssertionError("second call")):
            self.assertEqual(d.gpu_temp(), 44)
        json.dumps(r)

    def test_cardwire_uses_the_state_status_saw(self):
        self.record(smi())
        self.awake()
        self.addCleanup(gpu.gpu_engine.set_config_backend, None)
        d = self.make()
        gpu.gpu_engine.set_config_backend("cardwire")
        for engine, want in (({"policy": "standard", "runtime_status": "active"}, "ok"),
                             ({"policy": "standard", "runtime_status": "suspended"}, "asleep"),
                             ({"policy": "eco", "runtime_status": "active"}, "off"),
                             ({"policy": "smart", "runtime_status": "active"}, "asleep"),
                             ({"policy": "standard", "runtime_status": "active",
                               "device": {"vendor": "amd"}}, "missing"),
                             (None, "unknown")):
            with self.subTest(engine=engine):
                d.gpu_state_seen = (daemon.time.monotonic(), {"engine": engine})
                with patch.object(gpu, "state", side_effect=AssertionError("cardwire asked")):
                    self.assertEqual(d.monitor_gpu_state(), want)

    def test_cardwire_state_is_checked_against_sysfs(self):
        # review B1: cardwire said "awake" a moment ago, but the dGPU has gone to sleep since then
        self.record(smi())
        self.addCleanup(gpu.gpu_engine.set_config_backend, None)
        d = self.make()
        gpu.gpu_engine.set_config_backend("cardwire")
        active = {"engine": {"policy": "standard", "runtime_status": "active"}}
        put(R + DGPU + "/power/runtime_status", "suspended")
        d.gpu_state_seen = (daemon.time.monotonic() - 1, active)
        with patch.object(gpu, "state", side_effect=AssertionError("cardwire asked")):
            self.assertEqual(d.monitor_gpu_state(), "asleep")
            self.assertEqual(d.handle({"cmd": "monitor"})["gpu"]["state"], "asleep")
        shutil.rmtree(R + DGPU)
        with patch.object(gpu, "state", side_effect=AssertionError("cardwire asked")):
            self.assertEqual(d.monitor_gpu_state(), "missing")
        self.assertEqual(self.ran, [])

    def test_cardwire_state_is_reused_for_two_seconds_at_most(self):
        self.addCleanup(gpu.gpu_engine.set_config_backend, None)
        self.awake()
        d = self.make()
        gpu.gpu_engine.set_config_backend("cardwire")
        old = {"engine": {"policy": "standard", "runtime_status": "active"}}
        new = {"engine": {"policy": "eco", "runtime_status": "suspended"}}
        d.gpu_state_seen = (daemon.time.monotonic() - daemon.MONITOR_GPU_STATE_S - 0.1, old)
        with patch.object(gpu, "state", return_value=new) as state:
            self.assertEqual(d.monitor_gpu_state(), "off")
        state.assert_called_once()
        self.assertLessEqual(daemon.MONITOR_GPU_STATE_S, 2)

    def test_cardwire_old_state_asks_only_when_the_lock_is_free(self):
        self.addCleanup(gpu.gpu_engine.set_config_backend, None)
        d = self.make()
        gpu.gpu_engine.set_config_backend("cardwire")
        d.gpu_state_seen = None
        held, release = threading.Event(), threading.Event()

        def hold():
            with d.lock:
                held.set()
                release.wait(5)
        t = threading.Thread(target=hold)
        t.start()
        held.wait(5)
        try:
            with patch.object(gpu, "state") as state:
                self.assertEqual(d.monitor_gpu_state(), "unknown")
            state.assert_not_called()
        finally:
            release.set()
            t.join()
        fresh = {"engine": {"policy": "standard", "runtime_status": "suspended"}}
        with patch.object(gpu, "state", return_value=fresh) as state:
            self.assertEqual(d.monitor_gpu_state(), "asleep")
            self.assertEqual(d.monitor_gpu_state(), "asleep")
        state.assert_called_once()  # remembered for the next requests

    def test_status_remembers_the_gpu_state(self):
        d = self.make()
        with patch.object(d, "gpu_temp", return_value=None):
            d.handle({"cmd": "status"})
        self.assertIsNotNone(d.gpu_state_seen)
        self.assertEqual(d.gpu_state_seen[1]["mode"], "standard")

    def test_gpu_temp_unchanged_by_the_awake_helper(self):
        self.awake()
        self.assertEqual(daemon.Daemon.dgpu_awake(None, False), (True, "ok"))
        put(R + DGPU + "/power/runtime_status", "suspended")
        self.assertEqual(daemon.Daemon.dgpu_awake(None, False), (False, "asleep"))


class TestCli(MonitorBase):
    def test_monitor_prints_one_settled_sample(self):
        out = io.StringIO()
        with patch.object(client, "call", return_value={"cpu_temp": 54}) as call, redirect_stdout(out):
            self.assertEqual(client.main(["monitor"]), 0)
        call.assert_called_once_with("monitor", fresh=True)
        self.assertEqual(json.loads(out.getvalue()), {"cpu_temp": 54})
        self.assertIn("monitor", client.USAGE)

    def test_monitor_takes_no_arguments(self):
        with patch.object(client, "call") as call, redirect_stdout(io.StringIO()), \
                patch("sys.stderr", io.StringIO()):
            self.assertEqual(client.main(["monitor", "x"]), 2)
        call.assert_not_called()


if __name__ == "__main__":
    unittest.main()
