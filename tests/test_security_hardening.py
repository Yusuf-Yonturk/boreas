"""Security regressions without root privileges or Unix socket bind permissions."""

import errno
import io
import json
import os
from pathlib import Path
import re
import shlex
import socketserver
import stat
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from boreas import aura, client, config, daemon, fans, gpu, hw

REPO = Path(__file__).resolve().parents[1]


class ScriptedSocket:
    """Socket reads advance a fake clock, honoring the last per-recv timeout."""

    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.now = 0
        self.timeout = None
        self.written = bytearray()

    def settimeout(self, timeout):
        self.timeout = timeout

    def recv(self, size):
        if not self.chunks:
            return b""
        delay, data = self.chunks.pop(0)
        if self.timeout is not None and delay > self.timeout:
            self.now += self.timeout
            raise TimeoutError()
        self.now += delay
        if len(data) > size:
            self.chunks.insert(0, (0, data[size:]))
        return data[:size]

    def sendall(self, data):
        self.written.extend(data)

    def makefile(self, *args):
        sock = self

        class Reader:
            def readline(self, limit):
                line = bytearray()
                while len(line) < limit:
                    data = sock.recv(1)
                    if not data:
                        break
                    line.extend(data)
                    if data == b"\n":
                        break
                return bytes(line)

            def close(self):
                pass

        return Reader()


class SocketLimitTests(unittest.TestCase):
    def handle(self, chunks):
        sock = ScriptedSocket(chunks)
        server = Mock()
        server.daemon_obj.handle.return_value = {}
        with patch.object(daemon.time, "monotonic", side_effect=lambda: sock.now):
            daemon.Handler(sock, None, server)
        return sock, server.daemon_obj.handle

    def server(self):
        server = daemon.Server("unused", daemon.Handler, bind_and_activate=False)
        self.addCleanup(server.server_close)
        server.finish_request = Mock()
        server.shutdown_request = Mock()
        server.handle_error = Mock()
        return server

    def test_configured_resource_limits(self):
        self.assertEqual(daemon.MAX_REQUEST, 64 * 1024)
        self.assertEqual(daemon.MAX_CLIENTS, 16)
        self.assertEqual(daemon.REQUEST_TIMEOUT, 10)
        self.assertEqual(daemon.Handler.timeout, 30)

    def test_dripping_request_has_a_total_deadline(self):
        # The first byte may arrive near the idle limit. Every later recv is quick,
        # but the complete line still takes more than ten seconds.
        sock, handle = self.handle([(29, b'{'), (2, b'"cmd":'), (2, b'"status"'),
                                    (2, b' '), (2, b' '), (2, b' '), (2, b'}\n')])
        handle.assert_not_called()
        self.assertEqual(sock.written, b"")
        self.assertLessEqual(sock.now, 39)

    def test_idle_budget_and_deadline_restart_for_each_request(self):
        sock, handle = self.handle([(29, b'{"cmd":'), (9, b'"status"}\n'),
                                    (29, b'{"cmd":'), (9, b'"status"}\n')])
        self.assertEqual(handle.call_count, 2)
        self.assertEqual(sock.written.count(b'"ok": true'), 2)

    def test_pipelined_lines_are_preserved(self):
        line = b'{"cmd":"status","padding":"' + b'x' * 40000 + b'"}\n'
        sock, handle = self.handle([(0, line * 2)])
        self.assertEqual(handle.call_count, 2)
        self.assertEqual(sock.written.count(b'"ok": true'), 2)

    def test_request_size_boundary(self):
        prefix, suffix = b'{"cmd":"status","padding":"', b'"}\n'
        line = prefix + b'x' * (65536 - len(prefix) - len(suffix)) + suffix
        sock, handle = self.handle([(0, line)])
        handle.assert_called_once()
        self.assertTrue(json.loads(sock.written)["ok"])
        sock, handle = self.handle([(0, line[:-1] + b' \n')])
        handle.assert_not_called()
        self.assertEqual(json.loads(sock.written), {"ok": False, "error": "Request too large"})

    def test_connection_limit_rejects_immediately_and_releases_after_errors(self):
        with patch.object(daemon, "MAX_CLIENTS", 2, create=True):
            server = self.server()
        requests = [Mock() for _ in range(5)]
        with patch.object(daemon.threading.Thread, "start") as start:
            for request in requests[:3]:
                server.process_request(request, None)
            self.assertEqual(start.call_count, 2)
            server.shutdown_request.assert_called_once_with(requests[2])
            requests[2].sendall.assert_called_once_with(daemon.TOO_MANY_CLIENTS)
            server.process_request_thread(requests[0], None)
            server.process_request(requests[3], None)
            self.assertEqual(start.call_count, 3)
            server.finish_request.side_effect = RuntimeError("handler failed")
            server.process_request_thread(requests[1], None)
            server.process_request(requests[4], None)
            self.assertEqual(start.call_count, 4)
            server.handle_error.assert_called_once_with(requests[1], None)

    def test_thread_start_failure_releases_slot(self):
        with patch.object(daemon, "MAX_CLIENTS", 1, create=True):
            server = self.server()
        with patch.object(daemon.threading.Thread, "start", side_effect=RuntimeError("no thread")):
            with self.assertRaises(RuntimeError):
                server.process_request(Mock(), None)
        with patch.object(daemon.threading.Thread, "start") as start:
            server.process_request(Mock(), None)
            start.assert_called_once()

    def test_descriptor_exhaustion_backs_off_and_rate_limits_logs(self):
        for code in (errno.EMFILE, errno.ENFILE):
            with self.subTest(errno=code):
                server = self.server()
                with patch.object(socketserver.UnixStreamServer, "get_request", side_effect=OSError(code, "fds")), \
                        patch.object(daemon.time, "monotonic", side_effect=[0, 0.1, 5]), \
                        patch.object(daemon.time, "sleep") as sleep, patch.object(daemon, "log") as log:
                    for _ in range(3):
                        with self.assertRaises(OSError):
                            server.get_request()
                    self.assertEqual(sleep.call_args_list, [unittest.mock.call(0.1)] * 3)
                    self.assertEqual(log.call_count, 2)

    def test_other_accept_errors_have_no_backoff(self):
        server = self.server()
        with patch.object(socketserver.UnixStreamServer, "get_request", side_effect=OSError(errno.EAGAIN, "retry")), \
                patch.object(daemon.time, "sleep") as sleep, patch.object(daemon, "log") as log:
            with self.assertRaises(OSError):
                server.get_request()
            sleep.assert_not_called()
            log.assert_not_called()


