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
from boreas.translations import ALL_LANGS, EXTRA, MESSAGES, ORDER, _T  # noqa: E402


def gui_sources() -> set:
    """Texts translated with _("...") in the UI code and the values of constant tables used with _()."""
    keys = set()
    for f in ("boreas/gui/app.py", "boreas/gui/fans.py", "boreas/gui/gpu_panel.py",
              "boreas/gui/profile.py", "boreas/gui/keys.py",
              "boreas/gui/lighting.py", "boreas/gui/settings.py", "boreas/gui/ontop.py", "boreas/gui/tray.py",
              "boreas/gui/ambient.py", "boreas/i18n.py",
              "boreas/gui/dictation.py", "boreas/gui/gpu_users.py", "boreas/gui/monitor.py",
              "boreas/gui/sysinfo.py", "boreas/gui/diagnostics.py", "boreas/gui/updates.py", "boreas/gui/tuning.py",
              "boreas/gui/widgets.py"):
        with open(os.path.join(ROOT, f), encoding="utf-8") as fh:
            tree = ast.parse(fh.read())
        for n in ast.walk(tree):
            if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "_" and n.args \
                    and isinstance(n.args[0], ast.Constant):
                keys.add(n.args[0].value)
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from boreas.gui import app as A, fans as F, lighting as L, monitor as M
    keys |= {l for _, l in A.GPU_LABELS + L.AURA_SPEEDS}
    keys |= set(L.AURA_LABELS.values())
    keys |= set(A.GPU_HINTS.values()) | set(A.THEME_NAMES.values())
    keys |= {t for p in A.PAGES.values() for t in p} - {"Boreas"}
    keys |= set(i18n.BUILTIN_NAMES.values())
    for d in (F.TITLES, F.PPT_LABELS, F.NV_LABELS, M.LABELS, M.CARD_TITLES, M.GPU_REASONS):
        keys |= set(d.values())
    from boreas.gui import tuning as TU
    keys |= set(TU.LIMIT_LABELS.values()) | {TU.WARNING, TU.CO_WARNING, TU.MODULE_OLD, TU.LOG_UNREADABLE}
    from boreas import tuning
    keys |= {tuning.CORE_ERROR, tuning.CO_PER_CORE, tuning.CO_NOT_TAKEN, tuning.SUSPENDED}
    keys |= {"charging", "discharging", "full", "not charging", "Saved", "Not saved", "Applying…"}
    from boreas.gui import gpu_users as U
    keys |= set(U.REASONS.values()) | {"Owned by another user"}
    from boreas.gui import settings as S
    keys |= {t for _, t in S.KEY_ACTION_TEXTS}
    keys |= {t for _, label, info in S.DEVICE_ROWS for t in (label, info) if t}
    keys |= {label for _, label in S.PAGES}
    keys |= info_window_texts()
    return keys


def info_window_texts() -> set:
    """Labels the System information and Updates and files windows translate from data."""
    from boreas import sysfiles, sysinfo
    from boreas.gui import updates as U
    keys = set(sysinfo.LABELS) | {title for _, title in sysinfo.SECTIONS}
    keys |= {text for text, _color in U.BIOS_STATE.values()}
    from boreas.gui import sysinfo as GS
    keys |= set(GS.VALUE_TEXTS)
    with open(os.path.join(ROOT, "boreas/sysfiles.py"), encoding="utf-8") as fh:
        tree = ast.parse(fh.read())
    for n in ast.walk(tree):
        if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "_row":
            for arg in (n.args[1:2] + n.args[4:5]):
                for node in ((arg.body, arg.orelse) if isinstance(arg, ast.IfExp) else (arg,)):
                    if isinstance(node, ast.Constant) and node.value:
                        keys.add(node.value)
    assert sysfiles.OK  # the module the texts come from imports
    return keys


def fields(s: str) -> set:
    return {f for _, f, _, _ in string.Formatter().parse(s) if f}


