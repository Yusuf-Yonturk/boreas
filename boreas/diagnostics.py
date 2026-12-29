"""The diagnostics dump: one plain English text for a bug report, built by the service (root reads the
whole journal and the kernel log) and scrubbed again by the window or boreasctl with the user's names.

Stdlib only. Read-only: nothing is written, nothing is sent anywhere, no path comes from the request.
Every block is wrapped, so one failure writes "(failed: reason)" and the rest still comes.
nvidia-smi, lspci and PCI config space are never touched (they can wake a suspended dGPU).
"""

from __future__ import annotations

import copy
import json
import os
import re
import subprocess
import sys
import time

from . import __version__, config, hw, sysinfo, update

MAX_TEXT = 300_000      # the whole dump (Save writes all of it)
ISSUE_LIMIT = 60_000    # a GitHub issue body takes 65,536 characters: what goes to the clipboard for one
TRUNCATED = "[truncated]"
SERVICE_DOWN = "(service not running: only the system part)"
SERVICE_OLD = "(the running service is older and has no diagnostics: only the system part; restart it)"
JOURNAL = ["journalctl", "-u", "boreasd", "-b", "--no-pager", "-n", "300", "-o", "short-iso"]
DMESG = ["dmesg", "--ctime"]
DMESG_RX = re.compile(r"asus|nvidia|amdgpu|boreas|wmi|hid-|acpi.*error|hardware error|pcie", re.I)
DMESG_LINES = 150
UNITS = ("boreasd.service", "asusd.service", "supergfxd.service", "power-profiles-daemon.service",
         "nvidia-powerd.service", "cardwired.service", "ryzenadj.service", "auto-cpufreq.service", "tlp.service",
         "tuned.service", "tuned-ppd.service", "thermald.service")
MODULES_RX = re.compile(r"^(asus\S*|hid_asus|nvidia\S*|amdgpu|boreas_smu|\S*wmi\S*|platform_profile)\s")
# kernel command line values that name a disk
CMDLINE_HIDE = re.compile(r"(?i)\b((?:root|resume|rootflags|cryptdevice|cryptkey|rd\.luks\.\w+|"
                          r"rd\.lvm\.\w+|luks\.\w+|swap)=)\S+")
# the service logs "game: <executable> (keyboard profile N, mode M)" when a game profile starts
GAME_LOG_RX = re.compile(r"(\bgame: )(?!ended\b)(.*?)(?= \(keyboard profile |$)", re.M)
_STARTED = time.time()


def _run(args: list, timeout: float) -> str:
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LC_ALL": "C"}
    r = subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=env,
                       stdin=subprocess.DEVNULL, errors="replace")
    return r.stdout


def _block(title: str, fn) -> str:
    try:
        body = fn()
    except subprocess.TimeoutExpired as e:
        body = f"(failed: timed out after {e.timeout:g} s)"
    except Exception as e:  # one block's failure must not cost the rest
        body = f"(failed: {type(e).__name__}: {e})"
    body = (body or "").rstrip("\n") or "(empty)"
    return f"== {title} ==\n{body}\n"


def _redact_names(value):
    """Process lists (engine users and the like) become a count."""
    if isinstance(value, dict):
        return {k: (f"<{len(v)} entries>" if k in ("users", "processes", "blocked", "pids", "busy")
                    and isinstance(v, (list, tuple, dict)) else _redact_names(v)) for k, v in value.items()}
    if isinstance(value, list):
        if value and all(isinstance(x, str) for x in value):
            return f"<{len(value)} entries>"
        return [_redact_names(x) for x in value]
    return value