def gui_requests():
    """Exercise the GUI builders with all fans, power fields, CPU options and colors."""
    from PySide6.QtGui import QColor
    from boreas.gui import fans as F, lighting as L, profile as P
    requests = []

    def capture(cmd, **kw):
        requests.append({"cmd": cmd, **kw})
        return {}

    page = SimpleNamespace(
        mode_id=config.MAX_MODES - 1, edits=0, _set_status=Mock(),
        main=SimpleNamespace(status={"mode": config.MAX_MODES - 1}, call=capture),
        fans_apply=Mock(**{"isChecked.return_value": True}),
        power_apply=Mock(**{"isChecked.return_value": True}),
        sliders={k: Mock(slider=Mock(**{"value.return_value": 300}))
                 for k in (*hw.PPT_ATTRS, *hw.NV_ATTRS)},
        cpu_boost_cb=Mock(**{"currentData.return_value": max(hw.CPU_BOOST_MODES, key=len)}),
        cpu_governor_cb=Mock(**{"currentData.return_value": max(hw.CPU_GOVERNORS, key=len)}),
        cpu_temp=Mock(slider=Mock(**{"value.return_value": 95, "maximum.return_value": 96})),
        cpu_floor=Mock(slider=Mock(**{"value.return_value": 300, "minimum.return_value": 1})),
        fw_profile_cb=Mock(**{"currentData.return_value": max(hw.PROFILE_BY_BASE.values(), key=len)}),
        cpu_epp_cb=Mock(**{"currentData.return_value": max(hw.EPP_NAMES, key=len)}),
        cpu_cores=Mock(slider=Mock(**{"value.return_value": 4095, "maximum.return_value": 4096})),
        mode_command=Mock(**{"text.return_value": "x" * 500}),  # kept in the user's settings, not sent
        mode_names={i: f"Mode {i}" for i in range(config.MAX_MODES)},
        editors={fan: SimpleNamespace(curve=[110] * fans.POINTS + [100] * fans.POINTS)
                 for fan in fans.FANS}, curve_ready=set(fans.FANS))
    with patch.object(F, "run_async", side_effect=lambda fn, cb: fn()):
        F.FansWindow._apply(page)
    def capture_lighting(cmd, hold=None, completed=None, **kw):
        return capture(cmd, **kw)

    color = QColor(255, 255, 255)
    window = SimpleNamespace(_show_color2=Mock(), _fit_content=Mock(),
                             main=SimpleNamespace(action=capture_lighting), status={}, color=color, color2=color,
                             profile_id=str(config.MAX_KBD_PROFILES),
                             zone_colors=[color] * L.AURA_ZONE_COUNT,
                             aura_speed=Mock(**{"currentData.return_value": "normal"}))
    window._shown_aura = lambda mode: P.ProfileEditor._shown_aura(window, mode)
    for mode in L.AURA_LABELS:
        window.aura_mode = Mock(**{"currentData.return_value": mode})
        P.ProfileEditor.set_aura(window)
    from boreas.keylayout import LAYOUTS
    P.ProfileEditor.apply_key_colors(window, {key: [255, 255, 255] for key in LAYOUTS["strix17"]["leds"]}, None)
    P.ProfileEditor._write_brightness(window, 3, window.profile_id)
    return requests


