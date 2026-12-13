"""The virtual microphone: a PipeWire filter-chain that the user's own session runs.

Boreas writes no audio code of its own. It turns the choices in the microphone window into a PipeWire
configuration (render_conf) and runs it as a user unit (boreas-mic.service, written to
~/.config/systemd/user). Nothing here runs as root or talks to the Boreas service: the microphone belongs
to the user's session. Only numbers, a checked node name and checked plugin paths go into the file.

Stdlib only and without Qt, so it can be tested without PipeWire.
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import tempfile
import time

UNIT = "boreas-mic.service"
SOURCE_NODE = "boreas_virtual_mic"   # the Audio/Source applications record from
INPUT_NODE = "boreas_mic_in"         # the chain's capture stream; its Props carry the live controls
_SOURCE_NAME = re.compile(r"^[A-Za-z0-9_.:-]{1,200}$")
_PLUGIN_PATH = re.compile(r"^/[A-Za-z0-9_./+-]{1,300}\.so$")
TIMEOUT = 10
# after a restart: how often and how long to look for the running chain (systemctl returns at the fork)
START_CHECKS = 4
START_INTERVAL = 0.5
TEST_SECONDS = 3

NOISE_MODELS = ("off", "rnnoise", "deepfilter")
EQ_PRESETS = {
    "flat": (0.0, 0.0, 0.0, 0.0, 0.0),
    "voice": (-4.0, -1.0, 1.0, 3.0, 1.0),
    "bright": (-1.0, 0.0, 0.0, 3.0, 5.0),
    "warm": (3.0, 2.0, 0.0, -1.0, -3.0),
    "bass_cut": (-9.0, -3.0, 0.0, 0.0, 0.0),
}
EQ_PRESET_IDS = (*EQ_PRESETS, "custom")
# (filter, centre frequency in Hz, Q) for the five bands
EQ_BANDS = (("bq_lowshelf", 100.0, 0.7), ("bq_peaking", 400.0, 1.0), ("bq_peaking", 1000.0, 1.0),
            ("bq_peaking", 3000.0, 1.0), ("bq_highshelf", 8000.0, 0.7))
ECHO_FEEDBACK = 0.35
# four comb filters (Schroeder) made of the builtin delay: delay in seconds, feedback
REVERB_COMBS = ((0.0297, 0.77), (0.0371, 0.75), (0.0411, 0.73), (0.0437, 0.71))

DEFAULTS = {
    "enabled": False,
    "autostart": False,
    "source": "default",
    "noise": "rnnoise",
    "noise_strength": 50,
    "eq_on": False,
    "eq_preset": "voice",
    "eq_gains": [0.0, 0.0, 0.0, 0.0, 0.0],
    "echo_on": False,
    "echo_ms": 250,
    "echo_mix": 30,
    "reverb_on": False,
    "reverb_mix": 25,
    "pitch_on": False,
    "pitch_semitones": 0,
    "gain_db": 0,
}
_RANGES = {"noise_strength": (0, 100), "echo_ms": (50, 1000), "echo_mix": (0, 100), "reverb_mix": (0, 100),
           "pitch_semitones": (-12, 12), "gain_db": (-20, 12)}

# The LADSPA plugins this chain can use. None of them comes with Boreas; the user installs the package.
# key: (file name, label, input port, output port, package)
PLUGINS = {
    "rnnoise": ("librnnoise_ladspa.so", "noise_suppressor_mono", "Input", "Output", "noise-suppression-for-voice"),
    "deepfilter": ("libdeep_filter_ladspa.so", "deep_filter_mono", "Audio In", "Audio Out", "deepfilternet-ladspa"),
    "pitch": ("pitch_scale_1193.so", "pitchScale", "Input", "Output", "swh-plugins"),
}
_PLUGIN_CONTROL = {"rnnoise": "VAD Threshold (%)", "deepfilter": "Attenuation Limit (dB)",
                   "pitch": "Pitch co-efficient"}


def default_config() -> dict:
    return json.loads(json.dumps(DEFAULTS))


def sanitize(raw) -> dict:
    """Any stored value (JSON text, dict, garbage) --> a complete, valid configuration; a number out of
    range is clamped, anything else that is wrong becomes the default."""
    if isinstance(raw, (str, bytes)):
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            raw = {}
    if not isinstance(raw, dict):
        raw = {}
    cfg = default_config()
    for key in ("enabled", "autostart", "eq_on", "echo_on", "reverb_on", "pitch_on"):
        if isinstance(raw.get(key), bool):
            cfg[key] = raw[key]
    source = raw.get("source")
    if isinstance(source, str) and (source == "default" or _SOURCE_NAME.match(source)):
        cfg["source"] = source
    if raw.get("noise") in NOISE_MODELS:
        cfg["noise"] = raw["noise"]
    if raw.get("eq_preset") in EQ_PRESET_IDS:
        cfg["eq_preset"] = raw["eq_preset"]
    gains = raw.get("eq_gains")
    if isinstance(gains, list) and len(gains) == 5 and all(_number(g) for g in gains):
        cfg["eq_gains"] = [round(min(12.0, max(-12.0, float(g))), 1) for g in gains]
    for key, (lo, hi) in _RANGES.items():
        value = raw.get(key)
        if _number(value):
            cfg[key] = int(round(min(hi, max(lo, value))))
    return cfg


def _number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def eq_gains(cfg: dict) -> list:
    """The five band gains in dB the chain uses: the preset's, or the user's own for Custom."""
    if cfg["eq_preset"] == "custom":
        return list(cfg["eq_gains"])
    return list(EQ_PRESETS[cfg["eq_preset"]])


def ladspa_dirs() -> list:
    dirs = [d for d in os.environ.get("LADSPA_PATH", "").split(":") if d]
    dirs += ["/usr/lib/ladspa", "/usr/lib64/ladspa", "/usr/local/lib/ladspa", os.path.expanduser("~/.ladspa")]
    return dirs


def plugins_available(dirs=None) -> dict:
    """{'rnnoise', 'deepfilter', 'pitch': absolute path of the installed plugin or None, 'reverb': True}.
    The reverb is made of PipeWire's own delays and needs no plugin."""
    found = {}
    for key, (filename, *_rest) in PLUGINS.items():
        found[key] = None
        for folder in (ladspa_dirs() if dirs is None else dirs):
            path = os.path.join(os.path.abspath(folder), filename)
            if _PLUGIN_PATH.match(path) and ".." not in path.split("/") and os.path.isfile(path):
                found[key] = path
                break
    found["reverb"] = True
    return found