def redact_status(status: dict) -> dict:
    """The service status without what tells what the user runs: game names, keyboard profile names,
    process names."""
    s = copy.deepcopy(status or {})
    if isinstance(s.get("game_profiles"), list):
        s["game_profiles"] = f"<{len(s['game_profiles'])} entries>"
    if "game_active" in s:
        s["game_active"] = bool(s["game_active"])
    if isinstance(s.get("kbd_profiles"), list):
        s["kbd_profiles"] = [{**p, "name": "<name>"} if isinstance(p, dict) else p for p in s["kbd_profiles"]]
    if isinstance(s.get("gpu"), dict) and s["gpu"].get("engine") is not None:
        s["gpu"]["engine"] = _redact_names(s["gpu"]["engine"])
    return s


def redact_config(data: dict) -> dict:
    d = copy.deepcopy(data or {})
    if isinstance(d.get("game_profiles"), list):
        d["game_profiles"] = [{**b, "match": "<game>"} if isinstance(b, dict) else "<game>"
                              for b in d["game_profiles"]]
    if isinstance(d.get("kbd_profiles"), dict):
        d["kbd_profiles"] = {k: ({**p, "name": "<name>"} if isinstance(p, dict) else p)
                             for k, p in d["kbd_profiles"].items()}
    return d


def _boreas(service: bool = True) -> str:
    lines = [f"Boreas version: {__version__}",
             f"Installed as: {sysinfo.install_kind()}",
             f"Prefix: {hw.read('/etc/boreas/prefix') or '/usr'}",
             f"Python: {sys.version.split()[0]}",
             ]
    if service:
        lines.append(f"Service up for: {int(time.time() - _STARTED)} s")
    return "\n".join(lines)


def _machine(status) -> str:
    text = sysinfo.to_text(sysinfo.collect(status))
    # sub-headers, so the blocks of the dump stay the only "== ... ==" lines
    return "\n".join(f"-- {line[3:-3]} --" if line.startswith("== ") and line.endswith(" ==") else line
                     for line in text.splitlines())


def _config() -> str:
    with open(config.PATH, encoding="utf-8") as f:
        data = json.load(f)
    return json.dumps(redact_config(data), indent=1, sort_keys=True)


def _armoury() -> str:
    lines = []
    base = hw.p(hw.ARMOURY)
    for name in sorted(os.listdir(base)):
        d = f"{hw.ARMOURY}/{name}"
        cur = hw.read(d + "/current_value")
        lo, hi = hw.read(d + "/min_value"), hw.read(d + "/max_value")
        poss = hw.read(d + "/possible_values")
        extra = f" (min {lo}, max {hi})" if lo is not None or hi is not None else ""
        extra += f" [{poss}]" if poss else ""
        lines.append(f"{name}: {cur}{extra}")
    return "\n".join(lines) or "(none)"


def _platform() -> str:
    lines = [f"platform_profile: {hw.get_profile()}",
             f"choices: {' '.join(hw.get_profile_choices())}"]
    for name in (*hw.PPT_ATTRS, *hw.NV_ATTRS, "panel_od", "dgpu_disable", "egpu_enable", "gpu_mux_mode",
                 "charge_mode", "throttle_thermal_policy"):
        value = hw.read(f"{hw.NB_WMI}/{name}")
        if value is not None:
            lines.append(f"asus-nb-wmi {name}: {value}")
    return "\n".join(lines)


def _hwmon() -> str:
    names = []
    for d in sorted(os.listdir(hw.p("/sys/class/hwmon"))):
        names.append(f"{d}: {hw.read(f'/sys/class/hwmon/{d}/name')}")
    return "\n".join(names)


def _modules() -> str:
    found = [line.split()[0] for line in (hw.read("/proc/modules") or "").splitlines() if MODULES_RX.match(line)]
    return " ".join(sorted(found)) or "(none of the related modules)"


def _cmdline() -> str:
    return CMDLINE_HIDE.sub(lambda m: m.group(1) + "<hidden>", hw.read("/proc/cmdline") or "")


def _services() -> str:
    enabled = _run(["systemctl", "is-enabled", *UNITS], 3).splitlines()
    active = _run(["systemctl", "is-active", *UNITS], 3).splitlines()
    return "\n".join(f"{u}: {enabled[i] if i < len(enabled) else '?'}, {active[i] if i < len(active) else '?'}"
                     for i, u in enumerate(UNITS))