class RequestSizeTests(unittest.TestCase):
    def test_fully_populated_gui_requests_fit_comfortably(self):
        requests = gui_requests()
        update = requests[0]
        self.assertEqual(update["cmd"], "update_mode")
        self.assertEqual(set(update["data"]["ppt"]), set(hw.PPT_ATTRS))
        self.assertEqual(set(update["data"]["nv"]), set(hw.NV_ATTRS))
        for fan in fans.FANS:
            self.assertEqual(len(update["data"][f"fan_{fan}"]), 16)
        for request in requests[1:]:
            self.assertEqual(request["profile"], str(config.MAX_KBD_PROFILES))
        # A conservative combined envelope includes aura even though the GUI sends it separately.
        lighting = {"mode": max(aura.ALL_MODES, key=len), "color": [255] * 3,
                    "color2": [255] * 3, "speed": "normal", "zones": [[255] * 3] * aura.ZONE_COUNT}
        requests.append({**update, "data": {**update["data"], "aura": lighting}})
        for request in requests:
            with self.subTest(cmd=request["cmd"], mode=request.get("mode")):
                # Use the real client's serialization, including the newline and encoding.
                sock = Mock()
                sock.__enter__ = Mock(return_value=sock)
                sock.__exit__ = Mock(return_value=False)
                sock.recv.return_value = b'{"ok":true}\n'
                with patch.object(client.socket, "socket", return_value=sock):
                    client.call(**request)
                self.assertLess(len(sock.sendall.call_args.args[0]), 16 * 1024)


class InstallerIsolationTests(unittest.TestCase):
    def test_root_python_calls_are_isolated_except_explicit_source_directory(self):
        # install.sh: the two PySide6 checks and the language list read from the source folder (sys.argv[1])
        for path, expected in (("install.sh", 3), ("tools/install-reviewed.sh", 2)):
            commands = [line for line in (REPO / path).read_text().splitlines()
                        if not line.lstrip().startswith("#") and re.search(r"\bpython3(?:\s|$)", line)]
            isolated = 0
            for line in commands:
                if '(cd "$SRC" && python3' in line:
                    self.assertIn('(cd "$SRC" && python3 -m boreas.ryzen install-choice)', line)
                else:
                    self.assertRegex(line, r"\bpython3 -I -[cm]\b")
                    isolated += 1
            self.assertEqual(isolated, expected)

    def test_pyside_checks_ignore_cwd_and_pythonpath(self):
        script = (REPO / "install.sh").read_text()
        commands = re.findall(r'! (python3 [^\n]+?) 2>/dev/null; then', script)
        self.assertEqual(len(commands), 2)
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "executed"
            (Path(tmp) / "PySide6.py").write_text(f"open({str(marker)!r}, 'w').close()\n")
            for command in commands:
                result = subprocess.run(shlex.split(command), cwd=tmp,
                                        env={**os.environ, "PYTHONPATH": tmp}, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse(marker.exists())


class SetupUmaskTests(unittest.TestCase):
    def test_umask_precedes_file_writes(self):
        script = (REPO / "data/boreas-setup").read_text()
        self.assertRegex(script, r"set -e\numask 022\n")
        self.assertLess(script.index("umask 022"), script.index('> "$MASKED"'))

    def test_setup_files_are_0644_under_umask_000(self):
        try:
            import test_install
        except ImportError:  # run from the repository root, not through discover -s tests
            from tests import test_install
        fixture = test_install.SetupTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        run = subprocess.run
        with patch.object(test_install.subprocess, "run", side_effect=lambda *a, **kw: run(*a, umask=0, **kw)):
            for command in ("enable", "disable"):
                result = fixture.run_setup(command)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(stat.S_IMODE(fixture.masked.stat().st_mode), 0o644)
            self.assertEqual(stat.S_IMODE(fixture.off.stat().st_mode), 0o644)

    def test_setup_tightens_records_an_older_run_left_writable(self):
        try:
            import test_install
        except ImportError:
            from tests import test_install
        fixture = test_install.SetupTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.masked.parent.mkdir(parents=True, exist_ok=True)
        for path in (fixture.masked, fixture.off):
            path.write_text("")
            path.chmod(0o666)
        result = fixture.run_setup("enable", "--keep-off")
        self.assertEqual(result.returncode, 0, result.stderr)
        for path in (fixture.masked, fixture.off):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644, path)


class ProcessNameTests(unittest.TestCase):
    def test_comm_replaces_nonprintable_characters_and_limits_length(self):
        self.assertEqual(gpu.clean_comm("a\nb\tc\x00d\x1be\x7ff\u200bg\u202e"), "a?b?c?d?e?f?g?")
        self.assertEqual(gpu.clean_comm("<b>" + "x" * 30), "<b>" + "x" * 12)
        self.assertEqual(gpu.clean_comm("Türkçe"), "Türkçe")

    def test_proc_comm_removes_only_the_kernel_newline(self):
        with patch("builtins.open", return_value=io.StringIO("\n<b>\tname\n\n")):
            self.assertEqual(gpu._comm("123"), "?<b>?name?")

    def test_gui_tooltip_escapes_process_markup(self):
        from boreas.gui.app import gpu_users_summary
        from boreas.gui.app import plain_tip
        apps, names = gpu_users_summary(["<b>&game(12)"])
        self.assertEqual(apps, 1)
        self.assertEqual(plain_tip("cardwire\n" + names), "<qt>cardwire<br>&lt;b&gt;&amp;game(12)</qt>")
        # without markup the list stays plain text: "&" and quotes show as written, no entities
        self.assertEqual(plain_tip(gpu_users_summary(["Baldur's Gate(7)", "a&b(8)"])[1]),
                         "Baldur's Gate(7), a&b(8)")