def _num(value) -> str:
    value = float(value)
    if not math.isfinite(value):
        raise ValueError("not a finite number")
    return repr(value)


def _db(db) -> float:
    return 10.0 ** (float(db) / 20.0)


def _nodes(cfg: dict, plugins: dict) -> list:
    """The chain as [(name, type, label or plugin, extra dict, controls dict, in port(s), out port)].
    Each item feeds the next; the echo and reverb items carry their own inner links."""
    plugins = plugins or {}
    chain = [{"name": "boreas_in", "type": "builtin", "label": "copy", "control": {},
              "in": "In", "out": "Out"}]
    noise = cfg["noise"]
    if noise != "off" and _plugin(plugins, noise):
        _file, label, port_in, port_out, _pkg = PLUGINS[noise]
        chain.append({"name": "noise", "type": "ladspa", "plugin": _plugin(plugins, noise), "label": label,
                      "control": {_PLUGIN_CONTROL[noise]: float(cfg["noise_strength"])},
                      "in": port_in, "out": port_out})
    if cfg["eq_on"]:
        for i, ((label, freq, q), gain) in enumerate(zip(EQ_BANDS, eq_gains(cfg)), start=1):
            chain.append({"name": f"eq{i}", "type": "builtin", "label": label,
                          "control": {"Freq": freq, "Q": q, "Gain": float(gain)}, "in": "In", "out": "Out"})
    if cfg["echo_on"]:
        chain.append({"name": "echo", "kind": "echo", "ms": cfg["echo_ms"], "mix": cfg["echo_mix"]})
    if cfg["reverb_on"]:
        chain.append({"name": "reverb", "kind": "reverb", "mix": cfg["reverb_mix"]})
    if cfg["pitch_on"] and cfg["pitch_semitones"] and _plugin(plugins, "pitch"):
        _file, label, port_in, port_out, _pkg = PLUGINS["pitch"]
        chain.append({"name": "pitch", "type": "ladspa", "plugin": _plugin(plugins, "pitch"), "label": label,
                      "control": {_PLUGIN_CONTROL["pitch"]: 2.0 ** (cfg["pitch_semitones"] / 12.0)},
                      "in": port_in, "out": port_out})
    chain.append({"name": "boreas_out", "type": "builtin", "label": "mixer",
                  "control": {"Gain 1": _db(cfg["gain_db"])}, "in": "In 1", "out": "Out"})
    return chain