class TestCatalog(unittest.TestCase):
    def test_every_language_listed(self):
        self.assertEqual(set(ALL_LANGS) | {"en"}, set(i18n.LANGUAGES))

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


def load_tool():
    """tools/i18n.py, loaded under its own name (it is a script, not part of the package)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("boreas_i18n_tool", os.path.join(ROOT, "tools", "i18n.py"))
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    return tool


def install_section() -> str:
    with open(os.path.join(ROOT, "install.sh"), encoding="utf-8") as fh:
        script = fh.read()
    return script[script.index("# UI language: asked"):script.index("install -d /etc/xdg/boreas\n")]


class TestInstaller(unittest.TestCase):
    def test_install_sh_offers_every_language(self):
        """The menu and the code list come from i18n, so a language added there is offered at once."""
        section = install_section()
        self.assertIn("i18n.install_cli(sys.argv[2])", section)
        self.assertIn('CODES=$(boreas_lang codes 2>/dev/null)', section)
        self.assertIn("boreas_lang menu", section)
        self.assertIn('"Choose 1-%s or type a code [%s]: "', section)
        self.assertEqual(sorted(i18n.install_order()), sorted(i18n.LANGUAGES))
        self.assertEqual(i18n.install_order()[0], "en")
        self.assertEqual(i18n.install_order()[-1], "ar")  # right-to-left last, as before

    def run_section(self, typed=None, env_lang=None, conf=None, extra=False):
        """Runs install.sh's language section in sh; returns (written language, output)."""
        import subprocess
        import tempfile
        section = install_section()
        with tempfile.TemporaryDirectory() as d:
            src = ROOT
            path = os.path.join(d, "boreas.conf")
            if conf:
                with open(path, "w") as fh:
                    fh.write(f"[General]\nlanguage={conf}\n")
            # '[ -t 0 ]' is replaced so the typed answer is read from stdin as if from a terminal
            body = section.replace("CONF=/etc/xdg/boreas/boreas.conf", f"CONF={path}")
            if typed is not None:
                body = body.replace('[ -t 0 ]', 'true')
            if extra:  # as if all 38 languages were listed in EXTRA
                body = body.replace("i18n.install_cli(sys.argv[2])",
                                    "i18n.LANGUAGES.update(i18n.NAMES); i18n.install_cli(sys.argv[2])")
            body += 'echo "LANG=$lang"\n'
            env = {k: v for k, v in os.environ.items() if k != "BOREAS_LANG"}
            env["SRC"] = src
            env["LC_ALL"] = "tr_TR.UTF-8"  # where present: tr(1) must still lower-case I under it
            if env_lang is not None:
                env["BOREAS_LANG"] = env_lang
            result = subprocess.run(["sh", "-c", "set -e\nSRC=\"$SRC\"\n" + body], env=env,
                                    input=(typed or "") + "\n", capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.rsplit("LANG=", 1)[1].strip(), result.stdout

    def test_menu_accepts_a_number_or_a_code(self):
        codes = i18n.install_order()
        lang, out = self.run_section(typed="3")
        self.assertEqual(lang, codes[2])
        for n, code in enumerate(codes, 1):
            self.assertIn(f"{n}) {i18n.LANGUAGES[code]} ({code})", out)
        self.assertIn(f"Choose 1-{len(codes)} or type a code", out)
        self.assertEqual(self.run_section(typed="DE")[0], "de")
        self.assertEqual(self.run_section(typed="", conf="ja")[0], "ja")      # Enter keeps the previous one
        self.assertEqual(self.run_section(typed="99", conf="ja")[0], "ja")    # not in the list: kept too
        self.assertEqual(self.run_section(typed="xx")[0], "en")
        self.assertEqual(self.run_section(env_lang="tr")[0], "tr")
        lang, out = self.run_section(env_lang="xx")
        self.assertEqual(lang, "en")
        self.assertIn("Unknown language 'xx', using English", out)

    def test_menu_with_all_38_languages(self):
        lang, out = self.run_section(typed="zh-tw", extra=True)
        self.assertEqual(lang, "zh_TW")
        self.assertIn("Choose 1-38 or type a code", out)
        self.assertIn("(mk)", out)
        self.assertEqual(self.run_section(typed="FIL", extra=True)[0], "fil")
        self.assertEqual(self.run_section(typed="38", extra=True)[0], "ar")

    def test_menu_columns_fit_the_terminal(self):
        from unittest.mock import patch
        with patch.dict(i18n.LANGUAGES, i18n.NAMES):
            for width in (60, 80, 120):
                menu = i18n.install_menu(width)
                lines = menu.split("\n")
                self.assertTrue(all(line.startswith(chr(0x200E)) for line in lines))
                for n in range(1, 39):
                    self.assertRegex(menu, rf"(^|\s){n}\) ")
                if width >= 80:
                    self.assertLessEqual(max(i18n._cells(line) for line in lines), width)
                    self.assertLessEqual(len(lines), 19)

    def test_font_warning_covers_the_new_scripts(self):
        with open(os.path.join(ROOT, "install.sh"), encoding="utf-8") as fh:
            script = fh.read()
        block = script[script.index('case "$lang" in\n    zh|ja|ko)'):]
        block = block[:block.index("esac")]
        self.assertRegex(block, r"zh\|ja\|ko\) fl=\"\$lang\"; pkg=noto-fonts-cjk;")
        self.assertRegex(block, r"zh_TW\) fl=zh-tw; pkg=noto-fonts-cjk;")
        for code in ("th", "bn", "ne", "hi", "ar"):
            self.assertRegex(block, rf"\b{code}\b[^)]*\) fl=\"\$lang\"; pkg=noto-fonts;")

    def test_readme_language_count_matches_the_installer(self):
        core = 1 + len(ORDER)
        extra = len(i18n.LANGUAGES) - core
        self.assertGreater(extra, 0)
        for name in ("README.md", "README.tr.md"):
            with self.subTest(readme=name):
                with open(os.path.join(ROOT, name), encoding="utf-8") as fh:
                    text = fh.read()
                self.assertNotRegex(text, r"(?m)^- 11 (languages|dil),")
                self.assertRegex(text, rf"(?m)^- {core} \D*{extra}\b")

    def test_install_sh_copies_the_locales_package(self):
        with open(os.path.join(ROOT, "install.sh"), encoding="utf-8") as fh:
            script = fh.read()
        self.assertIn('install -d "$D/usr/lib/boreas/boreas/locales"\n', script)
        self.assertIn('install -m644 "$SRC"/boreas/locales/*.py "$D/usr/lib/boreas/boreas/locales/"\n', script)
        self.assertTrue(os.path.exists(os.path.join(ROOT, "boreas", "locales", "__init__.py")))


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

    def test_hardware_switch_messages_translated(self):
        i18n.set_language("tr")
        for message, expected in (
                ("Invalid boot sound setting", "Geçersiz açılış sesi ayarı"),
                ("The firmware did not accept the boot sound setting", "Bellenim açılış sesi ayarını kabul etmedi"),
                ("Status LEDs are not available on this laptop", "Bu dizüstünde durum ışıkları yok"),
                ("The firmware did not change the status LEDs", "Bellenim durum ışıklarını değiştirmedi"),
                ("Invalid status LED setting", "Geçersiz durum ışığı ayarı"),
                ("Status LED control is not enabled", "Durum ışığı denetimi açık değil"),
                ("No camera found", "Kamera bulunamadı"),
                ("No touchpad found", "Dokunmatik yüzey bulunamadı"),
                ("No touchscreen found", "Dokunmatik ekran bulunamadı"),
                ("Invalid device name", "Geçersiz aygıt adı"),
                ("Invalid device setting", "Geçersiz aygıt ayarı"),
                ("Invalid brightness", "Geçersiz parlaklık"),
                ("No display backlight found", "Ekran arka ışığı bulunamadı"),
                ("Invalid value for aura_key", "aura_key için geçersiz değer")):
            with self.subTest(message=message):
                self.assertEqual(i18n.tr_msg(message), expected)
        self.assertEqual(i18n.tr_msg("Could not apply camera_off: No camera found"),
                         i18n._("Could not apply {key}: {error}").format(key="camera_off", error="Kamera bulunamadı"))
        self.assertEqual(i18n._("Refresh rate: {hz} Hz").format(hz=240), "Yenileme hızı: 240 Hz")

    def test_every_hardware_switch_text_in_every_language(self):
        texts = ("Hardware switches", "Boot sound", "Camera", "Touchpad", "Touchscreen", "Status LEDs",
                 "Aura key (Fn+F4)", "Microphone muted", "Lighting: {effect}", "Keyboard brightness: {level}")
        for text in texts:
            self.assertEqual(set(MESSAGES[text]), set(ALL_LANGS), text)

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
        sources = ("Profile", "Profile: {name}", "Edit profile", "Edit key colors…", "Edit...", "Add game...", "Add executable...",
                   "Pick running game...", "Remove", "Executable", "No running programs found.",
                   "No keyboard lighting to save", "Too many keyboard profiles",
                   "Unknown keyboard profile", "The keyboard profile changed", "Invalid game executable name",
                   "Too many game profiles",
                   "Could not apply the game keyboard profile: {e}", "Invalid keyboard profile name",
                   "Invalid keyboard profile id", "Delete keyboard profile {name}?",
                   "Profile name must be 1 to 40 characters.", "Default", "Rename", "Duplicate",
                   "Delete", "Games", "now: {game}", "New profile", "Profile name:", "{name} copy",
                   "A keyboard profile with this name already exists")
        for lang in ALL_LANGS:
            i18n.set_language(lang)
            for source in sources:
                with self.subTest(lang=lang, source=source):
                    self.assertNotEqual(i18n.tr_msg(source), source)

    def test_keyboard_profile_redesign_uses_requested_turkish(self):
        expected = {"Per-key colors": "Tuş tuş renk", "Profile: {name}": "Profil: {name}",
                    "Edit profile": "Profili düzenle", "Edit key colors…": "Tuş renklerini düzenle…",
                    "Edit...": "Düzenle…",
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
        for lang in ALL_LANGS:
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
        for lang in ALL_LANGS:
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
        for lang in ALL_LANGS:
            i18n.set_language(lang)
            for text in shown:
                self.assertNotEqual(i18n.tr_msg(text), text, f"{lang}: {text}")

    def test_cardwire_transition_guidance_and_nested_errors_are_translated(self):
        error = "cardwire D-Bus request failed: Invalid cardwire D-Bus response"
        for lang in ALL_LANGS:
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
        self.assertEqual(set(MESSAGES[notice]), set(ALL_LANGS))
        for lang in ALL_LANGS:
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
        for lang in ALL_LANGS:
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
        self.assertEqual(set(MESSAGES[reason]), set(ALL_LANGS))
        for lang in ALL_LANGS:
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
            self.assertEqual(set(MESSAGES[text]), set(ALL_LANGS))
            for lang in ALL_LANGS:
                with self.subTest(text=text, lang=lang):
                    i18n.set_language(lang)
                    translated = MESSAGES[text][lang]
                    self.assertTrue(translated.strip())
                    self.assertNotEqual(translated, text)
                    self.assertEqual(i18n.tr_msg(text), translated)
                    self.assertNotIn(chr(0x2014), translated)
                    self.assertFalse(any(chr(c) in translated for c in range(0x2190, 0x2200)))
        for lang in ALL_LANGS:
            i18n.set_language(lang)
            reason = "Smart mode needs the cardwire backend"
            self.assertEqual(i18n.tr_msg(reason + ". The GPU mode was set to Standard."),
                             i18n._("{reason}. The GPU mode was set to Standard.").format(reason=i18n._(reason)))

    def test_smart_mode_name_is_untranslated_in_every_language(self):
        self.assertEqual(set(MESSAGES["Smart"]), set(ALL_LANGS))
        for lang in ("en", *ALL_LANGS):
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
            for lang in ALL_LANGS:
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
            self.assertEqual(set(MESSAGES[text]), set(ALL_LANGS))
            for lang in ALL_LANGS:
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
            self.assertEqual(set(MESSAGES[text]), set(ALL_LANGS))
            commands = re.findall(r"\((sudo systemctl [^)]+|boreasctl [^)]+)\)", text)
            for lang in ALL_LANGS:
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

    def test_game_rule_strings_translated_in_every_language(self):
        texts = ("Any game", "Any game started by Steam, Heroic or Lutris", "Steam game...", "Program path...",
                 "No Steam games found.", "Pick a program file, not a script.", "Steam game {id}",
                 "Invalid Steam app ID", "Invalid program path")

        def fields(text):
            return sorted(f for _, f, _, _ in string.Formatter().parse(text) if f is not None)

        for text in texts:
            self.assertIn(text, MESSAGES)
            self.assertEqual(set(MESSAGES[text]), set(ALL_LANGS))
            for lang in ALL_LANGS:
                with self.subTest(text=text, lang=lang):
                    i18n.set_language(lang)
                    translated = MESSAGES[text][lang]
                    self.assertTrue(translated.strip())
                    self.assertNotEqual(translated, text)
                    self.assertEqual(fields(translated), fields(text))
                    self.assertEqual(i18n.tr_msg(text), translated)
                    self.assertNotIn(chr(0x2014), translated)
                    self.assertNotIn(chr(0x2013), translated)
                    self.assertFalse(any(chr(c) in translated for c in range(0x2190, 0x2200)))
        i18n.set_language("tr")
        self.assertEqual(MESSAGES["Steam game {id}"]["tr"], "Steam oyunu {id}")
        self.assertEqual(i18n.tr_msg("Invalid Steam app ID"), "Geçersiz Steam uygulama kimliği")


class TestFnLockStrings(unittest.TestCase):
    EXPECTED = {"Fn lock": "Fn kilidi", "On: media keys work without Fn. Off: F1-F12 work without Fn. Fn+Esc changes it too.":
                    "Açıkken medya tuşları Fn olmadan çalışır. Kapalıyken F1-F12 Fn olmadan çalışır. "
                    "Fn+Esc de bunu değiştirir.",
                "Fn lock is not supported on this keyboard": "Bu klavyede Fn kilidi desteklenmiyor",
                "Invalid Fn lock value": "Geçersiz Fn kilidi değeri"}

    def tearDown(self):
        i18n.set_language("en")

    def test_every_language_translates_the_fn_lock_strings(self):
        for lang in ALL_LANGS:
            i18n.set_language(lang)
            for source, turkish in self.EXPECTED.items():
                with self.subTest(lang=lang, source=source):
                    text = i18n.tr_msg(source)
                    self.assertNotEqual(text, source)
                    self.assertIn("Fn", text)
                    if lang == "tr":
                        self.assertEqual(text, turkish)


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


class TestKeyboardLightStrings(unittest.TestCase):
    """Screen-off light, battery level, random color, light states, gradient and zone test."""

    SOURCES = {
        "Keep the keyboard light on when the screen is off": "Ekran kapalıyken klavye ışığını açık tut",
        "This screen does not report its power state": "Bu ekran güç durumunu bildirmiyor",
        "Keyboard brightness": "Klavye parlaklığı", "Invalid brightness": "Geçersiz parlaklık",
        "Random": "Rastgele", "Pick a random color": "Rastgele bir renk seç", "Random colors": "Rastgele renkler",
        "Keyboard light states": "Klavye ışığı durumları", "Awake": "Uyanık", "Boot": "Açılış", "Sleep": "Uyku",
        "Shutdown": "Kapanış", "Lightbar": "Işık çubuğu",
        "Which lights stay on in each state": "Her durumda hangi ışıklar yanık kalır",
        "On battery replaces Awake while unplugged": "Pilde, fiş çekiliyken Uyanık yerine geçer",
        "Restore defaults": "Varsayılanlara dön",
        "invalid keyboard light states": "geçersiz klavye ışığı durumları",
        "keyboard light states are not supported on this keyboard": "bu klavyede ışık durumları desteklenmiyor",
        "Gradient": "Renk geçişi", "Zone test": "Bölge testi",
        "Paints eight colors from left to right to check the zones":
            "Bölgeleri denemek için soldan sağa sekiz renk boyar",
        "gradient needs two colors": "renk geçişi için iki renk gerekir",
        "this keyboard has no gradient or zone test": "bu klavyede renk geçişi ve bölge testi yok",
    }

    def tearDown(self):
        i18n.set_language("en")

    def test_approved_turkish_and_every_language(self):
        for src, turkish in self.SOURCES.items():
            with self.subTest(src=src):
                self.assertEqual(len(_T[src]), len(ORDER))
                self.assertEqual(MESSAGES[src]["tr"], turkish)
                self.assertTrue(all(t.strip() for t in MESSAGES[src].values()))

    def test_service_messages_translate(self):
        i18n.set_language("de")
        for src in ("invalid keyboard light states", "keyboard light states are not supported on this keyboard",
                    "gradient needs two colors", "this keyboard has no gradient or zone test", "Invalid brightness"):
            with self.subTest(src=src):
                self.assertNotEqual(i18n.tr_msg(src), src)


class TestLocales(unittest.TestCase):
    """The languages in boreas/locales/: every code in EXTRA passes the same checks as tools/i18n.py check."""

    @classmethod
    def setUpClass(cls):
        cls.tool = load_tool()

    def test_names_cover_the_planned_languages(self):
        self.assertEqual(len(i18n.NAMES), 27)
        self.assertFalse(set(i18n.NAMES) & set(ORDER))
        self.assertTrue(set(EXTRA) <= set(i18n.NAMES), set(EXTRA) - set(i18n.NAMES))
        self.assertEqual(list(i18n.LANGUAGES)[len(ORDER) + 1:], [c for c in i18n.NAMES if c in EXTRA])
        self.assertEqual(ALL_LANGS, ORDER + EXTRA)
        self.assertFalse(set(i18n.RTL) & set(i18n.NAMES))  # none of them is right-to-left

    def test_every_extra_language_passes_the_checks(self):
        sources = list(_T)
        for code in EXTRA:
            with self.subTest(code=code):
                path = os.path.join(ROOT, "boreas", "locales", f"{code}.py")
                table = self.tool.read_table(path)
                errors, _warnings = self.tool.check_table(code, table, sources)
                self.assertEqual(errors, [])
                with open(path, encoding="utf-8") as fh:
                    self.assertTrue(fh.read().startswith(self.tool.HEADER))
                self.assertEqual({src for src in MESSAGES if code in MESSAGES[src]}, set(MESSAGES))
                for src in ("Quit", "Settings", "Apply", "Cancel"):
                    if src in MESSAGES:
                        self.assertNotEqual(MESSAGES[src][code], src, f"{code}: {src}")

    def test_extra_files_are_merged_with_english_fallback(self):
        import copy
        import types
        from unittest.mock import patch
        from boreas import translations
        module = types.ModuleType("boreas.locales.zz")
        module.T = {"Quit": "Zquit", "not a catalog text": "x", "Apply": ""}
        merged = copy.deepcopy(translations.MESSAGES)
        with patch.dict(sys.modules, {"boreas.locales.zz": module}), \
                patch.object(translations, "EXTRA", ("zz",)), patch.object(translations, "MESSAGES", merged):
            translations._merge_extra()
        self.assertEqual(merged["Quit"]["zz"], "Zquit")
        self.assertNotIn("not a catalog text", merged)
        self.assertNotIn("zz", merged["Apply"])  # empty: English is shown
        with patch.object(i18n, "MESSAGES", merged), patch.dict(i18n.LANGUAGES, {"zz": "Zz"}):
            i18n.set_language("zz")
            try:
                self.assertEqual(i18n._("Quit"), "Zquit")
                self.assertEqual(i18n._("Apply"), "Apply")
            finally:
                i18n.set_language("en")

    def test_check_finds_each_kind_of_error(self):
        t = self.tool
        sources = ["Quit", "Fan {n}: {rpm} RPM", " padded", "Wi-Fi off"]
        good = {"Quit": "Esci", "Fan {n}: {rpm} RPM": "Ventola {n}: {rpm} giri", " padded": " imbottito",
                "Wi-Fi off": "Wi-Fi spento"}
        self.assertEqual(t.check_table("it", good, sources), ([], []))
        cases = {
            "missing": {k: v for k, v in good.items() if k != "Quit"},
            "not in the catalog": {**good, "Extra": "x"},
            "empty": {**good, "Quit": "  "},
            "placeholders": {**good, "Fan {n}: {rpm} RPM": "Ventola {n}: {giri} giri"},
            "leading/trailing": {**good, " padded": "imbottito"},
            "mixed alphabets": {**good, "Quit": "Еsci"},  # Cyrillic Е
            "long dash": {**good, "Quit": "Esci " + chr(0x2014) + " ora"},
            "broken braces": {**good, "Fan {n}: {rpm} RPM": "Ventola {n: {rpm}"},
        }
        for kind, table in cases.items():
            with self.subTest(kind=kind):
                errors, _ = t.check_table("it", table, sources)
                self.assertTrue(any(kind in e for e in errors), errors)
        errors, _ = t.check_table("it", {**good, "Quit": "Esci " + chr(0x2192)}, sources)
        self.assertTrue(any("arrow" in e for e in errors), errors)
        self.assertEqual(t.check_table("it", {**good, "Quit": "Esci immediatamente"}, sources)[1][0][:2], "19")
        self.assertEqual(t.check_table("ru", {**good, "Quit": "Выйти немедленно сейчас"}, sources)[1], [])

    def test_mixed_script_helper(self):
        mixed = self.tool.mixed_words
        self.assertEqual(mixed("прivet"), ["прivet"])
        self.assertEqual(mixed("Wi-Fi-адаптер dGPU включена"), [])
        self.assertEqual(mixed("Ventilateur ΑΒΓ"), [])
        self.assertEqual(mixed("dGPUทำงาน"), ["dGPUทำงาน"])
        self.assertEqual(mixed("dGPU ทำงาน"), [])
        self.assertEqual(mixed("नमस्ते"), [])  # vowel signs are marks, not a word break

    def test_core_languages_pass_the_same_checks(self):
        """The checks are calibrated on the reviewed core languages: they must not flag them."""
        sources = list(_T)
        for code in ORDER:
            with self.subTest(code=code):
                table = {src: MESSAGES[src][code] for src in sources}
                self.assertEqual(self.tool.check_table(code, table, sources)[0], [])

    def test_export_import_check_round_trip(self):
        import io
        import json
        import tempfile
        from unittest.mock import patch
        t = self.tool
        with tempfile.TemporaryDirectory() as d, patch.object(t, "LOCALES", d):
            out = os.path.join(d, "de.json")
            with patch("sys.stdout", io.StringIO()):
                t.export("de", out)
            with open(out, encoding="utf-8") as fh:
                data = json.load(fh)
            self.assertEqual(set(data) - {"_context", "_glossary"}, set(_T))
            self.assertEqual(data["Quit"], MESSAGES["Quit"]["de"])
            self.assertIn("placeholders: {state}", data["_context"]["PCI power state: {state}"])
            self.assertIn("used in: ", data["_context"]["Quit"])
            glossary = " ".join(data["_glossary"])
            for term in ("Boreas", "ROG", "Aura", "TUF", "Eco", "Standard", "Optimized", "Ultimate", "Turbo",
                         "Silent", "Balanced", "Performance", "cardwire", "TGP", "PPT", "STAPM", "EPP", "SMT",
                         "NVML", "nvidia-smi", "KDE", "Hz", "Wi-Fi"):
                self.assertIn(term, glossary)
            # a fresh language starts empty (eo: a code with no translation anywhere)
            self.assertNotIn("eo", ALL_LANGS)
            with patch("sys.stdout", io.StringIO()):
                t.export("eo", os.path.join(d, "eo.json"))
            with open(os.path.join(d, "eo.json"), encoding="utf-8") as fh:
                self.assertEqual(json.load(fh)["Quit"], "")
            # the German texts written as a locale file pass, sorted, with the header and repr values
            data["Quit"] = "Beenden 'jetzt'"
            with open(out, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False)
            report = io.StringIO()
            with patch("sys.stdout", report):
                self.assertEqual(t.import_("nl", out), 0)
            path = os.path.join(d, "nl.py")
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
            self.assertTrue(text.startswith(t.HEADER))
            table = t.read_table(path)
            self.assertEqual(list(table), sorted(table))
            self.assertEqual(table["Quit"], "Beenden 'jetzt'")
            self.assertIn(f"{len(_T)}/{len(_T)} translated, 0 errors", report.getvalue())
            # an empty value is left out on import, so check reports it as missing
            data["Quit"] = ""
            with open(out, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False)
            report = io.StringIO()
            with patch("sys.stdout", report):
                self.assertEqual(t.main(["import", "nl", out]), 1)
            self.assertIn("error: missing: 'Quit'", report.getvalue())

    def test_tool_refuses_odd_codes(self):
        for code in ("../x", "IT", "it.py", ""):
            with self.subTest(code=code), self.assertRaises(SystemExit):
                self.tool.locale_path(code)


class TestNormalize(unittest.TestCase):
    def test_core_codes(self):
        for raw, code in (("tr_TR.UTF-8", "tr"), ("pt-BR", "pt"), ("zh_CN", "zh"), ("de@euro", "de"),
                          ("DE_de", "de"), ("xx", None), ("", None), (None, None), (".UTF-8", None)):
            with self.subTest(raw=raw):
                self.assertEqual(i18n.normalize(raw), code)

    def test_aliases_with_all_languages(self):
        from unittest.mock import patch
        with patch.dict(i18n.LANGUAGES, i18n.NAMES):
            for raw, code in (("zh_TW.UTF-8", "zh_TW"), ("zh_TW", "zh_TW"), ("ZH_tw", "zh_TW"), ("zh_HK", "zh_TW"),
                              ("zh-Hant", "zh_TW"), ("zh_Hant_TW.UTF-8", "zh_TW"), ("zh_CN.UTF-8", "zh"),
                              ("zh_SG", "zh"), ("nb_NO.UTF-8", "nb"), ("no_NO", "nb"), ("nn_NO", "nb"),
                              ("tl_PH", "fil"), ("fil_PH.UTF-8", "fil"), ("ko_KR.utf8", "ko"),
                              ("sr_RS@latin", "sr"), ("uk_UA", "uk"), ("pt_PT", "pt")):
                with self.subTest(raw=raw):
                    self.assertEqual(i18n.normalize(raw), code)
            self.assertEqual(i18n.set_language("zh_HK.UTF-8"), "zh_TW")
            i18n.set_language("en")

    def test_alias_falls_back_to_the_base_language_until_it_is_available(self):
        if "zh_TW" in i18n.LANGUAGES:
            self.skipTest("Traditional Chinese is available")
        self.assertEqual(i18n.normalize("zh_TW.UTF-8"), "zh")
        if "nb" not in i18n.LANGUAGES:
            self.assertIsNone(i18n.normalize("nb_NO"))