class KeyboardCommandSecurityTests(unittest.TestCase):
    """Run real JSON dispatch without requiring permission to bind a Unix socket."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = config.Config(os.path.join(tmp.name, "config.json"))
        cfg.fresh = False
        self.service = daemon.Daemon(cfg)

    def exchange(self, requests):
        wire = b"".join((json.dumps(req) + "\n").encode() for req in requests)
        sock = ScriptedSocket([(0, wire)])
        with patch.object(daemon, "log"):
            daemon.Handler(sock, None, SimpleNamespace(daemon_obj=self.service))
        return [json.loads(line) for line in sock.written.splitlines()]

    def test_all_profile_commands_roundtrip_over_json(self):
        d = self.service
        d.cfg["aura"] = {"mode": "static", "color": [1, 2, 3]}
        with patch.object(d, "apply_aura"), patch.object(hw, "set_kbd_brightness"), \
                patch.object(daemon.games, "running_candidates", return_value=["game.exe"]):
            replies = self.exchange([
                {"cmd": "kbd_profile_save", "name": "Game"},
                {"cmd": "game_bind", "match": r"C:\Games\GAME.EXE", "profile": "1"},
                {"cmd": "processes"}, {"cmd": "kbd_profile_apply", "id": "1"},
                {"cmd": "game_unbind", "match": "GAME.EXE"},
                {"cmd": "kbd_profile_delete", "id": "1"}])
        self.assertEqual(replies, [{"ok": True, "id": "1"}, {"ok": True},
                                   {"ok": True, "processes": ["game.exe"]},
                                   {"ok": True}, {"ok": True}, {"ok": True}])
        self.assertEqual(config.Config(d.cfg.path)["kbd_profiles"], {})

    def test_missing_arguments_are_short_english_errors_not_faults(self):
        requests = [{"cmd": "kbd_profile_save"}, {"cmd": "kbd_profile_save", "name": "Game"},
                    {"cmd": "kbd_profile_apply"}, {"cmd": "kbd_profile_delete"},
                    {"cmd": "game_bind"}, {"cmd": "game_bind", "match": "game", "profile": "1"},
                    {"cmd": "game_unbind"}]
        expected = ["Invalid keyboard profile name", "No keyboard lighting to save", "Unknown keyboard profile",
                    "Unknown keyboard profile", "Invalid game executable name", "Unknown keyboard profile",
                    "Invalid game executable name"]
        with patch.object(daemon, "log") as log:
            # exchange normally suppresses logs; inspect them here to detect fault tracebacks.
            sock = ScriptedSocket([(0, b"".join((json.dumps(r) + "\n").encode() for r in requests))])
            daemon.Handler(sock, None, SimpleNamespace(daemon_obj=self.service))
        self.assertEqual([json.loads(line) for line in sock.written.splitlines()],
                         [{"ok": False, "error": error} for error in expected])
        self.assertEqual(log.call_count, len(requests))
        self.assertTrue(all("Traceback" not in call.args[0] for call in log.call_args_list))

    def test_wrong_argument_types_are_value_errors_and_do_not_mutate_config(self):
        d = self.service
        d.cfg["aura"] = {"mode": "static", "color": [1, 2, 3]}
        before = json.dumps(d.cfg.data, sort_keys=True)
        requests = []
        for bad in (None, True, 1, [], {}):
            requests.extend((
                {"cmd": "kbd_profile_save", "name": bad},
                {"cmd": "kbd_profile_save", "name": "Game", "id": bad},
                {"cmd": "kbd_profile_apply", "id": bad},
                {"cmd": "kbd_profile_delete", "id": bad},
                {"cmd": "game_bind", "match": bad, "profile": "1"},
                *([{"cmd": "game_bind", "match": "game", "profile": bad}] if bad is not None else []),
                {"cmd": "game_unbind", "match": bad}))
        for request in requests:
            if request == {"cmd": "kbd_profile_apply", "id": None}:
                self.assertEqual(d.handle(request), {})
                self.assertEqual(json.dumps(d.cfg.data, sort_keys=True), before)
                continue
            with self.subTest(request=request), self.assertRaises(ValueError):
                d.handle(request)
        self.assertEqual(json.dumps(d.cfg.data, sort_keys=True), before)

    def test_game_mode_battery_profile_and_full_charge_commands_roundtrip_over_json(self):
        d = self.service
        d.cfg["aura"] = {"mode": "static", "color": [1, 2, 3]}
        with patch.object(d, "apply_aura"), patch.object(hw, "set_kbd_brightness"), \
                patch.object(hw, "set_profile"), patch.object(hw, "set_charge_limit", return_value=100):
            replies = self.exchange([
                {"cmd": "kbd_profile_save", "name": "Game"},
                {"cmd": "game_bind", "match": "game.exe", "profile": "1", "mode": 1},
                {"cmd": "game_bind", "match": "other.exe"},
                {"cmd": "set_game_defaults", "mode": 2, "profile": "1"},
                {"cmd": "set_battery_kbd_profile", "profile": "1"},
                {"cmd": "set_source_mode", "source": "battery", "mode": 2},
                {"cmd": "set_game_defaults"}, {"cmd": "set_battery_kbd_profile"}])
        self.assertEqual(replies, [{"ok": True, "id": "1"}] + [{"ok": True}] * 7)
        loaded = config.Config(d.cfg.path)
        self.assertEqual(loaded["game_profiles"], [{"match": "game.exe", "profile": "1", "mode": 1},
                                                   {"match": "other.exe", "profile": None, "mode": None}])
        self.assertEqual((loaded["game_mode"], loaded["game_profile"], loaded["battery_kbd_profile"]),
                         (None, None, None))

    def test_game_rules_roundtrip_over_json(self):
        d = self.service
        with patch.object(hw, "set_profile"):
            replies = self.exchange([
                {"cmd": "game_bind", "match": "@any", "mode": 1},
                {"cmd": "game_bind", "match": "@steam:730"},
                {"cmd": "game_bind", "match": "@path:/opt/Game/bin/game"},
                {"cmd": "game_bind", "match": "@steam:7a"},
                {"cmd": "game_bind", "match": "@path:../x"},
                {"cmd": "game_unbind", "match": "@any"}])
        self.assertEqual(replies, [{"ok": True}] * 3 + [{"ok": False, "error": "Invalid Steam app ID"},
                                                        {"ok": False, "error": "Invalid program path"},
                                                        {"ok": True}])
        self.assertEqual(config.Config(d.cfg.path)["game_profiles"], [
            {"match": "@steam:730", "profile": None, "mode": None},
            {"match": "@path:/opt/Game/bin/game", "profile": None, "mode": None}])

    def test_new_commands_reject_bad_types_and_unknown_ids_without_mutating_config(self):
        d = self.service
        d.cfg["aura"] = {"mode": "static", "color": [1, 2, 3]}
        with patch.object(d, "apply_aura"), patch.object(hw, "set_kbd_brightness"):
            d.handle({"cmd": "kbd_profile_save", "name": "Game"})
        before = json.dumps(d.cfg.data, sort_keys=True)
        requests = [{"cmd": "game_bind"}, {"cmd": "set_source_mode"}, {"cmd": "charge_full_once"}]
        for bad in (True, 1, [], {}, "9", "", 99, -1, 1.5):
            requests += [{"cmd": "game_bind", "match": "game", "profile": bad},
                         {"cmd": "game_bind", "match": "game", "mode": bad},
                         {"cmd": "set_game_defaults", "profile": bad}, {"cmd": "set_game_defaults", "mode": bad},
                         {"cmd": "set_battery_kbd_profile", "profile": bad},
                         {"cmd": "set_source_mode", "source": "ac", "mode": bad},
                         {"cmd": "set_source_mode", "source": bad, "mode": 0}]
        requests += [{"cmd": "set_source_mode", "source": "ac", "mode": None},
                     {"cmd": "set_source_mode", "source": None, "mode": 0}]
        requests += [{"cmd": "charge_full_once", "on": bad} for bad in (None, 1, 0, "true", [], {})]
        for request in requests:
            mode = request.get("mode")
            good_mode = type(mode) is int and mode in (0, 1, 2)      # the built-in modes exist
            if request["cmd"] == "set_source_mode":
                if request.get("source") in ("ac", "battery") and good_mode:
                    continue
            elif request.get("profile") == "1" or (good_mode and request["cmd"] != "charge_full_once"):
                continue            # valid ids (profile 1 exists)
            with self.subTest(request=request), self.assertRaises(ValueError):
                d.handle(request)
        self.assertEqual(json.dumps(d.cfg.data, sort_keys=True), before)
        self.assertFalse(d.full_once)

    def test_system_card_commands_reject_bad_types_without_mutating_config(self):
        from boreas import syspower
        d = self.service
        before = json.dumps(d.cfg.data, sort_keys=True)
        requests = []
        for bad in (True, 1, 0, [], {}, 1.5, "on", ""):
            if type(bad) is not bool:
                requests += [{"cmd": "set_lid_keep_awake", "value": bad}, {"cmd": "set_powerd_battery", "value": bad}]
            if type(bad) is not int:      # 0, 1 and 2 are the built-in modes
                requests.append({"cmd": "set_source_mode", "source": "usbc", "mode": bad})
            if not isinstance(bad, str):
                requests.append({"cmd": "set_mem_sleep", "value": bad})
        requests += [{"cmd": "set_lid_keep_awake"}, {"cmd": "set_powerd_battery"},
                     {"cmd": "set_lid_keep_awake", "value": None}, {"cmd": "set_powerd_battery", "value": None},
                     {"cmd": "set_mem_sleep", "value": "../../x"}, {"cmd": "set_mem_sleep", "value": "deep\nmem"},
                     {"cmd": "set_source_mode", "source": "usbc", "mode": 99}]
        with patch.object(syspower, "start_lid_inhibitor") as spawn, \
                patch.object(syspower, "mem_sleep_options", return_value=["s2idle", "deep"]), \
                patch.object(syspower, "set_mem_sleep", wraps=syspower.set_mem_sleep), \
                patch.object(syspower.hw, "write") as write, patch.object(d, "powerd_kick") as kick:
            for request in requests:
                with self.subTest(request=request), self.assertRaises(ValueError):
                    d.handle(request)
        spawn.assert_not_called()
        write.assert_not_called()
        kick.assert_not_called()
        self.assertEqual(json.dumps(d.cfg.data, sort_keys=True), before)

    def test_system_card_commands_roundtrip_over_json(self):
        from boreas import syspower
        d = self.service
        with patch.object(syspower, "set_mem_sleep") as sleep_write, \
                patch.object(syspower, "start_lid_inhibitor") as spawn, \
                patch.object(d, "powerd_kick") as kick, patch.object(d, "apply_mode"):
            replies = self.exchange([
                {"cmd": "set_mem_sleep", "value": "deep"},
                {"cmd": "set_lid_keep_awake", "value": True},
                {"cmd": "set_powerd_battery", "value": True},
                {"cmd": "set_source_mode", "source": "usbc", "mode": 2}])
        self.assertEqual(replies, [{"ok": True}] * 4)
        sleep_write.assert_called_once_with("deep")
        kick.assert_called_once()
        self.assertEqual(spawn.call_count, 1 if d.lid_present else 0)
        loaded = config.Config(d.cfg.path)
        self.assertEqual((loaded["mem_sleep"], loaded["lid_keep_awake"], loaded["powerd_battery_stop"],
                          loaded["mode_usbc"]), ("deep", True, True, 2))
        d.system_shutdown()

    def test_full_charge_command_roundtrips_over_json(self):
        d = self.service
        with patch.object(hw, "battery_info", return_value={"limit": 80, "status": "Charging", "capacity": 50}), \
                patch.object(hw, "set_charge_limit", return_value=100) as write:
            replies = self.exchange([{"cmd": "charge_full_once", "on": True}, {"cmd": "charge_full_once", "on": False}])
        self.assertEqual(replies, [{"ok": True}, {"ok": True}])
        self.assertFalse(d.full_once)
        self.assertEqual([c.args for c in write.call_args_list], [(100,), (80,)])

    def test_profile_redesign_commands_roundtrip_and_reject_duplicate_names_over_json(self):
        d = self.service
        d.cfg["aura"] = {"mode": "static", "color": [1, 2, 3]}
        d.cfg["kbd_brightness"] = 2
        with patch.object(d, "apply_aura"), patch.object(hw, "set_kbd_brightness", return_value=0):
            replies = self.exchange([
                {"cmd": "kbd_profile_save", "name": "Desk"},
                {"cmd": "kbd_profile_rename", "id": "1", "name": "  Work  "},
                {"cmd": "kbd_profile_duplicate", "id": "1", "name": "Work copy"},
                {"cmd": "kbd_profile_save", "name": "  WORK  "},
                {"cmd": "kbd_profile_rename", "id": "2", "name": "work"},
                {"cmd": "kbd_profile_duplicate", "id": "1", "name": "WORK COPY"},
                {"cmd": "set_aura", "mode": "breathe", "color": [7, 8, 9], "speed": "fast"},
                {"cmd": "set_kbd", "brightness": 0},
                {"cmd": "kbd_profile_apply", "id": None}])
        collision = {"ok": False, "error": "A keyboard profile with this name already exists"}
        self.assertEqual(replies, [{"ok": True, "id": "1"}, {"ok": True}, {"ok": True, "id": "2"},
                                   collision, collision, collision, {"ok": True}, {"ok": True}, {"ok": True}])
        loaded = config.Config(d.cfg.path)
        self.assertIsNone(loaded["kbd_profile_active"])
        self.assertEqual(loaded["kbd_profiles"]["1"]["name"], "Work")
        self.assertEqual(loaded["kbd_profiles"]["1"]["aura"]["color"], [1, 2, 3])
        self.assertEqual(loaded["kbd_profiles"]["2"]["aura"]["mode"], "breathe")
        self.assertEqual(loaded["kbd_profiles"]["2"]["brightness"], 0)
        # "No profile" is back to the lighting from before the first profile
        self.assertEqual((loaded["aura"], loaded["kbd_brightness"]), ({"mode": "static", "color": [1, 2, 3]}, 2))

    def test_rename_duplicate_missing_and_wrong_arguments_are_errors_without_mutation(self):
        d = self.service
        d.cfg["aura"] = {"mode": "static", "color": [1, 2, 3]}
        d.handle({"cmd": "kbd_profile_save", "name": "Desk"})
        before = json.dumps(d.cfg.data, sort_keys=True)
        for command in ("kbd_profile_rename", "kbd_profile_duplicate"):
            requests = [{"cmd": command}, {"cmd": command, "id": "1"}]
            expected = ["Unknown keyboard profile", "Invalid keyboard profile name"]
            for bad in (None, True, 1, [], {}, "", "a\nb", "a\0b", "a\u202eb", "x" * 41):
                requests.append({"cmd": command, "id": "1", "name": bad})
                expected.append("Invalid keyboard profile name")
            for bad in (None, True, 1, [], {}, "", "99"):
                requests.append({"cmd": command, "id": bad, "name": "Valid"})
                expected.append("Unknown keyboard profile")
            with self.subTest(command=command):
                self.assertEqual(self.exchange(requests), [{"ok": False, "error": error} for error in expected])
                self.assertEqual(json.dumps(d.cfg.data, sort_keys=True), before)
                self.assertEqual(config.Config(d.cfg.path).data, d.cfg.data)

    def test_large_decimal_ids_load_sort_and_increment_without_int_limit_errors(self):
        d = self.service
        huge = "9" * 5000
        d.cfg["kbd_profiles"] = {huge: {"name": "Huge", "aura": {"mode": "static", "color": [1, 2, 3]},
                                       "brightness": None}}
        d.cfg.save()
        loaded = config.Config(d.cfg.path)
        self.assertIn(huge, loaded["kbd_profiles"])
        d.cfg = loaded
        d.cfg["aura"] = {"mode": "static", "color": [3, 2, 1]}
        next_id = d.handle({"cmd": "kbd_profile_save", "name": "Next"})["id"]
        self.assertEqual(next_id, "1" + "0" * 5000)
        with patch.object(hw, "get_attr", return_value=None), patch.object(hw, "temps", return_value={}), \
                patch.object(daemon.gpu, "supported", return_value=False), patch.object(d, "gpu_temp", return_value=None):
            self.assertEqual([p["id"] for p in d.status()["kbd_profiles"]], [huge, next_id])


class DiagnosticsCommandSecurityTests(unittest.TestCase):
    """The diagnostics command reads what the service chooses: nothing in a request names a path."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = config.Config(os.path.join(tmp.name, "config.json"))
        cfg.fresh = False
        self.service = daemon.Daemon(cfg)

    def exchange(self, wire):
        sock = ScriptedSocket([(0, wire)])
        with patch.object(daemon, "log"):
            daemon.Handler(sock, None, SimpleNamespace(daemon_obj=self.service))
        return [json.loads(line) for line in sock.written.splitlines()]

    def test_extra_keys_never_reach_the_builder(self):
        seen = []
        with patch.object(daemon.diagnostics, "build",
                          lambda status, *args, **kw: seen.append((args, kw)) or "TEXT"):
            replies = self.exchange((json.dumps({"cmd": "diagnostics", "path": "/etc/shadow",
                                                 "cmd_line": ["sh", "-c", "id"], "journal": "yes"}) + "\n").encode())
        self.assertEqual(replies, [{"ok": True, "text": "TEXT"}])
        self.assertEqual(seen, [((), {"journal": True})])

    def test_request_size_limit_still_applies(self):
        with patch.object(daemon.diagnostics, "build", side_effect=AssertionError("must not run")):
            big = json.dumps({"cmd": "diagnostics", "pad": "x" * (daemon.MAX_REQUEST + 10)}).encode() + b"\n"
            replies = self.exchange(big)
        self.assertEqual(replies, [{"ok": False, "error": "Request too large"}])


