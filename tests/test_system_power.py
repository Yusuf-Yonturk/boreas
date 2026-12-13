"""The System settings on a fake sysfs tree: sleep type, the lid, nvidia-powerd on battery, the USB-C charger
mode and the battery details. Nothing here starts a process or touches the real system."""

import json
import os
import shutil
import subprocess
import threading
import unittest
from unittest.mock import Mock, patch

try:
    from .test_boreas import Base, R, enter_eco, get, put
except ImportError:
    from test_boreas import Base, R, enter_eco, get, put

from boreas import client, config, daemon, hw, i18n, syspolicy, syspower  # noqa: E402

MEM = R + syspower.MEM_SLEEP
ADP = R + "/sys/class/power_supply/ADP0/online"
BAT = R + "/sys/class/power_supply/BAT0"
UNIT = R + "/usr/lib/systemd/system/nvidia-powerd.service"
CHARGE_MODE = R + hw.NB_WMI + "/charge_mode"


def json_cfg(d):
    return json.dumps(d.cfg.data, sort_keys=True)


class TestMemSleep(Base):
    def setUp(self):
        super().setUp()
        put(MEM, "s2idle [deep]")

    def test_options_and_current(self):
        self.assertEqual(syspower.mem_sleep_options(), ["s2idle", "deep"])
        self.assertEqual(syspower.mem_sleep_current(), "deep")
        put(MEM, "deep")  # what a write leaves in the fake tree
        self.assertEqual(syspower.mem_sleep_current(), "deep")
        os.remove(MEM)
        self.assertEqual((syspower.mem_sleep_options(), syspower.mem_sleep_current()), ([], None))

    def test_set_writes_only_an_offered_type(self):
        syspower.set_mem_sleep("s2idle")
        self.assertEqual(hw.read(syspower.MEM_SLEEP), "s2idle")
        put(MEM, "s2idle [deep]")
        for bad in ("bogus", "", "deep; rm", "a" * 40, "DEEP", None, 1, True, ["deep"]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                syspower.set_mem_sleep(bad)
            self.assertEqual(get(MEM), "s2idle [deep]")

    def test_single_option_hides_the_row_and_a_stored_type_is_only_logged(self):
        put(MEM, "[s2idle]")
        d = daemon.Daemon(config.Config())
        self.assertNotIn("mem_sleep", d.status())
        d.cfg["mem_sleep"] = "deep"
        with patch.object(syspolicy, "log") as journal:
            d.apply_extras()
        self.assertTrue(any("Could not apply mem_sleep" in c.args[0] for c in journal.call_args_list))
        self.assertEqual(d.notice, "")
        self.assertEqual(get(MEM), "[s2idle]")
        # stored but no longer offered: the row stays, so it can be cleared
        self.assertEqual(d.status()["mem_sleep"], {"options": ["s2idle"], "current": "s2idle", "wanted": "deep",
                                                   "supported": False})

    def test_boot_and_resume_write_the_stored_type(self):
        d = daemon.Daemon(config.Config())
        self.assertEqual(d.status()["mem_sleep"]["wanted"], None)
        d.cfg["mem_sleep"] = "s2idle"
        d.apply_extras()
        self.assertEqual(get(MEM), "s2idle")

    def test_command_stores_survives_reload_and_default_goes_back_at_once(self):
        d = daemon.Daemon(config.Config())
        self.assertEqual(d.handle({"cmd": "set_mem_sleep", "value": "s2idle"}), {})
        self.assertEqual(get(MEM), "s2idle")
        self.assertEqual(config.Config()["mem_sleep"], "s2idle")
        put(MEM, "[s2idle] deep")
        self.assertEqual(d.handle({"cmd": "set_mem_sleep", "value": None}), {})
        self.assertIsNone(config.Config()["mem_sleep"])
        self.assertEqual(get(MEM), "deep")  # what the kernel had chosen when the service started

    def test_default_goes_back_to_the_boot_choice_after_a_service_restart(self):
        daemon.Daemon(config.Config())  # first start at this boot: the kernel chose deep
        self.assertEqual(hw.read(syspower.MEM_SLEEP_BOOT), "deep")
        put(MEM, "[s2idle] deep")  # Boreas wrote s2idle, then the service restarted (package update)
        d = daemon.Daemon(config.Config())
        self.assertEqual(d.mem_sleep_boot, "deep")
        d.handle({"cmd": "set_mem_sleep", "value": None})
        self.assertEqual(get(MEM), "deep")

    def test_a_bad_boot_record_is_not_trusted(self):
        put(R + syspower.MEM_SLEEP_BOOT, "../x")
        self.assertEqual(syspower.mem_sleep_boot(), "deep")
        self.assertEqual(hw.read(syspower.MEM_SLEEP_BOOT), "deep")

    def test_bad_values_change_nothing(self):
        d = daemon.Daemon(config.Config())
        before = json_cfg(d)
        for bad, error in ((5, "Invalid value for sleep type"), (True, "Invalid value for sleep type"),
                           ([], "Invalid value for sleep type"), ("mem", "Sleep type is not offered on this device"),
                           ("../x", "Sleep type is not offered on this device")):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, f"^{error}$"):
                d.handle({"cmd": "set_mem_sleep", "value": bad})
        self.assertEqual(json_cfg(d), before)
        self.assertEqual(get(MEM), "s2idle [deep]")

    def test_config_sanitize(self):
        for stored, expected in (("../x", None), ("deep", "deep"), (5, None), ("a" * 17, None), (None, None)):
            with open(os.environ["BOREAS_CONFIG"], "w") as f:
                json.dump({"mem_sleep": stored}, f)
            self.assertEqual(config.Config()["mem_sleep"], expected, stored)


