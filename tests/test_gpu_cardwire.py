"""cardwire D-Bus routing and transitions, with no real bus or service operations."""
import contextlib
import io
import json
import os
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from boreas import client, config, daemon, gpu, gpu_cardwire, gpu_engine, hw
try:
    from .test_gpu_engine import CardwireIsolation
except ImportError:
    from test_gpu_engine import CardwireIsolation

INSTALLED = gpu_cardwire.installed
PROC_PIDS = gpu._proc_pids

PCI = "0000:01:00.0"
DEVICE = "/sys/bus/pci/devices/" + PCI
GPU0 = gpu_cardwire.ROOT + "/Gpu/0"
GPU1 = gpu_cardwire.ROOT + "/Gpu/1"


class Bus:
    def __init__(self):
        self.mode = 1
        self.modes = [0, 1, 3]
        self.devices = {GPU0: ["0000:06:00.0", "integrated"],
                        GPU1: ["NVIDIA", [12, PCI], "discrete"]}
        self.signatures = {}
        self.device_failures = set()
        self.owner = True
        self.calls = []
        self.power_failures = {}
        self.error = None
        self.modes_error = None
        self.modes_json = None
        self.active = True
        self.active_state = "inactive"
        self.unit_file_state = "disabled"
        self.sub_state = "dead"
        self.ignore_write = False
        self.service_failure = None
        self.service_no_effect = False
        self.service_error_after_change = False
        self.never_answers = False

    def run(self, args, **kwargs):
        self.calls.append((args, kwargs))
        if args[0] == "systemctl":
            if (len(args) in (3, 4) and args[-1] == "cardwired.service"
                    and args[1] in ("enable", "disable", "start", "stop")
                    and (len(args) == 3 or (args[2] == "--now" and args[1] in ("enable", "disable")))):
                failure, self.service_failure = self.service_failure, None
                if failure and not self.service_error_after_change:
                    if isinstance(failure, Exception):
                        raise failure
                    return subprocess.CompletedProcess(args, 1, "", failure)
                if not self.service_no_effect:
                    if args[1] in ("enable", "disable"):
                        self.unit_file_state = "enabled" if args[1] == "enable" else "disabled"
                    if args[1] in ("start", "stop") or "--now" in args:
                        self.active = args[1] in ("enable", "start")
                    self.active_state = "active" if self.active else "inactive"
                    self.sub_state = "running" if self.active else "dead"
                    self.owner = self.active
                self.service_no_effect = False
                if failure:
                    if isinstance(failure, Exception):
                        raise failure
                    return subprocess.CompletedProcess(args, 1, "", failure)
                return subprocess.CompletedProcess(args, 0, "", "")
            if args == ["systemctl", "show", "-p", "ActiveState,UnitFileState", "-p", "SubState", "cardwired.service"]:
                return subprocess.CompletedProcess(args, 0,
                    f"ActiveState={self.active_state}\nUnitFileState={self.unit_file_state}\nSubState={self.sub_state}\n", "")
            if args != ["systemctl", "is-active", "--quiet", "cardwired.service"]:
                raise AssertionError("Unexpected service operation: " + repr(args))
            return subprocess.CompletedProcess(args, 0 if self.active else 3, "", "")
        if args[:3] != ["busctl", "--system", "--json=short"]:
            raise AssertionError("Unexpected command: " + repr(args))
        if self.never_answers:
            return subprocess.CompletedProcess(args, 1, "", "D-Bus is not ready")
        if self.error:
            return subprocess.CompletedProcess(args, 1, "", self.error)
        action = args[3]
        if action == "set-property":
            if not self.ignore_write:
                self.mode = int(args[-1])
            return subprocess.CompletedProcess(args, 0, "", "")
        if "NameHasOwner" in args:
            data, signature = [self.owner], "b"
        elif action == "get-property":
            data, signature = self.mode, "u"
        elif args[-1] == "AvailableModes":
            if isinstance(self.modes_error, Exception):
                raise self.modes_error
            if self.modes_error:
                return subprocess.CompletedProcess(args, 1, "", self.modes_error)
            if self.modes_json is not None:
                return subprocess.CompletedProcess(args, 0, self.modes_json, "")
            data, signature = [self.modes], "au"
        elif args[-1] == "GetManagedObjects":
            data, signature = [{p: {} for p in self.devices}], "a{oa{sa{sv}}}"
        elif args[-1] == "GetDevice":
            if args[5] in self.device_failures:
                return subprocess.CompletedProcess(args, 1, "", "org.freedesktop.DBus.Error.UnknownObject: gone")
            data, signature = self.devices[args[5]], self.signatures.get(args[5], "(ssu)")
        elif args[-1] == "PowerState":
            path = args[5]
            if self.power_failures.get(path, 0):
                self.power_failures[path] -= 1
                return subprocess.CompletedProcess(args, 1, "", "org.freedesktop.DBus.Error.UnknownObject: gone")
            data, signature = ["D3cold\n" if self.mode == 0 else "D0\n"], "s"
        else:
            raise AssertionError("Unexpected D-Bus call: " + repr(args))
        return subprocess.CompletedProcess(args, 0, json.dumps({"type": signature, "data": data}), "")

    def writes(self):
        return [args for args, _ in self.calls if args[0] == "busctl" and args[3] == "set-property"]

    def service_changes(self):
        return [args for args, _ in self.calls if args[:2] in
                (["systemctl", "enable"], ["systemctl", "disable"],
                 ["systemctl", "start"], ["systemctl", "stop"])]

    def count(self, method):
        return sum(args[-1] == method for args, _ in self.calls)