def _gpu_power() -> str:
    lines = []
    for path in sorted(os.listdir(hw.p("/sys/bus/pci/devices"))):
        d = f"/sys/bus/pci/devices/{path}"
        cls = hw.read(d + "/class") or ""
        if not cls.startswith("0x03"):
            continue
        lines.append(f"{path} {hw.read(d + '/vendor')}:{hw.read(d + '/device')} "
                     f"runtime {hw.read(d + '/power/runtime_status')}, control {hw.read(d + '/power/control')}")
    version = hw.read("/sys/module/nvidia/version")
    if version:
        lines.append(f"nvidia module: {version}")
    return "\n".join(lines) or "(no display devices)"


def _game_names() -> list:
    try:
        with open(config.PATH, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    profiles = data.get("game_profiles") if isinstance(data, dict) else None
    names = []
    for b in profiles if isinstance(profiles, list) else []:
        match = b.get("match") if isinstance(b, dict) else b
        if isinstance(match, str) and len(match.strip()) >= 3:
            names.append(match.strip())
    return sorted(set(names), key=len, reverse=True)


def redact_journal(text: str, names: list | None = None) -> str:
    """Game names out of the service log: the "game: ..." lines and any game profile name of the config."""
    text = GAME_LOG_RX.sub(lambda m: m.group(1) + "<game>", text)
    for name in _game_names() if names is None else names:
        text = re.sub(rf"(?<!\w){re.escape(name)}(?!\w)", "<game>", text, flags=re.I)
    return text


def _journal() -> str:
    return redact_journal(_run(JOURNAL, 8))


def _dmesg() -> str:
    try:
        text = _run(DMESG, 5)
    except (OSError, subprocess.SubprocessError):
        return "(not available)"
    lines = [line for line in text.splitlines() if DMESG_RX.search(line)]
    return "\n".join(lines[-DMESG_LINES:]) or "(not available)"


def cap(text: str, limit: int = MAX_TEXT) -> str:
    if len(text) <= limit:
        return text
    return text[:limit - len(TRUNCATED) - 1] + "\n" + TRUNCATED


def build(status: dict, journal: bool = True) -> str:
    """The whole dump, for the service. Identifiers of the machine are scrubbed here already."""
    blocks = [
        _block("Boreas", _boreas),
        _block("Machine", lambda: _machine(status)),
        _block("Service status", lambda: json.dumps(redact_status(status), indent=1, sort_keys=True)),
        _block("Config", _config),
        _block("asus-armoury attributes", _armoury),
        _block("Platform", _platform),
        _block("hwmon", _hwmon),
        _block("Kernel modules", _modules),
        _block("Kernel command line", _cmdline),
        _block("Services", _services),
        _block("GPU power", _gpu_power),
    ]
    if journal:
        blocks.append(_block("Service log", _journal))
        blocks.append(_block("Kernel log", _dmesg))
    sysinfo.forget_pci_table()  # the service lives long: the pci.ids table (megabytes) is not kept
    return cap(sysinfo.scrub_ids("\n".join(blocks)))


def service_too_old(error) -> bool:
    """A service started before an update answers the new command with "Unknown command: diagnostics"."""
    return str(error).startswith("Unknown command")


def build_local(status: dict | None = None, note: str = SERVICE_DOWN) -> str:
    """When the service does not answer: what the user can read alone."""
    text = note + "\n\n" + _block("Boreas", lambda: _boreas(False)) + "\n" + _block("Machine", lambda: _machine(status))
    return cap(sysinfo.scrub_ids(text))


def for_issue(text: str) -> str:
    """What fits into an issue: the whole text when short enough, else its start and a note."""
    note = "\n[truncated: the full text is longer than an issue allows; save it with Save... and attach the file]"
    if len(text) <= ISSUE_LIMIT:
        return text
    return text[:ISSUE_LIMIT - len(note)] + note