def _plugin(plugins: dict, key: str):
    path = plugins.get(key)
    if isinstance(path, str) and _PLUGIN_PATH.match(path) and ".." not in path.split("/"):
        return path
    return None


def graph(cfg: dict, plugins: dict | None = None) -> tuple[list, list]:
    """(nodes, links) of the filter graph: plain dicts, before they are written out."""
    nodes, links = [], []
    prev = None   # (node name, out port) that feeds the next item

    def link(src, dst):
        links.append((f"{src[0]}:{src[1]}", f"{dst[0]}:{dst[1]}"))

    for item in _nodes(cfg, plugins or {}):
        kind = item.get("kind")
        if kind == "echo":
            nodes.append({"name": "echo_delay", "type": "builtin", "label": "delay", "config": {"max-delay": 1.0},
                          "control": {"Delay (s)": item["ms"] / 1000.0, "Feedback": ECHO_FEEDBACK}})
            nodes.append({"name": "echo_mix", "type": "builtin", "label": "mixer",
                          "control": {"Gain 1": 1.0, "Gain 2": item["mix"] / 100.0}})
            link(prev, ("echo_delay", "In"))
            link(prev, ("echo_mix", "In 1"))
            link(("echo_delay", "Out"), ("echo_mix", "In 2"))
            prev = ("echo_mix", "Out")
        elif kind == "reverb":
            nodes.append({"name": "rev_mix", "type": "builtin", "label": "mixer",
                          "control": {"Gain 1": 1.0, **_reverb_gains(item["mix"])}})
            link(prev, ("rev_mix", "In 1"))
            for i, (delay, feedback) in enumerate(REVERB_COMBS, start=1):
                name = f"rev_comb{i}"
                nodes.insert(len(nodes) - 1, {"name": name, "type": "builtin", "label": "delay",
                                              "config": {"max-delay": 0.1},
                                              "control": {"Delay (s)": delay, "Feedback": feedback}})
                link(prev, (name, "In"))
                link((name, "Out"), ("rev_mix", f"In {i + 1}"))
            prev = ("rev_mix", "Out")
        else:
            nodes.append({k: v for k, v in item.items() if k not in ("in", "out")})
            if prev is not None:
                link(prev, (item["name"], item["in"]))
            prev = (item["name"], item["out"])
    return nodes, links


def _reverb_gains(mix) -> dict:
    wet = mix / 100.0 / len(REVERB_COMBS)
    return {f"Gain {i}": wet for i in range(2, len(REVERB_COMBS) + 2)}


def structure(cfg: dict, plugins: dict | None = None) -> tuple:
    """What needs a restart when it changes: the nodes and their links, the source. The control values
    are left out: those change live."""
    nodes, links = graph(cfg, plugins)
    return (cfg["source"], tuple((n["name"], n["type"], n["label"], n.get("plugin")) for n in nodes),
            tuple(links))


