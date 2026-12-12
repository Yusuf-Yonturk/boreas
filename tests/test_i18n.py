"""Translation tests: every source text has a translation in every language, placeholders are kept."""

import ast
import os
import re
import string
import sys
import unittest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)

from boreas import i18n  # noqa: E402
from boreas.translations import MESSAGES, ORDER, _T  # noqa: E402


def gui_sources() -> set:
    """Texts translated with _("...") in the UI code and the values of constant tables used with _()."""
    keys = set()
    for f in ("boreas/gui/app.py", "boreas/gui/fans.py", "boreas/gui/profile.py", "boreas/gui/keys.py",
              "boreas/gui/lighting.py", "boreas/i18n.py"):
        with open(os.path.join(ROOT, f), encoding="utf-8") as fh:
            tree = ast.parse(fh.read())
        for n in ast.walk(tree):
            if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "_" and n.args \
                    and isinstance(n.args[0], ast.Constant):
                keys.add(n.args[0].value)
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from boreas.gui import app as A, fans as F, lighting as L
    keys |= {l for _, l in A.GPU_LABELS + L.AURA_SPEEDS}
    keys |= set(L.AURA_LABELS.values())
    keys |= set(A.GPU_HINTS.values()) | set(A.THEME_NAMES.values())
    keys |= {t for p in A.PAGES.values() for t in p} - {"Boreas"}
    keys |= set(i18n.BUILTIN_NAMES.values())
    for d in (F.TITLES, F.PPT_LABELS, F.NV_LABELS):
        keys |= set(d.values())
    keys |= {"charging", "discharging", "full", "not charging", "Saved", "Not saved", "Applying…"}
    return keys


def fields(s: str) -> set:
    return {f for _, f, _, _ in string.Formatter().parse(s) if f}


class TestCatalog(unittest.TestCase):
    def test_every_language_listed(self):
        self.assertEqual(set(ORDER) | {"en"}, set(i18n.LANGUAGES))

    def test_every_entry_has_all_languages(self):
        for src, tr in _T.items():
            self.assertEqual(len(tr), len(ORDER), src)
            for t in tr:
                self.assertTrue(t.strip(), src)

    def test_placeholders_kept(self):
        for src, tr in MESSAGES.items():
            for lang, t in tr.items():
                self.assertEqual(fields(t), fields(src), f"{lang}: {src}")

    def test_all_gui_text_translated(self):
        missing = sorted(gui_sources() - set(MESSAGES))
        self.assertEqual(missing, [])