class FakeProc:
    def __init__(self, code=None):
        self.code = code
        self.terminated = 0
        self.pid = "not a pid"

    def poll(self):
        return self.code

    def terminate(self):
        self.terminated += 1
        self.code = -15

    def wait(self, timeout=None):
        return self.code

    def kill(self):
        self.code = -9


class TestLid(Base):
    def setUp(self):
        super().setUp()
        self.procs = []

        def popen(argv, **kw):
            p = FakeProc()
            self.procs.append((argv, kw, p))
            return p
        self.popen, self.killpg = Mock(side_effect=popen), Mock()
        for target, name, value in ((syspower.subprocess, "Popen", self.popen), (syspower.os, "killpg", self.killpg)):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def make(self, on=True):
        d = daemon.Daemon(config.Config())
        d.lid_present = True
        d.cfg["lid_keep_awake"] = on
        return d

    def test_sync_spawns_one_inhibitor(self):
        d = self.make()
        d.lid_sync()
        d.lid_sync()
        self.assertEqual(len(self.procs), 1)
        argv, kw, _p = self.procs[0]
        self.assertEqual(argv[:3], ["systemd-inhibit", "--what=handle-lid-switch", "--who=Boreas"])
        self.assertEqual(argv[-2:], ["sleep", "infinity"])
        self.assertTrue(kw["start_new_session"])
        self.assertTrue(d.status()["lid"]["held"])

    def test_dead_child_is_respawned_and_logged_once(self):
        d = self.make()
        d.lid_sync()
        self.procs[0][2].code = 1
        d.lid_started -= 60  # it ran for a while
        with patch.object(syspolicy, "log") as journal:
            for _ in range(3):
                d.tick()
        self.assertEqual(len(self.procs), 2)
        self.assertEqual(sum("systemd-inhibit exited" in c.args[0] for c in journal.call_args_list), 1)

    def test_quick_exits_stop_the_respawning_until_a_command(self):
        d = self.make()
        for _ in range(6):
            d.lid_sync()
            self.procs[-1][2].code = 1
        self.assertEqual(len(self.procs), 3)
        self.assertTrue(d.lid_gave_up)
        self.assertIn("Could not keep the lid from sleeping", d.notice)
        d.handle({"cmd": "set_lid_keep_awake", "value": True})
        self.assertEqual(len(self.procs), 4)

    def test_turning_off_and_shutdown_stop_the_inhibitor(self):
        d = self.make()
        d.lid_sync()
        p = self.procs[0][2]
        d.handle({"cmd": "set_lid_keep_awake", "value": False})
        self.assertEqual(p.terminated, 1)
        self.assertFalse(config.Config()["lid_keep_awake"])
        self.assertFalse(d.status()["lid"]["held"])
        d.handle({"cmd": "set_lid_keep_awake", "value": True})
        self.assertTrue(config.Config()["lid_keep_awake"])
        p2 = self.procs[1][2]
        d.shutdown()
        self.assertEqual(p2.terminated, 1)
        self.assertIsNone(d.lid_proc)

    def test_real_pid_gets_its_process_group_signalled(self):
        p = FakeProc()
        p.pid = 4242
        syspower.stop_process(p, wait=True)
        self.killpg.assert_called_once()
        self.assertEqual(self.killpg.call_args.args[0], 4242)

    def test_missing_binary_sets_a_notice(self):
        self.popen.side_effect = FileNotFoundError("systemd-inhibit")
        d = self.make()
        d.lid_sync()
        d.lid_sync()
        self.assertEqual(self.popen.call_count, 1)
        self.assertTrue(d.notice.startswith("Could not keep the lid from sleeping: "))
        self.assertFalse(d.status()["lid"]["held"])

    def test_off_or_without_a_lid_nothing_runs(self):
        d = self.make(on=False)
        d.tick()
        d.lid_present = False
        d.cfg["lid_keep_awake"] = True
        d.tick()
        self.assertEqual(self.procs, [])

    def test_command_validation(self):
        d = self.make(on=False)
        before = json_cfg(d)
        for bad in ("yes", 1, 0, None, [], {}):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "^Invalid value for lid setting$"):
                d.handle({"cmd": "set_lid_keep_awake", "value": bad})
        self.assertEqual(json_cfg(d), before)
        self.assertEqual(self.procs, [])

    def test_lid_presence(self):
        self.assertFalse(syspower.has_lid())
        put(R + "/proc/bus/input/devices", 'I: Bus=0019\nN: Name="Lid Switch"\n')
        self.assertTrue(syspower.has_lid())
        os.remove(R + "/proc/bus/input/devices")
        put(R + "/proc/acpi/button/lid/LID0/state", "state: open")
        self.assertTrue(syspower.has_lid())

    def test_logind_lid_action_from_the_files(self):
        self.assertIsNone(syspower.logind_lid_action())
        put(R + "/etc/systemd/logind.conf", "[Login]\n#HandleLidSwitch=ignore\n")
        self.assertEqual(syspower.logind_lid_action(), "suspend")
        put(R + "/usr/lib/systemd/logind.conf.d/10-x.conf", "[Login]\nHandleLidSwitch=lock\n")
        self.assertEqual(syspower.logind_lid_action(), "lock")
        put(R + "/etc/systemd/logind.conf.d/90-sunucu.conf",
            "[Login]\nHandleLidSwitch=ignore\nHandleLidSwitchExternalPower=ignore\n")
        self.assertEqual(syspower.logind_lid_action(), "ignore")
        # a drop-in in /etc replaces the one of the same name
        put(R + "/etc/systemd/logind.conf.d/10-x.conf", "[Other]\nHandleLidSwitch=poweroff\n")
        self.assertEqual(syspower.logind_lid_action(), "ignore")

    def test_logind_lid_action_takes_the_longest_value(self):
        put(R + "/etc/systemd/logind.conf", "[Login]\nHandleLidSwitch=ignore\n")
        put(R + "/etc/systemd/logind.conf.d/50-x.conf", "[Login]\nHandleLidSwitch=suspend-then-hibernate\n")
        self.assertEqual(syspower.logind_lid_action(), "suspend-then-hibernate")

    def test_status_reports_logind_without_running_anything(self):
        put(R + "/etc/systemd/logind.conf.d/90.conf", "[Login]\nHandleLidSwitch=ignore\n")
        d = self.make(on=False)
        with patch.object(syspower.subprocess, "run") as run:
            lid = d.status()["lid"]
        run.assert_not_called()
        self.assertEqual(lid, {"present": True, "keep_awake": False, "held": False, "logind": "ignore"})


