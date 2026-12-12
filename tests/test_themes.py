"""Offscreen tests for named Boreas themes."""

import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings  # noqa: E402
from PySide6.QtGui import QColor  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from boreas import i18n  # noqa: E402
from boreas.gui import app as A, common, scenes  # noqa: E402
from boreas.gui.themes import GROUPS, THEMES, THEME_IDS, palette_for  # noqa: E402


def luminance(value):
    color = QColor(value)

    def linear(channel):
        return channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4

    return 0.2126 * linear(color.redF()) + 0.7152 * linear(color.greenF()) + 0.0722 * linear(color.blueF())


class TestThemes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.settings = QSettings(str(scratch / "settings.ini"), QSettings.Format.IniFormat)
        self.enterContext(patch.object(common, "_asset_cache", scratch / "assets"))
        self.addCleanup(self.app.setStyleSheet, self.app.styleSheet())
        self.enterContext(patch.dict(common.T))

    def test_theme_specs_and_colors(self):
        self.assertEqual(THEME_IDS, tuple(THEMES))
        self.assertLessEqual({"nord", "paper", "rog", "aurora"}, set(THEME_IDS))
        self.assertEqual(len({spec["name"].casefold() for spec in THEMES.values()}), len(THEMES))
        for theme_id, spec in THEMES.items():
            with self.subTest(theme=theme_id):
                self.assertRegex(theme_id, r"\A[a-z0-9-]+\Z")
                self.assertTrue(spec["name"].strip())
                self.assertIn(spec["group"], GROUPS)
                self.assertIn(spec["base"], {"light", "dark"})
                base = common.LIGHT if spec["base"] == "light" else common.DARK
                self.assertLessEqual(spec["palette"].keys(), base.keys() - {"name"})
                for token, value in spec["palette"].items():
                    self.assertTrue(QColor(value).isValid(), f"{token}: {value}")
                merged = palette_for(theme_id)
                self.assertEqual(merged["name"], theme_id)
                for token in base.keys() - {"name"}:
                    fallback = (merged["onAccent"] if token == "onPrimary" else
                                merged["blue"] if token == "primary" else base[token])  # the button is the accent
                    self.assertEqual(merged[token], spec["palette"].get(token, fallback))

    def test_scenic_themes_have_a_painted_background(self):
        from boreas.gui import scenes
        from boreas.gui.themes import SCENIC
        self.assertEqual(set(scenes.SCENES), set(SCENIC))
        self.assertIsNone(scenes.render("dark", 300, 400))
        for theme_id in SCENIC:
            with self.subTest(theme=theme_id):
                common.apply_theme(self.app, theme_id)
                self.assertIn("rgba(", common.build_style(common.T).split("QFrame#card {")[1].split("}")[0])
                image = scenes.render(theme_id, 300, 400).toImage()
                self.assertEqual((image.width(), image.height()), (300, 400))
                self.assertTrue(any(image.pixelColor(x, y).alpha() for x in range(0, 300, 7) for y in range(0, 400, 7)))
                scenes.forget()
                self.assertEqual(scenes.render(theme_id, 300, 400).toImage(), image)  # same picture on every start

    def test_scene_cache_keeps_only_the_scenes_in_use(self):
        from boreas.gui import scenes
        self.addCleanup(scenes.forget)
        scenes.forget()
        window = scenes.render("pine", 300, 400)
        for width in range(301, 341):  # a window edge being dragged
            scenes.render("pine", width, 400)
            self.assertIs(scenes.render("pine", 300, 400), window)  # still painted: never drawn again
            self.assertLessEqual(len(scenes._cache), 3)
        self.assertIn(("pine", 340, 400, 1.0), scenes._cache)
        scenes.forget()
        self.assertEqual(scenes._cache, {})
        self.assertIsNot(scenes.render("pine", 300, 400), window)

    def test_catalogue_count_names_groups_and_order(self):
        expected = {
            "dark": [
                ("nord", "Nord"),
                ("catppuccin", "Catppuccin"),
                ("gruvbox", "Gruvbox"),
                ("tokyo-night", "Tokyo Night"),
                ("breeze", "Breeze"),
                ("adwaita", "Adwaita"),
                ("oled", "OLED"),
                ("modern-dark", "Modern Dark"),
                ("mono-luxe", "Mono Luxe"),
                ("carbon", "Carbon"),
                ("graphite-blue", "Graphite Blue"),
                ("midnight-emerald", "Midnight Emerald"),
                ("obsidian-copper", "Obsidian Copper"),
                ("slate-violet", "Slate Violet"),
                ("stealth", "Stealth"),
                ("instrument", "Instrument"),
                ("terminal", "Terminal"),
            ],
            "light": [
                ("paper", "Paper"),
                ("arctic", "Arctic"),
                ("frost", "Frost"),
                ("coral", "Coral"),
                ("porcelain", "Porcelain"),
                ("sand", "Sand"),
                ("mint", "Mint"),
                ("lilac", "Lilac"),
                ("newsprint", "Newsprint"),
                ("sky", "Sky"),
                ("snowstorm", "Snowstorm"),
                ("soft", "Soft"),
                ("brutalist", "Brutalist"),
                ("silver", "Silver"),
                ("mica", "Mica"),
                ("tonal", "Tonal"),
            ],
            "color": [
                ("rog", "ROG"),
                ("aurora", "Aurora"),
                ("mesh", "Mesh"),
                ("glass", "Glass"),
                ("north-wind", "North Wind"),
                ("glacier", "Glacier"),
                ("polar-night", "Polar Night"),
                ("northern-sea", "Northern Sea"),
                ("mountain-dusk", "Mountain Dusk"),
                ("pine", "Pine"),
                ("ember", "Ember"),
                ("tuf", "TUF"),
                ("cyberpunk", "Cyberpunk"),
                ("hud", "HUD"),
                ("rgb-edge", "RGB Edge"),
                ("racing", "Racing"),
                ("mecha", "Mecha"),
                ("keycap", "Keycap"),
                ("retro-console", "Retro Console"),
                ("synthwave", "Synthwave"),
                ("vaporwave", "Vaporwave"),
                ("blueprint", "Blueprint"),
                ("chalkboard", "Chalkboard"),
                ("pixel", "Pixel"),
                ("comic", "Comic"),
                ("holographic", "Holographic"),
                ("clay", "Clay"),
            ],
        }
        self.assertEqual(len(THEMES), 60)
        self.assertEqual(GROUPS, tuple(expected))
        for group, choices in expected.items():
            with self.subTest(group=group):
                actual = [(theme_id, spec["name"]) for theme_id, spec in THEMES.items() if spec["group"] == group]
                self.assertEqual(actual, choices)

    def test_unique_window_card_and_fill(self):
        seen = {}
        for theme_id in THEME_IDS:
            palette = palette_for(theme_id)
            colors = tuple(QColor(palette[token]).rgb() for token in ("win", "card", "fill"))
            with self.subTest(theme=theme_id):
                self.assertNotIn(colors, seen, f"Shares window, card and fill colors with {seen.get(colors)}")
            seen[colors] = theme_id

    def test_gradient_stop_contrast(self):
        for theme_id, spec in THEMES.items():
            if "bg" not in spec:
                continue
            palette = palette_for(theme_id)
            gradient = spec["bg"]
            with self.subTest(theme=theme_id):
                self.assertRegex(gradient, r"\Aq(?:linear|radial)gradient\(.*\)\Z")
                stops = re.findall(r"\bstop:\s*[0-9.]+\s+([^,\s)]+)", gradient)
                self.assertEqual(len(stops), gradient.count("stop:"))
                self.assertIn(len(stops), (2, 3, 4))
                for color in stops:
                    self.assertTrue(QColor(color).isValid() and QColor(color).alpha() == 255, color)
                darkest, *_, lightest = sorted(stops, key=luminance)
                for fg, minimum in (("text", 4.5), ("dim", 3.0)):
                    for stop in (darkest, lightest):
                        with self.subTest(fg=fg, stop=stop):
                            dark, light = sorted((luminance(palette[fg]), luminance(stop)))
                            self.assertGreaterEqual((light + 0.05) / (dark + 0.05), minimum)

    def test_contrast(self):
        for theme_id in THEME_IDS:
            palette = palette_for(theme_id)
            for fg, bg, minimum in (("text", "card", 4.5), ("text", "win", 4.5),
                                    ("segOnText", "segOn", 4.5), ("dim", "card", 3.0),
                                    ("onPrimary", "blue", 4.5), ("onAccent", "fill", 4.5),
                                    ("link", "win", 4.5), ("link", "card", 4.5)):
                with self.subTest(theme=theme_id, fg=fg, bg=bg):
                    dark, light = sorted((luminance(palette[fg]), luminance(palette[bg])))
                    self.assertGreaterEqual((light + 0.05) / (dark + 0.05), minimum)

    def test_build_and_apply_each_theme(self):
        for theme_id in THEME_IDS:
            with self.subTest(theme=theme_id):
                style = common.build_style(palette_for(theme_id))
                self.assertTrue(style.strip())
                common.apply_theme(self.app, theme_id)
                self.assertEqual(common.T["name"], theme_id)
                self.assertEqual(self.app.styleSheet(), style)
                for asset in ("chevron", "check"):
                    self.assertIn(f"/{asset}-{theme_id}.svg", style)
                check = Path(common._asset_cache, f"check-{theme_id}.svg").read_text()
                self.assertIn(f"stroke='{common.T['onAccent']}'", check)

    def test_builtin_style_has_no_theme_options(self):
        defaults = dict(onAccent="#ffffff", knob="#ffffff", handle="#ffffff",
                        handleBorder="rgba(0,0,0,0.18)", link="#2F7CF6")
        # the Apply button: the accent blue on the light theme, off-white with dark text on the dark one
        self.assertEqual((common.LIGHT.get("primary"), common.LIGHT["primaryHover"], common.LIGHT["onPrimary"]),
                         (None, "#4a8ef8", "#ffffff"))
        self.assertEqual((common.DARK["primary"], common.DARK["primaryHover"], common.DARK["onPrimary"]),
                         ("#e2e3e8", "#ffffff", "#1c1d20"))
        self.assertIn("QPushButton#primary { background:#e2e3e8;", common.build_style(common.DARK))
        self.assertIn(f"QPushButton#primary {{ background:{common.LIGHT['blue']};", common.build_style(common.LIGHT))
        nord = palette_for("nord")                       # a named theme keeps its own accent on the button
        self.assertIn(f"QPushButton#primary {{ background:{nord['blue']};", common.build_style(nord))
        for palette in (common.LIGHT, common.DARK):
            with self.subTest(theme=palette["name"]):
                style = common.build_style(palette)
                for optional in ("font-family", "gradient(", "letter-spacing", "text-transform"):
                    self.assertNotIn(optional, style)
                self.assertEqual({key: palette[key] for key in defaults}, defaults)

    def test_shape_and_background_options(self):
        paper = palette_for("paper")
        self.assertEqual(paper["card"], paper["win"])
        paper_style = common.build_style(paper)
        self.assertIn('font-family:"Source Serif 4", "DejaVu Serif", serif;', paper_style)
        self.assertIn(f"border-radius:{round(common.u(12) * 0.4)}px;", paper_style)

        rog_style = common.build_style(palette_for("rog"))
        self.assertEqual(set(re.findall(r"border-radius:(\d+)px", rog_style)), {"0"})
        self.assertRegex(rog_style, r"QFrame#card \{ [^}]*border:2px solid")
        self.assertRegex(rog_style, r"QLabel#h2 \{ [^}]*font-weight:800; letter-spacing:1px;")
        self.assertNotIn("text-transform", rog_style)

        aurora = palette_for("aurora")
        aurora_style = common.build_style(aurora)
        self.assertIn(f"QWidget#root {{ background:{aurora['_bg']}; }}", aurora_style)
        self.assertIn(f"QDialog, QMessageBox {{ background:{aurora['win']}; }}", aurora_style)

    def test_scheme_preference_from_settings_and_environment(self):
        with patch("PySide6.QtCore.QSettings", return_value=self.settings), patch.dict(os.environ):
            os.environ.pop("BOREAS_THEME", None)
            self.settings.setValue("theme", "PAPER")
            self.assertEqual(common.scheme_pref(), "paper")
            os.environ["BOREAS_THEME"] = "NORD"
            self.assertEqual(common.scheme_pref(), "paper")
            self.settings.setValue("theme", "auto")
            self.assertEqual(common.scheme_pref(), "nord")
            self.settings.setValue("theme", "unknown")
            self.assertEqual(common.scheme_pref(), "nord")
            os.environ["BOREAS_THEME"] = "unrecognized"
            self.assertEqual(common.scheme_pref(), "auto")

    def test_header_menu_applies_and_saves_the_checked_theme(self):
        self.addCleanup(i18n.set_language, i18n.current)
        i18n.set_language("tr")
        self.settings.setValue("theme", "dark")
        with patch.object(A, "QSettings", return_value=self.settings), patch.object(A, "run_async"):
            window = A.MainWindow()
        self.addCleanup(window.deleteLater)
        self.addCleanup(window.close)
        window.quitting = True
        window.tray.hide()
        window.timer.stop()
        window.update_timer.stop()

        actions = window.theme_menu.actions()
        self.assertEqual([action.text() for action in actions[:3]], [i18n._(name) for name in A.THEME_NAMES.values()])
        self.assertTrue(actions[3].isSeparator())
        self.assertTrue(actions[2].isChecked())
        self.assertEqual([action.text() for action in actions[4:]], ["Daha fazla tema…"])

        window.theme_btn.click()
        self.assertTrue(window.theme_menu.isVisible())
        window.theme_menu.hide()
        actions[4].trigger()
        picker = window.theme_picker
        self.addCleanup(picker.close)
        self.assertTrue(picker.isVisible())
        self.assertEqual(picker.windowTitle(), "Temalar")
        self.assertEqual(list(picker.tiles), ["dark", *(t for g in GROUPS[:1] for t, s in THEMES.items() if s["group"] == g),
                                              "light", *(t for g in GROUPS[1:] for t, s in THEMES.items() if s["group"] == g)])
        self.assertEqual([t for t, tile in picker.tiles.items() if tile.isChecked()], ["dark"])
        picker.grab()  # every tile paints without raising
        for tile in picker.tiles.values():  # the ones scrolled out of view too
            tile.grab()
        self.assertTrue(picker.tiles["pine"]._scene)   # scenic themes show their picture in the preview
        self.assertFalse(picker.tiles["dark"]._scene)
        paper = picker.tiles["paper"]
        probe = A.ValueSlider("Charge limit", 20, 100, 80, "%", max_text="Unlimited")
        self.addCleanup(probe.deleteLater)
        probe.name.setMaximumWidth(1)   # stale measurements, as if taken with another typeface
        probe.value.setFixedWidth(1)
        with patch.object(A, "theme_icon", wraps=A.theme_icon) as icon:
            paper.click()
            icon.assert_any_call("light", common.T["dim"])
        self.settings.sync()
        saved = QSettings(self.settings.fileName(), QSettings.Format.IniFormat)
        self.assertEqual(saved.value("theme"), "paper")
        self.assertEqual(common.T["name"], "paper")
        self.assertIn("Paper", window.theme_btn.toolTip())
        self.assertIn(f"border-radius:{round(8 * 0.4)}px", window.aura_color.styleSheet())
        self.assertNotIn(window, scenes._shown)
        picker.tiles["pine"].click()   # a scenic theme paints its picture in the window, at the window's size
        window.grab()
        key, picture = scenes._shown[window]
        self.assertEqual(key[:3], ("pine", window.width(), window.height()))
        self.assertEqual(picture.toImage(), scenes.render(*key).toImage())
        window.resize(window.width(), window.height() + 40)   # mid-resize: the old picture, stretched
        window.grab()
        self.assertEqual(scenes._shown[window][0], key)
        self.assertTrue(window._scene_timer.isActive())
        window._scene_timer.timeout.emit()                      # settled: drawn again at the new size
        window.grab()
        self.assertEqual(scenes._shown[window][0][2], window.height())
        paper.click()
        window.grab()
        self.assertNotIn(window, scenes._shown)
        self.assertGreaterEqual(probe.value.width(), probe.value_width())   # widths follow the theme's typeface
        fm = probe.name.fontMetrics()
        self.assertEqual(probe.name.maximumWidth(),
                         fm.horizontalAdvance(probe.name.text()) + fm.horizontalAdvance(" ") + 2)
        self.assertIn("transparent", common.build_style(palette_for("pine")).split("QScrollBar:vertical {")[1].split("}")[0])
        self.assertIn(common.T["link"], window.gpu_cardwire_hint.text())
        self.assertEqual([choice.data() for choice in window.theme_choices.actions() if choice.isChecked()], [])
        self.assertEqual([t for t, tile in picker.tiles.items() if tile.isChecked()], ["paper"])
        actions[0].trigger()
        self.assertEqual(self.settings.value("theme"), "auto")
        self.assertIn(common.T["name"], ("light", "dark"))
        self.assertEqual([choice.data() for choice in window.theme_choices.actions() if choice.isChecked()], ["auto"])
        self.assertEqual([t for t, tile in picker.tiles.items() if tile.isChecked()], [])

        with patch("PySide6.QtCore.QSettings", return_value=self.settings), \
                patch.dict(os.environ, {"BOREAS_THEME": "aurora"}):
            common.apply_theme(self.app)
        self.assertEqual(self.settings.value("theme"), "auto")
        self.assertIn("Aurora", window.theme_btn.toolTip())
        self.assertEqual([choice.data() for choice in window.theme_choices.actions() if choice.isChecked()], [])