def live_params(cfg: dict, plugins: dict | None = None) -> dict:
    """{'node:Control': value} for every control in the chain, as pw-cli set-param takes them."""
    params = {}
    for node in graph(cfg, plugins)[0]:
        for control, value in node["control"].items():
            params[f"{node['name']}:{control}"] = float(value)
    return params


def _q(text: str) -> str:
    """A quoted SPA-JSON string. Only fixed names and checked values reach here."""
    if not re.fullmatch(r"[A-Za-z0-9_.:/ ()%+-]{1,300}", text):
        raise ValueError(f"unexpected text in the chain: {text!r}")
    return f'"{text}"'


def render_conf(cfg: dict, plugins: dict | None = None) -> str:
    """The whole PipeWire configuration for `pipewire -c`, SPA-JSON. Numbers only, no free text."""
    cfg = sanitize(cfg)
    nodes, links = graph(cfg, plugins)
    out = ["# Written by Boreas. Changes here are replaced by the microphone window.",
           "context.properties = {", "    log.level = 0", "}",
           "context.spa-libs = {",
           "    audio.convert.* = audioconvert/libspa-audioconvert",
           "    support.* = support/libspa-support", "}",
           "context.modules = [",
           "    { name = libpipewire-module-rt args = { } flags = [ ifexists nofail ] }",
           "    { name = libpipewire-module-protocol-native }",
           "    { name = libpipewire-module-client-node }",
           "    { name = libpipewire-module-adapter }",
           "    { name = libpipewire-module-filter-chain",
           "        args = {",
           f"            node.description = {_q('Boreas Microphone')}",
           f"            media.name = {_q('Boreas Microphone')}",
           "            filter.graph = {",
           "                nodes = ["]
    for node in nodes:
        out.append("                    {")
        out.append(f"                        type = {node['type']}")
        out.append(f"                        name = {_q(node['name'])}")
        if node["type"] == "ladspa":
            out.append(f"                        plugin = {_q(node['plugin'])}")
        out.append(f"                        label = {_q(node['label'])}")
        if node.get("config"):
            pairs = " ".join(f"{_q(k)} = {_num(v)}" for k, v in node["config"].items())
            out.append(f"                        config = {{ {pairs} }}")
        if node["control"]:
            pairs = " ".join(f"{_q(k)} = {_num(v)}" for k, v in node["control"].items())
            out.append(f"                        control = {{ {pairs} }}")
        out.append("                    }")
    out.append("                ]")
    out.append("                links = [")
    for src, dst in links:
        out.append(f"                    {{ output = {_q(src)} input = {_q(dst)} }}")
    out.append("                ]")
    out.append(f"                inputs = [ {_q('boreas_in:In')} ]")
    out.append(f"                outputs = [ {_q('boreas_out:Out')} ]")
    out.append("            }")
    out.append("            audio.channels = 1")
    out.append("            audio.position = [ MONO ]")
    out.append("            capture.props = {")
    out.append(f"                node.name = {_q(INPUT_NODE)}")
    if cfg["source"] != "default":
        out.append(f"                target.object = {_q(cfg['source'])}")
    out.append("                node.passive = true")
    out.append("            }")
    out.append("            playback.props = {")
    out.append(f"                node.name = {_q(SOURCE_NODE)}")
    out.append(f"                node.description = {_q('Boreas Microphone')}")
    out.append("                media.class = Audio/Source")
    out.append("            }")
    out.append("        }")
    out.append("    }")
    out.append("]")
    return "\n".join(out) + "\n"


# ---- the user unit and the files ----

def config_dir() -> str:
    return os.path.expanduser("~/.config/boreas/mic")


def conf_path() -> str:
    return os.path.join(config_dir(), "boreas-mic.conf")


