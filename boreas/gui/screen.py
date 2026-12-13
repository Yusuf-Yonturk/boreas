"""Built-in display refresh rate. Runs in the user session, never in the root service.

One backend per display tool: kscreen-doctor (KDE), gdctl (GNOME 48+), hyprctl (Hyprland),
wlr-randr (sway and other wlroots desktops) and xrandr (X11 sessions only: under Wayland it talks to
XWayland, which does not report the panel's real rates)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess

READ_TIMEOUT = 5
WRITE_TIMEOUT = 10
_SAFE = re.compile(r"^[\w.\-@:]+$")      # output names and mode handles, as they reach argv
_PANEL = ("eDP", "LVDS")

# XDG_CURRENT_DESKTOP tokens; the first known one decides
_DESKTOPS = {
    "kde": "kwin", "plasma": "kwin",
    "gnome": "gnome", "ubuntu": "gnome",
    "hyprland": "hyprland",
    "sway": "wlroots", "river": "wlroots", "wayfire": "wlroots", "labwc": "wlroots",
    # not Mutter even when GNOME follows in the list: Unity is Compiz on X11, Budgie 10.10 runs on labwc
    "unity": "", "budgie": "",
}


def _run(argv: list[str], timeout: int = READ_TIMEOUT) -> str | None:
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                           env={**os.environ, "LC_ALL": "C"})
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    return r.stdout


def _safe(text) -> bool:
    return isinstance(text, str) and bool(_SAFE.match(text))


def _panel(name) -> bool:
    return isinstance(name, str) and name.startswith(_PANEL) and _safe(name)


def _session() -> tuple[str, str]:
    """(kind, desktop): kind is 'wayland', 'x11' or '' (unknown); desktop is 'kwin', 'gnome',
    'hyprland', 'wlroots' or ''."""
    env = os.environ
    if env.get("XDG_SESSION_TYPE") == "wayland" or env.get("WAYLAND_DISPLAY"):
        kind = "wayland"
    elif env.get("XDG_SESSION_TYPE") == "x11" or env.get("DISPLAY"):
        kind = "x11"
    else:
        kind = ""
    desktop = None
    for token in env.get("XDG_CURRENT_DESKTOP", "").lower().split(":"):
        if token.strip() in _DESKTOPS:
            desktop = _DESKTOPS[token.strip()]
            break
    if desktop is None:
        if env.get("HYPRLAND_INSTANCE_SIGNATURE"):
            desktop = "hyprland"
        elif env.get("SWAYSOCK"):
            desktop = "wlroots"
        else:
            desktop = ""
    return kind, desktop


def _order() -> list[str]:
    kind, desktop = _session()
    if desktop == "kwin":
        order = ["kscreen"]
    elif desktop == "gnome":
        order = ["gdctl"]
    elif desktop == "hyprland":
        order = ["hyprctl", "wlr-randr"]
    elif desktop == "wlroots":
        order = ["wlr-randr"]
    elif kind == "x11":
        order = []
    else:
        order = ["kscreen", "gdctl", "hyprctl", "wlr-randr"]
    if kind != "wayland":
        order.append("xrandr")  # never under Wayland: XWayland's answer is not the panel's
    return order


# ---------------------------------------------------------------- kscreen-doctor (KDE)

def _read_kscreen():
    out = _run(["kscreen-doctor", "-j"])
    if out is None:
        return None
    for o in json.loads(out).get("outputs", []):
        if not (o.get("enabled") and o["name"].startswith(_PANEL)) or not _safe(o["name"]):
            continue
        modes = {m["id"]: m for m in o.get("modes", [])}
        cur = modes.get(o.get("currentModeId"))
        if not cur:
            continue
        rates = {}
        for m in modes.values():
            if m["size"] == cur["size"]:
                hz = round(m["refreshRate"])
                rates.setdefault(hz, m["id"])
        return {"name": o["name"], "current": round(cur["refreshRate"]), "rates": rates}, None
    return None


def _apply_kscreen(info, best, extra) -> bool:
    return _run(["kscreen-doctor", f"output.{info['name']}.mode.{info['rates'][best]}"],
                WRITE_TIMEOUT) is not None


# ---------------------------------------------------------------- wlr-randr (sway, river, wayfire, labwc)

def _wlr_handle(m) -> str:
    return f"{int(m['width'])}x{int(m['height'])}@{float(m['refresh']):.3f}Hz"


def _read_wlr():
    out = _run(["wlr-randr", "--json"])  # wlr-randr 0.4 or newer; older ones print text, which json rejects
    if out is None:
        return None
    outputs = json.loads(out)
    if not isinstance(outputs, list):
        return None
    for o in outputs:
        if not (o.get("enabled") and _panel(o["name"])):
            continue
        modes = o.get("modes", [])
        cur = next((m for m in modes if m.get("current")), None)
        if not cur:
            continue
        rates = {round(cur["refresh"]): _wlr_handle(cur)}
        for m in modes:
            if (m["width"], m["height"]) == (cur["width"], cur["height"]):
                rates.setdefault(round(m["refresh"]), _wlr_handle(m))
        return {"name": o["name"], "current": round(cur["refresh"]), "rates": rates}, None
    return None


def _apply_wlr(info, best, extra) -> bool:
    # only the mode changes: wlr-randr keeps scale and position as they are
    return _run(["wlr-randr", "--output", info["name"], "--mode", info["rates"][best]],
                WRITE_TIMEOUT) is not None


# ---------------------------------------------------------------- hyprctl (Hyprland)

_HYPR_MODE = re.compile(r"^(\d+)x(\d+)@([\d.]+)Hz$")


def _read_hyprctl():
    out = _run(["hyprctl", "monitors", "-j"])
    if out is None:
        return None
    monitors = json.loads(out)
    if not isinstance(monitors, list):
        return None
    for o in monitors:
        if o.get("disabled") or not _panel(o["name"]):
            continue
        w, h = int(o["width"]), int(o["height"])
        rates = {}
        for text in o["availableModes"]:
            m = _HYPR_MODE.match(text)
            if m and (int(m.group(1)), int(m.group(2))) == (w, h):
                rates.setdefault(round(float(m.group(3))), f"{w}x{h}@{m.group(3)}")
        if not rates:
            continue
        extra = {"x": int(o["x"]), "y": int(o["y"]), "scale": float(o["scale"]),
                 "transform": int(o.get("transform", 0))}
        return {"name": o["name"], "current": round(float(o["refreshRate"])), "rates": rates}, extra
    return None


def _apply_hyprctl(info, best, extra) -> bool:
    # The rule replaces the monitor's whole rule: position, scale and transform are carried over;
    # vrr, bitdepth and mirror settings from hyprland.conf come back when the config is reloaded.
    rule = f"{info['name']},{info['rates'][best]},{extra['x']}x{extra['y']},{extra['scale']:g}"
    if extra["transform"]:
        rule += f",transform,{extra['transform']}"
    out = _run(["hyprctl", "keyword", "monitor", rule], WRITE_TIMEOUT)
    return out is not None and out.strip() == "ok"  # hyprctl exits 0 on errors too


# ---------------------------------------------------------------- gdctl (GNOME 48+)

_GD_MODE = re.compile(r"^(\d+)x(\d+)@([\d.]+)$")
_GD_CURRENT = re.compile(r"^is-current\s*(?:⇒|=>|:)\s*yes$")
_GD_TREE = "│├└─┃┣┗━ \t"
_GD_POS = re.compile(r"^\(\s*(-?\d+)\s*,\s*(-?\d+)\s*\)$")


def _tree(text: str) -> list:
    """gdctl's tree drawing --> nested [text, children] nodes; the depth is where the text starts."""
    root = ["", []]
    stack = [(-1, root)]
    for line in text.splitlines():
        clean = line.lstrip(_GD_TREE).strip()
        if not clean:
            continue
        depth = len(line) - len(line.lstrip(_GD_TREE))
        while stack[-1][0] >= depth:
            stack.pop()
        node = [clean, []]
        stack[-1][1][1].append(node)
        stack.append((depth, node))
    return root[1]