class Systemctl:
    """Records systemctl calls; nvidia-powerd is active or not, is-enabled answers rc."""

    def __init__(self):
        self.calls = []
        self.active = True
        self.enabled = 0
        self.stop_error = None
        self.block = None

    def __call__(self, args, **kw):
        if args[0] != "systemctl":
            raise AssertionError(f"unexpected command {args}")
        verb = args[1]
        self.calls.append(verb)
        if verb == "stop":
            if self.block is not None:
                self.block.wait(5)
            if self.stop_error:
                raise self.stop_error
            self.active = False
        if verb == "start":
            self.active = True
        rc = {"is-active": 0 if self.active else 3, "is-enabled": self.enabled}.get(verb, 0)
        return subprocess.CompletedProcess(args, rc, b"", b"")


class TestPowerd(Base):
    def setUp(self):
        super().setUp()
        put(UNIT, "[Unit]")
        self.sc = Systemctl()
        patcher = patch.object(syspower.subprocess, "run", side_effect=self.sc)
        patcher.start()
        self.addCleanup(patcher.stop)

    def make(self, on=True, ac=False):
        put(ADP, 1 if ac else 0)
        d = daemon.Daemon(config.Config())
        d.cfg["powerd_battery_stop"] = on
        return d

    def test_stops_on_battery_and_starts_again_on_ac(self):
        d = self.make()
        d.apply_powerd_policy()
        self.assertEqual(self.sc.calls, ["is-active", "stop"])
        self.assertTrue(config.Config()["powerd_stopped"])
        self.sc.calls.clear()
        put(ADP, 1)
        d.tick()  # the plug runs the policy in a worker
        d.powerd_wait()
        self.assertEqual(self.sc.calls, ["is-enabled", "reset-failed", "start"])
        self.assertFalse(d.cfg["powerd_stopped"])
        self.assertFalse(config.Config()["powerd_stopped"])

    def test_a_gpu_mode_change_on_battery_stops_it_again(self):
        d = self.make()
        d.apply_powerd_policy()
        self.sc.active = True  # _attach_dgpu started it when leaving Eco
        self.sc.calls.clear()
        with patch.object(d, "apply_gpu_target", return_value={}) as apply:
            self.assertEqual(d.handle({"cmd": "set_gpu", "target": "standard"}), {})
        apply.assert_called_once_with("standard", explicit=True)
        d.powerd_wait()
        self.assertEqual(self.sc.calls, ["is-active", "stop"])
        # option off and nothing owed: a GPU change starts no worker
        d.cfg["powerd_battery_stop"] = False
        d.cfg["powerd_stopped"] = False
        with patch.object(d, "powerd_kick") as kick, patch.object(d, "apply_gpu_target", return_value={}):
            d.handle({"cmd": "set_gpu", "target": "standard"})
        kick.assert_not_called()

    def test_a_unit_the_user_stopped_is_left_alone(self):
        self.sc.active = False
        d = self.make()
        d.apply_powerd_policy()
        self.assertEqual(self.sc.calls, ["is-active"])
        self.assertFalse(d.cfg["powerd_stopped"])
        put(ADP, 1)
        d.apply_powerd_policy()
        self.assertEqual(self.sc.calls, ["is-active"])

    def test_off_and_nothing_owed_runs_nothing(self):
        d = self.make(on=False, ac=True)
        d.apply_powerd_policy()
        for _ in range(2 * syspolicy.POWERD_EVERY):
            d.tick()
        d.powerd_wait()
        self.assertEqual(self.sc.calls, [])

    def test_not_installed(self):
        os.remove(UNIT)
        d = self.make()
        d.apply_powerd_policy()
        self.assertEqual(self.sc.calls, [])
        self.assertNotIn("powerd", d.status())

    def test_status(self):
        d = self.make()
        self.assertEqual(d.status()["powerd"], {"installed": True, "stop_on_battery": True, "stopped": False})

    def test_eco_runs_nothing(self):
        enter_eco()
        d = self.make()
        d.apply_powerd_policy()
        d.cfg["powerd_stopped"] = True
        put(ADP, 1)
        d.apply_powerd_policy()
        self.assertEqual(self.sc.calls, [])

    def test_disabled_unit_is_not_started_and_the_flag_clears(self):
        d = self.make(ac=True)
        d.cfg["powerd_stopped"] = True
        self.sc.active = False
        self.sc.enabled = 1
        d.apply_powerd_policy()
        self.assertEqual(self.sc.calls, ["is-enabled"])
        self.assertFalse(d.cfg["powerd_stopped"])

    def test_turning_the_option_off_on_battery_starts_it_again(self):
        d = self.make()
        d.apply_powerd_policy()
        self.sc.calls.clear()
        d.handle({"cmd": "set_powerd_battery", "value": False})
        d.powerd_wait()
        self.assertEqual(self.sc.calls, ["is-enabled", "reset-failed", "start"])
        self.assertFalse(config.Config()["powerd_battery_stop"])

    def test_a_hanging_systemctl_sets_a_notice_and_keeps_the_flag(self):
        self.sc.stop_error = subprocess.TimeoutExpired("systemctl", 15)
        d = self.make()
        d.apply_powerd_policy()
        self.assertEqual(d.notice, "Could not stop nvidia-powerd")
        self.assertFalse(d.cfg["powerd_stopped"])
        # the periodic check does not repeat it
        self.sc.calls.clear()
        for _ in range(syspolicy.POWERD_EVERY):
            d.tick()
        d.powerd_wait()
        self.assertEqual(self.sc.calls, [])

    def test_periodic_check_stops_a_unit_started_again_on_battery(self):
        d = self.make()
        d.apply_powerd_policy()
        self.sc.active = True  # leaving Eco starts the enabled NVIDIA services
        self.sc.calls.clear()
        for _ in range(syspolicy.POWERD_EVERY):
            d.tick()
        d.powerd_wait()
        self.assertEqual(self.sc.calls, ["is-active", "stop"])

    def test_command_validation(self):
        d = self.make(on=False)
        before = json_cfg(d)
        for bad in ("on", 1, None, [], {}):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "^Invalid value for nvidia-powerd setting$"):
                d.handle({"cmd": "set_powerd_battery", "value": bad})
        self.assertEqual(json_cfg(d), before)
        for bad in ("x", 1, []):  # bookkeeping is never settable
            with open(os.environ["BOREAS_CONFIG"], "w") as f:
                json.dump({"powerd_stopped": bad, "powerd_battery_stop": bad}, f)
            self.assertEqual((config.Config()["powerd_stopped"], config.Config()["powerd_battery_stop"]),
                             (False, False))

    def test_the_worker_does_not_hold_the_service_lock_while_systemctl_runs(self):
        d = self.make()
        self.sc.block = threading.Event()
        d.powerd_kick()
        for _ in range(200):
            if "stop" in self.sc.calls:
                break
            threading.Event().wait(0.01)
        self.assertIn("stop", self.sc.calls)
        got = d.lock.acquire(timeout=2)
        self.assertTrue(got)
        d.lock.release()
        self.sc.block.set()
        d.powerd_wait()
        self.assertTrue(d.cfg["powerd_stopped"])

    def test_the_start_holds_the_service_lock_but_the_checks_before_it_do_not(self):
        d = self.make(ac=True)
        d.cfg["powerd_stopped"] = True
        self.sc.active = False
        held = {}
        gate = threading.Event()
        real = self.sc.__call__

        def call(args, **kw):
            verb = args[1]
            if verb in ("is-enabled", "reset-failed", "start"):
                free = []  # probed from another thread: the service lock is reentrant

                def probe():
                    got = d.lock.acquire(blocking=False)
                    if got:
                        d.lock.release()
                    free.append(got)
                t = threading.Thread(target=probe)
                t.start()
                t.join(5)
                held[verb] = not free[0]
            if verb == "start":
                gate.wait(5)
            return real(args, **kw)
        with patch.object(syspower.subprocess, "run", side_effect=call):
            d.powerd_kick()
            for _ in range(200):
                if "start" in held:
                    break
                threading.Event().wait(0.01)
            # a GPU switch (which takes the same lock) waits for the start
            self.assertFalse(d.lock.acquire(timeout=0.2))
            gate.set()
            d.powerd_wait()
        self.assertEqual(held, {"is-enabled": False, "reset-failed": False, "start": True})
        self.assertFalse(d.cfg["powerd_stopped"])

    def test_ultimate_with_cardwire_counts_as_ready(self):
        hw.set_attr("gpu_mux_mode", 0)
        d = self.make()
        with patch.object(syspolicy.gpu, "internal_nvidia_present", return_value=True), \
                patch.object(syspolicy.gpu.gpu_engine, "selected", return_value=True), \
                patch.object(syspolicy.gpu, "state") as state:
            self.assertTrue(d.powerd_gpu_ready())
            d.apply_powerd_policy()
        state.assert_not_called()
        self.assertEqual(self.sc.calls, ["is-active", "stop"])

    def test_a_kick_while_the_worker_runs_is_not_lost(self):
        d = self.make()
        runs = []
        gate = threading.Event()

        def policy():
            runs.append(1)
            if len(runs) == 1:
                gate.wait(5)
        with patch.object(d, "apply_powerd_policy", side_effect=policy):
            d.powerd_kick()
            for _ in range(200):
                if runs:
                    break
                threading.Event().wait(0.01)
            d.powerd_kick()
            gate.set()
            d.powerd_wait()
        self.assertEqual(len(runs), 2)