def unit_path() -> str:
    return os.path.expanduser(f"~/.config/systemd/user/{UNIT}")


UNIT_TEXT = """\
# Written by Boreas: the virtual microphone (Settings --> Virtual microphone).
[Unit]
Description=Boreas virtual microphone
After=pipewire.service pipewire-session-manager.service
BindsTo=pipewire.service
ConditionPathExists=%h/.config/boreas/mic/boreas-mic.conf

[Service]
Type=simple
ExecStart=/usr/bin/pipewire -c %h/.config/boreas/mic/boreas-mic.conf
Restart=on-failure
RestartSec=2
LockPersonality=yes
MemoryDenyWriteExecute=yes
NoNewPrivileges=yes
RestrictNamespaces=yes
SystemCallArchitectures=native
SystemCallFilter=@system-service
Slice=session.slice

[Install]
WantedBy=default.target pipewire.service
"""


def write_private(path: str, text: str) -> None:
    """Write atomically (a temporary file, then rename), readable by the user only."""
    folder = os.path.dirname(path)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    tmp = f"{path}.tmp{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class MicService:
    """Starts, stops and updates the chain through `systemctl --user`. run is subprocess.run (tests swap it).
    Every command is an argument list; nothing goes through a shell."""

    def __init__(self, run=None, sleep=None):
        self.run = run or subprocess.run
        self.sleep = sleep or time.sleep
        self.applied: tuple | None = None   # the structure the running chain was started with
        self.unit_enabled: bool | None = None   # what this process last set with enable/disable

    def _cmd(self, argv: list) -> subprocess.CompletedProcess | None:
        try:
            return self.run(argv, capture_output=True, text=True, timeout=TIMEOUT, check=False)
        except (OSError, subprocess.SubprocessError):
            return None

    def systemctl(self, *args) -> bool:
        result = self._cmd(["systemctl", "--user", *args, UNIT])
        return result is not None and result.returncode == 0

    def is_active(self) -> bool:
        return self.systemctl("is-active", "--quiet")

    def ensure_unit(self) -> None:
        """The unit file in ~/.config/systemd/user; systemd reads it again only when it changed."""
        path = unit_path()
        try:
            with open(path, encoding="utf-8") as f:
                if f.read() == UNIT_TEXT:
                    return
        except OSError:
            pass
        write_private(path, UNIT_TEXT)
        self._cmd(["systemctl", "--user", "daemon-reload"])

    def apply(self, cfg: dict, plugins: dict | None = None, force: bool = False) -> str:
        """Bring the running chain in line with cfg. 'stopped', 'live' (values changed in place),
        'restarted', or 'failed'."""
        cfg = sanitize(cfg)
        if not cfg["enabled"]:
            self.stop()
            if self.unit_enabled is not False:
                # a microphone turned off does not come back at the next login, whatever was set before
                self.systemctl("disable")
                self.unit_enabled = False
            return "stopped"
        plugins = plugins_available() if plugins is None else plugins
        self.ensure_unit()
        text = render_conf(cfg, plugins)
        shape = structure(cfg, plugins)
        if (not force and self.applied is None and _read(conf_path()) == text and self.is_active()
                and self.source_present()):
            # already running with this very file (started at login): leave the apps recording from it alone
            self.applied = shape
            self._sync_autostart(cfg)
            return "live"
        write_private(conf_path(), text)
        if not force and shape == self.applied and self.is_active():
            if self.set_live(live_params(cfg, plugins)):
                self._sync_autostart(cfg)
                return "live"
        if not self.systemctl("restart") or not self.wait_running():
            # a chain that does not come up is stopped, so systemd does not keep restarting it
            self.stop()
            return "failed"
        self.applied = shape
        self._sync_autostart(cfg)
        return "restarted"

    def wait_running(self) -> bool:
        """systemctl returns as soon as pipewire is forked. The chain runs only if the unit is still active
        a moment later and its microphone node is there (a plugin that fails to load stops pipewire)."""
        for _attempt in range(START_CHECKS):
            self.sleep(START_INTERVAL)
            if self.is_active() and self.source_present():
                return True
        return False

    def _sync_autostart(self, cfg: dict) -> None:
        want = bool(cfg["autostart"])
        if self.unit_enabled != want and self.systemctl("enable" if want else "disable"):
            self.unit_enabled = want

    def stop(self) -> None:
        self.applied = None
        self.systemctl("stop")

    def set_autostart(self, on: bool) -> bool:
        if on:
            self.ensure_unit()
        ok = self.systemctl("enable" if on else "disable")
        if ok:
            self.unit_enabled = bool(on)
        return ok

    def _node(self, name: str) -> int | None:
        result = self._cmd(["pw-dump"])
        if result is None or result.returncode != 0:
            return None
        for obj in _objects(result.stdout):
            props = ((obj.get("info") or {}).get("props") or {})
            if obj.get("type") == "PipeWire:Interface:Node" and props.get("node.name") == name:
                if isinstance(obj.get("id"), int):
                    return obj["id"]
        return None

    def node_id(self) -> int | None:
        """The id of the chain's capture node in `pw-dump`."""
        return self._node(INPUT_NODE)

    def source_present(self) -> bool:
        """Is Boreas Microphone (the node applications record from) in the graph?"""
        return self._node(SOURCE_NODE) is not None

    def set_live(self, params: dict) -> bool:
        node = self.node_id()
        if node is None or not params:
            return False
        body = " ".join(f"{_q(k)} {_num(v)}" for k, v in params.items())
        result = self._cmd(["pw-cli", "set-param", str(node), "Props", f"{{ params = [ {body} ] }}"])
        return result is not None and result.returncode == 0

    def sources(self) -> list:
        """[(node.name, description)] of the microphones, without monitors and without Boreas's own."""
        result = self._cmd(["pw-dump"])
        if result is None or result.returncode != 0:
            return []
        found = []
        for obj in _objects(result.stdout):
            props = ((obj.get("info") or {}).get("props") or {})
            name = props.get("node.name")
            if (obj.get("type") != "PipeWire:Interface:Node" or props.get("media.class") != "Audio/Source"
                    or not isinstance(name, str) or not _SOURCE_NAME.match(name)
                    or name.endswith(".monitor") or name.startswith("boreas_")):
                continue
            desc = props.get("node.description") or props.get("node.nick") or name
            found.append((name, str(desc)[:120]))
        return found


