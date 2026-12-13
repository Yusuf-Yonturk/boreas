"""Key actions that need the user's session: microphone and speaker mute through PipeWire (wpctl) or
PulseAudio (pactl). Runs in the tray app, off the UI thread. Every function returns None when it cannot work."""

from __future__ import annotations

import os
import shutil
import subprocess

TIMEOUT = 3
WPCTL_TARGETS = {"mic": "@DEFAULT_AUDIO_SOURCE@", "speaker": "@DEFAULT_AUDIO_SINK@"}
PACTL = {"mic": ("set-source-mute", "get-source-mute", "@DEFAULT_SOURCE@"),
         "speaker": ("set-sink-mute", "get-sink-mute", "@DEFAULT_SINK@")}


def _run(args: list[str]) -> subprocess.CompletedProcess | None:
    try:
        # the C locale: pactl translates its "Mute: yes"
        r = subprocess.run(args, capture_output=True, text=True, timeout=TIMEOUT,
                           env={**os.environ, "LC_ALL": "C"})
    except (OSError, subprocess.SubprocessError):
        return None
    return r if r.returncode == 0 else None


def audio_available() -> bool:
    return bool(shutil.which("wpctl") or shutil.which("pactl"))


def _toggle(which: str) -> bool | None:
    """Toggle the default source or sink; returns True when it is muted now."""
    if shutil.which("wpctl"):
        target = WPCTL_TARGETS[which]
        if _run(["wpctl", "set-mute", target, "toggle"]) is not None:
            # the toggle went through: never toggle again through pactl (that would undo it)
            r = _run(["wpctl", "get-volume", target])
            return None if r is None else "[MUTED]" in r.stdout
    if shutil.which("pactl"):
        set_cmd, get_cmd, target = PACTL[which]
        if _run(["pactl", set_cmd, target, "toggle"]) is not None:
            r = _run(["pactl", get_cmd, target])
            if r is not None:
                return "yes" in r.stdout.split(":", 1)[-1].lower()
    return None


def toggle_mic() -> bool | None:
    return _toggle("mic")


def toggle_speaker() -> bool | None:
    return _toggle("speaker")


def next_rate(rates, current) -> int | None:
    """The next higher refresh rate, after the highest the lowest again."""
    rates = sorted(rates or ())
    if not rates:
        return None
    return next((r for r in rates if current is not None and r > current), rates[0])