class TestUsbc(Base):
    def usbc_supply(self, online=1):
        put(R + "/sys/class/power_supply/ucsi-source-psy-USBC000:001/type", "USB")
        put(R + "/sys/class/power_supply/ucsi-source-psy-USBC000:001/online", online)

    def make(self, usbc=hw.SILENT, charge_mode=2):
        put(CHARGE_MODE, charge_mode)
        d = daemon.Daemon(config.Config())
        d.cfg["mode_ac"], d.cfg["mode_battery"], d.cfg["mode_usbc"] = hw.BALANCED, hw.SILENT, usbc
        d.cfg.save()
        d.reapply()
        return d

    def test_charger_kind(self):
        for value, kind in ((2, "usbc"), (1, "barrel"), (3, "both")):
            put(CHARGE_MODE, value)
            self.assertEqual(syspower.charger_kind(), kind)
        put(ADP, 0)
        self.assertIsNone(syspower.charger_kind())
        os.remove(CHARGE_MODE)
        self.usbc_supply()
        self.assertEqual(syspower.charger_kind(), "usbc")
        put(ADP, 1)
        self.assertEqual(syspower.charger_kind(), "barrel")
        put(CHARGE_MODE, 0)  # an unknown value: the supplies decide
        self.assertEqual(syspower.charger_kind(), "barrel")

    def test_usbc_slot_follows_the_charger_with_one_settle(self):
        d = self.make()
        self.assertEqual(hw.get_profile(), "quiet")
        with patch.object(daemon.time, "sleep") as sleep:
            put(CHARGE_MODE, 1)
            d.tick()
            self.assertEqual(hw.get_profile(), "balanced")
            d.tick()
            put(CHARGE_MODE, 2)
            d.tick()
        self.assertEqual(hw.get_profile(), "quiet")
        self.assertEqual(sum(c.args == (2,) for c in sleep.call_args_list), 2)
        self.assertEqual(d.cfg["mode_usbc"], hw.SILENT)

    def test_without_a_usbc_mode_the_ac_mode_runs(self):
        d = self.make(usbc=None)
        self.assertEqual(hw.get_profile(), "balanced")
        self.assertEqual(d.source_key(), "mode_ac")

    def test_set_source_mode_usbc(self):
        d = self.make(usbc=None, charge_mode=1)
        with patch.object(d, "apply_mode", wraps=d.apply_mode) as apply:
            d.handle({"cmd": "set_source_mode", "source": "usbc", "mode": hw.TURBO})
            apply.assert_not_called()          # the barrel charger is connected: only stored
        self.assertEqual(config.Config()["mode_usbc"], hw.TURBO)
        put(CHARGE_MODE, 2)
        d.handle({"cmd": "set_source_mode", "source": "usbc", "mode": hw.SILENT})
        self.assertEqual(hw.get_profile(), "quiet")
        # clearing it while the USB-C charger is in goes back to the AC mode at once
        d.handle({"cmd": "set_source_mode", "source": "usbc", "mode": None})
        self.assertEqual(hw.get_profile(), "balanced")
        self.assertIsNone(config.Config()["mode_usbc"])

    def test_set_source_mode_ac_while_usbc_runs_only_stores(self):
        d = self.make()
        with patch.object(d, "apply_mode") as apply:
            d.handle({"cmd": "set_source_mode", "source": "ac", "mode": hw.TURBO})
        apply.assert_not_called()
        self.assertEqual(config.Config()["mode_ac"], hw.TURBO)

    def test_bad_values_and_rollback(self):
        d = self.make()
        before = json_cfg(d)
        for bad in (99, True, "1", [], 1.5):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "^No such mode: "):
                d.handle({"cmd": "set_source_mode", "source": "usbc", "mode": bad})
        for source in ("USBC", "usb", "", None, 1):
            with self.assertRaisesRegex(ValueError, "^Power source must be 'ac', 'battery' or 'usbc'$"):
                d.handle({"cmd": "set_source_mode", "source": source, "mode": 0})
        with self.assertRaisesRegex(ValueError, "^No such mode: "):
            d.handle({"cmd": "set_source_mode", "source": "ac", "mode": None})
        self.assertEqual(json_cfg(d), before)
        with patch.object(hw, "set_profile", side_effect=OSError(16, "busy")), self.assertRaises(OSError):
            d.handle({"cmd": "set_source_mode", "source": "usbc", "mode": hw.TURBO})
        self.assertEqual(d.cfg["mode_usbc"], hw.SILENT)
        self.assertEqual(config.Config()["mode_usbc"], hw.SILENT)

    def test_removing_the_usbc_mode_clears_it(self):
        d = self.make(usbc=None)
        new = d.handle({"cmd": "add_mode"})["mode"]
        d.handle({"cmd": "set_source_mode", "source": "usbc", "mode": new})
        d.handle({"cmd": "remove_mode", "mode": new})
        self.assertIsNone(config.Config()["mode_usbc"])

    def test_config_sanitize(self):
        for stored in (99, "x", True, "2"):
            with open(os.environ["BOREAS_CONFIG"], "w") as f:
                json.dump({"mode_usbc": stored}, f)
            self.assertIsNone(config.Config()["mode_usbc"], stored)
        with open(os.environ["BOREAS_CONFIG"], "w") as f:
            json.dump({"mode_ac": 1}, f)  # a file from before this setting
        self.assertIsNone(config.Config()["mode_usbc"])
        with open(os.environ["BOREAS_CONFIG"], "w") as f:
            json.dump({"mode_usbc": 2}, f)
        self.assertEqual(config.Config()["mode_usbc"], 2)

    def test_status(self):
        d = self.make(charge_mode=1)
        s = d.status()
        self.assertEqual((s["mode_usbc"], s["charger"], s["usbc_possible"]), (hw.SILENT, "barrel", False))
        self.usbc_supply(online=0)
        self.assertFalse(d.status()["usbc_possible"])  # found once, not scanned again on every status
        d.reapply()  # boot and resume (and a plug or unplug) look again
        self.assertTrue(d.status()["usbc_possible"])

    def test_status_reads_charge_mode_and_the_supplies_only_once(self):
        d = self.make(charge_mode=2)
        real = hw.get_attr
        reads = []

        def counting(name, *a, **k):
            reads.append(name)
            return real(name, *a, **k)
        with patch.object(syspower, "usbc_possible") as scan, patch.object(hw, "get_attr", side_effect=counting):
            s = d.status()
        scan.assert_not_called()
        self.assertEqual(reads.count("charge_mode"), 1)
        self.assertEqual(s["charger"], "usbc")

    def test_resume_takes_the_charger_without_a_second_apply(self):
        d = self.make(charge_mode=1)
        put(CHARGE_MODE, 2)
        d.reapply()
        self.assertEqual(hw.get_profile(), "quiet")
        with patch.object(d, "apply_mode") as apply:
            d.tick()
        apply.assert_not_called()


