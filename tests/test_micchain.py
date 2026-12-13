"""The virtual microphone (boreas/micchain.py, boreas/gui/mic.py). Offline: no PipeWire, no systemd;
every command goes to a fake runner."""

import ast
import itertools
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("BOREAS_SOCKET", os.path.join(tempfile.mkdtemp(prefix="boreas-nosock-"), "sock"))
os.environ["BOREAS_NO_UPDATE_CHECK"] = "1"
os.environ.setdefault("XDG_CONFIG_HOME", tempfile.mkdtemp(prefix="boreas-config-"))
ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)

from boreas import micchain as M  # noqa: E402
from boreas.translations import MESSAGES  # noqa: E402

PLUGINS = {"rnnoise": "/usr/lib/ladspa/librnnoise_ladspa.so", "deepfilter": "/usr/lib/ladspa/libdeep_filter_ladspa.so",
           "pitch": "/usr/lib/ladspa/pitch_scale_1193.so", "reverb": True}
NONE = {"rnnoise": None, "deepfilter": None, "pitch": None, "reverb": True}


def balanced(text: str) -> bool:
    """A small SPA-JSON tokenizer: quotes closed, brackets and braces paired, no stray text in strings."""
    stack, i = [], 0
    pairs = {"}": "{", "]": "["}
    while i < len(text):
        ch = text[i]
        if ch == "#":
            i = text.find("\n", i)
            if i < 0:
                break
            continue
        if ch == '"':
            end = text.find('"', i + 1)
            if end < 0 or "\n" in text[i:end]:
                return False
            i = end + 1
            continue
        if ch in "{[":
            stack.append(ch)
        elif ch in "}]":
            if not stack or stack.pop() != pairs[ch]:
                return False
        i += 1
    return not stack


ALLOWED_LINE = re.compile(
    r'^\s*('
    r'# Written by Boreas\. Changes here are replaced by the microphone window\.'
    r'|[{}\[\]]+'
    r'|[a-z.*-]+ = \{'
    r'|[a-z.*-]+ = \['
    r'|[a-z.*-]+ = [a-z0-9/-]+'
    r'|\{ name = libpipewire-module-[a-z-]+( args = \{ \} flags = \[ ifexists nofail \])? \}'
    r'|\{ name = libpipewire-module-filter-chain'
    r'|(node\.description|media\.name|name|label|plugin|node\.name|target\.object) = "[A-Za-z0-9_.:/ -]+"'
    r'|type = (builtin|ladspa)'
    r'|(config|control) = \{( "[A-Za-z0-9 ()%-]+" = -?\d+\.\d+(e-?\d+)?)+ \}'
    r'|\{ output = "[a-z0-9_]+:[A-Za-z0-9 ]+" input = "[a-z0-9_]+:[A-Za-z0-9 ]+" \}'
    r'|(inputs|outputs) = \[ "[a-z_]+:[A-Za-z]+" \]'
    r'|audio\.channels = 1|audio\.position = \[ MONO \]|node\.passive = true|media\.class = Audio/Source'
    r')\s*$')


class SanitizeTests(unittest.TestCase):
    def test_defaults_and_broken_input(self):
        for raw in (None, "", "{not json", "[1, 2]", 5, b"\xff", {"enabled": "yes"}):
            with self.subTest(raw=raw):
                self.assertEqual(M.sanitize(raw), M.DEFAULTS)
        self.assertFalse(M.DEFAULTS["enabled"])     # off until the user turns it on

    def test_each_key_is_checked(self):
        cfg = M.sanitize({"echo_ms": 5, "eq_gains": [1, 2, 3, 4], "source": '"; rm -rf ~', "noise": "x",
                          "noise_strength": 101, "echo_mix": -1, "reverb_mix": 1e9, "pitch_semitones": 13,
                          "gain_db": -21, "eq_preset": "loud", "autostart": 1, "pitch_on": "true"})
        self.assertEqual(cfg["echo_ms"], 50)
        self.assertEqual(cfg["eq_gains"], [0.0] * 5)
        self.assertEqual(cfg["source"], "default")
        self.assertEqual(cfg["noise"], "rnnoise")
        # numbers out of range are clamped
        self.assertEqual((cfg["noise_strength"], cfg["echo_mix"], cfg["reverb_mix"], cfg["pitch_semitones"],
                          cfg["gain_db"]), (100, 0, 100, 12, -20))
        for key in ("eq_preset", "autostart", "pitch_on"):
            self.assertEqual(cfg[key], M.DEFAULTS[key], key)
        self.assertEqual(M.sanitize({"echo_ms": "500", "gain_db": True})["echo_ms"], 250)
        self.assertEqual(M.sanitize({"gain_db": True})["gain_db"], 0)

    def test_valid_values_are_kept(self):
        raw = {"enabled": True, "autostart": True, "source": "alsa_input.pci-0000_08_00.6.analog-stereo",
               "noise": "deepfilter", "noise_strength": 80, "eq_on": True, "eq_preset": "custom",
               "eq_gains": [12, -12, 0.25, 3, -6.5], "echo_on": True, "echo_ms": 1000, "echo_mix": 0,
               "reverb_on": True, "reverb_mix": 100, "pitch_on": True, "pitch_semitones": -12, "gain_db": 12}
        cfg = M.sanitize(json.dumps(raw))
        self.assertEqual(cfg["eq_gains"], [12.0, -12.0, 0.2, 3.0, -6.5])
        raw["eq_gains"] = cfg["eq_gains"]
        self.assertEqual(cfg, raw)

    def test_gains_are_clamped_and_nan_refused(self):
        self.assertEqual(M.sanitize({"eq_gains": [99, -99, 0, 0, 0]})["eq_gains"], [12.0, -12.0, 0.0, 0.0, 0.0])
        self.assertEqual(M.sanitize({"eq_gains": [float("nan"), 0, 0, 0, 0]})["eq_gains"], [0.0] * 5)
        self.assertEqual(M.sanitize({"eq_gains": [True, 0, 0, 0, 0]})["eq_gains"], [0.0] * 5)