def _walk(node):
    for child in node[1]:
        yield child
        yield from _walk(child)


def _find(nodes, prefix):
    return next((n for n in nodes if n[0].startswith(prefix)), None)


def _gdctl_monitors(node) -> dict:
    monitors = {}
    for mon in node[1]:
        parts = mon[0].split()
        if len(parts) < 2 or parts[0] != "Monitor" or not _safe(parts[1]):
            continue
        modes, current = [], None
        modes_node = _find(mon[1], "Modes")
        for mode in modes_node[1] if modes_node else []:
            if not _GD_MODE.match(mode[0]):
                continue
            modes.append(mode[0])
            if any(_GD_CURRENT.match(n[0]) for n in _walk(mode)):
                current = mode[0]
        if current is None:
            cur_node = _find(mon[1], "Current mode")
            if cur_node and cur_node[1] and cur_node[1][0][0] in modes:
                current = cur_node[1][0][0]
        monitors[parts[1]] = {"current": current, "modes": modes}
    return monitors


def _gdctl_layout(text: str):
    """(monitors, logical): monitors {name: {'current': mode, 'modes': [mode, ...]}} from 'Monitors',
    logical [{'x','y','scale','transform','primary','monitors': [name]}] from 'Logical monitors'.
    None when anything looks unexpected: then nothing is written."""
    top = _tree(text)
    mons_node, logical_node = _find(top, "Monitors"), _find(top, "Logical monitors")
    if not mons_node or not logical_node:
        return None
    monitors = _gdctl_monitors(mons_node)
    logical = []
    for lm in logical_node[1]:
        if not lm[0].startswith("Logical monitor"):
            continue
        fields = {}
        for n in lm[1]:
            key, _, value = n[0].partition(":")
            fields[key.strip().lower()] = (value.strip(), n)
        pos = _GD_POS.match(fields.get("position", ("", None))[0])
        scale = fields.get("scale", ("", None))[0]           # as gdctl printed it: Mutter checks it exactly
        transform = fields.get("transform", ("normal", None))[0] or "normal"
        if not pos or not re.match(r"^\d+(\.\d+)?$", scale) or not re.match(r"^[\w-]+$", transform):
            return None
        names = []
        for n in fields.get("monitors", ("", ["", []]))[1][1]:
            parts = n[0].split()
            if len(parts) >= 2 and parts[0] == "Monitor":
                names.append(parts[1])
        if not names or any(nm not in monitors or not monitors[nm]["current"] for nm in names):
            return None
        logical.append({"x": pos.group(1), "y": pos.group(2), "scale": scale, "transform": transform,
                        "primary": fields.get("primary", ("no", None))[0].lower() == "yes",
                        "monitors": names})
    if not logical:
        return None
    return monitors, logical