class GpuTuneFieldTests(unittest.TestCase):
    """GPU tuning values arrive over the socket: only the known names, as bounded ints."""

    def test_unknown_or_non_int_fields_are_refused(self):
        bad = [{"gpu_tune": {"extra": 1}}, {"gpu_tune": {"core_offset": "50"}}, {"gpu_tune": {"core_lock": 1.5}},
               {"gpu_tune": {"mem_lock": True}}, {"gpu_tune": ["core_offset"]}, {"gpu_apply": "yes"},
               {"gpu_tune": {"core_lock": 99999}}]
        for data in bad:
            with self.subTest(data=data), self.assertRaises(ValueError):
                config.check_mode_fields(data)

    def test_stored_values_outside_the_caps_are_dropped(self):
        entry = config.sanitize_mode({"base": 0, "name": "x", "gpu_apply": 1,
                                      "gpu_tune": {"core_offset": 900, "mem_offset": -100, "cmd": "id"}})
        self.assertIs(entry["gpu_apply"], False)
        self.assertEqual(entry["gpu_tune"], {"mem_offset": -100})


if __name__ == "__main__":
    unittest.main()


class DeviceCommandSecurityTests(unittest.TestCase):
    """The hardware switches: the only stored path root writes through, and the raw WMI whitelist."""

    PORT = "/sys/devices/pci0000:00/usb3/3-0:1.0/usb3-port1"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = os.path.join(tmp.name, "root")
        patcher = patch.object(hw, "ROOT", self.root)
        patcher.start()
        self.addCleanup(patcher.stop)
        for path, value in ((self.PORT + "/disable", "0"), (self.PORT + "/connect_type", "not used"),
                            (hw.DEBUGFS_WMI + "/dsts", "DSTS(0x600c2) = 0x10007"),
                            (hw.DEBUGFS_WMI + "/devs", "DEVS(0x600c2, 0x0) = 0x1")):
            os.makedirs(os.path.dirname(self.root + path), exist_ok=True)
            Path(self.root + path).write_text(value + "\n")
        # a target outside sysfs that a hostile entry could try to reach through a link
        self.victim = os.path.join(tmp.name, "victim")
        os.makedirs(self.victim)
        Path(self.victim + "/disable").write_text("0\n")
        os.makedirs(self.root + "/sys/devices/evil", exist_ok=True)
        os.symlink(self.victim, self.root + "/sys/devices/evil/usb1-port1")
        self.config_path = os.path.join(tmp.name, "config.json")

    def service(self, stored):
        Path(self.config_path).write_text(json.dumps(stored))
        cfg = config.Config(self.config_path)
        cfg.fresh = False
        with patch.object(daemon, "log"):
            d = daemon.Daemon(cfg)
        self.addCleanup(d.key_listener.stop)
        return d

    def test_hostile_camera_ports_never_reach_a_write_outside_sys_devices(self):
        hostile = ["/etc/shadow", "../../etc/usb1-port1", "/sys/devices/../../etc/usb1-port1",
                   "/sys/devices/evil/usb1-port1", "/sys/devices/x/usb1-port1/../../../etc/usb1-port1",
                   "/sys/devices/a/usb1-port1\x00", self.PORT]
        d = self.service({"camera_off": True, "camera_ports": hostile})
        self.assertEqual(d.cfg["camera_ports"], ["/sys/devices/evil/usb1-port1", self.PORT])
        written = []
        real_write = hw.write

        def record(path, value):
            written.append(path)
            real_write(path, value)
        with patch.object(hw, "write", side_effect=record), patch.object(daemon, "log"):
            d.apply_extras()
            d.handle({"cmd": "set_device", "name": "camera", "enabled": True})
        self.assertEqual(written, [self.PORT + "/disable"] * 2)
        self.assertEqual(Path(self.victim + "/disable").read_text(), "0\n")

    def test_device_and_key_commands_roundtrip_over_json(self):
        d = self.service({})
        requests = [{"cmd": "set_aura_key", "value": "mic_mute"}, {"cmd": "set_aura_key", "value": ["open"]},
                    {"cmd": "set_device", "name": "../camera", "enabled": False},
                    {"cmd": "set_device", "name": "camera", "enabled": "false"},
                    {"cmd": "set_boot_sound", "value": True}, {"cmd": "set_backlight", "percent": "100"},
                    {"cmd": "wait_key", "since": 0, "since_seq": 0, "timeout": 0},
                    {"cmd": "wait_key", "since": 0, "since_seq": -1, "timeout": 0}]
        sock = ScriptedSocket([(0, b"".join((json.dumps(r) + "\n").encode() for r in requests))])
        with patch.object(daemon, "log"):
            daemon.Handler(sock, None, SimpleNamespace(daemon_obj=d))
        replies = [json.loads(line) for line in sock.written.splitlines()]
        self.assertEqual(replies[0], {"ok": True})
        self.assertEqual([r["ok"] for r in replies[1:6]], [False] * 5)
        self.assertEqual(replies[6], {"ok": True, "open": 0, "seq": 0, "events": []})
        self.assertFalse(replies[7]["ok"])
        self.assertEqual(config.Config(self.config_path)["aura_key"], "mic_mute")
        self.assertEqual(Path(self.root + self.PORT + "/disable").read_text(), "0\n")

    def test_the_wmi_device_id_written_is_always_the_constant(self):
        d = self.service({})
        written = []
        real_write = hw.write

        def record(path, value):
            written.append((path, str(value)))
            real_write(path, value)
        with patch.object(hw, "write", side_effect=record), patch.object(daemon, "log"):
            d.handle({"cmd": "set_status_led_control", "value": True})
            with self.assertRaises(OSError):   # the fake firmware does not change: the read back fails
                d.handle({"cmd": "set_status_led", "value": False, "dev_id": "0x00120057", "devid": 1,
                          "ctrl_param": 255})
        ids = [value for path, value in written if path.endswith("/dev_id")]
        self.assertTrue(ids)
        self.assertEqual(set(ids), {"0x000600c2"})
        self.assertEqual([value for path, value in written if path.endswith("/ctrl_param")], ["0"])
        self.assertTrue(all(path.startswith(hw.DEBUGFS_WMI + "/") for path, _ in written))
