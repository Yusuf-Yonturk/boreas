"""dGPU processes window backend (gpu_holders, gpu_kill, gpu_switch_now), the opt-in PCI backend and
the dGPU launcher, on the fake sysfs tree and a fake /proc. Nothing here touches the real machine:
signals go to patched pidfd functions, exec and subprocess calls are patched."""

import contextlib
import json
import os
import shutil
import signal
import struct
import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

try:
    from .test_boreas import ARM, DGPU, IGPU, R, TMP, Base, get, put
except ImportError:
    from test_boreas import ARM, DGPU, IGPU, R, TMP, Base, get, put

from boreas import client, config, daemon, dgpu, gpu, gpu_engine, gpu_holders, hw  # noqa: E402

PROC = TMP + "/proc-holders"
NODE = "/dev/nvidia0"


def write_proc(pid, comm, files=(), uid=1000, ppid=1, start=None, cgroup=None, state="S", uids=None):
    d = f"{PROC}/{pid}"
    shutil.rmtree(d, ignore_errors=True)
    put(d + "/comm", comm)
    rest = [state, str(ppid)] + ["0"] * 17 + [str(start if start is not None else pid * 10)] + ["0"] * 5
    put(d + "/stat", f"{pid} ({comm}) " + " ".join(rest))
    u = uids or (uid, uid, uid, uid)
    put(d + "/status", f"Name:\t{comm}\nUid:\t" + "\t".join(str(x) for x in u) + "\n")
    put(d + "/cgroup", "0::" + (cgroup or f"/user.slice/user-{uid}.slice/user@{uid}.service/app.slice/app-{comm}.scope"))
    os.makedirs(d + "/fd", exist_ok=True)
    for i, path in enumerate(files):
        os.symlink(path, f"{d}/fd/{i}")


class FakeSignals:
    """pidfd_open / pidfd_send_signal that record the signal and let the process exit (or not)."""

    def __init__(self, survives=()):
        self.sent = []
        self.fds = {}
        self.survives = set(survives)

    def open(self, pid, flags=0):
        if not os.path.isdir(f"{PROC}/{pid}"):
            raise ProcessLookupError(pid)
        fd = os.open(os.devnull, os.O_RDONLY)
        self.fds[fd] = pid
        return fd

    def send(self, fd, sig, *a):
        pid = self.fds[fd]
        self.sent.append((pid, sig))
        if (pid, sig) not in self.survives and pid not in self.survives:
            shutil.rmtree(f"{PROC}/{pid}", ignore_errors=True)


class HolderBase(Base):
    def setUp(self):
        super().setUp()
        shutil.rmtree(PROC, ignore_errors=True)
        os.makedirs(PROC)
        self.signals = FakeSignals()
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(gpu, "PROC", PROC))
        stack.enter_context(patch.object(gpu, "_fuser_pids", lambda nodes: None))
        stack.enter_context(patch.object(gpu, "_dgpu_nodes", lambda: [NODE]))
        stack.enter_context(patch.object(gpu_holders, "TERM_WAIT", 0.3))
        stack.enter_context(patch.object(gpu_holders, "KILL_WAIT", 0.3))
        stack.enter_context(patch.object(os, "pidfd_open", side_effect=self.signals.open, create=True))
        stack.enter_context(patch.object(signal, "pidfd_send_signal", side_effect=self.signals.send, create=True))
        stack.enter_context(patch.object(gpu, "_run", return_value=True))
        self.stack = stack

    def daemon(self):
        return daemon.Daemon(config.Config())