def _read_gdctl():
    out = _run(["gdctl", "show", "-v"])
    if out is None:
        return None
    layout = _gdctl_layout(out)
    if not layout:
        return None
    monitors, logical = layout
    in_use = {nm for lm in logical for nm in lm["monitors"]}
    for name, mon in monitors.items():
        if not _panel(name) or name not in in_use or not mon["current"]:
            continue
        cw, ch, crate = _GD_MODE.match(mon["current"]).groups()
        rates = {round(float(crate)): mon["current"]}
        for mode in mon["modes"]:
            w, h, rate = _GD_MODE.match(mode).groups()
            if (w, h) == (cw, ch):
                rates.setdefault(round(float(rate)), mode)
        return {"name": name, "current": round(float(crate)), "rates": rates}, layout
    return None


def _apply_gdctl(info, best, layout) -> bool:
    # gdctl set replaces the whole layout: every logical monitor is given again as it is, only the
    # panel's mode changes. Not --persistent: a persistent change makes GNOME ask to keep it.
    monitors, logical = layout
    argv = ["gdctl", "set"]
    for lm in logical:
        argv.append("--logical-monitor")
        if lm["primary"]:
            argv.append("--primary")
        argv += ["--x", lm["x"], "--y", lm["y"], "--scale", lm["scale"]]
        if lm["transform"] != "normal":
            argv += ["--transform", lm["transform"]]
        for name in lm["monitors"]:
            mode = info["rates"][best] if name == info["name"] else monitors[name]["current"]
            argv += ["--monitor", name, "--mode", mode]
    return _run(argv, WRITE_TIMEOUT) is not None


