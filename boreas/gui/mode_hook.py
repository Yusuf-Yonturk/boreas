"""A command of the user's own that runs each time Boreas switches to a mode.

It runs here, in the window/tray process, as the desktop user: the root service never runs a
command string it was sent. The commands are kept per user in the window's own settings
(QSettings key "mode_commands": a JSON object, mode id --> command), never in /etc/boreas.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time

KEY = "mode_commands"
MAX_LENGTH = 500
# A command that switches the mode itself (boreasctl mode ...) would bounce between modes for ever.
# Only a switch straight back to the mode just left (A --> B --> A) counts as a bounce: after
# LOOP_RUNS bounce runs within LOOP_WINDOW seconds the commands stop until it calms down. Going
# round different modes (Fn+F5, the tray) is held back only past LOOP_ANY runs in the window,
# far more than a person switches, which still ends a loop through three or more modes.
LOOP_RUNS, LOOP_ANY, LOOP_WINDOW = 3, 12, 30.0


def load(settings) -> dict[str, str]:
    """The stored commands; anything that is not an object of text --> text counts as none."""
    raw = settings.value(KEY, "")
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str) and v.strip()}


def command_for(settings, mode_id) -> str:
    return load(settings).get(str(mode_id), "")


def _save(settings, commands: dict) -> None:
    settings.setValue(KEY, json.dumps(commands, sort_keys=True))
    settings.sync()


def store(settings, mode_id, command: str, known_ids=None) -> None:
    """Keep the command for a mode (empty removes it); entries of modes that no longer exist go."""
    commands = load(settings)
    command = (command or "").strip()[:MAX_LENGTH]
    if command:
        commands[str(mode_id)] = command
    else:
        commands.pop(str(mode_id), None)
    if known_ids is not None:
        known = {str(i) for i in known_ids} | {str(mode_id)}
        commands = {k: v for k, v in commands.items() if k in known}
    _save(settings, commands)


def forget(settings, mode_id) -> None:
    """A deleted mode's command goes with it: a new mode may get the same id later."""
    commands = load(settings)
    if commands.pop(str(mode_id), None) is not None:
        _save(settings, commands)


def _reap(proc) -> None:
    code = proc.wait()  # no timeout: a long-running command is the user's choice, only the zombie is collected
    if code:
        print(f"mode command failed (exit {code})", file=sys.stderr, flush=True)


def run(command: str, mode_id, name: str = "", base=None):
    """Start the command with /bin/sh -c in its own session; never raises."""
    env = {**os.environ, "BOREAS_MODE": str(mode_id), "BOREAS_MODE_NAME": str(name or ""),
           "BOREAS_MODE_BASE": "" if base is None else str(base)}
    try:
        proc = subprocess.Popen(["/bin/sh", "-c", command], stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True, env=env)
    except (OSError, ValueError) as e:
        print(f"mode command could not start: {e}", file=sys.stderr, flush=True)
        return None
    threading.Thread(target=_reap, args=(proc,), name="mode-command", daemon=True).start()
    return proc


class ModeHook:
    """Watches the mode in each status and runs the new mode's command when it changes.

    The first status only sets the baseline (nothing runs when the window starts or after the
    service was unreachable); the same mode again runs nothing."""

    def __init__(self, settings_getter):
        self._settings = settings_getter
        self.mode = None
        self.runs: list[float] = []      # when a command ran
        self.bounces: list[float] = []   # when a command ran on a switch straight back
        self.before = None               # the mode before the one just left
        self.loop_logged = False

    def reset(self) -> None:
        """The status could not be read: the next one is a new baseline."""
        self.mode = self.before = None

    def observe(self, status: dict) -> None:
        cur = status.get("mode")
        if cur is None:
            return
        previous, self.mode = self.mode, cur
        if previous is None or previous == cur:
            return
        back, self.before = cur == self.before, previous
        command = command_for(self._settings(), cur)
        if not command:
            return
        now = time.monotonic()
        self.runs = [t for t in self.runs if now - t < LOOP_WINDOW]
        self.bounces = [t for t in self.bounces if now - t < LOOP_WINDOW]
        if (back and len(self.bounces) >= LOOP_RUNS) or len(self.runs) >= LOOP_ANY:
            if not self.loop_logged:
                self.loop_logged = True
                print("mode commands paused: the mode keeps switching", file=sys.stderr, flush=True)
            return
        self.loop_logged = False
        self.runs.append(now)
        if back:
            self.bounces.append(now)
        mode = next((m for m in status.get("modes", []) if m.get("id") == cur), {})
        run(command, cur, mode.get("name", ""), mode.get("base"))