class TestGpuHolders(HolderBase):
    def test_holders_parse_comm_uid_start_unit_and_protection(self):
        write_proc(7248, "steam", [NODE], start=5555)
        write_proc(1855, "kwin_wayland", ["/dev/dri/card1", NODE])
        write_proc(885, "nvidia-powerd", [NODE], uid=0, cgroup="/system.slice/nvidia-powerd.service")
        write_proc(1, "systemd", [NODE], uid=0, ppid=0, cgroup="/init.scope")
        write_proc(42, "bash", ["/dev/pts/0"])
        found, complete = gpu_holders.holders()
        self.assertTrue(complete)
        by_pid = {h["pid"]: h for h in found}
        self.assertEqual(sorted(by_pid), [1, 885, 1855, 7248])
        steam = by_pid[7248]
        self.assertEqual((steam["comm"], steam["uid"], steam["start"], steam["unit"], steam["protected"]),
                         ("steam", 1000, 5555, "app-steam.scope", None))
        self.assertEqual(by_pid[1855]["protected"], "session")
        self.assertEqual(by_pid[885]["protected"], "service")
        self.assertEqual(by_pid[885]["unit"], "nvidia-powerd.service")
        self.assertEqual(by_pid[1]["protected"], "self")

    def test_zombie_is_not_a_holder(self):
        write_proc(300, "game", [NODE], state="Z")
        self.assertEqual(gpu_holders.holders()[0], [])

    def test_daemon_lists_holders_with_closable_and_foreign_flags(self):
        write_proc(7248, "steam", [NODE])
        write_proc(8000, "other", [NODE], uid=1001)
        write_proc(1855, "kwin_wayland", [NODE])
        r = self.daemon().handle({"cmd": "gpu_holders", "_uid": 1000})
        rows = {h["pid"]: h for h in r["holders"]}
        self.assertTrue(rows[7248]["closable"])
        self.assertFalse(rows[7248]["foreign"])
        self.assertTrue(rows[8000]["foreign"])
        self.assertFalse(rows[1855]["closable"])
        self.assertFalse(rows[1855]["foreign"])
        self.assertNotIn("uids", rows[7248])
        self.assertEqual(r["backend"], "firmware")
        self.assertFalse(r["can_switch_now"])  # kwin_wayland and the other user's process stay
        self.assertEqual(sorted(r["blockers"]), ["kwin_wayland(1855)", "other(8000)"])

    def test_kill_sends_sigterm_or_sigkill_to_an_own_holder(self):
        d = self.daemon()
        write_proc(7248, "steam", [NODE], start=77)
        r = d.handle({"cmd": "gpu_kill", "pid": 7248, "start": 77, "_uid": 1000})
        self.assertEqual(r, {"gone": True, "remaining": []})
        self.assertEqual(self.signals.sent, [(7248, signal.SIGTERM)])
        write_proc(7300, "game", [NODE], start=5)
        d.handle({"cmd": "gpu_kill", "pid": 7300, "start": 5, "force": True, "_uid": 1000})
        self.assertEqual(self.signals.sent[-1], (7300, signal.SIGKILL))

    def test_kill_reports_a_process_that_does_not_exit(self):
        self.signals.survives.add(7248)
        write_proc(7248, "steam", [NODE], start=77)
        r = self.daemon().handle({"cmd": "gpu_kill", "pid": 7248, "start": 77, "_uid": 1000})
        self.assertEqual(r, {"gone": False, "remaining": [7248]})

    def test_kill_refusals_send_nothing(self):
        d = self.daemon()
        write_proc(7248, "steam", [NODE], start=77)
        write_proc(42, "bash", ["/dev/pts/0"])
        write_proc(1855, "kwin_wayland", [NODE])
        write_proc(885, "nvidia-powerd", [NODE], uid=0, cgroup="/system.slice/nvidia-powerd.service")
        write_proc(900, "setuid", [NODE], uids=(1000, 0, 0, 0))
        cases = [
            ({"pid": 42, "start": 420, "_uid": 1000}, gpu_holders.NOT_A_HOLDER),        # not a holder
            ({"pid": 7248, "start": 78, "_uid": 1000}, gpu_holders.NOT_A_HOLDER),       # stale start: PID reused
            ({"pid": 1855, "start": 18550, "_uid": 1000}, gpu_holders.CANNOT_CLOSE),    # the session
            ({"pid": 885, "start": 8850, "_uid": 0}, gpu_holders.CANNOT_CLOSE),         # a service, even for root
            ({"pid": 7248, "start": 77, "_uid": 1001}, gpu_holders.CANNOT_CLOSE),       # another user
            ({"pid": 7248, "start": 77}, gpu_holders.CANNOT_CLOSE),                     # no peer uid
            ({"pid": 900, "start": 9000, "_uid": 1000}, gpu_holders.CANNOT_CLOSE),      # setuid root
            ({"pid": "7248", "start": 77, "_uid": 1000}, gpu_holders.NOT_A_HOLDER),     # wrong types
            ({"pid": True, "start": 77, "_uid": 1000}, gpu_holders.NOT_A_HOLDER),
            ({"pid": 7248, "start": 77, "force": "yes", "_uid": 1000}, "Invalid value for force"),
        ]
        for req, message in cases:
            with self.subTest(req=req):
                with self.assertRaises(ValueError) as raised:
                    d.handle({"cmd": "gpu_kill", **req})
                self.assertEqual(str(raised.exception), message)
        self.assertEqual(self.signals.sent, [])
        self.assertTrue(os.path.isdir(f"{PROC}/7248"))

    def test_children_are_closed_only_when_they_pass_the_same_checks(self):
        write_proc(7248, "steam", [NODE], start=77)
        write_proc(7300, "steamwebhelper", [], ppid=7248)
        write_proc(7301, "helper-child", [], ppid=7300)
        write_proc(7400, "sudo", [], ppid=7248, uids=(0, 0, 0, 0))
        write_proc(7401, "root-child", [], ppid=7400, uid=0)
        write_proc(7500, "Xwayland", [], ppid=7248)
        self.daemon().handle({"cmd": "gpu_kill", "pid": 7248, "start": 77, "_uid": 1000})
        sent = [pid for pid, _sig in self.signals.sent]
        self.assertEqual(sorted(sent), [7248, 7300, 7301])
        self.assertLess(sent.index(7301), sent.index(7300))   # deepest first
        self.assertEqual(sent[-1], 7248)
        for pid in (7400, 7401, 7500):
            self.assertTrue(os.path.isdir(f"{PROC}/{pid}"))

    def test_a_process_swapped_after_the_check_is_not_signalled(self):
        write_proc(7248, "steam", [NODE], start=77)
        real_open = self.signals.open

        def swap(pid, flags=0):
            fd = real_open(pid)
            write_proc(pid, "other", [NODE], start=99)   # the PID now belongs to a new process
            return fd
        with patch.object(os, "pidfd_open", side_effect=swap):
            r = gpu_holders.kill(7248, 77, False, 1000)
        self.assertEqual(self.signals.sent, [])
        self.assertTrue(r["gone"])  # the process that was asked about is gone

    def test_switch_now_refused_on_cardwire_backend(self):
        d = self.daemon()
        write_proc(7248, "steam", [NODE])
        with patch.object(gpu_engine, "_config_backend", "cardwire"):
            with self.assertRaises(ValueError) as raised:
                d.handle({"cmd": "gpu_switch_now", "target": "eco", "_uid": 1000})
        self.assertEqual(str(raised.exception), gpu_holders.FIRMWARE_ONLY)
        self.assertEqual(self.signals.sent, [])

    def test_switch_now_with_a_protected_holder_writes_and_kills_nothing(self):
        d = self.daemon()
        write_proc(7248, "steam", [NODE])
        write_proc(1855, "kwin_wayland", [NODE])
        with self.assertRaises(ValueError) as raised:
            d.handle({"cmd": "gpu_switch_now", "target": "eco", "_uid": 1000})
        self.assertEqual(str(raised.exception), "The dGPU is still held by kwin_wayland(1855); close them or restart")
        self.assertEqual(self.signals.sent, [])
        self.assertEqual(get(f"{ARM}/dgpu_disable/current_value"), "0")
        self.assertNotEqual(d.cfg["gpu_target"], gpu.ECO)

    def test_switch_now_requires_a_peer_uid_and_a_valid_target(self):
        d = self.daemon()
        for req in ({"target": "eco"}, {"target": "standard", "_uid": 1000}):
            with self.subTest(req=req), self.assertRaises(ValueError):
                d.handle({"cmd": "gpu_switch_now", **req})
        self.assertEqual(get(f"{ARM}/dgpu_disable/current_value"), "0")

    def test_switch_now_closes_own_holders_and_applies_eco(self):
        d = self.daemon()
        write_proc(7248, "steam", [NODE])
        write_proc(8692, "steamwebhelper", [NODE])
        self.signals.survives.add((8692, signal.SIGTERM))  # ignores SIGTERM, ends on SIGKILL
        write_proc(885, "nvidia-powerd", [NODE], uid=0, cgroup="/system.slice/nvidia-powerd.service")
        listed = d.handle({"cmd": "gpu_holders", "_uid": 1000})
        self.assertTrue(listed["can_switch_now"])   # nvidia-powerd is stopped by the detach step itself

        def users(ignore=()):
            return [] if not os.path.isdir(f"{PROC}/7248") else ["steam(7248)"]
        with patch.object(gpu, "_nvidia_users", users):
            r = d.handle({"cmd": "gpu_switch_now", "target": "eco", "_uid": 1000})
        self.assertEqual(r, {})
        self.assertIn((7248, signal.SIGTERM), self.signals.sent)
        self.assertIn((8692, signal.SIGKILL), self.signals.sent)
        self.assertNotIn(885, [p for p, _s in self.signals.sent])
        self.assertEqual(get(f"{ARM}/dgpu_disable/current_value"), "1")
        self.assertEqual(d.cfg["gpu_target"], gpu.ECO)

    def test_switch_now_optimized_on_ac_closes_nothing(self):
        # on AC Optimized keeps the dGPU on: closing the apps would lose work for nothing
        d = self.daemon()
        write_proc(7248, "steam", [NODE])
        with patch.object(hw, "ac_online", return_value=True):
            d.handle({"cmd": "gpu_switch_now", "target": "optimized", "_uid": 1000})
        self.assertEqual(self.signals.sent, [])
        self.assertTrue(os.path.isdir(f"{PROC}/7248"))
        self.assertEqual(get(f"{ARM}/dgpu_disable/current_value"), "0")
        self.assertEqual(d.cfg["gpu_target"], gpu.OPTIMIZED)  # the choice is still saved

    def test_switch_now_optimized_on_battery_closes_and_applies(self):
        d = self.daemon()
        write_proc(7248, "steam", [NODE])

        def users(ignore=()):
            return [] if not os.path.isdir(f"{PROC}/7248") else ["steam(7248)"]
        with patch.object(hw, "ac_online", return_value=False), patch.object(gpu, "_nvidia_users", users):
            d.handle({"cmd": "gpu_switch_now", "target": "optimized", "_uid": 1000})
        self.assertIn((7248, signal.SIGTERM), self.signals.sent)
        self.assertEqual(get(f"{ARM}/dgpu_disable/current_value"), "1")

    def test_switch_now_closes_nothing_when_a_module_is_stuck(self):
        # a driver module that could not be unloaded still refuses after the apps are gone
        d = self.daemon()
        d.eco_stuck = True
        write_proc(7248, "steam", [NODE])
        with patch.object(gpu, "_nvidia_users", lambda ignore=(): ["steam(7248)"]):
            r = d.handle({"cmd": "gpu_switch_now", "target": "eco", "_uid": 1000})
        self.assertTrue(r.get("deferred"))
        self.assertEqual(self.signals.sent, [])
        self.assertTrue(os.path.isdir(f"{PROC}/7248"))

    def test_switch_now_closes_nothing_when_eco_is_already_active(self):
        d = self.daemon()
        put(f"{ARM}/dgpu_disable/current_value", 1)
        write_proc(7248, "steam", [NODE])
        d.handle({"cmd": "gpu_switch_now", "target": "eco", "_uid": 1000})
        self.assertEqual(self.signals.sent, [])