# ---------------------------------------------------------------- xrandr (X11 sessions only)

_XR_HEAD = re.compile(r"^(\S+) connected\b")
_XR_MODE = re.compile(r"^\s+(\d+x\d+)\S*\s+(.*)$")
_XR_RATE = re.compile(r"(\d+\.\d+)(\*?)")   # flags are padded with spaces: "240.00 +  60.00*"


def _read_xrandr():
    out = _run(["xrandr", "--query"])
    if out is None:
        return None
    name, rows = None, []
    for line in out.splitlines():
        if name is None:
            m = _XR_HEAD.match(line)
            if m and _panel(m.group(1)):
                name = m.group(1)
            continue
        if not line[:1].isspace():
            break
        m = _XR_MODE.match(line)
        if m:
            rows.append((m.group(1), _XR_RATE.findall(m.group(2))))
    if name is None:
        return None
    size = current = None
    for res, found in rows:
        for rate, star in found:
            if star:
                size, current = res, rate
    if size is None:
        return None  # connected but switched off
    rates = {round(float(current)): current}
    for res, found in rows:
        if res == size:
            for rate, _ in found:
                rates.setdefault(round(float(rate)), rate)
    return {"name": name, "current": round(float(current)), "rates": rates}, {"size": size}


def _apply_xrandr(info, best, extra) -> bool:
    # only the panel is named: other screens stay as they are
    return _run(["xrandr", "--output", info["name"], "--mode", extra["size"], "--rate", info["rates"][best]],
                WRITE_TIMEOUT) is not None


# ---------------------------------------------------------------- the public API

_BACKENDS = {
    "kscreen": ("kscreen-doctor", _read_kscreen, _apply_kscreen),
    "gdctl": ("gdctl", _read_gdctl, _apply_gdctl),
    "hyprctl": ("hyprctl", _read_hyprctl, _apply_hyprctl),
    "wlr-randr": ("wlr-randr", _read_wlr, _apply_wlr),
    "xrandr": ("xrandr", _read_xrandr, _apply_xrandr),
}


def _detect():
    """(info, extra) from the first backend that answers in this session, or (None, None)."""
    for backend in _order():
        tool, read, _ = _BACKENDS[backend]
        if not shutil.which(tool):
            continue
        try:
            found = read()
            if found and not all(_safe(str(h)) for h in found[0]["rates"].values()):
                found = None
        except (AttributeError, KeyError, TypeError, ValueError, IndexError):
            found = None  # an unexpected shape from one tool: the next one may still answer
        if not found:
            continue
        info, extra = found
        info["backend"] = backend
        return info, extra
    return None, None


def internal() -> dict | None:
    """{'name', 'current': Hz, 'rates': {Hz: handle}, 'backend'}: the rates at the current resolution.
    A handle means something only to its own backend. None without an internal panel or a supported
    display tool, and also when the tool's output has an unexpected shape."""
    return _detect()[0]


def set_rate(hz: int) -> bool:
    info, extra = _detect()
    if not info or not info["rates"]:
        return False
    best = min(info["rates"], key=lambda r: abs(r - hz))
    if best == info["current"]:
        return True
    try:
        return bool(_BACKENDS[info["backend"]][2](info, best, extra))
    except (KeyError, TypeError, ValueError):
        return False