class RenderTests(unittest.TestCase):
    FLAGS = ("eq_on", "echo_on", "reverb_on", "pitch_on")

    def combos(self):
        for bits in itertools.product((False, True), repeat=len(self.FLAGS)):
            for noise in M.NOISE_MODELS:
                for plugins in (PLUGINS, NONE):
                    cfg = M.sanitize({**dict(zip(self.FLAGS, bits)), "noise": noise, "pitch_semitones": 5,
                                      "enabled": True})
                    yield cfg, plugins

    def test_closed_chain_is_the_copy_and_gain_only(self):
        nodes, links = M.graph(M.sanitize({"noise": "off"}), PLUGINS)
        self.assertEqual([n["name"] for n in nodes], ["boreas_in", "boreas_out"])
        self.assertEqual(links, [("boreas_in:Out", "boreas_out:In 1")])

    def test_every_combination_parses_and_links_real_nodes(self):
        for cfg, plugins in self.combos():
            with self.subTest(cfg=cfg, plugins=bool(plugins["rnnoise"])):
                text = M.render_conf(cfg, plugins)
                self.assertTrue(balanced(text))
                nodes, links = M.graph(cfg, plugins)
                names = [n["name"] for n in nodes]
                self.assertEqual(len(names), len(set(names)))
                # the graph input feeds one filter only: the chain always starts with the copy node
                self.assertEqual(names[0], "boreas_in")
                self.assertEqual(nodes[0]["label"], "copy")
                self.assertEqual(names[-1], "boreas_out")
                inputs = [dst for _src, dst in links]
                self.assertEqual(len(inputs), len(set(inputs)), "an input port takes one link")
                for src, dst in links:
                    self.assertIn(src.split(":")[0], names)
                    self.assertIn(dst.split(":")[0], names)
                for line in text.splitlines():
                    self.assertRegex(line, ALLOWED_LINE)

    def test_missing_plugins_add_no_node(self):
        cfg = M.sanitize({"noise": "rnnoise", "pitch_on": True, "pitch_semitones": 4})
        names = [n["name"] for n in M.graph(cfg, NONE)[0]]
        self.assertNotIn("noise", names)
        self.assertNotIn("pitch", names)
        self.assertNotIn("ladspa", M.render_conf(cfg, NONE))
        names = [n["name"] for n in M.graph(cfg, PLUGINS)[0]]
        self.assertIn("noise", names)
        self.assertIn("pitch", names)

    def test_pitch_zero_adds_no_node_and_semitones_become_a_ratio(self):
        self.assertNotIn("pitch", [n["name"] for n in M.graph(M.sanitize({"pitch_on": True}), PLUGINS)[0]])
        params = M.live_params(M.sanitize({"pitch_on": True, "pitch_semitones": 12}), PLUGINS)
        self.assertAlmostEqual(params["pitch:Pitch co-efficient"], 2.0)
        params = M.live_params(M.sanitize({"pitch_on": True, "pitch_semitones": -12}), PLUGINS)
        self.assertAlmostEqual(params["pitch:Pitch co-efficient"], 0.5)

    def test_source_line_only_for_a_chosen_microphone(self):
        self.assertNotIn("target.object", M.render_conf(M.sanitize({}), NONE))
        text = M.render_conf(M.sanitize({"source": "alsa_input.usb-1"}), NONE)
        self.assertIn('target.object = "alsa_input.usb-1"', text)
        self.assertNotIn("rm -rf", M.render_conf({"source": '"; rm -rf ~'}, NONE))

    def test_plugin_paths_from_outside_are_refused(self):
        bad = {"rnnoise": '/x.so" } { evil', "pitch": "/usr/lib/../x.so", "deepfilter": "relative.so"}
        for noise in ("rnnoise", "deepfilter"):
            cfg = M.sanitize({"noise": noise, "pitch_on": True, "pitch_semitones": 2})
            self.assertEqual([n["type"] for n in M.graph(cfg, bad)[0]], ["builtin", "builtin"])

    def test_echo_and_gain_values(self):
        params = M.live_params(M.sanitize({"echo_on": True, "echo_ms": 500, "echo_mix": 40, "gain_db": -20}))
        self.assertAlmostEqual(params["echo_delay:Delay (s)"], 0.5)
        self.assertAlmostEqual(params["echo_mix:Gain 2"], 0.4)
        self.assertAlmostEqual(params["boreas_out:Gain 1"], 0.1)

    def test_live_params_name_nodes_and_controls_of_the_file(self):
        for cfg, plugins in self.combos():
            text = M.render_conf(cfg, plugins)
            for key in M.live_params(cfg, plugins):
                node, control = key.split(":", 1)
                self.assertIn(f'name = "{node}"', text)
                self.assertIn(f'"{control}" = ', text)

    def test_eq_presets_and_custom(self):
        cfg = M.sanitize({"eq_on": True, "eq_preset": "bass_cut", "eq_gains": [5, 5, 5, 5, 5]})
        self.assertEqual(M.eq_gains(cfg), list(M.EQ_PRESETS["bass_cut"]))
        cfg = M.sanitize({"eq_on": True, "eq_preset": "custom", "eq_gains": [5, 5, 5, 5, 5]})
        self.assertEqual(M.live_params(cfg)["eq3:Gain"], 5.0)

    def test_structure_ignores_values(self):
        a = M.sanitize({"echo_on": True, "echo_ms": 100})
        b = M.sanitize({"echo_on": True, "echo_ms": 900, "gain_db": 5})
        self.assertEqual(M.structure(a, PLUGINS), M.structure(b, PLUGINS))
        self.assertNotEqual(M.structure(a, PLUGINS), M.structure(M.sanitize({}), PLUGINS))
        self.assertNotEqual(M.structure(a, PLUGINS), M.structure({**a, "source": "alsa_input.x"}, PLUGINS))