class TestPeerCredentials(unittest.TestCase):
    class PeerSocket:
        def __init__(self, data, uid):
            self.data, self.uid, self.written = data, uid, bytearray()

        def settimeout(self, t):
            pass

        def recv(self, size):
            data, self.data = self.data[:size], self.data[size:]
            return data

        def getsockopt(self, level, option, size):
            import socket
            assert (level, option, size) == (socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            return struct.pack("3i", 4242, self.uid, self.uid)

        def sendall(self, data):
            self.written.extend(data)

        def makefile(self, *a, **k):
            sock = self

            class W:
                def write(self, b):
                    sock.written.extend(b)

                def flush(self):
                    pass

                def close(self):
                    pass
            return W()

    def exchange(self, reqs, uid):
        sock = self.PeerSocket(b"".join((json.dumps(r) + "\n").encode() for r in reqs), uid)
        server = Mock()
        server.daemon_obj.handle.return_value = {}
        with patch.object(daemon, "log"):
            daemon.Handler(sock, None, server)
        return [c.args[0] for c in server.daemon_obj.handle.call_args_list], sock

    def test_client_sent_uid_is_replaced_by_the_kernel_peer_uid(self):
        seen, _sock = self.exchange([{"cmd": "gpu_kill", "pid": 1, "start": 1, "_uid": 0}], 1000)
        self.assertEqual(seen[0]["_uid"], 1000)

    def test_without_peer_credentials_the_client_uid_is_dropped(self):
        sock = self.PeerSocket(b'{"cmd": "status", "_uid": 0}\n', 0)
        sock.getsockopt = Mock(side_effect=OSError("no"))
        server = Mock()
        server.daemon_obj.handle.return_value = {}
        with patch.object(daemon, "log"):
            daemon.Handler(sock, None, server)
        self.assertNotIn("_uid", server.daemon_obj.handle.call_args.args[0])

    def test_a_json_list_request_is_a_plain_error_not_a_crash(self):
        sock = self.PeerSocket(b"[1, 2]\n", 1000)
        server = SimpleNamespace(daemon_obj=SimpleNamespace(handle=lambda req: req.get("cmd")))
        with patch.object(daemon, "log") as log:
            daemon.Handler(sock, None, server)
        self.assertFalse(json.loads(sock.written.decode())["ok"])
        self.assertEqual(log.call_count, 1)  # the dispatch error, not a peer-credential fault


class TestPciBackend(HolderBase):
    def pci_tree(self):
        shutil.rmtree(ARM + "/dgpu_disable")
        os.makedirs(R + DGPU + "/drm/card1", exist_ok=True)

    def test_backend_accepted_from_config_and_env(self):
        with patch.object(gpu_engine, "_config_backend", "pci"):
            self.assertEqual(gpu_engine.backend(), "pci")
            self.assertFalse(gpu_engine.selected())
        with patch.dict(os.environ, BOREAS_GPU_BACKEND="pci"):
            self.assertEqual(gpu_engine.backend(), "pci")
        with patch.object(gpu_engine, "_config_backend", "bogus"):
            self.assertEqual(gpu_engine.backend(), "firmware")
        c = config.Config()
        c["gpu_backend"] = "pci"
        c.save()
        self.assertEqual(config.Config()["gpu_backend"], "pci")

    def test_refused_where_it_does_not_fit(self):
        d = self.daemon()
        with self.assertRaises(ValueError) as raised:     # the firmware switch exists
            d.handle({"cmd": "set_gpu_backend", "backend": "pci"})
        self.assertEqual(str(raised.exception), gpu.PCI_NEEDS)
        self.pci_tree()
        put(f"{ARM}/gpu_mux_mode/current_value", 0)        # the panel runs on the dGPU
        with self.assertRaises(ValueError):
            d.handle({"cmd": "set_gpu_backend", "backend": "pci"})
        put(f"{ARM}/gpu_mux_mode/current_value", 1)
        put(R + DGPU + "/removable", "removable")         # only an eGPU
        with self.assertRaises(ValueError):
            d.handle({"cmd": "set_gpu_backend", "backend": "pci"})
        put(R + DGPU + "/removable", "fixed")
        put(R + DGPU + "/boot_vga", 1)                     # the NVIDIA card is the boot display
        with self.assertRaises(ValueError):
            d.handle({"cmd": "set_gpu_backend", "backend": "pci"})
        shutil.rmtree(R + IGPU)                            # no iGPU next to it
        os.remove(R + DGPU + "/boot_vga")
        with self.assertRaises(ValueError):
            d.handle({"cmd": "set_gpu_backend", "backend": "pci"})
        self.assertEqual(config.Config()["gpu_backend"], "firmware")

    def test_offered_off_by_default_and_selected_explicitly(self):
        self.pci_tree()
        st = gpu.state()
        self.assertTrue(gpu.supported())
        self.assertTrue(st["pci_available"])
        self.assertEqual(st["backend"], "firmware")
        self.assertFalse(st["has_eco"])        # nothing changes until the user picks PCI
        d = self.daemon()
        self.assertEqual(d.handle({"cmd": "set_gpu_backend", "backend": "pci"}), {"backend": "pci"})
        self.assertEqual(config.Config()["gpu_backend"], "pci")
        st = gpu.state()
        self.assertTrue(st["has_eco"])
        self.assertEqual(st["mode"], gpu.STANDARD)
        self.assertTrue(os.path.isdir(R + DGPU))  # selecting the backend removes nothing

    def test_eco_detaches_marks_and_standard_rescans(self):
        self.pci_tree()
        with patch.object(gpu_engine, "_config_backend", "pci"), \
                patch.object(gpu, "_detach_dgpu", side_effect=lambda: shutil.rmtree(R + DGPU)) as detach, \
                patch.object(gpu, "_attach_dgpu") as attach:
            gpu.set_eco(True)
            detach.assert_called_once()
            self.assertTrue(os.path.exists(R + gpu.PCI_ECO_MARK))
            self.assertEqual(gpu.state()["mode"], gpu.ECO)
            self.assertTrue(gpu.state()["has_eco"])  # still offered while the dGPU is off the bus
            gpu.set_eco(True)                        # already in Eco: nothing again
            detach.assert_called_once()
            gpu.set_eco(False)
            attach.assert_called_once()
            self.assertFalse(os.path.exists(R + gpu.PCI_ECO_MARK))
        # no blacklist and no udev rule are written
        self.assertFalse(os.path.exists(R + "/etc/modprobe.d"))
        self.assertFalse(os.path.exists(R + "/etc/udev"))

    def test_eco_refused_with_a_display_on_the_dgpu(self):
        self.pci_tree()
        put(R + DGPU + "/drm/card1/card1-HDMI-A-1/status", "connected")
        with patch.object(gpu_engine, "_config_backend", "pci"), patch.object(gpu, "_detach_dgpu") as detach:
            with self.assertRaises(ValueError):
                gpu.set_eco(True)
        detach.assert_not_called()

    def test_switch_now_with_a_display_on_the_dgpu_closes_nothing(self):
        self.pci_tree()
        put(R + DGPU + "/drm/card1/card1-HDMI-A-1/status", "connected")
        c = config.Config()
        c["gpu_backend"] = "pci"
        c.save()
        write_proc(7248, "steam", [NODE])
        d = self.daemon()
        with patch.object(gpu, "_detach_dgpu") as detach:
            with self.assertRaises(ValueError) as raised:
                d.handle({"cmd": "gpu_switch_now", "target": "eco", "_uid": 1000})
        self.assertIn(gpu.DGPU_OUTPUT_CONNECTED, str(raised.exception))
        self.assertEqual(self.signals.sent, [])
        detach.assert_not_called()

    def test_status_scans_the_pci_devices_once(self):
        self.pci_tree()
        with patch.object(gpu, "_pci_offload_layout", wraps=gpu._pci_offload_layout) as layout:
            self.assertTrue(gpu.state()["pci_available"])
        layout.assert_called_once()
        with patch.object(gpu.glob, "glob", wraps=gpu.glob.glob) as scan:
            self.assertTrue(gpu._pci_offload_layout())
        scan.assert_called_once()  # one pass finds both the NVIDIA dGPU and the iGPU

    def test_busy_dgpu_defers_like_firmware(self):
        self.pci_tree()
        c = config.Config()
        c["gpu_backend"] = "pci"
        c.save()
        with patch.object(gpu, "_nvidia_users", lambda ignore=(): ["kwin_wayland(1234)"]):
            d = self.daemon()
            r = d.handle({"cmd": "set_gpu", "target": gpu.ECO})
            self.assertTrue(r["deferred"])
            self.assertTrue(d.eco_pending())
        self.assertFalse(os.path.exists(R + gpu.PCI_ECO_MARK))
        self.assertTrue(os.path.isdir(R + DGPU))

    def test_boot_takes_the_dgpu_off_again(self):
        self.pci_tree()
        c = config.Config()
        c["gpu_backend"], c["gpu_target"] = "pci", gpu.ECO
        c.save()
        d = self.daemon()
        with patch.object(gpu, "_detach_dgpu") as detach:
            d.reapply(at_boot=True)
        detach.assert_called_once()

    def test_leaving_the_backend_brings_the_dgpu_back(self):
        self.pci_tree()
        d = self.daemon()
        d.handle({"cmd": "set_gpu_backend", "backend": "pci"})
        with patch.object(gpu, "set_eco_pci") as eco:
            d.handle({"cmd": "set_gpu_backend", "backend": "firmware"})
        eco.assert_called_once_with(False)
        self.assertEqual(config.Config()["gpu_backend"], "firmware")


class TestDgpuLauncher(Base):
    def run_dgpu(self, argv, status=None, cardwire=None, exec_error=None):
        calls = []

        def execvpe(file, args, env):
            calls.append((file, list(args), env))
            if exec_error:
                raise exec_error
            raise SystemExit("exec")

        def call(cmd, timeout=30, **kw):
            if status is None:
                raise client.DaemonError("no service")
            return {"gpu": status}
        with patch.object(dgpu.os, "execvpe", execvpe), patch.object(client, "call", call), \
                patch.object(dgpu.shutil, "which", lambda name: "/usr/bin/cardwire" if cardwire else None), \
                patch.object(dgpu.subprocess, "run", return_value=subprocess.CompletedProcess(
                    ["cardwire", "list"], 0, stdout=cardwire or "")):
            try:
                code = dgpu.run(argv)
            except SystemExit:
                code = "exec"
        return code, calls

    def test_build_env(self):
        base = {"PATH": "/usr/bin", "DRI_PRIME": "0", "__NV_PRIME_RENDER_OFFLOAD_PROVIDER": "NVIDIA-G0"}
        for vendor in ("0x10de", "nvidia", "NVIDIA"):
            env = dgpu.build_env(base, vendor)
            self.assertEqual(env["__NV_PRIME_RENDER_OFFLOAD"], "1")
            self.assertEqual(env["__GLX_VENDOR_LIBRARY_NAME"], "nvidia")
            self.assertEqual(env["__VK_LAYER_NV_optimus"], "NVIDIA_only")
            self.assertNotIn("__NV_PRIME_RENDER_OFFLOAD_PROVIDER", env)
            self.assertEqual(env["PATH"], "/usr/bin")
        for vendor in ("0x1002", "amd"):
            env = dgpu.build_env({"PATH": "/bin"}, vendor)
            self.assertEqual(env, {"PATH": "/bin", "DRI_PRIME": "1"})
        self.assertEqual(base["DRI_PRIME"], "0")  # the caller's mapping is not changed

    def test_firmware_nvidia_execs_the_program_with_prime_variables(self):
        code, calls = self.run_dgpu(["--", "glxinfo", "-B"], status={"mode": "standard", "backend": "firmware"})
        self.assertEqual(code, "exec")
        file, args, env = calls[0]
        self.assertEqual((file, args), ("glxinfo", ["glxinfo", "-B"]))
        self.assertEqual(env["__NV_PRIME_RENDER_OFFLOAD"], "1")

    def test_service_unreachable_falls_back_to_sysfs(self):
        code, calls = self.run_dgpu(["vkcube"])
        self.assertEqual(code, "exec")
        self.assertEqual(calls[0][2]["__GLX_VENDOR_LIBRARY_NAME"], "nvidia")
        put(f"{ARM}/dgpu_disable/current_value", 1)
        self.assertEqual(self.run_dgpu(["vkcube"])[0], 1)

    def test_cardwire_backend_launches_through_cardwire_with_the_discrete_id(self):
        listing = ("ID  NAME                                PCI           RENDER      CARD   DEFAULT DISCRETE  BLOCKED\n"
                   "--  ----------------------------------  ------------  ----------  -----  -------  -------  -------\n"
                   "0   AMD Radeon 610M                     0000:08:00.0  renderD128  card1  (*)      ( )      false\n"
                   "1   NVIDIA GeForce RTX 4060 Laptop GPU  0000:01:00.0  renderD129  card0  ( )      (*)      false\n")
        status = {"mode": "standard", "backend": "cardwire",
                  "engine": {"policy": "standard", "device": {"vendor": "nvidia", "pci": "0000:01:00.0"}}}
        code, calls = self.run_dgpu(["steam"], status=status, cardwire=listing)
        self.assertEqual(code, "exec")
        self.assertEqual(calls[0][:2], ("cardwire", ["cardwire", "launch", "--gpu", "1", "steam"]))
        self.assertEqual(calls[0][2]["__NV_PRIME_RENDER_OFFLOAD"], "1")  # cardwire's vendor name is understood
        with patch.object(dgpu.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout=listing)):
            self.assertEqual(dgpu.cardwire_gpu_id(None), "1")  # by the DISCRETE column

    def test_eco_no_program_and_exec_failure(self):
        self.assertEqual(self.run_dgpu(["x"], status={"mode": "eco", "backend": "cardwire"})[0], 1)
        self.assertEqual(self.run_dgpu([], status={"mode": "standard"})[0], 2)
        self.assertEqual(self.run_dgpu(["--"], status={"mode": "standard"})[0], 2)
        err = FileNotFoundError(2, "No such file or directory")
        self.assertEqual(self.run_dgpu(["nothere"], status={"mode": "standard", "backend": "firmware"},
                                       exec_error=err)[0], 127)

    def test_no_dgpu_found(self):
        shutil.rmtree(R + DGPU)
        self.assertEqual(self.run_dgpu(["x"], status={"mode": "standard", "backend": "firmware"})[0], 1)

    def test_boreasctl_dgpu_routes_to_the_launcher(self):
        with patch.object(dgpu, "run", return_value=0) as run:
            self.assertEqual(client.main(["dgpu", "glxgears"]), 0)
        run.assert_called_once_with(["glxgears"])