class TestBatteryExtras(Base):
    def test_details_from_the_g713pv_files(self):
        for name, value in (("voltage_now", 16748000), ("voltage_min_design", 15860000), ("manufacturer", "AS3GWAF3KC"),
                            ("model_name", "GA50358"), ("technology", "Unknown"), ("power_now", 0)):
            put(f"{BAT}/{name}", value)
        info = hw.battery_info()
        self.assertEqual({k: info[k] for k in ("voltage_v", "design_voltage_v", "manufacturer", "model",
                                               "technology", "power_w")},
                         {"voltage_v": 16.75, "design_voltage_v": 15.86, "manufacturer": "AS3GWAF3KC",
                          "model": "GA50358", "technology": None, "power_w": None})
        put(BAT + "/power_now", 20500000)
        self.assertEqual(hw.battery_info()["power_w"], 20.5)
        put(BAT + "/power_now", -20500000)
        self.assertEqual(hw.battery_info()["power_w"], 20.5)
        put(BAT + "/technology", "Li-ion")
        self.assertEqual(hw.battery_info()["technology"], "Li-ion")

    def test_charge_based_battery_watts(self):
        for name in ("energy_full", "energy_full_design", "energy_now"):
            os.remove(f"{BAT}/{name}")
        put(BAT + "/charge_full", 4000000)
        put(BAT + "/charge_full_design", 5000000)
        put(BAT + "/charge_now", 2000000)
        put(BAT + "/voltage_min_design", 15000000)
        put(BAT + "/current_now", -1500000)
        put(BAT + "/voltage_now", 15000000)
        info = hw.battery_info()
        self.assertEqual(info["power_w"], 22.5)
        self.assertEqual((info["health"], info["energy_full_wh"]), (80, 60.0))

    def test_missing_files_give_none(self):
        info = hw.battery_info()
        for key in ("voltage_v", "design_voltage_v", "manufacturer", "model", "technology", "power_w"):
            self.assertIsNone(info[key], key)
        shutil.rmtree(BAT)
        self.assertEqual(hw.battery_info(), {})


