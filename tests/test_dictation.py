"""Dictation (speech to text): settings, commands, audio files, model download, the portal wire format and
the GUI controller. Offline: no microphone, no network, no real D-Bus portal."""

import array
import functools
import hashlib
import http.server
import math
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
import wave
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("BOREAS_SOCKET", os.path.join(tempfile.mkdtemp(prefix="boreas-nosock-"), "sock"))
os.environ["BOREAS_NO_UPDATE_CHECK"] = "1"
os.environ["BOREAS_NO_PORTAL"] = "1"   # never bind a shortcut on the real desktop
os.environ.setdefault("XDG_CONFIG_HOME", tempfile.mkdtemp(prefix="boreas-config-"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from boreas import dictation as D  # noqa: E402
from boreas import i18n  # noqa: E402
from boreas import portal as P  # noqa: E402


def sine(seconds: float, amplitude: float = 1.0, freq: float = 440.0) -> bytes:
    n = int(D.RATE * seconds)
    samples = array.array("h", (int(max(-32768, min(32767, amplitude * 32767 * math.sin(2 * math.pi * freq * i
                                                                                          / D.RATE))))
                                for i in range(n)))
    if sys.byteorder != "little":
        samples.byteswap()
    return samples.tobytes()


class TestSettings(unittest.TestCase):
    def test_defaults(self):
        cfg = D.sanitize({})
        self.assertEqual(cfg["dictation_enabled"], False)
        self.assertEqual(cfg["dictation_mode"], "hold")
        self.assertEqual(cfg["dictation_model"], "base")
        self.assertEqual(cfg["dictation_language"], "ui")
        self.assertEqual(cfg["dictation_source"], "default")
        self.assertEqual(cfg["dictation_max_seconds"], 30)
        self.assertEqual(cfg["dictation_threads"], min(8, os.cpu_count() or 1))

    def test_wrong_values_fall_back_or_clamp(self):
        cfg = D.sanitize({"dictation_mode": "x", "dictation_max_seconds": 0, "dictation_language": ";rm",
                          "dictation_source": "../x", "dictation_model": "huge", "dictation_threads": 99,
                          "dictation_enabled": "maybe"})
        self.assertEqual(cfg["dictation_mode"], "hold")
        self.assertEqual(cfg["dictation_max_seconds"], 5)
        self.assertEqual(cfg["dictation_language"], "ui")
        self.assertEqual(cfg["dictation_source"], "default")
        self.assertEqual(cfg["dictation_model"], "base")
        self.assertEqual(cfg["dictation_threads"], 16)
        self.assertFalse(cfg["dictation_enabled"])
        self.assertEqual(D.sanitize({"dictation_max_seconds": 999})["dictation_max_seconds"], 120)
        self.assertEqual(D.sanitize({"dictation_max_seconds": "abc"})["dictation_max_seconds"], 30)
        self.assertEqual(D.sanitize({"dictation_source": "a b"})["dictation_source"], "default")

    def test_valid_values_kept(self):
        # QSettings gives strings back from its file
        cfg = D.sanitize({"dictation_enabled": "true", "dictation_mode": "toggle", "dictation_model": "small",
                          "dictation_language": "tr", "dictation_max_seconds": "45", "dictation_threads": "4",
                          "dictation_source": "alsa_input.pci-0000_08_00.6.analog-stereo"})
        self.assertEqual(cfg, {"dictation_enabled": True, "dictation_mode": "toggle", "dictation_model": "small",
                               "dictation_language": "tr", "dictation_source":
                                   "alsa_input.pci-0000_08_00.6.analog-stereo",
                               "dictation_max_seconds": 45, "dictation_threads": 4})
        self.assertEqual(D.sanitize({"dictation_language": "auto"})["dictation_language"], "auto")

    def test_language(self):
        self.assertEqual(D.language("ui", "tr"), "tr")
        self.assertEqual(D.language("auto", "tr"), "auto")
        self.assertEqual(D.language("de", "tr"), "de")

    def test_language_maps_interface_codes_whisper_names_differently(self):
        self.assertEqual(D.language("ui", "zh_TW"), "zh")
        self.assertEqual(D.language("ui", "nb"), "no")
        self.assertEqual(D.language("ui", "fil"), "tl")
        self.assertEqual(D.sanitize({"dictation_language": "tl"})["dictation_language"], "tl")


class TestCommands(unittest.TestCase):
    def test_whisper_command_is_an_argument_list(self):
        argv = D.build_command("/usr/bin/whisper-cli", "/m/ggml-base.bin", "/run/x.wav", "tr", 4)
        self.assertEqual(argv, ["/usr/bin/whisper-cli", "-m", "/m/ggml-base.bin", "-f", "/run/x.wav", "-l", "tr",
                                "-nt", "-np", "-t", "4"])
        self.assertEqual(D.build_command("w", "m", "f", "tr; rm -rf ~", 99)[6], "auto")
        self.assertEqual(D.build_command("w", "m", "f", "en", 99)[-1], "16")
        self.assertEqual(D.build_command("w", "m", "f", "en", 0)[-1], "1")

    def test_record_command(self):
        # the default source: no --target (@DEFAULT_AUDIO_SOURCE@ is wpctl's name, not pw-record's)
        self.assertEqual(D.record_command("default"),
                         ["pw-record", "--rate", "16000", "--channels", "1", "--format", "s16", "--raw", "-"])
        argv = D.record_command("alsa_input.usb-mic", "/bin/fake")
        self.assertEqual(argv[0], "/bin/fake")
        self.assertEqual(argv[-3:], ["--target", "alsa_input.usb-mic", "-"])
        self.assertNotIn("--target", D.record_command("$(evil)"))

    def test_parse_output(self):
        self.assertEqual(D.parse_output("[BLANK_AUDIO]\n"), "")
        self.assertEqual(D.parse_output(""), "")
        self.assertEqual(D.parse_output(" Merhaba dünya.\n (music) Nasılsın?\n"), "Merhaba dünya. Nasılsın?")

    def test_find_binary(self):
        with tempfile.TemporaryDirectory() as d:
            with patch.dict(os.environ, {"PATH": d}):
                self.assertIsNone(D.find_binary())
                path = os.path.join(d, "whisper-cli")
                with open(path, "w") as f:
                    f.write("#!/bin/sh\n")
                os.chmod(path, 0o755)
                self.assertEqual(D.find_binary(), path)

    def test_parse_sources(self):
        dump = ('[{"info": {"props": {"media.class": "Audio/Source", "node.name": "alsa_input.mic",'
                ' "node.description": "Built-in mic"}}},'
                ' {"info": {"props": {"media.class": "Audio/Sink", "node.name": "alsa_output.x"}}},'
                ' {"info": {"props": {"media.class": "Audio/Source", "node.name": "boreas_virtual_mic"}}},'
                ' {"info": {"props": {"media.class": "Audio/Source", "node.name": "bad name;"}}},'
                ' {"info": null}, {}]')
        self.assertEqual(D.parse_sources(dump), [("alsa_input.mic", "Built-in mic")])
        self.assertEqual(D.parse_sources("not json"), [])


class TestAudio(unittest.TestCase):
    def test_write_wav(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {"XDG_RUNTIME_DIR": d}):
            path = D.write_wav(sine(0.5))
            self.assertTrue(path.startswith(d))
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            with wave.open(path) as w:
                self.assertEqual((w.getframerate(), w.getnchannels(), w.getsampwidth(), w.getnframes()),
                                 (16000, 1, 2, 8000))

    def test_rms(self):
        self.assertLess(D.rms_dbfs(bytes(3200)), -80)
        self.assertLess(D.rms_dbfs(b""), -80)
        self.assertAlmostEqual(D.rms_dbfs(sine(0.1)), -3.0, delta=0.2)

    def test_transcribe_deletes_the_audio(self):
        seen = {}

        def run(argv, **kw):
            seen["argv"], seen["kw"] = argv, kw
            wav = argv[argv.index("-f") + 1]
            seen["wav"] = wav
            seen["existed"] = os.path.exists(wav)
            return type("R", (), {"returncode": 0, "stdout": " Merhaba dünya\n", "stderr": ""})()
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {"XDG_RUNTIME_DIR": d}):
            text = D.transcribe(sine(0.5), "/bin/whisper-cli", "/m.bin", "tr", 4, run=run)
            self.assertEqual(text, "Merhaba dünya")
            self.assertTrue(seen["existed"])
            self.assertFalse(os.path.exists(seen["wav"]))
            self.assertFalse(seen["kw"]["shell"])
            self.assertEqual(seen["kw"]["timeout"], 120)

            def fail(argv, **kw):
                seen["wav"] = argv[argv.index("-f") + 1]
                return type("R", (), {"returncode": 1, "stdout": "", "stderr": "error: bad model\n"})()
            with self.assertRaisesRegex(RuntimeError, "bad model"):
                D.transcribe(sine(0.5), "w", "m", "tr", 4, run=fail)
            self.assertFalse(os.path.exists(seen["wav"]))
            self.assertEqual(os.listdir(d), [])


class _Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/moved":
            self.send_response(302)
            self.send_header("Location", "http://localhost:1/elsewhere")
            self.end_headers()
            return
        super().do_GET()


class TestDownload(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        with open(os.path.join(self.root, "model.bin"), "wb") as f:
            f.write(b"model bytes" * 1000)
        self.sha = hashlib.sha256(b"model bytes" * 1000).hexdigest()
        handler = functools.partial(_Quiet, directory=self.root)
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/"
        self.dest = os.path.join(tempfile.mkdtemp(), "asr", "ggml-base.bin")
        self.local = lambda url: url.startswith("http://127.0.0.1:")

    def test_good_checksum(self):
        seen = []
        D.download(self.url + "model.bin", self.dest, self.sha, lambda done, total: seen.append((done, total)),
                   check=self.local)
        with open(self.dest, "rb") as f:
            self.assertEqual(f.read(), b"model bytes" * 1000)
        self.assertEqual(seen[-1], (11000, 11000))
        self.assertFalse(os.path.exists(self.dest + ".part"))

    def test_wrong_checksum_leaves_nothing(self):
        with self.assertRaises(D.ChecksumError):
            D.download(self.url + "model.bin", self.dest, "0" * 64, check=self.local)
        self.assertFalse(os.path.exists(self.dest))
        self.assertFalse(os.path.exists(self.dest + ".part"))

    def test_redirect_to_another_host_refused(self):
        with self.assertRaises(OSError):
            D.download(self.url + "moved", self.dest, self.sha, check=self.local)
        self.assertFalse(os.path.exists(self.dest))
        self.assertFalse(os.path.exists(self.dest + ".part"))

    def test_only_https_to_hugging_face(self):
        self.assertTrue(D.allowed_url("https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-base.bin"))
        self.assertTrue(D.allowed_url("https://us.aws.cdn.hf.co/xet-bridge-us/abc"))
        self.assertTrue(D.allowed_url("https://cdn-lfs.huggingface.co/x"))
        self.assertFalse(D.allowed_url("http://huggingface.co/x"))
        self.assertFalse(D.allowed_url("https://huggingface.co.evil.example/x"))
        self.assertFalse(D.allowed_url("https://evilhf.co/x"))
        with self.assertRaises(ValueError):
            D.download("http://huggingface.co/x", self.dest, self.sha)

    def test_model_table(self):
        for name, (file, sha, size) in D.MODELS.items():
            self.assertRegex(sha, r"^[0-9a-f]{64}$")
            self.assertTrue(D.allowed_url(D.BASE_URL + file))
            self.assertGreater(size, 100_000_000)
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {"XDG_DATA_HOME": d}):
            self.assertEqual(D.model_path("base"), os.path.join(d, "boreas", "asr", "ggml-base.bin"))
            self.assertFalse(D.installed("base"))
            os.makedirs(D.model_dir())
            with open(D.model_path("base"), "wb") as f:
                f.truncate(D.MODELS["base"][2])
            self.assertTrue(D.installed("base"))


class TestPortalWire(unittest.TestCase):
    def test_keysyms(self):
        self.assertEqual(P.keysyms("a"), [0x61])
        self.assertEqual(P.keysyms("A"), [0x41])
        self.assertEqual(P.keysyms("ç"), [0xE7])      # Latin-1: its own keysym
        self.assertEqual(P.keysyms("ü"), [0xFC])
        self.assertEqual(P.keysyms("ğ"), [0x1000000 | 0x11F])
        self.assertEqual(P.keysyms("ı"), [0x1000000 | 0x131])
        self.assertEqual(P.keysyms("a\nb\tc\x07"), [0x61, 0xFF0D, 0x62, 0xFF09, 0x63])

    def test_marshal_round_trip(self):
        sig = "oa{sv}iu(sa{sv})as"
        values = ["/s/1", {"types": P.Variant("u", 1), "token": P.Variant("s", "x")}, -5, 0x100011F,
                  ("id", {"n": P.Variant("t", 2 ** 40)}), ["a", "bc"]]
        data = bytes(P.marshal(sig, values))
        self.assertEqual(P.unmarshal(sig, data),
                         ["/s/1", {"types": 1, "token": "x"}, -5, 0x100011F, ("id", {"n": 2 ** 40}), ["a", "bc"]])
        # uint32 really is sent as u
        self.assertEqual(bytes(P.marshal("u", [7])), b"\x07\0\0\0")

    def test_message_round_trip(self):
        raw = P.build_message(P.METHOD_CALL, 9, path="/org/x", interface="org.x.I", member="M",
                              destination="org.x", sig="oa{sv}iu", body=["/s", {}, 0x61, 1])
        self.assertEqual(len(raw), P.message_length(raw[:16]))
        msg = P.parse_message(raw)
        self.assertEqual((msg["type"], msg["serial"], msg["path"], msg["interface"], msg["member"], msg["sig"]),
                         (1, 9, "/org/x", "org.x.I", "M", "oa{sv}iu"))
        self.assertEqual(msg["body"], ["/s", {}, 0x61, 1])

    def test_request_path(self):
        self.assertEqual(P.request_path(":1.42", "boreasab"), "/org/freedesktop/portal/desktop/request/1_42/boreasab")


class FakePortal:
    """Answers like xdg-desktop-portal: each request answers with a Response signal."""

    def __init__(self, devices=1, code=0, shortcut_signals=()):
        self.unique = ":1.7"
        self.calls = []
        self.pending = []
        self.devices, self.code = devices, code
        self.shortcut_signals = list(shortcut_signals)
        self.closed = False
        self.session = "/org/freedesktop/portal/desktop/session/1_7/s"

    def add_match(self, rule):
        pass

    def call(self, dest, path, iface, member, sig="", *args, timeout=10.0):
        self.calls.append((iface, member, sig, args))
        if member in ("CreateSession", "SelectDevices", "Start", "BindShortcuts"):
            token = args[-1]["handle_token"].value
            handle = P.request_path(self.unique, token)
            results = {}
            if member == "CreateSession":
                results = {"session_handle": self.session}
            elif member == "Start":
                results = {"devices": self.devices, "restore_token": "new-token"}
            elif member == "BindShortcuts":
                results = {"shortcuts": [(P.SHORTCUT_ID, {"trigger_description": "Meta+Alt+D"})]}
            self.pending.append({"type": P.SIGNAL, "member": "Response", "path": handle,
                                 "body": [self.code if member == "Start" or member == "BindShortcuts" else 0,
                                          results]})
            if member == "BindShortcuts":
                self.pending += self.shortcut_signals
            return [handle]
        return []

    def wait_signal(self, test, timeout):
        for i, msg in enumerate(self.pending):
            if test(msg):
                return self.pending.pop(i)
        raise P.DBusError("no more signals")

    def close(self):
        self.closed = True


class TestPortalTyping(unittest.TestCase):
    def test_types_each_character_with_press_and_release(self):
        fake = FakePortal()
        token = P.type_text("ağ", "old-token", connect=lambda: fake, pause=0)
        self.assertEqual(token, "new-token")
        select = next(c for c in fake.calls if c[1] == "SelectDevices")
        options = select[3][-1]
        self.assertEqual((options["types"].sig, options["types"].value), ("u", 1))
        self.assertEqual((options["persist_mode"].sig, options["persist_mode"].value), ("u", 2))
        self.assertEqual(options["restore_token"].value, "old-token")
        keys = [c[3][2:] for c in fake.calls if c[1] == "NotifyKeyboardKeysym"]
        self.assertEqual(keys, [(0x61, 1), (0x61, 0), (0x100011F, 1), (0x100011F, 0)])
        self.assertTrue(all(c[2] == "oa{sv}iu" for c in fake.calls if c[1] == "NotifyKeyboardKeysym"))
        self.assertEqual(fake.calls[-1][1], "Close")
        self.assertTrue(fake.closed)

    def test_refused_permission(self):
        fake = FakePortal(code=1)
        with self.assertRaises(P.PortalDenied):
            P.type_text("a", connect=lambda: fake, pause=0)
        self.assertFalse(any(c[1] == "NotifyKeyboardKeysym" for c in fake.calls))
        self.assertTrue(fake.closed)

    def test_no_keyboard_granted(self):
        fake = FakePortal(devices=2)
        with self.assertRaises(P.PortalDenied):
            P.type_text("a", connect=lambda: fake, pause=0)
        self.assertFalse(any(c[1] == "NotifyKeyboardKeysym" for c in fake.calls))

    def test_shortcut_listener(self):
        fake = FakePortal()
        session = fake.session
        fake.shortcut_signals = [
            {"type": P.SIGNAL, "interface": P.SHORTCUTS, "member": "Activated",
             "body": [session, "other", 1, {}]},
            {"type": P.SIGNAL, "interface": P.SHORTCUTS, "member": "Activated",
             "body": [session, P.SHORTCUT_ID, 1, {}]},
            {"type": P.SIGNAL, "interface": P.SHORTCUTS, "member": "Deactivated",
             "body": [session, P.SHORTCUT_ID, 2, {}]},
        ]
        events = []
        listener = P.ShortcutListener(lambda name, value: events.append((name, value)), connect=lambda: fake)
        listener.run()   # in this thread: ends when the fake has no more signals
        self.assertEqual(events[:3], [("bound", "Meta+Alt+D"), ("pressed", None), ("released", None)])
        bind = next(c for c in fake.calls if c[1] == "BindShortcuts")
        self.assertEqual(bind[2], "oa(sa{sv})sa{sv}")
        self.assertEqual(bind[3][1][0][1]["preferred_trigger"].value, "LOGO+ALT+d")

    def test_stopped_listener_never_binds(self):
        fake = FakePortal()
        events = []
        listener = P.ShortcutListener(lambda name, value: events.append(name), connect=lambda: fake)
        listener.stop()   # before run() has a connection
        listener.run()
        self.assertFalse(any(c[1] in ("CreateSession", "BindShortcuts") for c in fake.calls))
        self.assertEqual(events, [])
        self.assertTrue(fake.closed)


# ---- GUI ----

from PySide6.QtCore import QCoreApplication  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

qa = QApplication.instance() or QApplication(sys.argv)

from boreas.gui import dictation as GD  # noqa: E402


class FakeSettings:
    def __init__(self, **values):
        self.values = values

    def value(self, key, default=None, type=None):
        return self.values.get(key, default)

    def setValue(self, key, value):
        self.values[key] = value

    def sync(self):
        pass


def wait_for(test, seconds=10.0):
    end = time.monotonic() + seconds
    while not test() and time.monotonic() < end:
        QCoreApplication.processEvents()
        time.sleep(0.01)
    return test()


class GuiCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.bin = os.path.join(self.tmp, "bin")
        self.data = os.path.join(self.tmp, "data")
        self.run_dir = os.path.join(self.tmp, "run")
        os.makedirs(self.bin)
        os.makedirs(self.run_dir)
        env = patch.dict(os.environ, {"PATH": self.bin + os.pathsep + os.environ.get("PATH", ""),
                                      "XDG_DATA_HOME": self.data, "XDG_RUNTIME_DIR": self.run_dir})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(i18n.set_language, i18n.current)  # other modules' tests expect their language back
        i18n.set_language("tr")

    def script(self, name, body):
        path = os.path.join(self.bin, name)
        with open(path, "w") as f:
            f.write(f"#!{sys.executable}\n" + body)
        os.chmod(path, 0o755)
        return path

    def fake_whisper(self):
        self.args_file = os.path.join(self.tmp, "args")
        self.script("whisper-cli", f"""import sys, wave
args = sys.argv[1:]
wav = args[args.index('-f') + 1]
with wave.open(wav) as w:
    assert w.getframerate() == 16000 and w.getnchannels() == 1
open({self.args_file!r}, 'w').write(' '.join(args))
print('Merhaba dunya')
""")

    def fake_model(self):
        os.makedirs(D.model_dir(), exist_ok=True)
        with open(D.model_path("base"), "wb") as f:
            f.truncate(D.MODELS["base"][2])

    def fake_recorder(self, seconds=1.0):
        pcm = os.path.join(self.tmp, "speech.raw")
        with open(pcm, "wb") as f:
            f.write(sine(seconds, 0.5))
        return self.script("fake-pw-record", f"""import sys
sys.stdout.buffer.write(open({pcm!r}, 'rb').read())
sys.stdout.flush()
""")


class TestController(GuiCase):
    def test_records_transcribes_and_types(self):
        self.fake_whisper()
        self.fake_model()
        recorder = self.fake_recorder()
        settings = FakeSettings(dictation_enabled="true", dictation_language="tr", dictation_portal_token="t0")
        c = GD.DictationController(settings)
        typed, texts, states = [], [], []
        c.typer = lambda text, token: typed.append((text, token)) or "t1"
        c.text_ready.connect(texts.append)
        c.state_changed.connect(states.append)
        with patch.dict(os.environ, {"BOREAS_PWRECORD": recorder}):
            self.assertTrue(c.start())
            self.assertTrue(wait_for(lambda: c.state == "idle" and typed))
        self.assertEqual(texts, ["Merhaba dunya"])
        self.assertEqual(typed, [("Merhaba dunya ", "t0")])
        self.assertEqual(settings.values["dictation_portal_token"], "t1")
        self.assertEqual(states[:2], ["listening", "transcribing"])
        self.assertEqual(os.listdir(self.run_dir), [])   # the temporary WAV is gone
        with open(self.args_file) as f:
            args = f.read().split()
        self.assertEqual(args[args.index("-l") + 1], "tr")

    def test_test_button_types_nothing(self):
        self.fake_whisper()
        self.fake_model()
        recorder = self.fake_recorder()
        c = GD.DictationController(FakeSettings(dictation_enabled=True))
        typed, texts = [], []
        c.typer = lambda text, token: typed.append(text)
        c.text_ready.connect(texts.append)
        with patch.dict(os.environ, {"BOREAS_PWRECORD": recorder}):
            c.start(test=True)
            self.assertTrue(wait_for(lambda: texts and c.state == "idle"))
        self.assertEqual(texts, ["Merhaba dunya"])
        self.assertEqual(typed, [])

    def test_missing_whisper_or_model(self):
        errors = []
        c = GD.DictationController(FakeSettings(dictation_enabled=True))
        c.error.connect(errors.append)
        with patch.object(D, "find_binary", return_value=None):
            self.assertFalse(c.start())
        self.assertEqual(errors[-1], "whisper-cli bulunamadı: whisper-cpp paketini kurun")
        self.fake_whisper()
        self.assertFalse(c.start())
        self.assertEqual(errors[-1], "Model indirilmedi")
        self.assertEqual(c.state, "idle")

    def test_refused_typing_is_reported(self):
        self.fake_whisper()
        self.fake_model()
        recorder = self.fake_recorder()
        c = GD.DictationController(FakeSettings(dictation_enabled=True))
        errors = []
        c.error.connect(errors.append)

        def refuse(text, token):
            raise P.PortalDenied("Start")
        c.typer = refuse
        with patch.dict(os.environ, {"BOREAS_PWRECORD": recorder}):
            c.start()
            self.assertTrue(wait_for(lambda: errors))
        self.assertEqual(errors, ["Yazmak için masaüstünden izin gerekir"])

    def test_settings_are_checked_when_written(self):
        settings = FakeSettings()
        c = GD.DictationController(settings)
        c.set_value("dictation_max_seconds", 999)
        c.set_value("dictation_mode", "bogus")
        c.set_value("dictation_source", "../x")
        self.assertEqual(settings.values["dictation_max_seconds"], 120)
        self.assertEqual(settings.values["dictation_mode"], "hold")
        self.assertEqual(settings.values["dictation_source"], "default")

    def test_shortcut_hold_and_toggle(self):
        settings = FakeSettings(dictation_enabled=True)
        c = GD.DictationController(settings)
        calls = []
        c.start = lambda test=False: calls.append("start")
        c.stop = lambda: calls.append("stop")
        c.toggle = lambda: calls.append("toggle")
        c.listener = object()
        c._on_event("bound", "Meta+Alt+D")
        c._on_event("pressed", None)
        c._on_event("released", None)
        settings.values["dictation_mode"] = "toggle"
        c._on_event("pressed", None)
        c._on_event("released", None)
        self.assertEqual(calls, ["start", "stop", "toggle"])
        self.assertEqual(c.trigger, "Meta+Alt+D")

    def test_events_of_an_old_listener_are_dropped(self):
        settings = FakeSettings(dictation_enabled=True)
        c = GD.DictationController(settings)
        calls = []
        c.start = lambda test=False: calls.append("start")
        old, new = object(), object()
        c.listener = new
        c._on_event("pressed", None, old)
        c._on_event("bound", "Meta+X", old)
        self.assertEqual((calls, c.trigger), ([], ""))
        c._on_event("pressed", None, new)
        self.assertEqual(calls, ["start"])

    def test_listener_events_carry_their_listener(self):
        c = GD.DictationController(FakeSettings(dictation_enabled=True))
        made = []

        class Listener:
            def __init__(self, cb):
                self.cb = cb
                made.append(self)

            def start(self):
                pass

            def stop(self):
                pass
        c.listener_factory = Listener
        seen = []
        c._on_event = lambda name, value, source=None: seen.append((name, source))
        c._event.disconnect()
        c._event.connect(c._on_event)
        with patch.dict(os.environ, {"BOREAS_NO_PORTAL": ""}):
            c.apply()
        made[0].cb("pressed", None)
        self.assertEqual(seen, [("pressed", made[0])])

    def test_refused_shortcut_is_shown(self):
        c = GD.DictationController(FakeSettings(dictation_enabled=True))
        labels = []
        c.shortcut_changed.connect(labels.append)
        c.listener = listener = object()
        c._on_event("error", "denied", listener)
        self.assertIsNone(c.listener)
        self.assertTrue(c.shortcut_error)
        self.assertEqual(labels, [""])

    def test_recorder_failure_is_reported(self):
        self.fake_whisper()
        self.fake_model()
        recorder = self.script("bad-pw-record", """import sys
sys.stderr.write("failed to connect: Host is down\\n")
sys.exit(1)
""")
        c = GD.DictationController(FakeSettings(dictation_enabled=True))
        errors = []
        c.error.connect(errors.append)
        with patch.dict(os.environ, {"BOREAS_PWRECORD": recorder}):
            self.assertTrue(c.start())
            self.assertTrue(wait_for(lambda: errors and c.state == "idle"))
        self.assertEqual(errors, ["Sesle yazdırma başarısız: failed to connect: Host is down"])

    def test_short_recording_stopped_by_the_user_is_silent(self):
        self.fake_whisper()
        self.fake_model()
        recorder = self.script("slow-pw-record", "import time\ntime.sleep(30)\n")
        c = GD.DictationController(FakeSettings(dictation_enabled=True))
        errors = []
        c.error.connect(errors.append)
        with patch.dict(os.environ, {"BOREAS_PWRECORD": recorder}):
            self.assertTrue(c.start())
            self.assertTrue(wait_for(lambda: c.proc is not None and c.proc.state() == GD.QProcess.Running))
            c.stop()
            self.assertTrue(wait_for(lambda: c.state == "idle"))
        self.assertEqual(errors, [])

    def test_missing_recorder(self):
        self.fake_whisper()
        self.fake_model()
        c = GD.DictationController(FakeSettings(dictation_enabled=True))
        errors = []
        c.error.connect(errors.append)
        with patch.dict(os.environ, {"BOREAS_PWRECORD": ""}), patch.object(D, "find_binary", return_value="/usr/bin/whisper-cli"), \
                patch.object(GD.shutil, "which", return_value=None):
            self.assertFalse(c.start())
        self.assertEqual(errors, ["pw-record bulunamadı: pipewire paketini kurun"])

    def test_listener_only_while_on(self):
        settings = FakeSettings()
        c = GD.DictationController(settings)
        made = []

        class Listener:
            def __init__(self, cb):
                made.append(self)
                self.stopped = False

            def start(self):
                pass

            def stop(self):
                self.stopped = True
        c.listener_factory = Listener
        with patch.dict(os.environ, {"BOREAS_NO_PORTAL": ""}):
            c.apply()
            self.assertEqual(made, [])
            c.set_value("dictation_enabled", True)
            self.assertEqual(len(made), 1)
            c.set_value("dictation_enabled", False)
            self.assertTrue(made[0].stopped)
            self.assertIsNone(c.listener)

    def test_silence_stops_in_toggle_mode(self):
        c = GD.DictationController(FakeSettings(dictation_mode="toggle"))
        c.state = "listening"
        stopped = []
        c.stop = lambda: stopped.append(True)

        class Proc:
            def __init__(self):
                self.chunks = [sine(0.5, 0.5), bytes(int(D.RATE * 2 * 1.6))]

            def readAllStandardOutput(self):
                return self.chunks.pop(0)
        c.proc = Proc()
        c._read()
        self.assertTrue(c.heard)
        self.assertEqual(stopped, [])
        c._read()
        self.assertEqual(stopped, [True])


class TestCard(GuiCase):
    def card(self, **values):
        c = GD.DictationController(FakeSettings(**values))
        # pw-dump is not run: the microphone list comes from here
        patcher = patch.object(GD, "run_async", lambda fn, cb=None: cb and cb([("alsa_input.mic", "Built-in")]))
        patcher.start()
        self.addCleanup(patcher.stop)
        return c, GD.DictationCard(c)

    def test_recognition_languages_use_whisper_codes(self):
        with patch.dict(i18n.LANGUAGES, i18n.NAMES):
            c, card = self.card()
        data = [card.language.itemData(i) for i in range(card.language.count())]
        self.assertEqual(data[:3], ["ui", "auto", "en"])
        self.assertEqual(len(data), len(set(data)))
        self.assertIn("no", data)   # Norsk bokmål
        self.assertIn("tl", data)   # Filipino
        self.assertNotIn("zh_TW", data)  # whisper has one Chinese: zh
        self.assertTrue(all(d in ("ui", "auto") or D.sanitize({"dictation_language": d})["dictation_language"] == d
                            for d in data))

    def test_off_by_default(self):
        c, card = self.card()
        self.assertFalse(card.enabled.isChecked())
        self.assertFalse(card.body.isEnabled())

    def test_whisper_missing_warning(self):
        with patch.object(D, "find_binary", return_value=None):
            c, card = self.card(dictation_enabled=True)
        self.assertEqual(card.state_label.text(), "whisper-cli bulunamadı: whisper-cpp paketini kurun")
        self.assertFalse(card.test_button.isEnabled())

    def test_download_button_while_model_missing(self):
        self.fake_whisper()
        c, card = self.card(dictation_enabled=True)
        self.assertFalse(card.download_button.isHidden())
        self.assertEqual(card.state_label.text(), "Model indirilmedi")
        self.fake_model()
        card.refresh()
        self.assertTrue(card.download_button.isHidden())
        self.assertEqual(card.state_label.text(), "Hazır")
        self.assertTrue(card.test_button.isEnabled())
        self.assertTrue(card.dictate_button.isEnabled())

    def test_download_before_whisper_is_installed(self):
        with patch.object(D, "find_binary", return_value=None):
            c, card = self.card(dictation_enabled=True)
            self.assertFalse(card.download_button.isHidden())
            self.assertEqual(card.state_label.text(), "whisper-cli bulunamadı: whisper-cpp paketini kurun")
            self.assertFalse(card.dictate_button.isEnabled())

    def test_dictate_button_starts_and_stops(self):
        self.fake_whisper()
        self.fake_model()
        c, card = self.card(dictation_enabled=True)
        calls = []
        c.toggle = lambda: calls.append("toggle")
        card.dictate_button.clicked.disconnect()
        card.dictate_button.clicked.connect(c.toggle)
        self.assertEqual(card.dictate_button.text(), "Konuş ve yaz")
        card.dictate_button.click()
        self.assertEqual(calls, ["toggle"])
        c.state = "listening"
        card.refresh()
        self.assertTrue(card.dictate_button.isEnabled())   # a second press stops
        c.state = "transcribing"
        card.refresh()
        self.assertFalse(card.dictate_button.isEnabled())

    def test_controls_write_the_settings(self):
        c, card = self.card()
        card.enabled.click()
        self.assertEqual(c.settings.values["dictation_enabled"], True)
        self.assertTrue(card.body.isEnabled())
        card.mode.activated.emit(card.mode.findData("toggle"))
        card.model.activated.emit(card.model.findData("small"))
        card.language.activated.emit(card.language.findData("de"))
        self.assertEqual(card.source.findData("alsa_input.mic"), 1)
        card.source.activated.emit(1)
        v = c.settings.values
        self.assertEqual((v["dictation_mode"], v["dictation_model"], v["dictation_language"], v["dictation_source"]),
                         ("toggle", "small", "de", "alsa_input.mic"))
        self.assertTrue(card.model.itemText(0).startswith("Base · 148 MB"))

    def test_shortcut_label(self):
        c, card = self.card(dictation_enabled=True)
        self.assertTrue(card.shortcut_label.isHidden())
        c.shortcut_changed.emit("Meta+Alt+D")
        self.assertEqual(card.shortcut_label.text(), "Kısayol: Meta+Alt+D")

    def test_shortcut_refused_label(self):
        c, card = self.card(dictation_enabled=True)
        c.listener = listener = object()
        c._on_event("error", "denied", listener)
        self.assertFalse(card.shortcut_label.isHidden())
        self.assertEqual(card.shortcut_label.text(), "Kısayol kullanılamıyor: Konuş ve yaz düğmesini kullanın")

    def test_download_result(self):
        c, card = self.card(dictation_enabled=True)
        c._downloaded(D.ChecksumError("x"))
        self.assertEqual(card.state_label.text(), "İndirme başarısız: dosya sağlama toplamıyla uyuşmadı")
        self.assertTrue(card.bar.isHidden())


class TestAppWiring(GuiCase):
    """The card in the Settings window and the Dictate item in the tray."""

    def setUp(self):
        super().setUp()
        try:
            import test_gui as G
        except ImportError:
            from . import test_gui as G
        from boreas.gui import app as A
        self.A = A
        for target, name, value in ((A, "run_async", lambda *a, **k: None),
                                    (GD, "run_async", lambda *a, **k: None)):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.fake = G.FakeSettings()
        with patch.object(A, "QSettings", lambda *args: self.fake), \
                patch.object(A.QTimer, "singleShot", lambda *args: None):
            self.w = A.MainWindow()
        self.w.timer.stop()
        self.w.update_timer.stop()
        self.w.busy = False
        self.w.status = dict(G.TestSettingsWindow.FULL)
        self.w.action = lambda cmd, after=None, **kw: None
        self.w.render()

    def tearDown(self):
        if self.w.settings_window is not None:
            self.w.settings_window.close()
        self.w.quitting = True
        self.w.tray.hide()
        self.w.close()

    def texts(self):
        return [a.text() for a in self.w.tray_menu.actions()]

    def test_settings_window_has_the_card(self):
        self.w.open_settings()
        card = self.w.settings_window.dictation_card
        self.assertIs(card.c, self.w.dictation)
        self.assertFalse(card.body.isEnabled())

    def test_tray_item_follows_the_setting(self):
        self.assertNotIn("Konuş ve yaz", self.texts())
        self.w.dictation.set_value("dictation_enabled", True)
        self.w.render()
        self.assertIn("Konuş ve yaz", self.texts())
        self.w.dictation.set_value("dictation_enabled", False)
        self.w.render()
        self.assertNotIn("Konuş ve yaz", self.texts())

    def test_tray_tip_while_listening(self):
        self.w.dictation._set_state("listening")
        self.assertIn("Dinleniyor…", self.w.tray.toolTip())
        self.w.render()   # the 2 s refresh keeps it
        self.assertIn("Dinleniyor…", self.w.tray.toolTip())
        self.w.dictation._set_state("transcribing")
        self.w.render()
        self.assertIn("Yazıya çevriliyor…", self.w.tray.toolTip())
        self.w.dictation._set_state("idle")
        self.assertNotIn("Yazıya çevriliyor…", self.w.tray.toolTip())
        self.assertIn("Boreas · ", self.w.tray.toolTip())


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