class PluginTests(unittest.TestCase):
    def test_found_by_file_name_in_the_given_folders(self):
        with tempfile.TemporaryDirectory() as one, tempfile.TemporaryDirectory() as two:
            self.assertEqual(M.plugins_available([one, two]), NONE)
            open(os.path.join(two, "librnnoise_ladspa.so"), "w").close()
            open(os.path.join(one, "pitch_scale_1193.so"), "w").close()
            found = M.plugins_available([one, two])
            self.assertEqual(found["rnnoise"], os.path.join(two, "librnnoise_ladspa.so"))
            self.assertEqual(found["pitch"], os.path.join(one, "pitch_scale_1193.so"))
            self.assertIsNone(found["deepfilter"])
            self.assertTrue(found["reverb"])

    def test_ladspa_path_is_searched_first(self):
        with tempfile.TemporaryDirectory() as folder:
            open(os.path.join(folder, "libdeep_filter_ladspa.so"), "w").close()
            with patch.dict(os.environ, {"LADSPA_PATH": folder}):
                self.assertEqual(M.ladspa_dirs()[0], folder)
                self.assertEqual(M.plugins_available()["deepfilter"], os.path.join(folder, "libdeep_filter_ladspa.so"))


class Runner:
    """A fake subprocess.run: records argv lists, answers from a table."""

    def __init__(self, active=True, dump=None, fail=()):
        self.calls = []
        self.active = active
        self.dump = dump if dump is not None else DUMP
        self.fail = set(fail)

    def __call__(self, argv, **kwargs):
        assert isinstance(argv, list), argv
        assert not kwargs.get("shell"), kwargs
        assert kwargs.get("timeout") == M.TIMEOUT
        self.calls.append(argv)
        code = 0
        out = ""
        if argv[:2] == ["systemctl", "--user"] and argv[2] == "is-active":
            code = 0 if self.active else 3
        elif argv[0] == "pw-dump":
            out = json.dumps(self.dump)
        if argv[0] in self.fail or (len(argv) > 2 and argv[2] in self.fail):
            code = 1
        return subprocess.CompletedProcess(argv, code, out, "")