def _objects(text: str) -> list:
    try:
        data = json.loads(text or "[]")
    except ValueError:
        return []
    return [obj for obj in data if isinstance(obj, dict)] if isinstance(data, list) else []


def _read(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


def test_recording(popen=None, run=None, sleep=None, seconds: int = TEST_SECONDS) -> bool:
    """Records a few seconds of the virtual microphone, then plays them back on the default output.
    The recording is a private temporary file, removed afterwards. True when both steps worked."""
    popen = popen or subprocess.Popen
    run = run or subprocess.run
    sleep = sleep or time.sleep
    fd, path = tempfile.mkstemp(prefix="boreas-mic-", suffix=".wav")
    os.close(fd)
    try:
        try:
            rec = popen(["pw-record", "--target", SOURCE_NODE, path], stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            return False
        try:
            sleep(seconds)
        finally:
            rec.terminate()
            try:
                rec.wait(2)
            except subprocess.TimeoutExpired:
                rec.kill()
                rec.wait(2)
        if os.path.getsize(path) == 0:
            return False
        try:
            played = run(["pw-play", path], capture_output=True, text=True, timeout=TIMEOUT, check=False)
        except (OSError, subprocess.SubprocessError):
            return False
        return played.returncode == 0
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def listen_argv() -> list:
    """Plays the virtual microphone on the default output (headphones), until the process is stopped."""
    return ["pw-loopback", "-C", SOURCE_NODE]