class TestCli(Base):
    def test_commands(self):
        with patch.object(client, "call", return_value={}) as call:
            for argv, expected in ((["sleep-type", "deep"], ("set_mem_sleep", {"value": "deep"})),
                                   (["sleep-type", "default"], ("set_mem_sleep", {"value": None})),
                                   (["lid", "awake"], ("set_lid_keep_awake", {"value": True})),
                                   (["lid", "default"], ("set_lid_keep_awake", {"value": False})),
                                   (["powerd-battery", "stop"], ("set_powerd_battery", {"value": True})),
                                   (["powerd-battery", "keep"], ("set_powerd_battery", {"value": False})),
                                   (["usbc-mode", "silent"], ("set_source_mode", {"source": "usbc", "mode": 2})),
                                   (["usbc-mode", "4"], ("set_source_mode", {"source": "usbc", "mode": 4})),
                                   (["usbc-mode", "same"], ("set_source_mode", {"source": "usbc", "mode": None}))):
                with self.subTest(argv=argv):
                    self.assertEqual(client.main(argv), 0)
                    self.assertEqual((call.call_args.args[0], call.call_args.kwargs), expected)
            for argv in (["lid", "on"], ["powerd-battery"], ["usbc-mode"]):
                self.assertEqual(client.main(argv), 2)
        for word in ("sleep-type", "lid awake|default", "powerd-battery stop|keep", "usbc-mode"):
            self.assertIn(word, client.USAGE)


class TestTranslations(unittest.TestCase):
    def tearDown(self):
        i18n.set_language("en")

    def test_service_messages_are_translated(self):
        i18n.set_language("tr")
        for text, expected in (
                ("Could not keep the lid from sleeping: systemd-inhibit exited with 1",
                 "Kapağın uykuya sokması engellenemedi: systemd-inhibit exited with 1"),
                ("Could not stop nvidia-powerd", "nvidia-powerd durdurulamadı"),
                ("Sleep type is not offered on this device", "Bu cihazda bu uyku türü sunulmuyor"),
                ("Power source must be 'ac', 'battery' or 'usbc'", "Güç kaynağı 'ac', 'battery' veya 'usbc' olmalı"),
                ("Invalid value for lid setting", "Geçersiz kapak ayarı değeri"),
                ("Invalid value for nvidia-powerd setting", "Geçersiz nvidia-powerd ayarı değeri"),
                ("Invalid value for sleep type", "Geçersiz uyku türü değeri")):
            self.assertEqual(i18n.tr_msg(text), expected)


if __name__ == "__main__":
    unittest.main()