DUMP = [
    {"id": 41, "type": "PipeWire:Interface:Node", "info": {"props": {"node.name": "boreas_mic_in"}}},
    {"id": 42, "type": "PipeWire:Interface:Node",
     "info": {"props": {"node.name": "alsa_input.pci-0000_08_00.6.analog-stereo", "media.class": "Audio/Source",
                        "node.description": "Built-in Microphone"}}},
    {"id": 43, "type": "PipeWire:Interface:Node",
     "info": {"props": {"node.name": "alsa_output.x.monitor", "media.class": "Audio/Source"}}},
    {"id": 44, "type": "PipeWire:Interface:Node",
     "info": {"props": {"node.name": "boreas_virtual_mic", "media.class": "Audio/Source"}}},
    {"id": 45, "type": "PipeWire:Interface:Node",
     "info": {"props": {"node.name": "evil\"; rm", "media.class": "Audio/Source"}}},
    {"id": 46, "type": "PipeWire:Interface:Node",
     "info": {"props": {"node.name": "alsa_output.speakers", "media.class": "Audio/Sink"}}},
]


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        patcher = patch.dict(os.environ, {"HOME": self.home.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.sleeps = []
        sleeper = patch.object(M.time, "sleep", self.sleeps.append)
        sleeper.start()
        self.addCleanup(sleeper.stop)

    def test_off_stops_and_disables(self):
        run = Runner()
        service = M.MicService(run)
        self.assertEqual(service.apply(M.sanitize({}), NONE), "stopped")
        self.assertEqual(run.calls, [["systemctl", "--user", "stop", "boreas-mic.service"],
                                     ["systemctl", "--user", "disable", "boreas-mic.service"]])
        self.assertFalse(os.path.exists(M.conf_path()))
        run.calls.clear()
        service.apply(M.sanitize({}), NONE)        # known to be disabled: only stopped again
        self.assertEqual(run.calls, [["systemctl", "--user", "stop", "boreas-mic.service"]])

    def test_first_start_writes_unit_and_conf_and_restarts(self):
        run = Runner()
        service = M.MicService(run)
        cfg = M.sanitize({"enabled": True, "echo_on": True})
        self.assertEqual(service.apply(cfg, NONE), "restarted")
        self.assertIn(["systemctl", "--user", "daemon-reload"], run.calls)
        restart = run.calls.index(["systemctl", "--user", "restart", "boreas-mic.service"])
        # systemctl returns at the fork: the unit and its node are looked for after a moment
        self.assertEqual(run.calls[restart + 1:restart + 3],
                         [["systemctl", "--user", "is-active", "--quiet", "boreas-mic.service"], ["pw-dump"]])
        self.assertEqual(self.sleeps, [M.START_INTERVAL])
        self.assertEqual(run.calls[-1], ["systemctl", "--user", "disable", "boreas-mic.service"])
        for path, text in ((M.conf_path(), M.render_conf(cfg, NONE)), (M.unit_path(), M.UNIT_TEXT)):
            with self.subTest(path=path):
                self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
                with open(path) as f:
                    self.assertEqual(f.read(), text)
        self.assertEqual(stat.S_IMODE(os.stat(M.config_dir()).st_mode), 0o700)
        self.assertEqual([n for n in os.listdir(M.config_dir())], ["boreas-mic.conf"])  # no temporary left

    def test_value_change_goes_live_without_restart(self):
        run = Runner(dump=DUMP)
        service = M.MicService(run)
        service.apply(M.sanitize({"enabled": True, "echo_on": True}), NONE)
        run.calls.clear()
        self.assertEqual(service.apply(M.sanitize({"enabled": True, "echo_on": True, "echo_mix": 70}), NONE), "live")
        self.assertNotIn(["systemctl", "--user", "restart", "boreas-mic.service"], run.calls)
        self.assertNotIn(["systemctl", "--user", "daemon-reload"], run.calls)   # the unit did not change
        setp = [c for c in run.calls if c[0] == "pw-cli"]
        self.assertEqual(len(setp), 1)
        self.assertEqual(setp[0][:4], ["pw-cli", "set-param", "41", "Props"])
        self.assertIn('"echo_mix:Gain 2" 0.7', setp[0][4])
        self.assertTrue(balanced(setp[0][4]))
        with open(M.conf_path()) as f:
            self.assertIn('"Gain 2" = 0.7', f.read())     # the next start has the new value too

    def test_structure_change_restarts(self):
        run = Runner(dump=DUMP)
        service = M.MicService(run)
        service.apply(M.sanitize({"enabled": True}), NONE)
        run.calls.clear()
        self.assertEqual(service.apply(M.sanitize({"enabled": True, "reverb_on": True}), NONE), "restarted")
        self.assertIn(["systemctl", "--user", "restart", "boreas-mic.service"], run.calls)
        self.assertFalse(any(c[0] == "pw-cli" for c in run.calls))

    def test_failed_live_change_falls_back_to_restart(self):
        run = Runner(dump=DUMP, fail={"pw-cli"})
        service = M.MicService(run)
        service.apply(M.sanitize({"enabled": True}), NONE)
        self.assertEqual(service.apply(M.sanitize({"enabled": True, "gain_db": 3}), NONE), "restarted")
        dump = [n for n in DUMP if n["id"] != 41]     # no capture node found
        run = Runner(dump=dump)
        service = M.MicService(run)
        service.apply(M.sanitize({"enabled": True}), NONE)
        self.assertEqual(service.apply(M.sanitize({"enabled": True, "gain_db": 3}), NONE), "restarted")

    def test_stopped_chain_is_restarted_not_set(self):
        run = Runner(dump=DUMP)
        service = M.MicService(run)
        service.apply(M.sanitize({"enabled": True}), NONE)
        run.active = False
        run.calls.clear()
        # stopped from outside (PipeWire restarted): no set-param on a missing chain, a restart instead
        self.assertEqual(service.apply(M.sanitize({"enabled": True, "gain_db": 3}), NONE), "failed")
        self.assertFalse(any(c[0] == "pw-cli" for c in run.calls))
        self.assertIn(["systemctl", "--user", "restart", "boreas-mic.service"], run.calls)

    def test_restart_that_does_not_come_up_is_failed_and_stopped(self):
        # a plugin that fails to load: systemctl restart exits 0, but pipewire is gone a moment later
        for runner in (Runner(active=False), Runner(dump=[n for n in DUMP if n["id"] != 44])):
            with self.subTest(active=runner.active):
                self.sleeps.clear()
                service = M.MicService(runner)
                self.assertEqual(service.apply(M.sanitize({"enabled": True}), NONE), "failed")
                self.assertEqual(self.sleeps, [M.START_INTERVAL] * M.START_CHECKS)
                self.assertEqual(runner.calls[-1], ["systemctl", "--user", "stop", "boreas-mic.service"])
                self.assertIsNone(service.applied)

    def test_chain_already_running_with_the_same_file_is_not_restarted(self):
        cfg = M.sanitize({"enabled": True, "echo_on": True})
        M.write_private(M.conf_path(), M.render_conf(cfg, NONE))
        M.write_private(M.unit_path(), M.UNIT_TEXT)
        run = Runner()
        service = M.MicService(run)
        self.assertEqual(service.apply(cfg, NONE), "live")
        self.assertNotIn(["systemctl", "--user", "restart", "boreas-mic.service"], run.calls)
        self.assertFalse(any(c[0] == "pw-cli" for c in run.calls))
        self.assertEqual(service.applied, M.structure(cfg, NONE))
        # another file on disk, or nothing running: a normal restart
        for runner, text in ((Runner(), "# old\n"), (Runner(active=False), M.render_conf(cfg, NONE))):
            M.write_private(M.conf_path(), text)
            M.MicService(runner).apply(cfg, NONE)
            self.assertIn(["systemctl", "--user", "restart", "boreas-mic.service"], runner.calls)

    def test_restart_failure_is_reported(self):
        run = Runner(fail={"restart"})
        self.assertEqual(M.MicService(run).apply(M.sanitize({"enabled": True}), NONE), "failed")

    def test_missing_commands_do_not_raise(self):
        def missing(argv, **kwargs):
            raise FileNotFoundError(argv[0])
        service = M.MicService(missing)
        self.assertEqual(service.apply(M.sanitize({"enabled": True}), NONE), "failed")
        self.assertEqual(service.sources(), [])
        self.assertIsNone(service.node_id())

    def test_autostart_enables_and_disables_the_unit(self):
        run = Runner()
        service = M.MicService(run)
        self.assertTrue(service.set_autostart(True))
        self.assertEqual(run.calls[-1], ["systemctl", "--user", "enable", "boreas-mic.service"])
        self.assertTrue(os.path.exists(M.unit_path()))
        service.set_autostart(False)
        self.assertEqual(run.calls[-1], ["systemctl", "--user", "disable", "boreas-mic.service"])

    def test_autostart_follows_on_and_off(self):
        run = Runner()
        service = M.MicService(run)
        service.apply(M.sanitize({"enabled": True, "autostart": True}), NONE)
        self.assertEqual(run.calls[-1], ["systemctl", "--user", "enable", "boreas-mic.service"])
        service.apply(M.sanitize({"enabled": False, "autostart": True}), NONE)
        self.assertEqual(run.calls[-2:], [["systemctl", "--user", "stop", "boreas-mic.service"],
                                          ["systemctl", "--user", "disable", "boreas-mic.service"]])
        run.calls.clear()
        service.apply(M.sanitize({"enabled": False}), NONE)
        self.assertEqual(run.calls, [["systemctl", "--user", "stop", "boreas-mic.service"]])
        # autostart switched off while running: the live change disables the unit, once
        service.apply(M.sanitize({"enabled": True, "autostart": True}), NONE)
        run.calls.clear()
        self.assertEqual(service.apply(M.sanitize({"enabled": True, "autostart": False}), NONE), "live")
        self.assertEqual(run.calls[-1], ["systemctl", "--user", "disable", "boreas-mic.service"])
        run.calls.clear()
        service.apply(M.sanitize({"enabled": True, "gain_db": 2}), NONE)
        self.assertNotIn(["systemctl", "--user", "disable", "boreas-mic.service"], run.calls)
        # a microphone turned off with autostart already False still disables a unit enabled earlier
        service = M.MicService(run)
        run.calls.clear()
        service.apply(M.sanitize({"enabled": False, "autostart": False}), NONE)
        self.assertIn(["systemctl", "--user", "disable", "boreas-mic.service"], run.calls)

    def test_sources_skip_monitors_own_and_odd_names(self):
        self.assertEqual(M.MicService(Runner(dump=DUMP)).sources(),
                         [("alsa_input.pci-0000_08_00.6.analog-stereo", "Built-in Microphone")])
        self.assertEqual(M.MicService(Runner(dump={"not": "a list"})).sources(), [])

    def test_unit_is_confined_and_waits_for_its_file(self):
        for line in ("NoNewPrivileges=yes", "MemoryDenyWriteExecute=yes", "LockPersonality=yes",
                     "RestrictNamespaces=yes", "SystemCallFilter=@system-service", "BindsTo=pipewire.service",
                     "ConditionPathExists=%h/.config/boreas/mic/boreas-mic.conf",
                     "ExecStart=/usr/bin/pipewire -c %h/.config/boreas/mic/boreas-mic.conf",
                     # BindsTo stops it with PipeWire; this brings it back when PipeWire starts again
                     "WantedBy=default.target pipewire.service"):
            self.assertIn(line + "\n", M.UNIT_TEXT)

    def test_recording_test_records_then_plays_and_cleans_up(self):
        made = []

        class Rec:
            def __init__(self, argv, **kwargs):
                made.append(self)
                self.argv, self.code = argv, None
                with open(argv[-1], "wb") as f:
                    f.write(b"RIFF")

            def terminate(self):
                self.code = -15

            def wait(self, timeout=None):
                return self.code
        run = Runner()
        slept = []
        self.assertTrue(M.test_recording(popen=Rec, run=run, sleep=slept.append))
        path = made[0].argv[-1]
        self.assertEqual(made[0].argv[:3], ["pw-record", "--target", "boreas_virtual_mic"])
        self.assertEqual(made[0].code, -15)
        self.assertEqual(slept, [M.TEST_SECONDS])
        self.assertEqual(run.calls, [["pw-play", path]])
        self.assertFalse(os.path.exists(path))       # the recording does not stay

        def missing(argv, **kwargs):
            raise FileNotFoundError(argv[0])
        self.assertFalse(M.test_recording(popen=missing, run=run, sleep=slept.append))
        self.assertFalse(M.test_recording(popen=Rec, run=Runner(fail={"pw-play"}), sleep=slept.append))

    def test_listen_is_an_argument_list(self):
        self.assertEqual(M.listen_argv(), ["pw-loopback", "-C", "boreas_virtual_mic"])


class StdlibTests(unittest.TestCase):
    def test_micchain_imports_no_qt_and_no_root_code(self):
        with open(os.path.join(ROOT, "boreas/micchain.py"), encoding="utf-8") as f:
            tree = ast.parse(f.read())
        names = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        names |= {(n.module or "").split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        self.assertLessEqual(names, {"__future__", "json", "math", "os", "re", "subprocess", "tempfile", "time"})

    def test_no_long_dashes_or_unicode_arrows(self):
        for path in ("boreas/micchain.py", "boreas/gui/mic.py"):
            with open(os.path.join(ROOT, path), encoding="utf-8") as f:
                text = f.read()
            for ch in map(chr, (0x2013, 0x2014, 0x2192, 0x21D2)):
                self.assertNotIn(ch, text, path)

    def test_window_texts_are_translated(self):
        with open(os.path.join(ROOT, "boreas/gui/mic.py"), encoding="utf-8") as f:
            tree = ast.parse(f.read())
        keys = {n.args[0].value for n in ast.walk(tree) if isinstance(n, ast.Call)
                and getattr(n.func, "id", None) == "_" and n.args and isinstance(n.args[0], ast.Constant)}
        self.assertIn("Virtual microphone", keys)
        self.assertEqual(sorted(k for k in keys if k not in MESSAGES), [])
        self.assertIn("Settings...", MESSAGES)
        self.assertIn("Virtual microphone", MESSAGES)


# ---- the window (offscreen) ----

from PySide6.QtCore import QSettings  # noqa: E402
from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

from boreas import i18n  # noqa: E402

qa = QApplication.instance() or QApplication(sys.argv)
qa.setQuitOnLastWindowClosed(False)


class FakeService:
    def __init__(self):
        self.applied = []
        self.autostart = []
        self.active = True

    def is_active(self):
        return self.active

    def apply(self, cfg, plugins=None, force=False):
        self.applied.append(cfg)
        return "restarted" if cfg["enabled"] else "stopped"

    def set_autostart(self, on):
        self.autostart.append(on)
        return True

    def sources(self):
        return [("alsa_input.usb-mic", "USB Mic")]


class FakeMain(QWidget):
    def __init__(self, settings):
        super().__init__()
        self.settings = settings


def sync(fn, callback=None):
    result = fn()
    if callback:
        callback(result)


class WindowTests(unittest.TestCase):
    def setUp(self):
        from boreas.gui import mic as W
        self.W = W
        self.addCleanup(i18n.set_language, i18n.current)   # other test modules in this run keep theirs
        i18n.set_language("tr")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.settings = QSettings(os.path.join(self.tmp.name, "boreas.conf"), QSettings.IniFormat)
        self.main = FakeMain(self.settings)
        self.service = FakeService()
        patcher = patch.object(W, "run_async", sync)
        patcher.start()
        self.addCleanup(patcher.stop)

    def window(self, plugins=NONE):
        self.main.mic = self.W.MicController(self.settings, service=self.service, plugins=plugins)
        window = self.W.MicWindow(self.main)
        self.addCleanup(window.deleteLater)
        return window

    def stored(self):
        return M.sanitize(self.settings.value("mic_chain", ""))

    def test_builds_off_with_hints_when_plugins_are_missing(self):
        window = self.window()
        self.assertEqual(window.windowTitle(), "Sanal mikrofon")
        self.assertFalse(window.enabled.isChecked())
        self.assertEqual(window.status_label.text(), "Durdu")
        self.assertFalse(window.noise.isEnabled())
        self.assertFalse(window.noise_hint.isHidden())
        self.assertIn("noise-suppression-for-voice", window.noise_hint.text())
        self.assertFalse(window.pitch_on.isEnabled())
        self.assertFalse(window.pitch_hint.isHidden())
        self.assertFalse(window.listen_button.isEnabled())

    def test_plugins_present_enable_the_boxes(self):
        window = self.window(PLUGINS)
        self.assertTrue(window.noise.isEnabled())
        self.assertTrue(window.noise_hint.isHidden())
        self.assertTrue(window.pitch_on.isEnabled())
        self.assertTrue(window.pitch_hint.isHidden())

    def test_slider_change_is_stored_and_applied_after_a_moment(self):
        window = self.window()
        window.enabled.click()
        self.assertTrue(self.stored()["enabled"])
        window.mic.apply_now()
        self.assertEqual(window.status_label.text(), "Boreas Mikrofonu olarak çalışıyor")
        window.echo_mix.slider.setValue(70)
        self.assertEqual(self.stored()["echo_mix"], 70)
        self.assertTrue(window.mic._timer.isActive())    # debounced, not one apply per step
        window.mic.apply_now()
        self.assertEqual(self.service.applied[-1]["echo_mix"], 70)

    def test_changes_while_off_store_but_do_not_start(self):
        window = self.window()
        window.gain.slider.setValue(-6)
        self.assertEqual(self.stored()["gain_db"], -6)
        self.assertFalse(window.mic._timer.isActive())
        self.assertEqual(self.service.applied, [])

    def test_eq_band_makes_the_preset_custom(self):
        window = self.window()
        window.eq_on.click()
        window.eq_bands[0].slider.setValue(-9)
        cfg = self.stored()
        self.assertEqual(cfg["eq_preset"], "custom")
        self.assertEqual(cfg["eq_gains"][0], -9.0)
        self.assertEqual(cfg["eq_gains"][1:], list(M.EQ_PRESETS["voice"])[1:])
        window.eq_preset.setCurrentIndex(window.eq_preset.findData("flat"))
        window.eq_preset.activated.emit(window.eq_preset.currentIndex())
        self.assertEqual(self.stored()["eq_preset"], "flat")
        self.assertEqual([b.slider.value() for b in window.eq_bands], [0] * 5)

    def test_reset_keeps_on_off_and_source(self):
        window = self.window()
        window.mic.update(enabled=True, source="alsa_input.usb-mic", echo_on=True, gain_db=6)
        window.reset_button.click()
        cfg = self.stored()
        self.assertTrue(cfg["enabled"])
        self.assertEqual(cfg["source"], "alsa_input.usb-mic")
        self.assertFalse(cfg["echo_on"])
        self.assertEqual(cfg["gain_db"], 0)

    def test_sources_fill_the_input_list(self):
        window = self.window()
        window.refresh_sources()
        self.assertEqual([window.source.itemData(i) for i in range(window.source.count())],
                         ["default", "alsa_input.usb-mic"])
        window.source.setCurrentIndex(1)
        window.source.activated.emit(1)
        self.assertEqual(self.stored()["source"], "alsa_input.usb-mic")

    def test_autostart_switch(self):
        window = self.window()
        window.autostart.click()
        self.assertEqual(self.service.autostart, [])      # off: only the choice is stored
        self.assertFalse(window.mic._timer.isActive())
        self.assertTrue(self.stored()["autostart"])
        window.mic.update(enabled=True)
        window.mic.apply_now()
        window.autostart.click()
        # through apply, one at a time with the other changes (never a separate enable/disable thread)
        self.assertTrue(window.mic._timer.isActive())
        window.mic.apply_now()
        self.assertFalse(self.service.applied[-1]["autostart"])
        window.autostart.click()
        window.mic.apply_now()
        self.assertTrue(self.service.applied[-1]["autostart"])
        self.assertEqual(self.service.autostart, [])

    def test_listen_runs_loopback_and_stops_with_the_window(self):
        window = self.window()
        window.mic.update(enabled=True)

        class Proc:
            def __init__(self, argv, **kwargs):
                self.argv, self.code = argv, None

            def poll(self):
                return self.code

            def terminate(self):
                self.code = -15

            def wait(self, timeout=None):
                return self.code
        with patch.object(self.W.subprocess, "Popen", Proc):
            window.listen_button.click()
            self.assertEqual(window.mic.listener.argv, ["pw-loopback", "-C", "boreas_virtual_mic"])
            self.assertTrue(window.listen_button.isChecked())
            proc = window.mic.listener
            window.close()
            self.assertEqual(proc.code, -15)
            self.assertIsNone(window.mic.listener)
            # quitting the app stops it too (the controller listens for aboutToQuit)
            window.mic.listen(True)
            proc = window.mic.listener
            window.mic.stop_listening()
            self.assertEqual(proc.code, -15)
            self.assertIsNone(window.mic.listener)
            window.mic.stop_listening()     # nothing to stop: no error

    def test_noise_hint_names_the_chosen_models_package_and_strength_unit(self):
        window = self.window({**NONE, "rnnoise": "/usr/lib/ladspa/librnnoise_ladspa.so"})
        self.assertTrue(window.noise_hint.isHidden())
        window.mic.update(noise="deepfilter")
        self.assertFalse(window.noise_hint.isHidden())
        self.assertIn("deepfilternet-ladspa", window.noise_hint.text())
        window.mic.plugins["deepfilter"] = "/usr/lib/ladspa/libdeep_filter_ladspa.so"
        window.render()
        self.assertTrue(window.noise_hint.isHidden())
        self.assertTrue(window.noise_strength.value.text().endswith("dB"))
        window.mic.update(noise="rnnoise")
        self.assertTrue(window.noise_strength.value.text().endswith("%"))

    def test_reveal_sees_new_plugins_and_restarts_a_chain_stopped_from_outside(self):
        found = dict(NONE)
        window = self.window()
        window.mic._scan = lambda: dict(found)
        self.assertFalse(window.noise.isEnabled())
        found["rnnoise"] = "/usr/lib/ladspa/librnnoise_ladspa.so"
        with patch.object(self.W.MicWindow, "refresh_sources"), patch.object(window, "show"):
            window.reveal()
            self.assertTrue(window.noise.isEnabled())
            item = window.noise.model().item(window.noise.findData("rnnoise"))
            self.assertTrue(item.isEnabled())
            window.mic.update(enabled=True)
            window.mic.apply_now()
            count = len(self.service.applied)
            window.reveal()                       # still running: nothing applied
            self.assertEqual(len(self.service.applied), count)
            self.service.active = False           # PipeWire restarted and took the chain with it
            window.reveal()
            self.assertEqual(len(self.service.applied), count + 1)
        self.assertEqual(window.status_label.text(), "Boreas Mikrofonu olarak çalışıyor")

    def test_status_is_never_empty_and_test_button(self):
        window = self.window()
        window.mic.cfg["enabled"] = True          # on, before the first apply has answered
        self.assertEqual(window.mic.status_text(), "Durdu")
        window.mic.cfg["enabled"] = False
        window.render()
        self.assertFalse(window.test_button.isEnabled())
        window.mic.update(enabled=True)
        self.assertTrue(window.test_button.isEnabled())
        with patch.object(M, "test_recording", return_value=True) as rec:
            window.test_button.click()
        rec.assert_called_once_with()
        self.assertFalse(window.mic.testing)
        self.assertTrue(window.test_button.isEnabled())

    def test_resume_starts_only_a_chain_left_on(self):
        self.main.mic = self.W.MicController(self.settings, service=self.service, plugins=NONE)
        self.W.resume_at_start(self.main)
        self.assertEqual(self.service.applied, [])
        self.main.mic.update(enabled=True)
        self.W.resume_at_start(self.main)
        self.assertTrue(self.service.applied[-1]["enabled"])


class SettingsRowTests(unittest.TestCase):
    def test_settings_window_has_the_microphone_row(self):
        os.environ["BOREAS_NO_UPDATE_CHECK"] = "1"
        from boreas.gui import app as A, mic as W
        self.addCleanup(i18n.set_language, i18n.current)   # other test modules in this run keep theirs
        i18n.set_language("tr")
        w = A.MainWindow()
        self.addCleanup(lambda: (w.tray.hide(), setattr(w, "quitting", True), w.close()))
        service = FakeService()
        w.mic = W.MicController(w.settings, service=service, plugins=NONE)
        w.mic.cfg = M.sanitize({})
        w.open_settings()
        sw = w.settings_window
        self.assertEqual(sw.mic_settings.text(), "Ayarlar…")
        self.assertFalse(sw.mic_switch.isChecked())
        with patch.object(W, "run_async", sync):
            sw.mic_switch.click()
            self.assertTrue(w.mic.cfg["enabled"])
            w.mic.apply_now()
        self.assertTrue(service.applied[-1]["enabled"])
        with patch.object(W.MicWindow, "refresh_sources"):
            sw.mic_settings.click()
        self.assertTrue(w.mic_window.isVisible())
        self.assertTrue(w.mic_window.enabled.isChecked())
        w.mic_window.close()
        # turning it off in the window moves the Settings switch too
        w.mic.update(enabled=False)
        self.assertFalse(sw.mic_switch.isChecked())
        w.mic._timer.stop()
        sw.close()


def tearDownModule():
    """Delete the windows these tests opened, as test_gui does: later setStyleSheet calls in the
    same process (the theme tests) would otherwise restyle every leftover widget."""
    from PySide6.QtCore import QEvent
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance()
    if app is None:
        return
    for window in app.topLevelWidgets():
        window.close()
        window.deleteLater()
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


if __name__ == "__main__":
    unittest.main()