class CardwireTests(CardwireIsolation):
    def setUp(self):
        super().setUp()
        self.patch(gpu_cardwire, "installed", return_value=True)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.patch(hw, "ROOT", self.tmp.name)
        self.patch(gpu_engine, "_instance", None)
        self.patch(gpu_engine, "_config_backend", "firmware")
        self.patch(gpu_cardwire, "_available_cache", (float("-inf"), False))
        self.patch(gpu_cardwire, "_active_cache", (float("-inf"), False))
        self.patch(gpu_cardwire, "_available_modes_cache", (float("-inf"), None))
        self.patch(gpu_cardwire, "_read_failure", (float("-inf"), None))
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("BOREAS_GPU_BACKEND", None)
        self.bus = Bus()
        self.run = self.patch(gpu_cardwire.subprocess, "run", side_effect=self.bus.run)
        self.patch(gpu, "_proc_pids", return_value=set())
        self.client = gpu_cardwire.Client()
        self.put(DEVICE + "/vendor", "0x10de")
        self.put(DEVICE + "/class", "0x030000")
        self.put(DEVICE + "/power/runtime_status", "active")
        self.put(DEVICE + "/drm/card1/dev", "226:1")
        self.put(DEVICE + "/drm/renderD129/dev", "226:129")
        self.put("/sys/class/drm/card1-HDMI-A-1/status", "disconnected")
        self.put(hw.ARMOURY + "/gpu_mux_mode/current_value", 1)
        self.put(hw.ARMOURY + "/dgpu_disable/current_value", 0)
        self.put(hw.ARMOURY + "/pending_reboot/current_value", 0)

    def patch(self, obj, name, *args, **kwargs):
        patcher = patch.object(obj, name, *args, **kwargs)
        value = patcher.start()
        self.addCleanup(patcher.stop)
        return value

    def put(self, path, value):
        path = hw.p(path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as stream:
            stream.write(str(value) + "\n")

    def make_daemon(self, backend="firmware", target="standard"):
        d = daemon.Daemon.__new__(daemon.Daemon)
        d.cfg = config.Config(self.tmp.name + "/config.json")
        d.cfg["gpu_backend"], d.cfg["gpu_target"] = backend, target
        d.cfg.save()
        d.lock = threading.RLock()
        d.notice, d.eco_stuck = "", False
        d.gpu_temp_cache = (float("-inf"), None)
        d.gpu_temp_call = daemon.monitor.SlowCall()
        gpu_engine.set_config_backend(backend)
        return d

    def test_backend_from_environment(self):
        os.environ["BOREAS_GPU_BACKEND"] = "cardwire"
        self.assertEqual(gpu_engine.backend(), "cardwire")
        self.assertTrue(gpu_engine.selected())

    def test_retired_environment_backend_alias_selects_cardwire(self):
        gpu_engine.set_config_backend("firmware")
        os.environ["BOREAS_GPU_BACKEND"] = "ebpf"
        self.assertEqual(gpu_engine.backend(), "cardwire")
        self.assertTrue(gpu_engine.selected())
        self.assertIsInstance(gpu_engine.get(), gpu_cardwire.Client)

    def test_backend_switch_rejects_retired_backend_before_any_side_effect(self):
        d = self.make_daemon("cardwire", "eco")
        with patch.object(gpu_engine, "reset") as reset:
            with self.assertRaises(ValueError) as raised:
                d.handle({"cmd": "set_gpu_backend", "backend": "ebpf"})
        self.assertEqual(str(raised.exception), "GPU backend must be 'firmware' or 'cardwire'")
        self.assert_selection(d, "cardwire", "eco")
        self.assertEqual(self.bus.calls, [])
        reset.assert_not_called()

    def test_backend_from_config(self):
        gpu_engine.set_config_backend("cardwire")
        self.assertEqual(gpu_engine.backend(), "cardwire")
        self.assertTrue(gpu_engine.selected())

    def test_invalid_environment_overrides_config_with_firmware(self):
        gpu_engine.set_config_backend("cardwire")
        os.environ["BOREAS_GPU_BACKEND"] = "invalid"
        self.assertEqual(gpu_engine.backend(), "firmware")
        self.assertFalse(gpu_engine.selected())

    def test_invalid_config_is_firmware(self):
        gpu_engine.set_config_backend("invalid")
        self.assertEqual(gpu_engine.backend(), "firmware")
        self.assertFalse(gpu_engine.selected())

    def test_environment_takes_precedence(self):
        gpu_engine.set_config_backend("firmware")
        os.environ["BOREAS_GPU_BACKEND"] = "cardwire"
        self.assertEqual(gpu_engine.backend(), "cardwire")

    def test_config_round_trip(self):
        d = self.make_daemon("cardwire")
        self.assertEqual(config.Config(d.cfg.path)["gpu_backend"], "cardwire")

    def test_status_integrated(self):
        self.bus.mode = 0
        status = self.client.request("status")
        self.assertEqual(status["policy"], "eco")
        self.assertEqual(status["cardwire_mode"], 0)
        self.assertEqual(status["power_state"], "D3cold")
        self.assertIsNone(status["runtime_status"])
        self.assertEqual(status["device"], {"vendor": "nvidia", "pci": PCI})

    def test_status_hybrid(self):
        status = self.client.request("status")
        self.assertEqual(status["policy"], "standard")
        self.assertEqual(status["cardwire_mode"], 1)
        self.assertEqual(status["runtime_status"], "active")

    def test_rtd3_status_reads_nvidia_proc_power_file(self):
        path = "/proc/driver/nvidia/gpus/" + PCI + "/power"
        for mode in (0, 1, 3):
            for value in ("Not supported", "Disabled", "Enabled (fine-grained)"):
                with self.subTest(mode=mode, value=value):
                    self.bus.mode = mode
                    self.put(path, "Runtime D3 status:          " + value + "\nVideo Memory: Active")
                    status = self.client.request("status")
                    self.assertEqual(status["rtd3_status"], value)
                    self.assertEqual(status["device"]["pci"], PCI)

    def test_rtd3_status_is_none_without_the_proc_status_line(self):
        path = "/proc/driver/nvidia/gpus/" + PCI + "/power"
        self.assertIsNone(self.client.request("status")["rtd3_status"])
        self.put(path, "Video Memory: Active")
        self.assertIsNone(self.client.request("status")["rtd3_status"])
        self.put(path, "Runtime D3 status: Disabled")
        with patch("builtins.open", side_effect=PermissionError("denied")):
            self.assertIsNone(self.client.request("status")["rtd3_status"])

    def test_rtd3_status_is_none_for_amd_even_with_a_proc_file(self):
        self.known_devices(head=True, vendor="AMD")
        self.put("/proc/driver/nvidia/gpus/" + PCI + "/power", "Runtime D3 status: Disabled")
        self.assertIsNone(self.client.request("status")["rtd3_status"])

    def test_manual_mode_is_refused(self):
        self.bus.mode = 2
        with self.assertRaisesRegex(OSError, "cardwire is in Manual mode; choose Eco or Standard in Boreas"):
            self.client.request("status")

    def test_status_smart(self):
        self.bus.mode = 3
        status = self.client.request("status")
        self.assertEqual(status["policy"], "smart")
        self.assertEqual(status["cardwire_mode"], 3)
        self.assertIsNone(status["runtime_status"])
        self.assertFalse(self.bus.writes())

    def test_smart_from_integrated_writes_only_smart_without_outputs_probe(self):
        self.bus.mode = 0
        check = self.patch(self.client, "_check_outputs")
        self.assertEqual(self.client.request("smart")["policy"], "smart")
        self.assertEqual([w[-1] for w in self.bus.writes()], ["3"])
        check.assert_not_called()

    def test_smart_from_hybrid_writes_only_smart(self):
        self.assertEqual(self.client.request("smart")["policy"], "smart")
        self.assertEqual([w[-1] for w in self.bus.writes()], ["3"])
        self.assertEqual(self.client.connectors, ["/sys/class/drm/card1-HDMI-A-1/status"])

    def test_smart_already_selected_does_not_write_or_check_outputs(self):
        self.bus.mode = 3
        check = self.patch(self.client, "_check_outputs")
        preflight = self.patch(self.client, "preflight", wraps=self.client.preflight)
        self.assertEqual(self.client.request("smart")["policy"], "smart")
        preflight.assert_called_once_with()
        check.assert_not_called()
        self.assertFalse(self.bus.writes())
        self.assertFalse(self.client.mode_written)

    def test_smart_from_hybrid_refuses_connected_dgpu_display_without_write(self):
        self.put("/sys/class/drm/card1-HDMI-A-1/status", "connected")
        with self.assertRaisesRegex(OSError, "^A display is connected to the dGPU; refusing Smart$"):
            self.client.request("smart")
        self.assertFalse(self.bus.writes())

    def test_smart_ignores_connected_igpu_display(self):
        self.put("/sys/class/drm/card0-HDMI-A-1/status", "connected")
        self.assertEqual(self.client.request("smart")["policy"], "smart")
        self.assertEqual([w[-1] for w in self.bus.writes()], ["3"])

    def test_smart_preserves_unreadable_connector_message(self):
        self.put("/sys/class/drm/card1-HDMI-A-1/status", "unknown")
        with self.assertRaisesRegex(OSError, "^Cannot read connector status$"):
            self.client.request("smart")
        self.assertFalse(self.bus.writes())

    def test_smart_from_manual_reveals_connectors_before_checking(self):
        self.bus.mode = 2
        with self.hidden_connectors():
            self.assertEqual(self.client.request("smart")["policy"], "smart")
        self.assertEqual([w[-1] for w in self.bus.writes()], ["1", "3"])

    def test_smart_from_manual_display_refusal_restores_manual(self):
        self.bus.mode = 2
        self.put("/sys/class/drm/card1-HDMI-A-1/status", "connected")
        with self.hidden_connectors(), self.assertRaisesRegex(OSError, "refusing Smart$"):
            self.client.request("smart")
        self.assertEqual([w[-1] for w in self.bus.writes()], ["1", "2"])
        self.assertEqual(self.bus.mode, 2)
        self.assertFalse(self.client.mode_written)

    def test_smart_from_manual_hybrid_verification_failure_rolls_back(self):
        self.bus.mode, self.bus.ignore_write = 2, True
        with self.assertRaisesRegex(OSError, "^cardwire did not apply the requested policy$"):
            self.client.request("smart")
        self.assertEqual([w[-1] for w in self.bus.writes()], ["1", "2"])
        self.assertEqual(self.bus.mode, 2)
        self.assertFalse(self.client.mode_written)

    def test_smart_from_manual_unapplied_smart_rolls_back(self):
        self.bus.mode = 2
        run = self.bus.run
        def ignore_smart(args, **kwargs):
            self.bus.ignore_write = args[3] == "set-property" and args[-1] == "3"
            return run(args, **kwargs)
        self.run.side_effect = ignore_smart
        with self.assertRaisesRegex(ValueError, "^cardwire did not apply the requested policy$"):
            self.client.request("smart")
        self.assertEqual([w[-1] for w in self.bus.writes()], ["1", "3", "2"])
        self.assertEqual(self.bus.mode, 2)
        self.assertFalse(self.client.mode_written)

    def test_unapplied_smart_is_value_error(self):
        self.bus.ignore_write = True
        with self.assertRaisesRegex(ValueError, "^cardwire did not apply the requested policy$"):
            self.client.request("smart")
        self.assertEqual([w[-1] for w in self.bus.writes()], ["3"])

    def test_smart_from_manual_failed_write_after_apply_rolls_back(self):
        self.bus.mode = 2
        run = self.bus.run
        def fail(args, **kwargs):
            result = run(args, **kwargs)
            if args[3] == "set-property" and args[-1] == "3":
                raise subprocess.TimeoutExpired(args, 30)
            return result
        self.run.side_effect = fail
        with self.assertRaisesRegex(OSError, "cardwire did not answer in time"):
            self.client.request("smart")
        self.assertEqual([w[-1] for w in self.bus.writes()], ["1", "3", "2"])
        self.assertEqual(self.bus.mode, 2)
        self.assertFalse(self.client.mode_written)

    def test_dbus_error_keeps_name_and_message(self):
        self.bus.error = "org.freedesktop.DBus.Error.AccessDenied: permission denied"
        with self.assertRaisesRegex(OSError, self.bus.error):
            self.client.request("status")

    def test_error_is_logged_once_and_status_waits_before_retry(self):
        self.bus.error = "org.freedesktop.DBus.Error.Failed: unavailable"
        with contextlib.redirect_stderr(io.StringIO()) as log:
            for _ in range(3):
                with self.assertRaises(OSError):
                    self.client.request("status")
        self.assertEqual(len(log.getvalue().splitlines()), 1)
        self.assertEqual(len(self.bus.calls), 1)
        self.bus.error = None
        # One second past the window: exactly +READ_RETRY can round to just under it.
        with patch.object(gpu_cardwire.time, "monotonic",
                          return_value=gpu_cardwire._read_failure[0] + gpu_cardwire.READ_RETRY + 1):
            self.assertEqual(self.client.request("status")["policy"], "standard")

    def test_status_retries_after_the_window_whatever_the_clock_value(self):
        # A small monotonic clock (a fresh boot or CI runner) once made t + 30 - t < 30.
        self.bus.error = "org.freedesktop.DBus.Error.Failed: unavailable"
        clock = [0.0]
        self.patch(gpu_cardwire.time, "monotonic", side_effect=lambda: clock[0])
        for start in (17.3, 123.456789, 363.214553262, 4321.0987654321):
            with self.subTest(start=start):
                gpu_cardwire.clear_caches()
                self.bus.error = "org.freedesktop.DBus.Error.Failed: unavailable"
                clock[0] = start
                with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(OSError):
                    self.client.request("status")
                self.bus.error = None
                clock[0] = start + gpu_cardwire.READ_RETRY + 1
                self.assertEqual(self.client.request("status")["policy"], "standard")

    def test_changed_error_is_logged(self):
        with contextlib.redirect_stderr(io.StringIO()) as log:
            for now, name in ((0, "Failed"), (30, "AccessDenied")):
                with patch.object(gpu_cardwire.time, "monotonic", return_value=now):
                    self.bus.error = "org.freedesktop.DBus.Error." + name
                    with self.assertRaises(OSError):
                        self.client.request("status")
        self.assertEqual(len(log.getvalue().splitlines()), 2)

    def test_eco_writes_uint_zero_and_verifies(self):
        status = self.client.request("eco")
        self.assertEqual(status["policy"], "eco")
        self.assertEqual(self.bus.writes()[0][-3:], ["Mode", "u", "0"])
        actions = [args[3] for args, _ in self.bus.calls]
        self.assertIn("get-property", actions[actions.index("set-property") + 1:])

    def test_unapplied_policy_is_an_error(self):
        self.bus.ignore_write = True
        with self.assertRaisesRegex(OSError, "did not apply the requested policy"):
            self.client.request("eco")

    def test_standard_writes_uint_one(self):
        self.bus.mode = 0
        self.assertEqual(self.client.request("standard")["policy"], "standard")
        self.assertEqual(self.bus.writes()[0][-2:], ["u", "1"])

    def test_available_modes_numeric(self):
        self.assertEqual(self.client.available_modes(), {0, 1, 3})

    def test_available_modes_strings(self):
        self.bus.modes = ["INTEGRATED", "Hybrid", "manual", "sMaRt"]
        self.assertEqual(self.client.available_modes(), {0, 1, 2, 3})

    def test_available_requires_service_and_readable_mode(self):
        self.assertTrue(gpu_cardwire.available())
        self.assertEqual(len(self.bus.calls), 2)
        self.assertTrue(gpu_cardwire.available())
        self.assertEqual(len(self.bus.calls), 2)

    def test_available_inactive_never_calls_busctl(self):
        self.bus.active = False
        self.assertFalse(gpu_cardwire.available())
        self.assertTrue(all(args[0] == "systemctl" for args, _ in self.bus.calls))

    def test_available_dbus_error_does_not_escape(self):
        self.bus.error = "org.freedesktop.DBus.Error.ServiceUnknown: missing"
        self.assertFalse(gpu_cardwire.available())

    def test_missing_busctl_is_oserror(self):
        self.run.side_effect = FileNotFoundError("busctl not found")
        with self.assertRaisesRegex(OSError, "busctl not found"):
            self.client.request("status")
        self.assertFalse(gpu_cardwire.available())

    def test_timeout_is_oserror(self):
        self.run.side_effect = subprocess.TimeoutExpired(["busctl"], 10)
        with self.assertRaises(OSError):
            self.client.request("status")
        self.assertFalse(gpu_cardwire.available())

    def test_invalid_json_is_oserror(self):
        self.run.return_value = subprocess.CompletedProcess([], 0, "broken JSON", "")
        self.run.side_effect = None
        with self.assertRaises(OSError):
            self.client.request("status")

    def test_read_and_write_timeouts(self):
        self.client.request("eco")
        for args, kwargs in self.bus.calls:
            self.assertEqual(kwargs["timeout"], 30 if args[3] == "set-property" else 3)
            self.assertTrue(kwargs["capture_output"])
            self.assertTrue(kwargs["text"])

    def test_gpu_path_selected_by_pci_not_object_number(self):
        self.client.request("status")
        paths = [args[5] for args, _ in self.bus.calls if args[-1] == "PowerState"]
        self.assertEqual(paths, [GPU1])
        self.assertEqual(self.client.gpu_path, GPU1)

    def test_gpu_path_is_cached(self):
        self.client.request("status")
        self.client.request("status")
        self.assertEqual(self.bus.count("GetManagedObjects"), 1)

    def test_stale_gpu_path_is_rediscovered_once(self):
        self.client.request("status")
        self.bus.devices[GPU0], self.bus.devices[GPU1] = self.bus.devices[GPU1], self.bus.devices[GPU0]
        self.bus.power_failures[GPU1] = 1
        self.client.request("status")
        self.assertEqual(self.client.gpu_path, GPU0)
        self.assertEqual(self.bus.count("GetManagedObjects"), 2)
        self.assertEqual(self.bus.count("PowerState"), 3)

    def test_power_state_failure_is_optional_and_retry_is_bounded(self):
        self.bus.power_failures[GPU1] = 10
        self.assertIsNone(self.client.request("status")["power_state"])
        self.assertEqual(self.bus.count("GetManagedObjects"), 2)
        self.assertEqual(self.bus.count("PowerState"), 2)

    def test_device_identity_and_nodes_survive_integrated_sysfs_denial(self):
        self.client.request("status")
        self.bus.mode = 0
        with patch.object(hw, "read", side_effect=AssertionError("Eco must not read PCI sysfs")):
            status = self.client.request("status")
        self.assertEqual(status["device"]["pci"], PCI)
        self.assertIsNone(status["runtime_status"])
        self.assertEqual(self.client.nodes, ["/dev/dri/card1", "/dev/dri/renderD129"])

    def test_runtime_unreadable_in_standard_is_none(self):
        os.remove(hw.p(DEVICE + "/power/runtime_status"))
        self.assertIsNone(self.client.request("status")["runtime_status"])

    def test_process_users_use_proc_and_clean_names(self):
        self.patch(gpu, "_proc_pids", return_value={"42", str(os.getpid()), "bogus"})
        proc = self.tmp.name + "/proc"
        os.makedirs(proc + "/42")
        with open(proc + "/42/comm", "w") as stream:
            stream.write("game\nname\n")
        self.patch(gpu, "PROC", proc)
        self.assertEqual(self.client.request("status")["users"], ["game?name(42)"])

    def test_amd_identity_and_cached_nodes(self):
        self.put(DEVICE + "/vendor", "0x1002")
        self.patch(gpu, "amd_offload_present", return_value=True)
        self.patch(gpu, "_amd_candidate", side_effect=lambda path, vendor: path == DEVICE)
        proc = self.patch(gpu, "_proc_pids", return_value={"42"})
        self.patch(gpu, "_comm", return_value="game")
        status = self.client.request("status")
        self.assertEqual(status["device"], {"vendor": "amd", "pci": PCI})
        self.assertEqual(status["users"], ["game(42)"])
        self.assertEqual(proc.call_args.args[0], ["/dev/dri/card1", "/dev/dri/renderD129"])

    def test_client_never_changes_services_or_writes_firmware(self):
        write = self.patch(hw, "set_attr")
        mux = self.patch(gpu, "set_mux")
        for enabled in (True, False):
            self.client.set_eco(enabled)
        self.client.close(strict=True)
        self.assertTrue(all(args[0] == "busctl" or args ==
                            ["systemctl", "is-active", "--quiet", "cardwired.service"]
                            for args, _ in self.bus.calls))
        write.assert_not_called()
        mux.assert_not_called()

    def test_connected_dgpu_monitor_refuses_eco_before_write(self):
        self.put("/sys/class/drm/card1-HDMI-A-1/status", "connected")
        with self.assertRaisesRegex(OSError, "A display is connected to the dGPU; refusing Eco"):
            self.client.request("eco")
        self.assertFalse(self.bus.writes())

    def test_connected_igpu_monitor_does_not_refuse_eco(self):
        self.put("/sys/class/drm/card0-HDMI-A-1/status", "connected")
        self.assertEqual(self.client.request("eco")["policy"], "eco")

    def test_close_releases_integrated(self):
        self.bus.mode = 0
        self.client.close(strict=True)
        self.assertEqual(self.bus.mode, 1)
        self.assertEqual(self.bus.writes()[0][-2:], ["u", "1"])

    def test_strict_close_reports_failure(self):
        self.bus.error = "org.freedesktop.DBus.Error.Failed: rejected"
        with self.assertRaisesRegex(OSError, "Failed"):
            self.client.close(strict=True)
        self.client.close()

    def test_singleton_changes_backend_and_releases_old(self):
        gpu_engine.set_config_backend("cardwire")
        old = gpu_engine.get()
        self.assertIsInstance(old, gpu_cardwire.Client)
        self.assertIs(old, gpu_engine.get())
        with patch.object(old, "close") as close:
            gpu_engine.set_config_backend("firmware")
            self.assertIsNone(gpu_engine.get())
        close.assert_called_once_with(strict=True)
        gpu_engine.set_config_backend("cardwire")
        self.assertIsInstance(gpu_engine.get(), gpu_cardwire.Client)
        self.assertIsNot(old, gpu_engine.get())

    def test_reset_cardwire_releases_and_discards_client(self):
        gpu_engine.set_config_backend("cardwire")
        old = gpu_engine.get()
        self.assertFalse(self.bus.calls)
        gpu_engine.reset()
        self.assertIsNone(gpu_engine._instance)
        self.assertIsNot(old, gpu_engine.get())

    def test_unavailable_transition_preserves_config_and_firmware(self):
        d = self.make_daemon()
        self.bus.active = False
        write = self.patch(hw, "set_attr")
        with self.assertRaisesRegex(ValueError, "cardwire is not running: install it and enable cardwired.service"):
            d.set_gpu_backend("cardwire")
        self.assertEqual(config.Config(d.cfg.path)["gpu_backend"], "firmware")
        self.assertEqual(gpu_engine.backend(), "firmware")
        write.assert_not_called()
        self.assertFalse(self.bus.writes())

    def test_ultimate_transition_is_refused(self):
        d = self.make_daemon()
        self.put(hw.ARMOURY + "/gpu_mux_mode/current_value", 0)
        with self.assertRaisesRegex(ValueError, "Leave Ultimate and reboot before selecting cardwire"):
            d.set_gpu_backend("cardwire")
        self.assertEqual(d.cfg["gpu_backend"], "firmware")
        self.assertFalse(self.bus.calls)

    def test_pending_ultimate_transition_is_refused(self):
        d = self.make_daemon(target="ultimate")
        with self.assertRaisesRegex(ValueError, "Leave Ultimate"):
            d.set_gpu_backend("cardwire")

    def test_unsupported_device_transition_is_refused(self):
        d = self.make_daemon()
        self.patch(gpu, "supported", return_value=False)
        with self.assertRaisesRegex(ValueError, "GPU switching is not supported"):
            d.set_gpu_backend("cardwire")

    def test_missing_integrated_mode_is_refused(self):
        d = self.make_daemon()
        self.bus.modes = [1, 2]
        with self.assertRaisesRegex(ValueError, "cardwire does not offer Integrated mode on this device"):
            d.set_gpu_backend("cardwire")
        self.assertEqual(d.cfg["gpu_backend"], "firmware")
        self.assertFalse(self.bus.writes())

    def test_firmware_eco_transition_is_refused(self):
        d = self.make_daemon(target="eco")
        self.put(hw.ARMOURY + "/dgpu_disable/current_value", 1)
        with self.assertRaisesRegex(ValueError, "Leave firmware Eco and reboot before selecting cardwire"):
            d.set_gpu_backend("cardwire")
        self.assertFalse(self.bus.writes())

    def test_successful_transition_persists_config_and_applies_eco(self):
        d = self.make_daemon(target="eco")
        write = self.patch(hw, "set_attr")
        self.assertEqual(d.set_gpu_backend("cardwire"), {"backend": "cardwire"})
        self.assertEqual(config.Config(d.cfg.path)["gpu_backend"], "cardwire")
        self.assertEqual(self.bus.mode, 0)
        self.assertEqual(gpu_engine.backend(), "cardwire")
        write.assert_not_called()

    def test_cardwire_to_firmware_releases_to_hybrid_without_firmware_writes(self):
        d = self.make_daemon("cardwire", "eco")
        self.bus.mode = 0
        write = self.patch(hw, "set_attr")
        detach = self.patch(gpu, "_detach_dgpu")
        self.assertEqual(d.set_gpu_backend("firmware"), {"backend": "firmware"})
        self.assertEqual(self.bus.mode, 1)
        self.assertEqual(self.bus.writes()[0][-2:], ["u", "1"])
        self.assertEqual(d.cfg["gpu_target"], "standard")
        write.assert_not_called()
        detach.assert_not_called()

    def test_cardwire_to_firmware_preserves_pending_ultimate(self):
        d = self.make_daemon("cardwire", "ultimate")
        write = self.patch(hw, "set_attr")
        d.set_gpu_backend("firmware")
        self.assertEqual(d.cfg["gpu_target"], "ultimate")
        write.assert_not_called()

    def test_failed_cardwire_opt_in_never_detaches_or_writes_firmware(self):
        d = self.make_daemon(target="eco")
        self.put("/sys/class/drm/card1-HDMI-A-1/status", "connected")
        write = self.patch(hw, "set_attr")
        detach = self.patch(gpu, "_detach_dgpu")
        with self.assertRaisesRegex(OSError, "A display is connected"):
            d.set_gpu_backend("cardwire")
        self.assertEqual(d.cfg["gpu_backend"], "firmware")
        self.assertEqual(gpu_engine.backend(), "firmware")
        self.assertEqual(self.bus.mode, 1)
        write.assert_not_called()
        detach.assert_not_called()

    def test_save_failure_restores_cardwire_eco_policy(self):
        d = self.make_daemon("cardwire", "eco")
        gpu_engine.get().request("eco")
        write = self.patch(hw, "set_attr")
        with patch.object(d.cfg, "save", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                d.set_gpu_backend("firmware")
        self.assertEqual(d.cfg["gpu_backend"], "cardwire")
        self.assertEqual(gpu_engine.backend(), "cardwire")
        self.assertEqual(self.bus.mode, 0)
        write.assert_not_called()

    def test_rollback_with_pending_ultimate_never_writes_mux(self):
        d = self.make_daemon("cardwire", "ultimate")
        write = self.patch(hw, "set_attr")
        mux = self.patch(gpu, "set_mux")
        with patch.object(d.cfg, "save", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                d.set_gpu_backend("firmware")
        self.assertEqual(d.cfg["gpu_backend"], "cardwire")
        self.assertEqual(d.cfg["gpu_target"], "ultimate")
        self.assertEqual(self.bus.mode, 1)
        write.assert_not_called()
        mux.assert_not_called()

    def test_failed_release_preserves_cardwire_without_firmware_writes(self):
        d = self.make_daemon("cardwire", "eco")
        gpu_engine.get().request("eco")
        self.bus.ignore_write = True
        write = self.patch(hw, "set_attr")
        with self.assertRaisesRegex(OSError, "did not apply the requested policy"):
            d.set_gpu_backend("firmware")
        self.assertEqual(d.cfg["gpu_backend"], "cardwire")
        self.assertEqual(gpu_engine.backend(), "cardwire")
        self.assertEqual(self.bus.mode, 0)
        write.assert_not_called()

    def test_explicit_policy_recovers_from_manual_without_reset(self):
        d = self.make_daemon("cardwire")
        self.bus.mode = 2
        reset = self.patch(gpu_engine, "reset")
        d.apply_gpu_target("eco", explicit=True)
        self.assertEqual(self.bus.mode, 0)
        reset.assert_not_called()

    def test_stale_optimized_falls_back_to_standard_once_regardless_of_power(self):
        for online in (False, True):
            for mode in (0, 1, 2, 3):
                with self.subTest(online=online, mode=mode):
                    d = self.make_daemon("cardwire", "optimized")
                    # as a real start does: the saved pair comes from the file on disk
                    d.cfg = config.Config(d.cfg.path)
                    self.assertEqual(d.cfg["gpu_target"], "optimized")
                    self.bus.mode, self.bus.calls = mode, []
                    with patch.object(hw, "ac_online", return_value=online), \
                            patch.object(d.cfg, "save", wraps=d.cfg.save) as save, \
                            patch.object(d, "set_notice", wraps=d.set_notice) as notice:
                        self.assertEqual(d.apply_gpu_target("optimized"), {})
                        self.assertEqual(d.cfg["gpu_target"], "standard")
                        self.assertEqual(config.Config(d.cfg.path)["gpu_target"], "standard")
                        self.assertEqual(self.bus.mode, 1)
                        self.assertEqual([w[-1] for w in self.bus.writes()], ["1"])
                        self.assertEqual(d.notice, "Optimized is not available with the cardwire backend. "
                                         "The GPU mode was set to Standard.")
                        d.apply_gpu_target(d.cfg["gpu_target"])
                        save.assert_called_once_with()
                        notice.assert_called_once_with(d.notice)
                    self.assertEqual([w[-1] for w in self.bus.writes()], ["1", "1"])

    def test_stale_optimized_with_cardwire_override_falls_back_to_standard(self):
        d = self.make_daemon("firmware", "optimized")
        os.environ["BOREAS_GPU_BACKEND"] = "cardwire"
        d.cfg = config.Config(d.cfg.path)
        self.assertEqual(d.cfg["gpu_target"], "optimized")
        self.bus.mode = 0
        self.patch(hw, "ac_online", return_value=False)
        self.assertEqual(d.apply_gpu_target(d.cfg["gpu_target"]), {})
        self.assertEqual(d.cfg["gpu_target"], "standard")
        saved = config.Config(d.cfg.path)
        self.assertEqual(saved["gpu_target"], "standard")
        self.assertEqual(saved["gpu_backend"], "firmware")
        self.assertEqual([w[-1] for w in self.bus.writes()], ["1"])
        self.assertEqual(self.bus.mode, 1)

    def test_set_optimized_refused_on_effective_cardwire_before_saving(self):
        for backend, override in (("cardwire", None), ("firmware", "cardwire"), ("firmware", "cardwire")):
            for target in ("eco", "standard", "smart", "optimized", "ultimate"):
                with self.subTest(backend=backend, override=override, target=target), patch.dict(os.environ):
                    if override is not None:
                        os.environ["BOREAS_GPU_BACKEND"] = override
                    d = self.make_daemon(backend, target)
                    with open(d.cfg.path, "rb") as stream:
                        before = stream.read()
                    with patch.object(d.cfg, "save") as save, patch.object(d, "apply_gpu_target") as apply:
                        with self.assertRaisesRegex(ValueError, "^Optimized is not available with the cardwire backend$"):
                            d.handle({"cmd": "set_gpu", "target": "optimized"})
                    self.assertEqual(d.cfg["gpu_target"], target)
                    with open(d.cfg.path, "rb") as stream:
                        self.assertEqual(stream.read(), before)
                    save.assert_not_called()
                    apply.assert_not_called()
                    self.assertFalse(self.bus.writes())

    def test_entering_cardwire_converts_optimized_to_standard_on_ac_and_battery(self):
        for online in (True, False):
            for mode in (0, 1, 2, 3):
                with self.subTest(online=online, mode=mode):
                    d = self.make_daemon("firmware", "optimized")
                    self.bus.mode, self.bus.calls = mode, []
                    with patch.object(hw, "ac_online", return_value=online):
                        self.assertEqual(d.set_gpu_backend("cardwire"), {"backend": "cardwire"})
                    self.assertEqual(d.cfg["gpu_target"], "standard")
                    self.assertEqual(d.cfg["gpu_backend"], "cardwire")
                    saved = config.Config(d.cfg.path)
                    self.assertEqual(saved["gpu_target"], "standard")
                    self.assertEqual(saved["gpu_backend"], "cardwire")
                    self.assertEqual(self.bus.mode, 1)
                    self.assertEqual([w[-1] for w in self.bus.writes()], ["1"])

    def test_gpu_state_smart_has_no_backend_error_and_offers_smart(self):
        gpu_engine.set_config_backend("cardwire")
        self.bus.mode = 3
        status = gpu.state()
        self.assertEqual(status["mode"], gpu.SMART)
        self.assertIsNone(status["backend_error"])
        self.assertIs(status["has_smart"], True)
        self.assertFalse(self.bus.writes())

    def test_gpu_state_has_smart_false_for_other_backends(self):
        for backend in ("firmware",):
            with self.subTest(backend=backend):
                gpu_engine.set_config_backend(backend)
                self.assertIs(gpu.state()["has_smart"], False)
        self.assertEqual(self.bus.count("AvailableModes"), 0)

    def test_gpu_state_has_smart_false_without_available_mode_three(self):
        gpu_engine.set_config_backend("cardwire")
        self.bus.modes = [0, 1]
        self.assertIs(gpu.state()["has_smart"], False)

    def test_gpu_state_has_smart_false_when_cardwired_is_unreachable(self):
        gpu_engine.set_config_backend("cardwire")
        self.bus.error = "not ready"
        status = gpu.state()
        self.assertIs(status["has_smart"], False)
        self.assertIn("not ready", status["backend_error"])

    def test_gpu_state_available_modes_failure_does_not_escape(self):
        gpu_engine.set_config_backend("cardwire")
        for error, response in (("not ready", None), (None, "bad response"),
                                (subprocess.TimeoutExpired([], 3), None)):
            with self.subTest(error=error, response=response):
                gpu_cardwire.clear_caches()
                self.bus.modes_error, self.bus.modes_json = error, response
                failure = gpu_cardwire._read_failure
                for _ in range(2):
                    status = gpu.state()
                    self.assertIs(status["has_smart"], False)
                    self.assertEqual(status["mode"], gpu.STANDARD)
                    self.assertIsNone(status["backend_error"])
                    self.assertEqual(gpu_cardwire._read_failure, failure)

    def test_gpu_state_available_modes_cached_for_sixty_seconds_across_clients(self):
        gpu_engine.set_config_backend("cardwire")
        now = self.patch(gpu_cardwire.time, "monotonic", return_value=0)
        for second in range(60):
            now.return_value = second
            self.assertTrue(gpu.state()["has_smart"])
            self.assertIn(3, gpu_cardwire.Client().available_modes(fresh=False))
        self.assertEqual(self.bus.count("AvailableModes"), 1)
        now.return_value = 60
        self.assertTrue(gpu.state()["has_smart"])
        self.assertEqual(self.bus.count("AvailableModes"), 2)

    def test_gpu_state_available_modes_failure_keeps_last_known_value_and_is_cached(self):
        gpu_engine.set_config_backend("cardwire")
        now = self.patch(gpu_cardwire.time, "monotonic", return_value=0)
        for offered in (True, False):
            with self.subTest(offered=offered):
                gpu_cardwire.clear_caches()
                self.bus.calls, self.bus.modes_error = [], None
                self.bus.modes = [0, 1, 3] if offered else [0, 1]
                self.assertIs(gpu.state()["has_smart"], offered)
                now.return_value += 60
                self.bus.modes_error = "AvailableModes failed"
                for _ in range(10):
                    status = gpu.state()
                    self.assertIs(status["has_smart"], offered)
                    self.assertEqual(status["mode"], gpu.STANDARD)
                    self.assertIsNone(status["backend_error"])
                self.assertEqual(self.bus.count("AvailableModes"), 2)

    def test_clear_caches_and_fresh_available_invalidate_available_modes(self):
        gpu_engine.set_config_backend("cardwire")
        for invalidate in (gpu_cardwire.clear_caches, lambda: gpu_cardwire.available(fresh=True)):
            with self.subTest(invalidate=invalidate):
                gpu_cardwire.clear_caches()
                self.bus.calls, self.bus.modes = [], [0, 1, 3]
                self.assertTrue(gpu.state()["has_smart"])
                self.bus.modes = [0, 1]
                self.assertTrue(gpu.state()["has_smart"])
                invalidate()
                self.assertFalse(gpu.state()["has_smart"])
                self.assertEqual(self.bus.count("AvailableModes"), 2)

    def test_set_smart_queries_fresh_modes_and_propagates_dbus_error_before_saving(self):
        d = self.make_daemon("cardwire", "standard")
        self.assertTrue(gpu.state()["has_smart"])
        self.bus.modes = [0, 1]
        with self.assertRaisesRegex(ValueError, "cardwire does not offer Smart mode"):
            d.handle({"cmd": "set_gpu", "target": "smart"})
        self.bus.modes_error = "org.freedesktop.DBus.Error.AccessDenied: denied"
        with self.assertRaisesRegex(OSError, "org.freedesktop.DBus.Error.AccessDenied: denied"):
            d.handle({"cmd": "set_gpu", "target": "smart"})
        self.assertEqual(self.bus.count("AvailableModes"), 3)
        self.assertEqual(d.cfg["gpu_target"], "standard")
        self.assertEqual(config.Config(d.cfg.path)["gpu_target"], "standard")
        self.assertFalse(self.bus.writes())

    def test_set_backend_queries_fresh_integrated_modes_and_propagates_dbus_error(self):
        d = self.make_daemon()
        self.assertIn(0, self.client.available_modes(fresh=False))
        self.bus.modes = [1, 3]
        with self.assertRaisesRegex(ValueError, "cardwire does not offer Integrated mode"):
            d.set_gpu_backend("cardwire")
        self.bus.modes_error = "org.freedesktop.DBus.Error.AccessDenied: denied"
        with self.assertRaisesRegex(OSError, "org.freedesktop.DBus.Error.AccessDenied: denied"):
            d.set_gpu_backend("cardwire")
        self.assertEqual(self.bus.count("AvailableModes"), 3)
        self.assertEqual(d.cfg["gpu_backend"], "firmware")
        self.assertEqual(config.Config(d.cfg.path)["gpu_backend"], "firmware")
        self.assertFalse(self.bus.writes())

    def test_set_smart_refused_on_other_backends_before_saving(self):
        for backend in ("firmware",):
            with self.subTest(backend=backend):
                d = self.make_daemon(backend, "eco")
                with self.assertRaisesRegex(ValueError, "^Smart mode needs the cardwire backend$"):
                    d.handle({"cmd": "set_gpu", "target": "smart"})
                self.assertEqual(d.cfg["gpu_target"], "eco")
                self.assertEqual(config.Config(d.cfg.path)["gpu_target"], "eco")
        self.assertFalse(self.bus.writes())

    def test_set_smart_refused_without_available_mode_three_before_saving(self):
        d = self.make_daemon("cardwire", "standard")
        self.bus.modes = [0, 1]
        with self.assertRaisesRegex(ValueError, "^cardwire does not offer Smart mode on this device$"):
            d.handle({"cmd": "set_gpu", "target": "smart"})
        self.assertEqual(d.cfg["gpu_target"], "standard")
        self.assertEqual(config.Config(d.cfg.path)["gpu_target"], "standard")
        self.assertFalse(self.bus.writes())

    def test_set_smart_saves_target_and_never_calls_set_eco(self):
        d = self.make_daemon("cardwire")
        eco = self.patch(gpu, "set_eco")
        self.assertEqual(d.handle({"cmd": "set_gpu", "target": "smart"}), {})
        self.assertEqual(config.Config(d.cfg.path)["gpu_target"], "smart")
        self.assertEqual([w[-1] for w in self.bus.writes()], ["3"])
        eco.assert_not_called()

    def test_set_smart_with_cardwire_override_keeps_target_when_config_reloads(self):
        os.environ["BOREAS_GPU_BACKEND"] = "cardwire"
        d = self.make_daemon("firmware")
        self.assertEqual(d.handle({"cmd": "set_gpu", "target": "smart"}), {})
        saved = config.Config(d.cfg.path)
        self.assertEqual(saved["gpu_backend"], "firmware")
        self.assertEqual(saved["gpu_target"], "smart")
        self.assertEqual([w[-1] for w in self.bus.writes()], ["3"])

    def test_adopt_smart_with_cardwire_override_keeps_target_when_config_reloads(self):
        os.environ["BOREAS_GPU_BACKEND"] = "cardwire"
        d = self.make_daemon("firmware", "eco")
        self.bus.mode = 3
        self.assertEqual(d.apply_gpu_target("eco"), {})
        saved = config.Config(d.cfg.path)
        self.assertEqual(saved["gpu_backend"], "firmware")
        self.assertEqual(saved["gpu_target"], "smart")
        self.assertFalse(self.bus.writes())

    def test_nonexplicit_apply_adopts_cardwire_smart_and_saves_without_writing(self):
        for target in ("eco", "standard"):
            with self.subTest(target=target):
                d = self.make_daemon("cardwire", target)
                self.bus.mode = 3
                with patch.object(daemon, "log") as log, patch.object(gpu, "set_eco") as eco:
                    self.assertEqual(d.apply_gpu_target(target), {})
                log.assert_called_once_with("GPU mode adopted from cardwire: smart")
                self.assertEqual(d.cfg["gpu_target"], "smart")
                self.assertEqual(config.Config(d.cfg.path)["gpu_target"], "smart")
                eco.assert_not_called()
                self.assertFalse(self.bus.writes())

    def test_nonexplicit_apply_never_adopts_smart_over_saved_ultimate(self):
        d = self.make_daemon("cardwire", "ultimate")
        self.bus.mode = 3
        with patch.object(daemon, "log") as log:
            self.assertEqual(d.apply_gpu_target("ultimate"), {})
        self.assertEqual(d.cfg["gpu_target"], "ultimate")
        self.assertEqual(config.Config(d.cfg.path)["gpu_target"], "ultimate")
        log.assert_not_called()
        self.assertFalse(self.bus.writes())

    def test_explicit_eco_replaces_smart_through_hybrid(self):
        d = self.make_daemon("cardwire", "smart")
        self.bus.mode = 3
        self.assertEqual(d.handle({"cmd": "set_gpu", "target": "eco"}), {})
        self.assertEqual([w[-1] for w in self.bus.writes()], ["1", "0"])
        self.assertEqual(config.Config(d.cfg.path)["gpu_target"], "eco")

    def test_refused_explicit_eco_keeps_the_saved_mode(self):
        # The saved mode is what a later backend switch and the next boot apply.
        d = self.make_daemon("cardwire", "standard")
        self.bus.mode = 1
        self.put("/sys/class/drm/card1-HDMI-A-1/status", "connected")
        with self.assertRaisesRegex(OSError, "refusing Eco"):
            d.handle({"cmd": "set_gpu", "target": "eco"})
        self.assertFalse(self.bus.writes())
        self.assertEqual(d.cfg["gpu_target"], "standard")
        self.assertEqual(config.Config(d.cfg.path)["gpu_target"], "standard")

    def test_explicit_standard_replaces_smart_and_optimized_is_refused(self):
        ac = self.patch(hw, "ac_online", return_value=True)
        for target, online, writes in (("standard", True, ["1"]), ("standard", False, ["1"]),
                                       ("optimized", True, []), ("optimized", False, [])):
            with self.subTest(target=target, online=online):
                d = self.make_daemon("cardwire", "smart")
                self.bus.mode, self.bus.calls = 3, []
                ac.return_value = online
                if target == "optimized":
                    with self.assertRaisesRegex(ValueError, "^Optimized is not available with the cardwire backend$"):
                        d.handle({"cmd": "set_gpu", "target": target})
                else:
                    self.assertEqual(d.handle({"cmd": "set_gpu", "target": target}), {})
                self.assertEqual([w[-1] for w in self.bus.writes()], writes)
                expected = "smart" if target == "optimized" else "standard"
                self.assertEqual(d.cfg["gpu_target"], expected)
                self.assertEqual(config.Config(d.cfg.path)["gpu_target"], expected)

    def test_smart_ac_changes_do_not_apply_any_gpu_policy(self):
        d = self.make_daemon("cardwire", "smart")
        self.tick_ready(d)
        self.bus.mode = 3
        ac = self.patch(hw, "ac_online", return_value=False)
        self.patch(daemon.time, "sleep")
        self.patch(d, "switch_source_mode")
        apply = self.patch(d, "apply_gpu_target")
        for online in (False, True):
            ac.return_value = online
            d.tick()
            self.assertEqual(d.last_ac, online)
        apply.assert_not_called()
        self.assertFalse(self.bus.writes())

    def test_smart_ac_changes_from_hybrid_through_tick_never_write_to_bus(self):
        d = self.make_daemon("cardwire", "smart")
        self.tick_ready(d)
        self.bus.mode = 1
        ac = self.patch(hw, "ac_online", return_value=True)
        self.patch(daemon.time, "sleep")
        self.patch(d, "switch_source_mode")
        for online in (False, True):
            ac.return_value = online
            d.tick()
            self.assertEqual(d.last_ac, online)
            self.assertEqual(self.bus.mode, 1)
            self.assertEqual(config.Config(d.cfg.path)["gpu_target"], "smart")
            self.assertFalse(self.bus.writes())

    def test_cardwire_ac_flips_with_each_saved_target_write_nothing(self):
        for target in ("eco", "standard", "smart", "optimized"):
            for mode in (0, 1, 3):
                with self.subTest(target=target, mode=mode):
                    d = self.make_daemon("cardwire", target)
                    self.tick_ready(d)
                    self.bus.mode, self.bus.calls = mode, []
                    with patch.object(hw, "ac_online", return_value=False) as ac, \
                            patch.object(daemon.time, "sleep"), patch.object(d, "switch_source_mode"), \
                            patch.object(d, "apply_gpu_target", wraps=d.apply_gpu_target) as apply:
                        for online in (False, True):
                            ac.return_value = online
                            d.tick()
                            self.assertEqual(d.last_ac, online)
                            self.assertEqual(d.cfg["gpu_target"], target)
                            self.assertEqual(self.bus.mode, mode)
                            self.assertFalse(self.bus.writes())
                        apply.assert_not_called()

    def test_smart_resume_and_boot_are_idempotent(self):
        d = self.make_daemon("cardwire", "smart")
        d.source_mode_pending = False
        self.patch(d, "apply_extras")
        self.patch(d, "switch_source_mode")
        self.patch(hw, "ac_online", return_value=False)
        self.bus.mode = 3
        eco = self.patch(gpu, "set_eco")
        d.reapply(at_boot=True)
        d.reapply(at_boot=False)
        self.assertIsNone(d.gpu_retry)
        eco.assert_not_called()
        self.assertFalse(self.bus.writes())

    def test_smart_startup_retries_when_cardwired_comes_up_in_hybrid(self):
        d = self.make_daemon("cardwire", "smart")
        self.tick_ready(d)
        self.patch(d, "apply_extras")
        self.patch(d, "switch_source_mode")
        now = self.patch(daemon.time, "monotonic", return_value=0)
        self.bus.error = "not ready"
        d.reapply(at_boot=True)
        self.assertEqual(d.gpu_retry["target"], "smart")
        self.assertFalse(self.bus.writes())
        self.bus.error = None
        now.return_value = 5
        d.tick()
        self.assertEqual([w[-1] for w in self.bus.writes()], ["3"])
        self.assertEqual(self.bus.mode, 3)
        self.assertIsNone(d.gpu_retry)
        self.assertEqual(d.notice, "")

    def test_smart_retry_is_idempotent_when_cardwired_comes_up_in_smart(self):
        d = self.make_daemon("cardwire", "smart")
        now = self.patch(daemon.time, "monotonic", return_value=0)
        self.bus.error = "not ready"
        d.apply_gpu_target("smart")
        self.assertIsNotNone(d.gpu_retry)
        self.bus.error, self.bus.mode = None, 3
        now.return_value = 5
        d.retry_cardwire()
        self.assertIsNone(d.gpu_retry)
        self.assertFalse(self.bus.writes())

    def test_smart_write_failure_uses_retry_and_explicit_error_paths(self):
        d = self.make_daemon("cardwire", "smart")
        self.bus.ignore_write = True
        d.apply_gpu_target("smart")
        self.assertEqual(d.gpu_retry["target"], "smart")
        self.assertIn("Could not change the GPU mode: cardwire did not apply", d.notice)
        with self.assertRaisesRegex(ValueError, "cardwire did not apply the requested policy"):
            d.apply_gpu_target("smart", explicit=True)
        self.assertIsNone(d.gpu_retry)

    def test_leaving_cardwire_smart_for_firmware_saves_standard_without_firmware_writes(self):
        d = self.make_daemon("cardwire", "smart")
        self.bus.mode = 3
        write = self.patch(hw, "set_attr")
        self.assertEqual(d.set_gpu_backend("firmware"), {"backend": "firmware"})
        saved = config.Config(d.cfg.path)
        self.assertEqual(saved["gpu_backend"], "firmware")
        self.assertEqual(saved["gpu_target"], "standard")
        self.assertEqual([w[-1] for w in self.bus.writes()], ["1"])
        write.assert_not_called()

    def test_leaving_cardwire_makes_optimized_selectable_again(self):
        for backend in ("firmware",):
            for online in (False, True):
                with self.subTest(backend=backend, online=online):
                    d = self.make_daemon("cardwire", "smart")
                    self.bus.mode, self.bus.active, self.bus.calls = 3, False, []
                    with patch.object(hw, "ac_online", return_value=online), patch.object(gpu, "set_eco") as eco:
                        self.assertEqual(d.set_gpu_backend(backend), {"backend": backend})
                        self.assertIs(gpu.state()["has_optimized"], True)
                        self.assertIs(gpu.state()["has_smart"], False)
                        eco.reset_mock()
                        self.assertEqual(d.handle({"cmd": "set_gpu", "target": "optimized"}), {})
                        eco.assert_called_once_with(not online)
                    saved = config.Config(d.cfg.path)
                    self.assertEqual(saved["gpu_target"], "optimized")
                    self.assertEqual(saved["gpu_backend"], backend)
                    self.assertFalse(self.bus.writes())

    def test_backend_save_failure_restores_cardwire_smart(self):
        d = self.make_daemon("cardwire", "smart")
        self.bus.mode = 3
        with patch.object(d.cfg, "save", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                d.set_gpu_backend("firmware")
        self.assertEqual(d.cfg["gpu_backend"], "cardwire")
        self.assertEqual(d.cfg["gpu_target"], "smart")
        self.assertEqual(gpu_engine.backend(), "cardwire")
        self.assertEqual(self.bus.mode, 3)
        self.assertEqual([w[-1] for w in self.bus.writes()], ["1", "3"])
        self.assertEqual(config.Config(d.cfg.path)["gpu_target"], "smart")

    def test_gpu_temperature_smart_never_runs_nvidia_smi(self):
        d = self.make_daemon("cardwire", "smart")
        self.patch(hw, "ac_online", return_value=True)
        run = self.patch(daemon.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "48\n", ""))
        self.assertEqual(d.gpu_temp({"engine": {"policy": "standard", "runtime_status": "active"}}), 48)
        run.assert_called_once_with(["nvidia-smi", "--query-gpu=temperature.gpu", "--format=csv,noheader,nounits"],
                                    capture_output=True, text=True, timeout=3)
        d.gpu_temp_cache = (float("-inf"), None)
        run.reset_mock()
        self.assertIsNone(d.gpu_temp({"engine": {"policy": "smart", "runtime_status": "active"}}))
        run.assert_not_called()
        self.assertFalse(self.bus.calls)

    def test_cli_sends_smart_target(self):
        with patch.object(client, "call", return_value={}) as call:
            self.assertEqual(client.main(["gpu", "smart"]), 0)
        call.assert_called_once_with("set_gpu", target="smart", timeout=60)
        self.assertIn("gpu eco|standard|optimized|ultimate|smart", client.USAGE)

    def test_gpu_state_reports_cardwire_and_engine_runtime(self):
        gpu_engine.set_config_backend("cardwire")
        status = gpu.state()
        self.assertEqual(status["backend"], "cardwire")
        self.assertTrue(status["cardwire_available"])
        self.assertEqual(status["dgpu_runtime"], "active")
        self.assertIsNone(gpu.eco_refusal(status))
        self.assertIsNone(gpu.eco_refusal({"backend": "cardwire"}))

    def test_gpu_state_hides_optimized_only_on_cardwire(self):
        for backend in ("firmware", "cardwire"):
            with self.subTest(backend=backend):
                gpu_engine.set_config_backend(backend)
                status = gpu.state()
                self.assertIs(status["has_eco"], True)
                self.assertIs(status["has_optimized"], backend != "cardwire")
                self.assertIs(status["has_smart"], backend == "cardwire")

    def test_gpu_state_optimized_on_firmware_still_requires_eco(self):
        for capable in (False, True):
            with self.subTest(capable=capable), patch.object(gpu, "eco_capable", return_value=capable):
                status = gpu.state()
                self.assertIs(status["has_eco"], capable)
                self.assertIs(status["has_optimized"], capable)

    def test_gpu_state_does_not_probe_cardwire_on_unsupported_device(self):
        self.patch(gpu, "supported", return_value=False)
        available = self.patch(gpu_cardwire, "available")
        self.assertFalse(gpu.state()["cardwire_available"])
        available.assert_not_called()

    def test_gpu_state_eco_uses_no_sysfs_runtime_probe(self):
        gpu_engine.set_config_backend("cardwire")
        gpu_engine.get().request("eco")
        probe = self.patch(gpu, "dgpu_runtime_status")
        self.assertIsNone(gpu.state()["dgpu_runtime"])
        probe.assert_not_called()

    def test_gpu_temperature_eco_never_runs_nvidia_smi(self):
        d = self.make_daemon("cardwire", "eco")
        self.assertIsNone(d.gpu_temp({"engine": {"policy": "eco", "runtime_status": "active"}}))
        self.assertFalse(self.bus.calls)

    def test_gpu_temperature_amd_never_runs_nvidia_smi(self):
        d = self.make_daemon("cardwire")
        self.assertIsNone(d.gpu_temp({"engine": {"policy": "standard", "runtime_status": "active",
                                                "device": {"vendor": "amd"}}}))
        self.assertFalse(self.bus.calls)

    def test_cli_sends_cardwire_backend(self):
        with patch.object(client, "call", return_value={"backend": "cardwire"}) as call, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(client.main(["gpu-backend", "cardwire"]), 0)
        call.assert_called_once_with("set_gpu_backend", backend="cardwire", timeout=90)
        self.assertIn("gpu-backend firmware|cardwire", client.USAGE)

    def known_devices(self, head=False, vendor="Nvidia"):
        signature = "(ssuubussa{sv})" if head else "(ssuubbbbssbs)"
        def fields(pci, default, discrete, card, render):
            if head:
                return [["GPU", pci, render, card, default, 1 if discrete else 0,
                         vendor, "driver", {"nvidia_minor": {"type": "u", "data": 2}}]]
            return [["GPU", pci, render, card, default, discrete, False, True,
                     vendor, "driver", vendor == "Nvidia", "2"]]
        self.bus.devices = {GPU0: fields("0000:06:00.0", True, False, 0, 128),
                            GPU1: fields(PCI, False, True, 1, 129)}
        self.bus.signatures = {GPU0: signature, GPU1: signature}

    def live_v0123_devices(self):
        # Verbatim busctl --system --json=short GetDevice replies from cardwire 0.12.3
        # (ROG Strix G713PV, 29 Nov 2026): no outer parentheses, members as a flat list.
        replies = {
            GPU0: '{"type":"ssuubbbbssbs","data":["AMD Radeon 610M","0000:08:00.0",128,1,'
                  'true,false,false,true,"AMD","amdgpu",false,"none"]}',
            GPU1: '{"type":"ssuubbbbssbs","data":["NVIDIA GeForce RTX 4060 Laptop GPU",'
                  '"0000:01:00.0",129,0,false,true,false,true,"Nvidia","nvidia",true,"0"]}',
        }
        for path, text in replies.items():
            reply = json.loads(text)
            self.bus.devices[path] = reply["data"]
            self.bus.signatures[path] = reply["type"]

    def test_live_v0123_reply_identifies_dgpu_without_sysfs(self):
        self.live_v0123_devices()
        self.bus.mode = 0
        with patch.object(hw, "read", side_effect=AssertionError("No sysfs identity probe")):
            status = self.client.request("status")
        self.assertEqual(status["device"], {"vendor": "nvidia", "pci": PCI})
        self.assertEqual(self.client.gpu_path, GPU1)
        self.assertEqual(self.client.cards, ["card0"])
        self.assertEqual(self.client.nodes, ["/dev/dri/card0", "/dev/dri/renderD129",
                                             "/dev/nvidia0", "/dev/nvidiactl"])

    def test_live_v0123_reply_allows_eco_from_smart_with_hidden_pci(self):
        self.live_v0123_devices()
        self.bus.mode = 3
        self.put("/sys/class/drm/card0-HDMI-A-1/status", "disconnected")
        with patch.object(gpu, "nvidia_pci_devices", side_effect=AssertionError("No sysfs fallback")):
            status = self.client.request("eco")
        self.assertEqual(status["policy"], "eco")
        self.assertEqual([w[-1] for w in self.bus.writes()], ["1", "0"])

    def test_v0123_device_identity_works_with_hidden_sysfs_in_integrated(self):
        self.known_devices()
        self.bus.mode = 0
        with patch.object(hw, "read", side_effect=AssertionError("No sysfs identity probe")):
            status = self.client.request("status")
        self.assertEqual(status["device"], {"vendor": "nvidia", "pci": PCI})
        self.assertEqual(self.client.cards, ["card1"])
        self.assertEqual(self.client.nodes, ["/dev/dri/card1", "/dev/dri/renderD129",
                                             "/dev/nvidia2", "/dev/nvidiactl"])
        self.assertEqual(self.client.gpu_path, GPU1)

    def test_head_device_identity_works_with_hidden_sysfs_in_integrated(self):
        self.known_devices(head=True)
        self.bus.mode = 0
        with patch.object(hw, "read", side_effect=AssertionError("No sysfs identity probe")):
            self.assertEqual(self.client.request("status")["device"]["pci"], PCI)
        self.assertEqual(self.client.nodes[-2:], ["/dev/nvidia2", "/dev/nvidiactl"])

    def test_two_discrete_devices_are_rejected(self):
        self.known_devices()
        self.bus.devices[GPU0][0][4:6] = [False, True]
        with self.assertRaisesRegex(OSError, "Could not identify the dGPU"):
            self.client.request("status")

    def test_no_discrete_device_is_rejected_even_if_sysfs_has_nvidia(self):
        self.known_devices(head=True)
        self.bus.devices[GPU1][0][5] = 0
        with self.assertRaisesRegex(OSError, "Could not identify the dGPU"):
            self.client.request("status")

    def test_default_discrete_gpu_is_not_selected(self):
        self.known_devices()
        self.bus.devices[GPU1][0][4] = True
        with self.assertRaisesRegex(OSError, "Could not identify the dGPU"):
            self.client.request("status")

    def test_unknown_signature_falls_back_to_sysfs(self):
        self.assertEqual(self.client.request("status")["device"]["pci"], PCI)
        self.assertEqual(self.client.nodes, ["/dev/dri/card1", "/dev/dri/renderD129"])

    def test_unknown_signature_with_hidden_sysfs_is_an_identity_error(self):
        with patch.object(gpu, "nvidia_pci_devices", return_value=[]), \
                patch.object(gpu, "amd_offload_present", return_value=False):
            with self.assertRaisesRegex(OSError, "Could not identify the dGPU"):
                self.client.request("status")

    def test_getdevice_error_on_one_object_does_not_hide_valid_discrete(self):
        self.known_devices()
        self.bus.device_failures.add(GPU0)
        self.assertEqual(self.client.request("status")["device"]["pci"], PCI)
        self.assertEqual(self.client.gpu_path, GPU1)
        self.assertEqual(self.bus.count("GetDevice"), 2)

    def test_known_identity_cache_is_replaced_after_object_failure(self):
        self.known_devices(head=True)
        self.client.request("status")
        self.bus.devices[GPU0], self.bus.devices[GPU1] = self.bus.devices[GPU1], self.bus.devices[GPU0]
        self.bus.devices[GPU0][0][1:4] = ["0000:02:00.0", 130, 2]
        self.bus.power_failures[GPU1] = 1
        status = self.client.request("status")
        self.assertEqual(self.client.device["pci"], "0000:02:00.0")
        self.assertEqual(status["device"]["pci"], "0000:02:00.0")
        self.assertEqual(self.client.cards, ["card2"])
        self.assertEqual(self.bus.count("GetManagedObjects"), 2)

    def test_head_amd_vendor_and_device_nodes(self):
        self.known_devices(head=True, vendor="AMD")
        self.assertEqual(self.client.request("status")["device"]["vendor"], "amd")
        self.assertEqual(self.client.nodes, ["/dev/dri/card1", "/dev/dri/renderD129"])

    def test_vendor_can_fall_back_to_pci_vendor(self):
        self.known_devices(vendor="Unknown Vendor")
        self.assertEqual(self.client.request("status")["device"]["vendor"], "nvidia")

    def test_cardwire_stopped_to_firmware_does_not_write_mode(self):
        d = self.make_daemon("cardwire", "eco")
        self.bus.mode, self.bus.active = 0, False
        d.set_gpu_backend("firmware")
        self.assertEqual(d.cfg["gpu_backend"], "firmware")
        self.assertFalse(self.bus.writes())

    def test_cardwire_without_bus_owner_is_already_released(self):
        self.bus.owner = False
        self.client.close(strict=True)
        self.assertFalse(self.bus.writes())
        self.assertEqual(self.bus.count(gpu_cardwire.SERVICE), 1)

    def test_reset_stopped_cardwire_does_not_write_mode(self):
        d = self.make_daemon("cardwire")
        gpu_engine.get()
        self.bus.active = False
        gpu_engine.reset()
        self.assertIsNone(gpu_engine._instance)
        self.assertFalse(self.bus.writes())

    def test_shutdown_close_preserves_integrated_policy(self):
        self.bus.mode = 0
        self.client.close()
        self.assertEqual(self.bus.mode, 0)
        self.assertFalse(self.bus.calls)

    def test_cardwire_has_no_atexit_release(self):
        gpu_engine.set_config_backend("cardwire")
        with patch("atexit.register") as register:
            gpu_engine.get()
        register.assert_not_called()

    def test_main_finally_preserves_cardwire_mode(self):
        self.bus.mode = 0
        gpu_engine._instance = self.client
        d = Mock(last_profile="balanced", last_ac=True)
        with patch.object(daemon, "wait_for_hardware", return_value=True), \
                patch.object(daemon, "Daemon", return_value=d), \
                patch.object(daemon.signal, "signal"), patch.object(daemon.os, "unlink"), \
                patch.object(daemon, "Server", side_effect=OSError("stop before serving")):
            with self.assertRaisesRegex(OSError, "stop before serving"):
                daemon.main()
        d.shutdown.assert_called_once()
        self.assertEqual(self.bus.mode, 0)
        self.assertFalse(self.bus.writes())

    def tick_ready(self, d):
        d.last_ac, d.last_profile = True, "balanced"
        d.ticks, d.source_mode_pending, d.aura_follow_error = 0, False, ""
        self.patch(hw, "ac_online", return_value=True)
        self.patch(hw, "get_profile", return_value="balanced")
        for name in ("maintain_cpu_temp", "track_temp", "follow_aura"):
            self.patch(d, name)

    def test_startup_failure_retries_on_tick_and_stops_after_success(self):
        d = self.make_daemon("cardwire", "eco")
        self.tick_ready(d)
        self.patch(d, "apply_extras")
        self.patch(d, "switch_source_mode")
        now = self.patch(daemon.time, "monotonic", return_value=0)
        notice = self.patch(d, "set_notice", wraps=d.set_notice)
        self.bus.error = "org.freedesktop.DBus.Error.ServiceUnknown: starting"
        d.reapply(at_boot=True)
        self.assertIsNotNone(d.gpu_retry)
        calls = len(self.bus.calls)
        now.return_value = 4
        d.tick()
        self.assertEqual(len(self.bus.calls), calls)
        now.return_value = 5
        d.tick()
        self.assertEqual(notice.call_count, 1)
        self.bus.error = None
        now.return_value = 30
        d.tick()
        self.assertEqual(self.bus.mode, 0)
        self.assertIsNone(d.gpu_retry)
        writes = len(self.bus.writes())
        now.return_value = 40
        d.tick()
        self.assertEqual(len(self.bus.writes()), writes)
        self.assertEqual(notice.call_count, 1)

    def test_retry_deadline_expires_without_another_apply(self):
        d = self.make_daemon("cardwire", "eco")
        self.tick_ready(d)
        now = self.patch(daemon.time, "monotonic", return_value=0)
        self.bus.error = "not ready"
        d.apply_gpu_target("eco")
        calls = len(self.bus.calls)
        now.return_value = 120
        d.tick()
        now.return_value = 130
        d.tick()
        self.assertIsNone(d.gpu_retry)
        self.assertEqual(len(self.bus.calls), calls)

    def test_resume_standard_failure_is_scheduled_for_retry(self):
        d = self.make_daemon("cardwire", "standard")
        self.patch(d, "apply_extras")
        self.patch(d, "switch_source_mode")
        self.patch(hw, "ac_online", return_value=True)
        self.bus.error = "not ready"
        d.reapply(at_boot=False)
        self.assertEqual(d.gpu_retry["target"], "standard")

    def test_failed_write_schedules_retry_without_repeating_notice(self):
        d = self.make_daemon("cardwire", "eco")
        self.tick_ready(d)
        now = self.patch(daemon.time, "monotonic", return_value=0)
        notice = self.patch(d, "set_notice", wraps=d.set_notice)
        self.bus.ignore_write = True
        d.apply_gpu_target("eco")
        now.return_value = 5
        d.tick()
        self.assertEqual(notice.call_count, 1)
        self.assertEqual(d.gpu_retry["until"], 120)
        self.bus.ignore_write = False
        now.return_value = 10
        d.tick()
        self.assertIsNone(d.gpu_retry)
        self.assertEqual(self.bus.mode, 0)

    def test_explicit_request_cancels_automatic_retry(self):
        d = self.make_daemon("cardwire", "eco")
        self.bus.error = "not ready"
        d.apply_gpu_target("eco")
        self.assertIsNotNone(d.gpu_retry)
        self.bus.error = None
        d.apply_gpu_target("standard", explicit=True)
        self.assertIsNone(d.gpu_retry)
        self.assertEqual(self.bus.mode, 1)

    def test_backend_change_cancels_automatic_retry(self):
        d = self.make_daemon("cardwire", "eco")
        self.bus.error = "not ready"
        d.apply_gpu_target("eco")
        self.bus.active = False
        d.set_gpu_backend("firmware")
        self.assertIsNone(d.gpu_retry)

    def test_optimized_entering_cardwire_on_battery_with_monitor_applies_standard(self):
        d = self.make_daemon("firmware", "optimized")
        self.patch(hw, "ac_online", return_value=False)
        self.put("/sys/class/drm/card1-HDMI-A-1/status", "connected")
        with patch.object(gpu_cardwire.Client, "_check_outputs") as check:
            self.assertEqual(d.set_gpu_backend("cardwire"), {"backend": "cardwire"})
        check.assert_not_called()
        self.assertEqual(d.cfg["gpu_backend"], "cardwire")
        self.assertEqual(d.cfg["gpu_target"], "standard")
        self.assertEqual(config.Config(d.cfg.path)["gpu_target"], "standard")
        self.assertEqual(self.bus.mode, 1)
        self.assertEqual([w[-1] for w in self.bus.writes()], ["1"])

    def test_cardwire_readability_preflight_preserves_firmware(self):
        d = self.make_daemon("firmware")
        self.patch(gpu_cardwire, "available", return_value=True)
        self.bus.error = "not readable"
        with patch.object(gpu_engine, "reset") as reset:
            with self.assertRaises(OSError):
                d.set_gpu_backend("cardwire")
        reset.assert_not_called()
        self.assertEqual(d.cfg["gpu_backend"], "firmware")
        self.assertFalse(self.bus.writes())

    def test_smart_selection_succeeds_first_time(self):
        d = self.make_daemon(target="eco")
        self.bus.mode = 3
        d.set_gpu_backend("cardwire")
        self.assertEqual(self.bus.mode, 0)
        self.assertEqual([args[-1] for args in self.bus.writes()], ["1", "0"])

    def test_manual_selection_succeeds_first_time(self):
        d = self.make_daemon("firmware", "standard")
        self.bus.mode = 2
        with patch.object(gpu_engine, "reset"):
            d.set_gpu_backend("cardwire")
        self.assertEqual(self.bus.mode, 1)
        self.assertEqual([args[-1] for args in self.bus.writes()], ["1"])

    def test_rejected_smart_selection_never_changes_saved_mode(self):
        d = self.make_daemon(target="eco")
        self.bus.mode = 3
        self.put("/sys/class/drm/card1-HDMI-A-1/status", "connected")
        with self.assertRaisesRegex(OSError, "A display is connected"):
            d.set_gpu_backend("cardwire")
        self.assertEqual(self.bus.mode, 3)
        self.assertEqual([args[-1] for args in self.bus.writes()], ["1", "3"])

    def test_rejection_after_switch_without_mode_write_does_not_release_cardwire(self):
        d = self.make_daemon(target="standard")
        self.bus.mode = 3
        def reject(*args, **kwargs):
            gpu_engine.get()
            raise OSError("policy refused")
        with patch.object(d, "apply_gpu_target", side_effect=reject):
            with self.assertRaisesRegex(OSError, "policy refused"):
                d.set_gpu_backend("cardwire")
        self.assertEqual(gpu_engine.backend(), "firmware")
        self.assertEqual(self.bus.mode, 3)
        self.assertFalse(self.bus.writes())

    def test_failed_release_before_switch_does_not_reapply_old_policy(self):
        d = self.make_daemon("cardwire", "eco")
        self.bus.mode, self.bus.ignore_write = 0, True
        apply = self.patch(d, "apply_gpu_target")
        with self.assertRaisesRegex(OSError, "did not apply"):
            d.set_gpu_backend("firmware")
        apply.assert_not_called()
        self.assertEqual([args[-1] for args in self.bus.writes()], ["1"])
        self.assertEqual(gpu_engine.backend(), "cardwire")

    def test_connector_status_missing_is_rejected(self):
        os.remove(hw.p("/sys/class/drm/card1-HDMI-A-1/status"))
        with self.assertRaisesRegex(OSError, "Cannot read connector status"):
            self.client.request("eco")
        self.assertFalse(self.bus.writes())

    def test_no_connectors_is_rejected(self):
        # G3 permits an empty connector list in Hybrid; hidden lists are tested separately.
        self.client._device_info()
        with patch.object(gpu_cardwire.glob, "glob", return_value=[]):
            self.assertEqual(self.client.request("eco")["policy"], "eco")
        self.assertEqual(self.client.connectors, [])

    def test_empty_card_list_is_rejected(self):
        self.client._device_info()
        self.client.cards = []
        with self.assertRaisesRegex(OSError, "Cannot read connector status"):
            self.client.request("eco")
        self.assertFalse(self.bus.writes())

    def test_connector_names_cached_in_hybrid_still_require_readable_status(self):
        self.known_devices()
        self.client.request("status")
        self.assertEqual(self.client.connectors, ["/sys/class/drm/card1-HDMI-A-1/status"])
        os.remove(hw.p("/sys/class/drm/card1-HDMI-A-1/status"))
        with self.assertRaisesRegex(OSError, "Cannot read connector status"):
            self.client.request("eco")
        self.assertFalse(self.bus.writes())

    def test_integrated_skips_connector_check(self):
        self.known_devices()
        self.bus.mode = 0
        with patch.object(self.client, "_check_outputs", side_effect=AssertionError("Already Eco")):
            self.assertEqual(self.client.request("eco")["policy"], "eco")

    def test_status_timeout_is_cached_for_thirty_seconds(self):
        now = self.patch(gpu_cardwire.time, "monotonic", return_value=0)
        self.run.side_effect = subprocess.TimeoutExpired(["busctl"], 3)
        with self.assertRaises(OSError) as first:
            self.client.request("status")
        self.assertEqual(self.run.call_count, 1)
        now.return_value = 29
        with self.assertRaises(OSError) as second:
            self.client.request("status")
        self.assertIs(first.exception, second.exception)
        self.assertFalse(gpu_cardwire.available())
        self.assertEqual(self.run.call_count, 1)
        now.return_value = 30
        self.run.side_effect = self.bus.run
        self.assertEqual(self.client.request("status")["policy"], "standard")
        self.assertGreater(self.run.call_count, 1)

    def test_explicit_eco_bypasses_status_error_cooldown(self):
        self.patch(gpu_cardwire.time, "monotonic", return_value=0)
        self.bus.error = "temporary failure"
        with self.assertRaises(OSError):
            self.client.request("status")
        self.bus.error = None
        self.assertEqual(self.client.request("eco")["policy"], "eco")
        self.assertEqual(self.bus.mode, 0)

    def test_available_cache_expires_and_probes_again(self):
        now = self.patch(gpu_cardwire.time, "monotonic", return_value=0)
        self.assertTrue(gpu_cardwire.available())
        calls = len(self.bus.calls)
        now.return_value = 9
        self.bus.active = False
        self.assertTrue(gpu_cardwire.available())
        self.assertEqual(len(self.bus.calls), calls)
        now.return_value = 10
        self.assertFalse(gpu_cardwire.available())
        self.assertEqual(len(self.bus.calls), calls + 1)

    def test_pci_vendor_in_getdevice_does_not_require_sysfs(self):
        self.known_devices(head=True, vendor="0x1002")
        self.bus.mode = 0
        with patch.object(hw, "read", side_effect=AssertionError("PCI vendor is already known")):
            self.assertEqual(self.client.request("status")["device"]["vendor"], "amd")

    def test_unknown_signature_multiple_sysfs_dgpus_are_rejected(self):
        extra = "/sys/bus/pci/devices/0000:02:00.0"
        self.put(extra + "/vendor", "0x10de")
        self.put(extra + "/class", "0x030000")
        with self.assertRaisesRegex(OSError, "Could not identify the dGPU"):
            self.client.request("status")

    def test_getdevice_card_number_selects_connector_check(self):
        self.known_devices(head=True)
        self.bus.devices[GPU1][0][3] = 7
        self.put("/sys/class/drm/card7-DP-1/status", "connected")
        with self.assertRaisesRegex(OSError, "A display is connected"):
            self.client.request("eco")
        self.assertEqual(self.client.cards, ["card7"])
        self.assertFalse(self.bus.writes())

    def test_unowned_cardwire_to_firmware_does_not_write_mode(self):
        d = self.make_daemon("cardwire", "eco")
        self.bus.owner = False
        d.set_gpu_backend("firmware")
        self.assertEqual(d.cfg["gpu_backend"], "firmware")
        self.assertFalse(self.bus.writes())

    @contextlib.contextmanager
    def hidden_connectors(self):
        self.known_devices()
        original = gpu_cardwire.glob.glob
        def visible(pattern):
            if pattern.endswith('/card1-*') and self.bus.mode != 1:
                return []
            return original(pattern)
        with patch.object(gpu_cardwire.glob, 'glob', side_effect=visible):
            yield

    def test_smart_eco_reveals_connectors_before_checking(self):
        self.bus.mode = 3
        with self.hidden_connectors():
            self.assertEqual(self.client.request('eco')['policy'], 'eco')
        self.assertEqual([args[-1] for args in self.bus.writes()], ['1', '0'])
        self.assertEqual(self.client.connectors, ['/sys/class/drm/card1-HDMI-A-1/status'])

    def test_manual_eco_reveals_connectors_before_checking(self):
        self.bus.mode = 2
        with self.hidden_connectors():
            self.assertEqual(self.client.request('eco')['policy'], 'eco')
        self.assertEqual([args[-1] for args in self.bus.writes()], ['1', '0'])

    def test_smart_eco_connector_rejection_restores_smart(self):
        self.bus.mode = 3
        self.put('/sys/class/drm/card1-HDMI-A-1/status', 'connected')
        with self.hidden_connectors(), self.assertRaisesRegex(OSError, 'A display is connected'):
            self.client.request('eco')
        self.assertEqual(self.bus.mode, 3)
        self.assertEqual([args[-1] for args in self.bus.writes()], ['1', '3'])

    def test_manual_eco_unreadable_connector_restores_manual(self):
        self.bus.mode = 2
        os.remove(hw.p('/sys/class/drm/card1-HDMI-A-1/status'))
        with self.hidden_connectors(), self.assertRaisesRegex(OSError, 'Cannot read connector status'):
            self.client.request('eco')
        self.assertEqual(self.bus.mode, 2)
        self.assertEqual([args[-1] for args in self.bus.writes()], ['1', '2'])

    def test_smart_selection_optimized_on_battery_converts_to_standard(self):
        d = self.make_daemon(target='optimized')
        self.bus.mode = 3
        self.patch(hw, 'ac_online', return_value=False)
        with self.hidden_connectors():
            d.set_gpu_backend('cardwire')
        self.assertEqual(self.bus.mode, 1)
        self.assertEqual([args[-1] for args in self.bus.writes()], ['1'])
        self.assertEqual(d.cfg['gpu_target'], 'standard')
        self.assertEqual(config.Config(d.cfg.path)['gpu_target'], 'standard')

    def test_manual_selection_eco_reveals_outputs(self):
        d = self.make_daemon(target='eco')
        self.bus.mode = 2
        with self.hidden_connectors():
            d.set_gpu_backend('cardwire')
        self.assertEqual(self.bus.mode, 0)
        self.assertEqual([args[-1] for args in self.bus.writes()], ['1', '0'])

    def test_firmware_battery_optimized_entering_cardwire_applies_standard_without_outputs_check(self):
        d = self.make_daemon('firmware', 'optimized')
        self.known_devices()
        self.patch(hw, 'ac_online', return_value=False)
        with patch.object(gpu_cardwire.Client, '_check_outputs') as check:
            self.assertEqual(d.set_gpu_backend('cardwire'), {'backend': 'cardwire'})
        check.assert_not_called()
        self.assertEqual(d.cfg['gpu_target'], 'standard')
        self.assertEqual(config.Config(d.cfg.path)['gpu_target'], 'standard')
        self.assertEqual(self.bus.mode, 1)
        self.assertEqual([w[-1] for w in self.bus.writes()], ['1'])

    def test_no_connectors_hidden_is_not_cached_as_no_outputs(self):
        self.bus.mode = 3
        with self.hidden_connectors():
            self.client._device_info()
            with self.assertRaisesRegex(OSError, 'Cannot read connector status'):
                self.client._check_outputs(3)
        self.assertIsNone(self.client.connectors)
        self.assertFalse(self.bus.writes())

    def test_empty_connector_cache_survives_integrated_mode(self):
        self.known_devices()
        with patch.object(gpu_cardwire.glob, 'glob', return_value=[]):
            self.client.request('status')
        self.assertEqual(self.client.connectors, [])
        with patch.object(gpu_cardwire.glob, 'glob', wraps=gpu_cardwire.glob.glob) as scan:
            self.client.request('eco')
            scan.assert_called_once_with(hw.p('/sys/class/drm/card1-*'))
            self.client.request('status')
            scan.assert_called_once()
        self.assertEqual(self.bus.mode, 0)
        self.assertEqual(self.client.connectors, ['/sys/class/drm/card1-HDMI-A-1/status'])

    def test_unknown_connector_status_refuses_eco(self):
        self.put('/sys/class/drm/card1-HDMI-A-1/status', 'unknown')
        with self.assertRaisesRegex(OSError, 'Cannot read connector status'):
            self.client.request('eco')
        self.assertFalse(self.bus.writes())

    def test_retry_applies_by_ten_seconds_after_service_ready_at_six(self):
        d = self.make_daemon('cardwire', 'eco')
        self.tick_ready(d)
        now = self.patch(daemon.time, 'monotonic', return_value=0)
        self.bus.error = 'not ready'
        d.apply_gpu_target('eco')
        self.assertEqual(gpu_cardwire._read_failure[0], 0)
        probes = []
        for tick in range(1, 11):
            now.return_value = tick
            if tick == 6:
                self.bus.error = None
            before = len(self.bus.calls)
            d.tick()
            if len(self.bus.calls) > before:
                probes.append(tick)
        self.assertEqual(probes, [5, 10])
        self.assertEqual(self.bus.mode, 0)
        self.assertIsNone(d.gpu_retry)

    def test_retry_updates_changed_notice_but_suppresses_same_text(self):
        d = self.make_daemon('cardwire', 'eco')
        self.tick_ready(d)
        now = self.patch(daemon.time, 'monotonic', return_value=0)
        notice = self.patch(d, 'set_notice', wraps=d.set_notice)
        self.bus.error = 'first error'
        d.apply_gpu_target('eco')
        now.return_value = 5
        d.tick()
        self.assertEqual(notice.call_count, 1)
        self.bus.error = 'different error'
        now.return_value = 10
        d.tick()
        self.assertEqual(notice.call_count, 2)
        self.assertIn('different error', d.notice)
        now.return_value = 15
        d.tick()
        self.assertEqual(notice.call_count, 2)

    def test_selection_bypasses_negative_available_cache(self):
        d = self.make_daemon()
        self.bus.active = False
        self.assertFalse(gpu_cardwire.available())
        before = len(self.bus.calls)
        self.bus.active = True
        d.set_gpu_backend('cardwire')
        self.assertEqual(self.bus.calls[before][0], ['systemctl', 'is-active', '--quiet', 'cardwired.service'])
        self.assertEqual(self.bus.calls[before + 1][0][3], 'get-property')
        self.assertEqual(d.cfg['gpu_backend'], 'cardwire')

    def test_selection_bypasses_status_error_cooldown(self):
        d = self.make_daemon()
        self.bus.error = 'not ready'
        with self.assertRaises(OSError):
            self.client.request('status')
        self.bus.error = None
        d.set_gpu_backend('cardwire')
        self.assertEqual(d.cfg['gpu_backend'], 'cardwire')
        self.assertIsNone(gpu_cardwire._cached_error())

    def test_selection_rechecks_cached_available_service(self):
        d = self.make_daemon()
        self.assertTrue(gpu_cardwire.available())
        self.bus.active = False
        before = len(self.bus.calls)
        with self.assertRaisesRegex(ValueError, 'cardwire is not running'):
            d.set_gpu_backend('cardwire')
        self.assertEqual(len(self.bus.calls), before + 1)
        self.assertEqual(d.cfg['gpu_backend'], 'firmware')
        self.assertFalse(self.bus.writes())

    def test_missing_unit_files_cost_no_subprocess_for_available_or_state(self):
        self.patch(gpu_cardwire, 'installed', new=INSTALLED)
        self.patch(gpu_cardwire.os.path, 'exists', return_value=False)
        self.run.side_effect = AssertionError('No subprocess for absent cardwire')
        for backend in ('firmware', 'cardwire'):
            gpu_engine.set_config_backend(backend)
            self.assertFalse(gpu_cardwire.available())
            self.assertFalse(gpu_cardwire.available(fresh=True))
            self.assertFalse(gpu.state()['cardwire_available'])
        self.run.assert_not_called()

    def test_installed_checks_all_supported_unit_directories(self):
        for path in ('/usr/lib/systemd/system/cardwired.service', '/etc/systemd/system/cardwired.service',
                     '/lib/systemd/system/cardwired.service', None):
            with patch.object(gpu_cardwire.os.path, 'exists', side_effect=lambda p: p == path) as exists:
                self.assertEqual(INSTALLED(), path is not None)
                self.assertLessEqual(exists.call_count, 3)
        self.assertFalse(self.bus.calls)

    def test_stopped_enabled_integrated_close_refuses_without_writing(self):
        self.bus.active, self.bus.unit_file_state = False, 'enabled'
        self.put('/var/lib/cardwire/mode.json', json.dumps({'mode': 'integrated'}))
        with self.assertRaisesRegex(OSError, 'cardwire will block the dGPU again at its next start'):
            self.client.close(strict=True)
        self.assertFalse(self.bus.writes())
        self.assertEqual(sum(args[1] == 'show' for args, _ in self.bus.calls), 1)

    def test_stopped_enabled_smart_preflight_preserves_backend(self):
        d = self.make_daemon('cardwire', 'eco')
        self.bus.active, self.bus.unit_file_state = False, 'enabled'
        self.put('/var/lib/cardwire/mode.json', json.dumps({'mode': 'smart'}))
        reset = self.patch(gpu_engine, 'reset')
        for backend in ('firmware',):
            with self.assertRaisesRegex(OSError, 'cardwire will block the dGPU again'):
                d.set_gpu_backend(backend)
            self.assertEqual(d.cfg['gpu_backend'], 'cardwire')
        reset.assert_not_called()
        self.assertFalse(self.bus.writes())

    def test_stopped_enabled_hybrid_and_manual_are_released(self):
        self.bus.active, self.bus.unit_file_state = False, 'enabled'
        for mode in ('hybrid', 'manual'):
            self.put('/var/lib/cardwire/mode.json', json.dumps({'mode': mode}))
            self.client.close(strict=True)
        self.assertFalse(self.bus.writes())

    def test_stopped_enabled_without_mode_file_is_released(self):
        self.bus.active, self.bus.unit_file_state = False, 'enabled'
        self.client.close(strict=True)
        self.assertFalse(self.bus.writes())
        self.assertTrue(any(args[1] == 'show' for args, _ in self.bus.calls))

    def test_stopped_unenabled_blocking_modes_are_released(self):
        self.bus.active = False
        for state in ('disabled', 'static', ''):
            self.bus.unit_file_state = state
            for mode in ('integrated', 'smart'):
                self.put('/var/lib/cardwire/mode.json', json.dumps({'mode': mode}))
                self.client.close(strict=True)
        self.assertFalse(self.bus.writes())

    def test_starting_and_reloading_close_are_not_released(self):
        self.bus.active = False
        for state in ('activating', 'reloading'):
            self.bus.active_state = state
            with self.assertRaisesRegex(OSError, 'cardwired is starting; try again in a few seconds'):
                self.client.close(strict=True)
        self.assertFalse(self.bus.writes())

    def test_auto_restart_preflight_is_not_released(self):
        d = self.make_daemon('cardwire')
        self.bus.active, self.bus.sub_state = False, 'auto-restart'
        with self.assertRaisesRegex(OSError, 'cardwired is starting; try again in a few seconds'):
            d.set_gpu_backend('firmware')
        self.assertEqual(d.cfg['gpu_backend'], 'cardwire')
        self.assertFalse(self.bus.writes())

    def test_users_scan_is_cached_for_five_seconds(self):
        now = self.patch(gpu_cardwire.time, 'monotonic', return_value=0)
        proc = self.patch(gpu, '_proc_pids', return_value={'42'})
        self.patch(gpu, '_comm', return_value='game')
        self.assertEqual(self.client.request('status')['users'], ['game(42)'])
        proc.assert_called_once_with(self.client.nodes, budget=1.5)
        proc.return_value = set()
        now.return_value = 4.99
        self.assertEqual(self.client.request('status')['users'], ['game(42)'])
        self.assertEqual(proc.call_count, 1)
        now.return_value = 5
        self.assertEqual(self.client.request('status')['users'], [])
        self.assertEqual(proc.call_count, 2)

    def test_users_scan_stops_inside_large_fd_directory_at_budget(self):
        clock = [0.0]
        self.patch(gpu.time, 'monotonic', side_effect=lambda: clock[0])
        self.patch(gpu, 'PROC', '/fake-proc')
        def entries(path):
            return ['1', '2', '3'] if path == '/fake-proc' else ['0', '1', '2', '3']
        self.patch(gpu.os, 'listdir', side_effect=entries)
        def link(path):
            clock[0] += 0.5
            return '/dev/dri/card1' if path == '/fake-proc/1/fd/0' else '/unrelated'
        readlink = self.patch(gpu.os, 'readlink', side_effect=link)
        self.assertEqual(PROC_PIDS(['/dev/dri/card1'], budget=1.5), {'1'})
        self.assertEqual(clock[0], 1.5)
        self.assertEqual([c.args[0] for c in readlink.call_args_list],
                         ['/fake-proc/1/fd/0', '/fake-proc/2/fd/0', '/fake-proc/2/fd/1'])

    def test_users_scan_stops_before_next_process_at_budget(self):
        self.patch(gpu.time, 'monotonic', side_effect=[0, 0, 0, 1.5])
        self.patch(gpu, 'PROC', '/fake-proc')
        listing = self.patch(gpu.os, 'listdir', side_effect=[['1', '2'], ['0']])
        self.patch(gpu.os, 'readlink', return_value='/dev/dri/card1')
        self.assertEqual(PROC_PIDS(['/dev/dri/card1'], budget=1.5), {'1'})
        self.assertEqual(listing.call_count, 2)

    def assert_invalid_saved_modes_released(self, state):
        self.bus.active, self.bus.unit_file_state = False, state
        for content in ('', '[]', '{"mode": "hyb', 'null', '17',
                        '{"mode": "unknown"}', '{"mode": []}'):
            with self.subTest(content=content):
                self.put('/var/lib/cardwire/mode.json', content)
                self.assertFalse(gpu_cardwire.release_required())
                self.client.close(strict=True)
        self.assertFalse(self.bus.writes())

    def test_enabled_invalid_saved_modes_default_to_hybrid(self):
        self.assert_invalid_saved_modes_released('enabled')

    def test_disabled_invalid_saved_modes_are_released(self):
        self.assert_invalid_saved_modes_released('disabled')

    def test_missing_unit_invalid_saved_modes_are_released(self):
        self.assert_invalid_saved_modes_released('')

    def test_unenabled_release_never_opens_saved_mode_file(self):
        self.bus.active = False
        for state in ('disabled', 'static', ''):
            self.bus.unit_file_state = state
            with self.subTest(state=state), patch('builtins.open', side_effect=AssertionError('Do not read mode.json')):
                self.assertFalse(gpu_cardwire.release_required())
                self.client.close(strict=True)

    def test_invalid_saved_mode_allows_backend_exit(self):
        d = self.make_daemon('cardwire')
        self.bus.active, self.bus.unit_file_state = False, 'enabled'
        self.put('/var/lib/cardwire/mode.json', '[]')
        d.set_gpu_backend('firmware')
        self.assertEqual(d.cfg['gpu_backend'], 'firmware')
        self.assertFalse(self.bus.writes())

    def test_eco_rescans_connector_added_after_status(self):
        self.client.request('status')
        self.put('/sys/class/drm/card1-DP-2/status', 'connected')
        with self.assertRaisesRegex(OSError, 'A display is connected'):
            self.client.request('eco')
        self.assertIn('/sys/class/drm/card1-DP-2/status', self.client.connectors)
        self.assertFalse(self.bus.writes())

    def test_eco_rescans_connector_removed_after_status(self):
        self.put('/sys/class/drm/card1-DP-2/status', 'disconnected')
        self.client.request('status')
        os.remove(hw.p('/sys/class/drm/card1-DP-2/status'))
        os.rmdir(hw.p('/sys/class/drm/card1-DP-2'))
        self.assertEqual(self.client.request('eco')['policy'], 'eco')
        self.assertNotIn('/sys/class/drm/card1-DP-2/status', self.client.connectors)

    def test_status_mode_race_does_not_cache_hidden_empty_connectors(self):
        self.known_devices()
        def hidden(pattern):
            self.bus.mode = 0
            return []
        with patch.object(gpu_cardwire.glob, 'glob', side_effect=hidden):
            self.client.request('status')
        self.assertIsNone(self.client.connectors)
        self.bus.mode = 1
        self.put('/sys/class/drm/card1-HDMI-A-1/status', 'connected')
        with self.assertRaisesRegex(OSError, 'A display is connected'):
            self.client.request('eco')
        self.assertFalse(self.bus.writes())

    def test_eco_mode_race_refuses_hidden_empty_scan(self):
        self.known_devices()
        self.client.request('status')
        previous = list(self.client.connectors)
        def hidden(pattern):
            self.bus.mode = 3
            return []
        with patch.object(gpu_cardwire.glob, 'glob', side_effect=hidden):
            with self.assertRaisesRegex(OSError, 'Cannot read connector status'):
                self.client.request('eco')
        self.assertEqual(self.client.connectors, previous)
        self.assertFalse(self.bus.writes())

    def test_connector_removed_during_check_is_rescanned(self):
        read = hw.read
        def unplug(path):
            if path == '/sys/class/drm/card1-HDMI-A-1/status':
                os.remove(hw.p(path))
                os.rmdir(hw.p(os.path.dirname(path)))
                return None
            return read(path)
        with patch.object(hw, 'read', side_effect=unplug):
            self.assertEqual(self.client.request('eco')['policy'], 'eco')
        self.assertEqual(self.client.connectors, [])

    def test_retry_success_clears_its_failure_notice(self):
        d = self.make_daemon('cardwire', 'eco')
        self.tick_ready(d)
        now = self.patch(daemon.time, 'monotonic', return_value=0)
        self.bus.error = 'not ready'
        d.apply_gpu_target('eco')
        self.assertEqual(d.notice, d.gpu_retry['message'])
        self.bus.error = None
        now.return_value = 5
        d.tick()
        self.assertIsNone(d.gpu_retry)
        self.assertEqual(self.bus.mode, 0)
        self.assertEqual(d.notice, '')

    def test_retry_success_preserves_a_newer_notice(self):
        d = self.make_daemon('cardwire', 'standard')
        self.tick_ready(d)
        now = self.patch(daemon.time, 'monotonic', return_value=0)
        self.bus.error = 'not ready'
        d.apply_gpu_target('standard')
        d.set_notice('newer notice')
        self.bus.error = None
        now.return_value = 5
        d.tick()
        self.assertIsNone(d.gpu_retry)
        self.assertEqual(d.notice, 'newer notice')

    def test_retry_success_clears_changed_write_failure_notice(self):
        d = self.make_daemon('cardwire', 'eco')
        self.tick_ready(d)
        now = self.patch(daemon.time, 'monotonic', return_value=0)
        self.bus.ignore_write = True
        d.apply_gpu_target('eco')
        self.assertIn('Could not change the GPU mode:', d.notice)
        self.assertEqual(d.notice, d.gpu_retry['message'])
        self.bus.ignore_write = False
        now.return_value = 5
        d.tick()
        self.assertIsNone(d.gpu_retry)
        self.assertEqual(d.notice, '')

    def assert_eco_write_rollback(self, mode, failed_mode, timeout=False, written=False):
        self.bus.mode, self.client.mode_written = mode, written
        run = self.bus.run
        def fail(args, **kwargs):
            result = run(args, **kwargs)
            if args[3] == 'set-property' and args[-1] == str(failed_mode):
                if timeout:
                    raise subprocess.TimeoutExpired(args, 30)
                return subprocess.CompletedProcess(args, 1, '', 'org.freedesktop.DBus.Error.Failed: write failed')
            return result
        self.run.side_effect = fail
        message = 'cardwire did not answer in time' if timeout else 'write failed'
        with self.assertRaisesRegex(OSError, message):
            self.client.request('eco')
        self.assertEqual(self.bus.mode, mode)
        self.assertEqual([args[-1] for args in self.bus.writes()],
                         ['1', str(mode)] if failed_mode == 1 else ['1', '0', str(mode)])
        self.assertEqual(self.client.mode_written, written)

    def test_smart_failed_integrated_write_restores_smart(self):
        self.assert_eco_write_rollback(3, 0)

    def test_manual_integrated_timeout_restores_manual(self):
        self.assert_eco_write_rollback(2, 0, timeout=True)

    def test_failed_hybrid_write_after_apply_restores_smart(self):
        self.assert_eco_write_rollback(3, 1)

    def test_failed_hybrid_write_timeout_restores_manual(self):
        self.assert_eco_write_rollback(2, 1, timeout=True)

    def test_successful_rollback_preserves_previous_mode_written(self):
        self.assert_eco_write_rollback(3, 0, written=True)

    def test_hybrid_verification_failure_restores_manual(self):
        self.bus.mode = 2
        self.bus.ignore_write = True
        with self.assertRaisesRegex(OSError, 'cardwire did not apply the requested policy'):
            self.client.request('eco')
        self.assertEqual([args[-1] for args in self.bus.writes()], ['1', '2'])
        self.assertFalse(self.client.mode_written)

    def test_integrated_verification_failure_restores_smart(self):
        self.bus.mode = 3
        run = self.bus.run
        def ignore_integrated(args, **kwargs):
            self.bus.ignore_write = args[3] == 'set-property' and args[-1] == '0'
            return run(args, **kwargs)
        self.run.side_effect = ignore_integrated
        with self.assertRaisesRegex(OSError, 'cardwire did not apply the requested policy'):
            self.client.request('eco')
        self.assertEqual(self.bus.mode, 3)
        self.assertEqual([args[-1] for args in self.bus.writes()], ['1', '0', '3'])
        self.assertFalse(self.client.mode_written)

    def test_connector_refusal_survives_failed_smart_rollback(self):
        self.bus.mode = 3
        self.put('/sys/class/drm/card1-HDMI-A-1/status', 'connected')
        run = self.bus.run
        def fail_rollback(args, **kwargs):
            if args[3] == 'set-property' and args[-1] == '3':
                self.bus.calls.append((args, kwargs))
                return subprocess.CompletedProcess(args, 1, '', 'org.freedesktop.DBus.Error.Failed: restore failed')
            return run(args, **kwargs)
        self.run.side_effect = fail_rollback
        with self.assertRaisesRegex(OSError, 'A display is connected.*; rollback failed: .*restore failed'):
            self.client.request('eco')
        self.assertEqual(self.bus.mode, 1)
        self.assertTrue(self.client.mode_written)
        self.assertEqual([args[-1] for args in self.bus.writes()], ['1', '3'])

    def test_integrated_failure_survives_failed_manual_rollback(self):
        self.bus.mode = 2
        run = self.bus.run
        def fail(args, **kwargs):
            if args[3] == 'set-property' and args[-1] in ('0', '2'):
                self.bus.calls.append((args, kwargs))
                detail = 'primary failure' if args[-1] == '0' else 'secondary failure'
                return subprocess.CompletedProcess(args, 1, '', 'org.freedesktop.DBus.Error.Failed: ' + detail)
            return run(args, **kwargs)
        self.run.side_effect = fail
        with self.assertRaisesRegex(OSError, 'primary failure; rollback failed: .*secondary failure'):
            self.client.request('eco')
        self.assertEqual(self.bus.mode, 1)
        self.assertTrue(self.client.mode_written)

    def assert_busctl_exception_is_sanitized(self, exc, expected, command):
        self.run.side_effect = exc
        with contextlib.redirect_stderr(io.StringIO()) as log:
            with self.assertRaises(OSError) as raised:
                self.client.request(command)
        self.assertEqual(str(raised.exception), expected)
        self.assertNotIn('--system', str(raised.exception))
        self.assertNotIn(gpu_cardwire.SERVICE, str(raised.exception))
        self.assertIn(str(exc), log.getvalue())

    def test_read_timeout_hides_argv_and_logs_detail(self):
        args = ['busctl', '--system', '--json=short', 'get-property', gpu_cardwire.SERVICE]
        self.assert_busctl_exception_is_sanitized(subprocess.TimeoutExpired(args, 3),
                                                'cardwire did not answer in time', 'status')

    def test_write_timeout_hides_argv_and_logs_detail(self):
        args = ['busctl', '--system', 'set-property', gpu_cardwire.SERVICE]
        self.assert_busctl_exception_is_sanitized(subprocess.TimeoutExpired(args, 30),
                                                'cardwire did not answer in time', 'standard')

    def test_missing_busctl_hides_errno_and_logs_detail(self):
        self.assert_busctl_exception_is_sanitized(FileNotFoundError(2, 'No such file or directory', 'busctl'),
                                                'busctl not found', 'status')

    def test_other_subprocess_failure_hides_argv_and_logs_detail(self):
        exc = subprocess.CalledProcessError(1, ['busctl', '--system', gpu_cardwire.SERVICE])
        self.assert_busctl_exception_is_sanitized(exc, 'cardwire D-Bus request failed', 'status')

    def assert_selection(self, d, backend, target):
        self.assertEqual((d.cfg['gpu_backend'], d.cfg['gpu_target']), (backend, target))
        saved = config.Config(d.cfg.path)
        self.assertEqual((saved['gpu_backend'], saved['gpu_target']), (backend, target))
        self.assertEqual(gpu_engine.backend(), backend)

    def assert_service(self, active, enabled):
        self.assertEqual((self.bus.active, self.bus.unit_file_state),
                         (active, 'enabled' if enabled else 'disabled'))
        self.assertEqual(self.bus.owner, active)

    def assert_start_selection(self, previous, target='eco'):
        d = self.make_daemon(previous, target)
        self.bus.active, self.bus.owner = False, False
        with patch.object(gpu_cardwire, 'wait_ready', wraps=gpu_cardwire.wait_ready) as wait:
            d.set_gpu_backend('cardwire', start_cardwired=True)
        wait.assert_called_once_with()
        self.assertEqual(self.bus.service_changes(), [['systemctl', 'enable', '--now', 'cardwired.service']])
        self.assert_service(True, True)
        self.assert_selection(d, 'cardwire', target)
        self.assertEqual(self.bus.mode, 0 if target == 'eco' else 1)

    def test_start_flag_firmware_selects_and_applies_cardwire(self):
        self.assert_start_selection('firmware')

    def test_start_flag_firmware_standard_selects_and_applies_cardwire(self):
        self.assert_start_selection('firmware', 'standard')

    def assert_start_rollback(self, previous, enabled, failure):
        self.bus.active, self.bus.owner = False, False
        self.bus.unit_file_state = 'enabled' if enabled else 'disabled'
        d = self.make_daemon(previous, 'eco')
        if failure == 'integrated':
            self.bus.modes = [1, 3]
            expected = 'cardwire does not offer Integrated mode on this device'
        elif failure == 'mode':
            self.bus.ignore_write = True
            expected = 'cardwire did not apply the requested policy'
        else:
            self.bus.never_answers = True
            expected = 'cardwired did not answer on D-Bus after it was started'
        clock = [0.0]
        def sleep(seconds):
            clock[0] += seconds
        with patch.object(gpu_cardwire.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(gpu_cardwire.time, 'sleep', side_effect=sleep) as sleeps, \
                patch.object(gpu, '_detach_dgpu') as detach:
            with self.assertRaises((ValueError, OSError)) as raised:
                d.set_gpu_backend('cardwire', start_cardwired=True)
        self.assertEqual(str(raised.exception), expected)
        if failure == 'wait':
            self.assertEqual(clock[0], 15)
            self.assertEqual(sleeps.call_count, 30)
        self.assertEqual(self.bus.service_changes(), [
            ['systemctl', 'enable', '--now', 'cardwired.service'],
            ['systemctl', 'stop', 'cardwired.service'] if enabled else
            ['systemctl', 'disable', '--now', 'cardwired.service']])
        self.assert_service(False, enabled)
        self.assert_selection(d, previous, 'eco')
        detach.assert_not_called()

    def test_start_rollback_disabled_firmware_integrated_not_offered(self):
        self.assert_start_rollback('firmware', False, 'integrated')

    def test_start_rollback_enabled_firmware_integrated_not_offered(self):
        self.assert_start_rollback('firmware', True, 'integrated')

    def test_start_rollback_disabled_firmware_mode_write_fails(self):
        self.assert_start_rollback('firmware', False, 'mode')

    def test_start_rollback_enabled_firmware_mode_write_fails(self):
        self.assert_start_rollback('firmware', True, 'mode')

    def test_start_wait_expiry_restores_disabled_service(self):
        self.assert_start_rollback('firmware', False, 'wait')

    def test_start_wait_expiry_restores_enabled_inactive_service(self):
        self.assert_start_rollback('firmware', True, 'wait')

    def test_start_flag_missing_installation_keeps_exact_old_refusal(self):
        d = self.make_daemon()
        self.bus.active = False
        self.patch(gpu_cardwire, 'installed', return_value=False)
        with self.assertRaises(ValueError) as raised:
            d.set_gpu_backend('cardwire', start_cardwired=True)
        self.assertEqual(str(raised.exception), 'cardwire is not running: install it and enable cardwired.service')
        self.assertEqual(self.bus.service_changes(), [])

    def test_start_flag_active_service_does_not_enable_it(self):
        d = self.make_daemon()
        d.set_gpu_backend('cardwire', start_cardwired=True)
        self.assertEqual(self.bus.service_changes(), [])
        self.assert_service(True, False)
        self.assert_selection(d, 'cardwire', 'standard')

    def test_no_start_flag_stopped_installation_names_option(self):
        self.bus.active = False
        d = self.make_daemon()
        with self.assertRaises(ValueError) as raised:
            d.set_gpu_backend('cardwire')
        self.assertEqual(str(raised.exception), 'cardwire is not running: install it and enable cardwired.service, or let Boreas start it (boreasctl gpu-backend cardwire --start-cardwired)')
        self.assertEqual(self.bus.service_changes(), [])

    def test_start_flag_nonservice_refusals_do_not_start_service(self):
        d = self.make_daemon()
        self.bus.active = False
        with patch.object(gpu, 'supported', return_value=False):
            with self.assertRaisesRegex(ValueError, 'GPU switching is not supported'):
                d.set_gpu_backend('cardwire', start_cardwired=True)
        d.cfg['gpu_target'] = 'ultimate'
        with self.assertRaisesRegex(ValueError, 'Leave Ultimate'):
            d.set_gpu_backend('cardwire', start_cardwired=True)
        d.cfg['gpu_target'] = 'standard'
        self.put(hw.ARMOURY + '/dgpu_disable/current_value', 1)
        with self.assertRaisesRegex(ValueError, 'Leave firmware Eco and reboot'):
            d.set_gpu_backend('cardwire', start_cardwired=True)
        self.assertEqual(self.bus.service_changes(), [])
        self.assertFalse(self.bus.writes())

    def test_firmware_ignores_start_service_flag(self):
        for previous in ('cardwire',):
            with self.subTest(previous=previous):
                self.bus.calls.clear()
                d = self.make_daemon(previous)
                d.set_gpu_backend('firmware', start_cardwired=True)
                self.assertEqual(self.bus.service_changes(), [])
                self.assert_selection(d, 'firmware', 'standard')

    def test_same_backend_ignores_service_flags(self):
        for backend in ('firmware', 'cardwire'):
            with self.subTest(backend=backend):
                d = self.make_daemon(backend)
                before = len(self.bus.calls)
                self.assertEqual(d.set_gpu_backend(backend, start_cardwired=True), {'backend': backend})
                self.assertEqual(len(self.bus.calls), before)

    def test_dispatcher_only_literal_json_true_enables_start_flag(self):
        d = self.make_daemon()
        for value in ('yes', 1, 'true', False, None, True):
            with self.subTest(value=value), patch.object(d, 'set_gpu_backend', return_value={}) as select:
                d.handle({'cmd': 'set_gpu_backend', 'backend': 'cardwire', 'start_cardwired': value})
                select.assert_called_once_with('cardwire', start_cardwired=value is True)

    def test_dispatcher_cannot_choose_another_systemd_unit(self):
        d = self.make_daemon()
        self.bus.active, self.bus.owner = False, False
        d.handle({'cmd': 'set_gpu_backend', 'backend': 'cardwire', 'start_cardwired': True,
                  'unit': 'sshd.service', 'service': 'other.service'})
        self.assertEqual(self.bus.service_changes(), [['systemctl', 'enable', '--now', 'cardwired.service']])
        for args in self.bus.service_changes():
            self.assertEqual(args[-1], 'cardwired.service')

    def test_service_helper_whitelist_fixed_unit_and_argv(self):
        import inspect
        self.assertEqual(list(inspect.signature(gpu_cardwire.change_service).parameters), ['verb', 'now'])
        for verb in ('restart', 'reboot', 'isolate', 'enable --now', 'stop; reboot'):
            with self.subTest(verb=verb), self.assertRaises(ValueError):
                gpu_cardwire.change_service(verb)
        with self.assertRaises(ValueError):
            gpu_cardwire.change_service('start', now=True)
        self.assertEqual(self.bus.calls, [])
        for verb, now in [('enable', False), ('disable', True), ('start', False), ('stop', False)]:
            gpu_cardwire.change_service(verb, now=now)
            args, kwargs = self.bus.calls[-1]
            self.assertEqual(args, ['systemctl', verb, *(['--now'] if now else []), 'cardwired.service'])
            self.assertEqual(kwargs, {'capture_output': True, 'text': True, 'timeout': 30})

    def test_service_helper_failure_and_timeout_include_trimmed_stderr_and_clear_cache(self):
        for failure, expected in [('  denied\n', 'cardwired service operation failed: denied'),
                                  (subprocess.TimeoutExpired(['systemctl'], 30, stderr=b'  stalled\n'),
                                   'cardwired service operation timed out: stalled')]:
            with self.subTest(expected=expected):
                self.bus.service_failure = failure
                with patch.object(gpu_cardwire, 'clear_caches', wraps=gpu_cardwire.clear_caches) as clear:
                    with self.assertRaises(OSError) as raised:
                        gpu_cardwire.change_service('disable', now=True)
                self.assertEqual(str(raised.exception), expected)
                clear.assert_called_once_with()

    def test_service_state_requires_exact_enabled_unit_file_state(self):
        for state in ('disabled', 'static', 'enabled-runtime', 'enabled'):
            for active in (True, False):
                with self.subTest(state=state, active=active):
                    self.bus.active, self.bus.unit_file_state = active, state
                    self.assertEqual(gpu_cardwire.service_state(), (active, state == 'enabled'))

    def test_bus_fake_rejects_other_units_and_verbs(self):
        for args in [['systemctl', 'stop', 'other.service'], ['systemctl', 'restart', 'cardwired.service'],
                     ['systemctl', 'start', '--now', 'cardwired.service']]:
            with self.subTest(args=args), self.assertRaises(AssertionError):
                self.bus.run(args)
        # Valid operations also update the fake's recorded service state.
        gpu_cardwire.change_service('stop')
        self.assertFalse(self.bus.active)

    def test_wait_polls_until_mode_answers(self):
        clock = [0.0]
        def sleep(seconds):
            clock[0] += seconds
        with patch.object(gpu_cardwire.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(gpu_cardwire.time, 'sleep', side_effect=sleep) as sleeps, \
                patch.object(gpu_cardwire, '_mode', side_effect=[OSError('not ready'), 1]) as mode:
            gpu_cardwire.wait_ready()
        self.assertEqual(clock[0], 0.5)
        sleeps.assert_called_once_with(0.5)
        self.assertEqual(mode.call_count, 2)

    def test_start_restore_failure_uses_combined_error_and_notice(self):
        d = self.make_daemon()
        self.bus.active, self.bus.owner = False, False
        self.bus.modes = [1]
        def fail_after_ready():
            self.bus.service_failure = 'restore denied'
        with patch.object(gpu_cardwire, 'wait_ready', side_effect=fail_after_ready):
            with self.assertRaisesRegex(OSError, '^cardwire does not offer Integrated mode on this device; rollback failed: cardwired service operation failed: restore denied$'):
                d.set_gpu_backend('cardwire', start_cardwired=True)
        self.assertEqual(d.notice, 'Backend rollback failed: cardwired service operation failed: restore denied')
        self.assert_selection(d, 'firmware', 'standard')

    def test_state_cardwire_fields_share_one_cached_service_probe(self):
        for installed, active in [(True, False), (True, True), (False, False)]:
            with self.subTest(installed=installed, active=active):
                gpu_cardwire.clear_caches()
                self.bus.calls.clear()
                self.bus.active = active
                with patch.object(gpu_cardwire, 'installed', return_value=installed), \
                        patch.object(gpu_cardwire.time, 'monotonic', return_value=0):
                    first, second = gpu.state(), gpu.state()
                for status in (first, second):
                    self.assertEqual(status['cardwire_installed'], installed)
                    self.assertEqual(status['cardwire_active'], active)
                    self.assertEqual(status['cardwire_available'], installed and active)
                probes = [args for args, _ in self.bus.calls if args[0] == 'systemctl']
                self.assertEqual(probes, [['systemctl', 'is-active', '--quiet', 'cardwired.service']] if installed else [])

    def test_state_cardwire_fields_unsupported_and_probe_errors_never_raise(self):
        with patch.object(gpu, 'supported', return_value=False):
            status = gpu.state()
        self.assertFalse(status['cardwire_installed'])
        self.assertFalse(status['cardwire_active'])
        self.assertEqual(self.bus.calls, [])
        for failure in (OSError('probe failed'), subprocess.TimeoutExpired(['systemctl'], 3)):
            gpu_cardwire.clear_caches()
            with patch.object(gpu_cardwire, 'service_active', side_effect=failure):
                status = gpu.state()
            self.assertTrue(status['cardwire_installed'])
            self.assertFalse(status['cardwire_active'])

    def test_cli_backend_explicit_service_flags(self):
        for backend, flag, key in [('cardwire', '--start-cardwired', 'start_cardwired')]:
            with self.subTest(backend=backend), patch.object(client, 'call', return_value={'backend': backend}) as call, \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(client.main(['gpu-backend', backend, flag]), 0)
                call.assert_called_once_with('set_gpu_backend', backend=backend, timeout=90, **{key: True})
        self.assertIn('  gpu-backend firmware|cardwire [--start-cardwired]\n', client.USAGE)

    def test_cli_backend_rejects_wrong_unknown_or_multiple_flags(self):
        for backend, extras in [('firmware', ['--stop-cardwired']), ('firmware', ['--start-cardwired']),
                                ('firmware', ['--unknown']), ('cardwire', ['--stop-cardwired']),
                                ('cardwire', ['--unknown']), ('cardwire', ['unexpected']),
                                ('cardwire', ['--stop-cardwired', '--start-cardwired']),
                                ('cardwire', ['--start-cardwired', '--start-cardwired'])]:
            with self.subTest(backend=backend, extras=extras), patch.object(client, 'call') as call, \
                    contextlib.redirect_stderr(io.StringIO()) as stderr:
                self.assertEqual(client.main(['gpu-backend', backend, *extras]), 1)
                self.assertEqual(stderr.getvalue(), 'error: invalid gpu-backend option\n')
                call.assert_not_called()

    def test_state_running_service_with_unreadable_dbus_keeps_active_field(self):
        with patch.object(gpu_cardwire, '_mode', side_effect=OSError('not ready')):
            for _ in range(2):
                status = gpu.state()
                self.assertTrue(status['cardwire_installed'])
                self.assertTrue(status['cardwire_active'])
                self.assertFalse(status['cardwire_available'])
        self.assertEqual([args for args, _ in self.bus.calls if args[0] == 'systemctl'],
                         [['systemctl', 'is-active', '--quiet', 'cardwired.service']])

    def test_service_change_invalidates_both_status_caches(self):
        first = gpu.state()
        self.assertTrue(first['cardwire_active'])
        self.assertTrue(first['cardwire_available'])
        gpu_cardwire.change_service('disable', now=True)
        stopped = gpu.state()
        self.assertFalse(stopped['cardwire_active'])
        self.assertFalse(stopped['cardwire_available'])
        gpu_cardwire.change_service('enable', now=True)
        running = gpu.state()
        self.assertTrue(running['cardwire_active'])
        self.assertTrue(running['cardwire_available'])

    def test_partial_enable_failure_restores_service_and_firmware(self):
        d = self.make_daemon('firmware', 'eco')
        self.bus.active, self.bus.owner = False, False
        self.bus.service_failure, self.bus.service_error_after_change = 'start denied', True
        with patch.object(gpu, 'set_eco') as policy:
            with self.assertRaisesRegex(OSError, '^cardwired service operation failed: start denied$'):
                d.set_gpu_backend('cardwire', start_cardwired=True)
        policy.assert_not_called()
        self.assert_service(False, False)
        self.assert_selection(d, 'firmware', 'eco')
        self.assertEqual(self.bus.service_changes(), [
            ['systemctl', 'enable', '--now', 'cardwired.service'],
            ['systemctl', 'disable', '--now', 'cardwired.service']])

    def test_service_helper_empty_stderr_has_translatable_failure(self):
        self.run.side_effect = None
        self.run.return_value = subprocess.CompletedProcess([], 1, '', '')
        with self.assertRaises(OSError) as raised:
            gpu_cardwire.change_service('stop')
        self.assertEqual(str(raised.exception), 'cardwired service operation failed')

    def test_service_helper_timeout_without_stderr_has_translatable_failure(self):
        self.bus.service_failure = subprocess.TimeoutExpired(['systemctl'], 30)
        with self.assertRaises(OSError) as raised:
            gpu_cardwire.change_service('start')
        self.assertEqual(str(raised.exception), 'cardwired service operation timed out')

    def test_start_flag_never_takes_over_a_service_started_meanwhile(self):
        d = self.make_daemon('firmware', 'standard')
        self.bus.active = self.bus.owner = False
        self.bus.unit_file_state = 'disabled'
        self.bus.modes = [1]  # Integrated not offered: the selection fails after the probe.

        def state():
            self.bus.active = self.bus.owner = True
            return True, False

        self.patch(gpu_cardwire, 'service_state', side_effect=state)
        with self.assertRaisesRegex(ValueError, 'does not offer Integrated'):
            d.set_gpu_backend('cardwire', start_cardwired=True)
        self.assertEqual(self.bus.service_changes(), [])
        self.assertTrue(self.bus.active)
        self.assertEqual(d.cfg['gpu_backend'], 'firmware')

    def test_service_state_timeout_is_a_translatable_error(self):
        self.run.side_effect = subprocess.TimeoutExpired(['systemctl', 'show'], 3)
        with self.assertRaises(OSError) as raised:
            gpu_cardwire.service_state()
        self.assertEqual(str(raised.exception), 'cardwired service operation timed out')