def runtime_error_texts(path: str) -> set:
    """The messages raised as RuntimeError("...") in a module; f-string parts become sample values."""
    def texts(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.value
        elif isinstance(node, ast.JoinedStr):
            yield "".join(v.value if isinstance(v, ast.Constant) else "x1" for v in node.values)
        elif isinstance(node, ast.IfExp):
            yield from texts(node.body)
            yield from texts(node.orelse)
    with open(os.path.join(ROOT, path), encoding="utf-8") as fh:
        tree = ast.parse(fh.read())
    found = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "RuntimeError" and n.args:
            found |= set(texts(n.args[0]))
    return found


class TestSetupAndUpdateErrors(unittest.TestCase):
    """setup.py and update.py errors are shown in the window, inside an already translated sentence."""

    def tearDown(self):
        i18n.set_language("en")

    def test_every_runtime_error_message_is_in_the_catalog(self):
        i18n.set_language("tr")
        texts = runtime_error_texts("boreas/setup.py") | runtime_error_texts("boreas/update.py")
        self.assertIn("pkexec not found. Run in a terminal: sudo boreas-setup enable", texts)
        missing = sorted(t for t in texts if i18n.tr_msg(t) == t)
        self.assertEqual(missing, [])


class TestInstaller(unittest.TestCase):
    def test_install_sh_offers_every_language(self):
        with open(os.path.join(ROOT, "install.sh"), encoding="utf-8") as fh:
            script = fh.read()
        codes = re.search(r'^CODES="([^"]+)"', script, re.M).group(1).split()
        self.assertEqual(sorted(codes), sorted(i18n.LANGUAGES))
        menu = script[script.index("cat <<'EOF'"):script.index("\nEOF\n")]
        numbers = sorted(int(n) for n in re.findall(r"(\d+)\) ", menu))
        self.assertEqual(numbers, list(range(1, len(codes) + 1)))
        for n, code in enumerate(codes, 1):
            self.assertRegex(menu, rf"\b{n}\) {re.escape(i18n.LANGUAGES[code])}")
        self.assertIn(f'"Choose 1-{len(codes)} [%s]: "', script)


class TestLookup(unittest.TestCase):
    def tearDown(self):
        i18n.set_language("en")
        os.environ.pop("BOREAS_LANG", None)

    def test_english_is_default(self):
        os.environ.pop("BOREAS_LANG", None)
        self.assertEqual(i18n.choose(None), "en")
        self.assertEqual(i18n._("Quit"), "Quit")

    def test_choose_order(self):
        class S:
            def value(self, k, d=None):
                return "de_DE" if k == "language" else d
        self.assertEqual(i18n.choose(S()), "de")
        os.environ["BOREAS_LANG"] = "pt_BR.UTF-8"
        self.assertEqual(i18n.choose(S()), "pt")
        os.environ["BOREAS_LANG"] = "xx"
        self.assertEqual(i18n.choose(S()), "de")  # unknown languages are skipped

    def test_daemon_messages_translated(self):
        i18n.set_language("tr")
        self.assertEqual(i18n.tr_msg("Could not write the cpu fan curve: Battery not found"),
                         "cpu fan eğrisi yazılamadı: Pil bulunamadı")
        self.assertEqual(i18n.tr_msg("Could not write to the SMU: busy"), "SMU'ya yazılamadı: busy")
        self.assertEqual(i18n.tr_msg("CPU temperature limit must be 75..96"), "CPU sıcaklık limiti 75..96 olmalı")
        self.assertEqual(i18n.tr_msg("something new"), "something new")

    def test_hot_limit_notice_translated(self):
        i18n.set_language("tr")
        self.assertEqual(i18n.tr_msg("CPU at 88 °C: this mode's 80 °C limit is not being held"),
                         "CPU 88 °C'de: bu modun 80 °C limiti tutturulamıyor")

    def test_daemon_messages_match_templates(self):
        """Messages produced by the service must match the catalog templates (the test breaks if the source changes)."""
        with open(os.path.join(ROOT, "boreas/daemon.py"), encoding="utf-8") as fh:
            src = fh.read()
        for m in re.findall(r'set_notice\((f?"[^"]+")', src):
            text = m.lstrip("f").strip('"')
            if text.startswith("{CONFLICT_NOTICE}"):
                continue
            if text.endswith(". "):  # two-part Eco message: the second part is a separate string
                text += "It will be applied after a reboot."
            pattern = re.sub(r"\{[^}]+\}", "X", text)
            i18n.set_language("tr")
            self.assertNotEqual(i18n.tr_msg(pattern), pattern, text)

    def test_specific_template_wins_over_the_generic_one(self):
        i18n.set_language("tr")
        self.assertEqual(i18n.tr_msg("Could not apply the postponed Eco mode: [Errno 5] I/O error"),
                         "Ertelenen Eco modu uygulanamadı: [Errno 5] I/O error")
        self.assertEqual(i18n.tr_msg("Could not apply aura: Aura keyboard not found"),
                         "aura uygulanamadı: Aura klavye bulunamadı")

    def test_keyboard_profile_messages_have_real_translations(self):
        sources = ("Profile", "Profile: {name}", "Edit profile", "Edit key colors…", "Edit...", "More", "Add game...", "Add executable...",
                   "Pick running game...", "Remove", "Executable", "No running programs found.",
                   "No keyboard lighting to save", "Too many keyboard profiles",
                   "Unknown keyboard profile", "The keyboard profile changed", "Invalid game executable name",
                   "Too many game profiles",
                   "Could not apply the game keyboard profile: {e}", "Invalid keyboard profile name",
                   "Invalid keyboard profile id", "Delete keyboard profile {name}?",
                   "Profile name must be 1 to 40 characters.", "Default", "Rename", "Duplicate",
                   "Delete", "Games", "now: {game}", "New profile", "Profile name:", "{name} copy",
                   "A keyboard profile with this name already exists")
        for lang in ORDER:
            i18n.set_language(lang)
            for source in sources:
                with self.subTest(lang=lang, source=source):
                    self.assertNotEqual(i18n.tr_msg(source), source)

    def test_keyboard_profile_redesign_uses_requested_turkish(self):
        expected = {"Per-key colors": "Tuş tuş renk", "Profile: {name}": "Profil: {name}",
                    "Edit profile": "Profili düzenle", "Edit key colors…": "Tuş renklerini düzenle…",
                    "Edit...": "Düzenle…", "More": "Daha fazla",
                    "The keyboard profile changed": "Klavye profili değişti",
                    "Add game...": "Oyun ekle…", "Remove": "Kaldır",
                    "Default": "Varsayılan", "Rename": "Yeniden adlandır",
                    "Duplicate": "Çoğalt", "Delete": "Sil", "Games": "Oyunlar",
                    "now: {game}": "şu an: {game}", "New profile": "Yeni profil", "Profile name:": "Profil adı:",
                    "{name} copy": "{name} kopya",
                    "A keyboard profile with this name already exists": "Bu adda bir klavye profili zaten var"}
        i18n.set_language("tr")
        for source, translated in expected.items():
            with self.subTest(source=source):
                self.assertEqual(i18n.tr_msg(source), translated)

    def test_fan_led_messages_are_translated(self):
        expected = {"Fan key color": "Fan rengi", "Follows mode": "Moda göre", "Off": "Kapalı",
                    "Invalid fan key color setting": "Geçersiz fan tuşu rengi ayarı"}
        for lang in ORDER:
            i18n.set_language(lang)
            for source, turkish in expected.items():
                with self.subTest(lang=lang, source=source):
                    text = i18n.tr_msg(source)
                    self.assertNotEqual(text, source)
                    if lang == "tr":
                        self.assertEqual(text, turkish)

    def test_game_keyboard_error_uses_specific_template_and_translates_detail(self):
        source = "Could not apply the game keyboard profile: {e}"
        detail = "Aura keyboard not found"
        for lang in ORDER:
            with self.subTest(lang=lang):
                i18n.set_language(lang)
                self.assertEqual(i18n.tr_msg(source.format(e=detail)),
                                 MESSAGES[source][lang].format(e=MESSAGES[detail][lang]))

    def test_gpu_engine_errors_are_translated(self):
        """What the GPU card and the backend switch can show must not stay in English."""
        shown = []
        def message(node):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                return [node.value]
            if isinstance(node, ast.IfExp):
                return message(node.body) + message(node.orelse)
            if isinstance(node, ast.JoinedStr):
                return ["".join(v.value if isinstance(v, ast.Constant) else "x1" for v in node.values)]
            return []
        with open(os.path.join(ROOT, "boreas/gpu_cardwire.py"), encoding="utf-8") as fh:
            tree = ast.parse(fh.read())
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and getattr(node.func, "id", None) in ("OSError", "ValueError")
                    and node.args):
                shown += message(node.args[0])
        shown += ["GPU switching is not supported on this device", "Eco and Optimized need an NVIDIA dGPU",
                  "Eco and Optimized are not supported on this device",
                  "Eco is offered here only through the cardwire backend",
                  "Backend transition could not be applied immediately", "No such fan: turbine", "Invalid value for ppt"]
        self.assertGreaterEqual(len(shown), 14)
        for lang in ORDER:
            i18n.set_language(lang)
            for text in shown:
                self.assertNotEqual(i18n.tr_msg(text), text, f"{lang}: {text}")

    def test_cardwire_transition_guidance_and_nested_errors_are_translated(self):
        error = "cardwire D-Bus request failed: Invalid cardwire D-Bus response"
        for lang in ORDER:
            i18n.set_language(lang)
            for text in ("Backend rollback failed: " + error,
                         error + "; rollback failed: " + error,
                         "Could not change the GPU mode: " + error):
                translated = i18n.tr_msg(text)
                self.assertNotEqual(translated, text)
                self.assertNotIn("cardwire D-Bus request failed", translated)
                self.assertNotIn("Invalid cardwire D-Bus response", translated)

    def test_retired_backend_notice_is_translated_in_every_language(self):
        notice = "The built-in eBPF GPU engine was removed. eBPF GPU switching now uses cardwire: install cardwire and pick it as the GPU backend."
        self.assertEqual(set(MESSAGES[notice]), set(ORDER))
        for lang in ORDER:
            with self.subTest(lang=lang):
                i18n.set_language(lang)
                self.assertTrue(MESSAGES[notice][lang].strip())
                self.assertNotEqual(MESSAGES[notice][lang], notice)
                self.assertEqual(i18n.tr_msg(notice), MESSAGES[notice][lang])

    def test_cardwire_backend_errors_are_translated_in_every_language(self):
        shown = ["GPU backend must be 'firmware' or 'cardwire'",
                 "cardwire is not running: install it and enable cardwired.service",
                 "cardwire does not offer Integrated mode on this device",
                 "Leave firmware Eco and reboot before selecting cardwire",
                 "Leave Ultimate and reboot before selecting cardwire"]
        for lang in ORDER:
            i18n.set_language(lang)
            for text in shown:
                with self.subTest(lang=lang, text=text):
                    self.assertIn(text, MESSAGES)
                    translated = MESSAGES[text][lang]
                    self.assertTrue(translated.strip())
                    self.assertNotEqual(translated, text)
                    self.assertEqual(i18n.tr_msg(text), translated)
                    self.assertEqual(i18n.tr_msg("Could not change the GPU mode: " + text),
                                     i18n._("Could not change the GPU mode: {error}").format(error=translated))

    def test_optimized_cardwire_refusal_and_fallback_translated_in_every_language(self):
        reason = "Optimized is not available with the cardwire backend"
        self.assertIn(reason, MESSAGES)
        self.assertEqual(set(MESSAGES[reason]), set(ORDER))
        for lang in ORDER:
            with self.subTest(lang=lang):
                i18n.set_language(lang)
                translated = MESSAGES[reason][lang]
                self.assertTrue(translated.strip())
                self.assertNotEqual(translated, reason)
                self.assertEqual(i18n.tr_msg(reason), translated)
                self.assertEqual(i18n.tr_msg(reason + ". The GPU mode was set to Standard."),
                                 i18n._("{reason}. The GPU mode was set to Standard.").format(reason=translated))
                self.assertNotIn(chr(0x2014), translated)
                self.assertFalse(any(chr(c) in translated for c in range(0x2190, 0x2200)))

    def test_smart_strings_translated_in_every_language(self):
        shown = ("cardwire decides per app: the dGPU stays off until an app is allowed in cardwire",
                 "A display is connected to the dGPU; refusing Smart", "Smart mode needs the cardwire backend",
                 "cardwire does not offer Smart mode on this device")
        for text in shown:
            self.assertIn(text, MESSAGES)
            self.assertEqual(set(MESSAGES[text]), set(ORDER))
            for lang in ORDER:
                with self.subTest(text=text, lang=lang):
                    i18n.set_language(lang)
                    translated = MESSAGES[text][lang]
                    self.assertTrue(translated.strip())
                    self.assertNotEqual(translated, text)
                    self.assertEqual(i18n.tr_msg(text), translated)
                    self.assertNotIn(chr(0x2014), translated)
                    self.assertFalse(any(chr(c) in translated for c in range(0x2190, 0x2200)))
        for lang in ORDER:
            i18n.set_language(lang)
            reason = "Smart mode needs the cardwire backend"
            self.assertEqual(i18n.tr_msg(reason + ". The GPU mode was set to Standard."),
                             i18n._("{reason}. The GPU mode was set to Standard.").format(reason=i18n._(reason)))

    def test_smart_mode_name_is_untranslated_in_every_language(self):
        self.assertEqual(set(MESSAGES["Smart"]), set(ORDER))
        for lang in ("en", *ORDER):
            with self.subTest(lang=lang):
                i18n.set_language(lang)
                self.assertEqual(i18n._("Smart"), "Smart")
                self.assertEqual(i18n.tr_msg("Smart"), "Smart")
                if lang != "en":
                    self.assertEqual(MESSAGES["Smart"][lang], "Smart")

    def test_cardwire_saved_mode_and_startup_guidance_in_all_languages(self):
        shown = ["cardwired is starting; try again in a few seconds",
                 "cardwire will block the dGPU again at its next start: start cardwired so Boreas can switch it to Hybrid, or disable it (sudo systemctl disable cardwired)"]
        source = ""
        for path in ("boreas/gpu_cardwire.py", "boreas/daemon.py"):
            with open(os.path.join(ROOT, path), encoding="utf-8") as stream:
                source += stream.read()
        for text in shown:
            self.assertIn(text, source)
            self.assertIn(text, MESSAGES)
            for lang in ORDER:
                i18n.set_language(lang)
                translated = MESSAGES[text][lang]
                self.assertNotEqual(translated, text, f"{lang}: {text}")
                self.assertEqual(i18n.tr_msg(text), translated)
                self.assertEqual(i18n.tr_msg("Could not change the GPU mode: " + text),
                                 i18n._("Could not change the GPU mode: {error}").format(error=translated))

    def test_cardwire_subprocess_messages_in_all_languages(self):
        shown = ('cardwire did not answer in time', 'busctl not found')
        with open(os.path.join(ROOT, 'boreas/gpu_cardwire.py'), encoding='utf-8') as stream:
            source = stream.read()
        for text in shown:
            self.assertIn(text, source)
            self.assertIn(text, MESSAGES)
            self.assertEqual(set(MESSAGES[text]), set(ORDER))
            for lang in ORDER:
                with self.subTest(text=text, lang=lang):
                    i18n.set_language(lang)
                    translated = MESSAGES[text][lang]
                    self.assertTrue(translated.strip())
                    self.assertNotEqual(translated, text)
                    self.assertEqual(i18n.tr_msg(text), translated)
                    for prefix in ('cardwire D-Bus request failed: ', 'Could not change the GPU mode: '):
                        self.assertEqual(i18n.tr_msg(prefix + text),
                                         i18n._(prefix + '{error}').format(error=translated))

    def test_mode_names(self):
        i18n.set_language("es")
        self.assertEqual(i18n.mode_name({"id": 2, "name": "Silent", "builtin": True}), "Silencioso")
        self.assertEqual(i18n.mode_name({"id": 3, "name": "Özel 1", "builtin": False}), "Personalizado 1")
        self.assertEqual(i18n.mode_name({"id": 4, "name": "Oyun", "builtin": False}), "Oyun")

    def test_confirmed_backend_switch_messages_in_every_language(self):
        shown = (
            "cardwired is not running. Boreas will enable and start the cardwired service. Continue?",
            "cardwire is not running: install it and enable cardwired.service, or let Boreas start it (boreasctl gpu-backend cardwire --start-cardwired)",
            "cardwired did not answer on D-Bus after it was started",
            "cardwired service operation failed",
            "cardwired service operation timed out",
            "cardwired service operation failed: {error}",
            "cardwired service operation timed out: {error}",
            "Invalid cardwired service operation",
            "error: invalid gpu-backend option")
        for text in shown:
            self.assertIn(text, MESSAGES)
            self.assertEqual(set(MESSAGES[text]), set(ORDER))
            commands = re.findall(r"\((sudo systemctl [^)]+|boreasctl [^)]+)\)", text)
            for lang in ORDER:
                with self.subTest(text=text, lang=lang):
                    i18n.set_language(lang)
                    translated = MESSAGES[text][lang]
                    self.assertTrue(translated.strip())
                    self.assertNotEqual(translated, text)
                    self.assertEqual(fields(translated), fields(text))
                    self.assertEqual(i18n.tr_msg(text), translated)
                    for command in commands:
                        self.assertIn(command, translated)
                    self.assertNotIn(chr(0x2014), translated)
                    self.assertFalse(any(chr(c) in translated for c in range(0x2190, 0x2200)))


class TestNoLongDashes(unittest.TestCase):
    def test_no_em_or_en_dash(self):
        """The project never uses long dashes (U+2014, U+2013)."""
        bad = []
        for base, dirs, files in os.walk(ROOT):
            dirs[:] = [d for d in dirs if d not in (".git", "__pycache__", "target")]
            for name in files:
                if name.endswith((".png", ".gif", ".jpg", ".svg", ".pyc", ".log", ".txt")) or name == "LICENSE":
                    continue
                path = os.path.join(base, name)
                with open(path, encoding="utf-8", errors="ignore") as fh:
                    for no, line in enumerate(fh, 1):
                        if chr(0x2014) in line or chr(0x2013) in line:
                            bad.append(f"{os.path.relpath(path, ROOT)}:{no}")
        self.assertEqual(bad, [])
