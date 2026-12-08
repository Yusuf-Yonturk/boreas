#!/usr/bin/env python3
"""Save offscreen Boreas previews with local sample data."""

import argparse
import os
import sys
import tempfile
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")  # tools/theme-art.py asks for a taller screen
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import QSettings  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from boreas import i18n  # noqa: E402
from boreas.gui import app as A, common  # noqa: E402
from boreas.gui.themes import THEME_IDS  # noqa: E402


STATUS = {
    "mode": 0,
    "modes": [
        {"id": 2, "name": "Silent", "base": 2, "builtin": True},
        {"id": 0, "name": "Balanced", "base": 0, "builtin": True},
        {"id": 1, "name": "Turbo", "base": 1, "builtin": True},
    ],
    "ac": True,
    "attrs": {"panel_overdrive": {"current": 1}},
    "temps": {"cpu": 56, "gpu": 42},
    "fans": {"cpu": 2300, "gpu": 2100},
    "gpu": {"mode": "standard", "has_mux": True, "has_eco": True, "pending_reboot": False,
            "backend": "firmware", "cardwire_installed": False},
    "kbd": {"brightness": 2, "max": 3},
    "aura_device": True,
    "aura": {"mode": "static", "color": [142, 163, 228]},
    "battery": {"capacity": 76, "limit": 80, "status": "Charging", "power_w": 25},
}
DISPLAY = {"name": "eDP-1", "current": 165, "rates": {60: "1", 165: "2"}}


def fake_call(command, **_kwargs):
    if command == "status":
        return deepcopy(STATUS)
    raise RuntimeError(f"Unexpected command in theme preview: {command}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("outdir", type=Path, metavar="OUTDIR")
    parser.add_argument("themes", nargs="*", metavar="theme_id")
    args = parser.parse_args()
    available = ("light", "dark", *THEME_IDS)
    theme_ids = args.themes or available
    for theme_id in theme_ids:
        if theme_id not in available:
            parser.error(f"unknown theme {theme_id!r} (choose from {', '.join(available)})")

    args.outdir.mkdir(parents=True, exist_ok=True)
    app = QApplication([])
    i18n.set_language("en")
    with tempfile.TemporaryDirectory(prefix=".theme-preview-", dir=args.outdir) as scratch:
        scratch = Path(scratch)
        settings = QSettings(str(scratch / "settings.ini"), QSettings.Format.IniFormat)
        settings.setValue("theme", theme_ids[0])
        settings.setValue("update_check", False)
        with (
            patch.object(A, "QSettings", return_value=settings),
            patch.object(A, "call", side_effect=fake_call),
            patch.object(A, "run_async", side_effect=lambda work, done: done(work())),
            patch.object(A.screen, "internal", return_value=DISPLAY),
            patch.object(A, "wayland_session", return_value=True),
            patch.object(A, "AUTOSTART", scratch / "autostart.desktop"),
            patch.object(A.MainWindow, "_prebuild_fans"),
            patch.object(common, "_asset_cache", scratch / "assets"),
        ):
            common.apply_theme(app, theme_ids[0])
            window = A.MainWindow()
            window.timer.stop()
            window.update_timer.stop()
            window.tray.hide()
            window.show()
            try:
                for theme_id in theme_ids:
                    window._set_theme(theme_id)
                    window.render()
                    app.processEvents()
                    path = args.outdir / f"{theme_id}.png"
                    if not window.grab().save(str(path)):
                        parser.exit(1, f"Could not save {path}\n")
            finally:
                window.quitting = True
                window.close()
                settings.sync()

    print(f"Saved {len(theme_ids)} theme previews to {args.outdir}")


if __name__ == "__main__":
    main()