class TestCli(HolderBase):
    def test_gpu_users_kill_and_switch_now(self):
        replies = {"gpu_holders": {"holders": [{"pid": 7248, "start": 77, "comm": "steam", "user": "u",
                                                "unit": None, "protected": None, "foreign": False}],
                                   "complete": True},
                   "gpu_kill": {"gone": True, "remaining": []}, "gpu_switch_now": {}}
        sent = []

        def call(cmd, timeout=30, **kw):
            sent.append((cmd, kw))
            return replies[cmd]
        with patch.object(client, "call", call), patch("builtins.print"):
            self.assertEqual(client.main(["gpu-users"]), 0)
            self.assertEqual(client.main(["gpu-kill", "7248", "--force"]), 0)
            self.assertEqual(client.main(["gpu", "eco", "--now"]), 0)
            self.assertEqual(client.main(["gpu-kill", "1"]), 1)
        self.assertIn(("gpu_kill", {"pid": 7248, "start": 77, "force": True}), sent)
        self.assertIn(("gpu_switch_now", {"target": "eco"}), sent)

    def test_now_with_a_mode_that_closes_nothing_is_refused(self):
        sent = []
        with patch.object(client, "call", lambda cmd, timeout=30, **kw: sent.append(cmd) or {}), \
                patch("builtins.print"):
            for mode in ("standard", "ultimate", "smart"):
                self.assertEqual(client.main(["gpu", mode, "--now"]), 2)
        self.assertEqual(sent, [])


if __name__ == "__main__":
    unittest.main()
