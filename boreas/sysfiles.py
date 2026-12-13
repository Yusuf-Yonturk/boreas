"""System files status: whether the files Boreas installed are in place, and the service with them.

Runs in the window as the user: stat and read on world readable paths, and `systemctl is-enabled` /
`is-active`, which need no privileges. It changes nothing.

Paths follow the install: install.sh rewrites the /usr/lib/boreas and /usr/bin/boreas paths in the code
for an install under another prefix, so update.HELPER and setup.SETUP name the folders of this copy.
`root` puts every path under a folder (the tests).
"""

from __future__ import annotations

import os
import subprocess

from . import __version__, setup, update

OK, MISSING, DIFFERS, WARNING, INFO = "ok", "missing", "differs", "warning", "info"
COMMANDS = ("boreas", "boreasd", "boreasctl", "boreas-setup")
OTHERS = ("asusd.service", "supergfxd.service", "power-profiles-daemon.service")
LEFTOVERS = ("/etc/boreas/preserved-gpu-engines", "/etc/boreas/boreas-gpu-engine")


def _row(rid: str, label: str, path: str, state: str, detail: str = "") -> dict:
    return {"id": rid, "label": label, "path": path, "state": state, "detail": detail}


def _systemctl(verb: str, unit: str) -> str:
    try:
        r = subprocess.run(["systemctl", verb, unit], capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout.strip()


def paths() -> dict:
    lib = os.path.dirname(update.HELPER)
    bin_dir = os.path.dirname(setup.SETUP)
    prefix = os.path.dirname(bin_dir)
    usr = prefix == "/usr"
    return {
        "prefix": prefix, "lib": lib, "bin": bin_dir,
        "unit": "/usr/lib/systemd/system/boreasd.service" if usr else "/etc/systemd/system/boreasd.service",
        "sleep": "/usr/lib/systemd/system-sleep/boreas" if usr else "/etc/systemd/system/boreas-resume.service",
        "desktop": f"{prefix}/share/applications/boreas.desktop",
        "icon": f"{prefix}/share/icons/hicolor/scalable/apps/boreas.svg",
    }


def installed_version(root: str = "") -> str | None:
    try:
        with open(root + os.path.join(paths()["lib"], "boreas", "__init__.py"), encoding="utf-8") as f:
            return update.parse_version(f.read())
    except OSError:
        return None


def check(status: dict | None = None, root: str = "") -> list[dict]:
    """One row per part: state ok, missing, differs, warning or info. label and detail are English
    texts the window translates (a detail can also be a path)."""
    pa = paths()
    rows = []

    def there(path):
        return os.path.exists(root + path)

    # (1) the program files
    lib = pa["lib"] + "/boreas"
    version = installed_version(root)
    if version is None:
        rows.append(_row("program", "Program files", lib, MISSING, "Missing"))
    elif update.version_key(version) != update.version_key(__version__):
        rows.append(_row("program", "Program files", lib, DIFFERS, "Different version"))
    elif not update._root_tree(root + lib):
        rows.append(_row("program", "Program files", lib, WARNING, "Files can be changed by a normal user"))
    else:
        rows.append(_row("program", "Program files", lib, OK, version))

    # (2) the update helper
    helper = update.HELPER
    if not there(helper):
        rows.append(_row("helper", "Update helper", helper, MISSING, "Missing"))
    elif not update._root_only(root + helper):
        rows.append(_row("helper", "Update helper", helper, WARNING, "Files can be changed by a normal user"))
    else:
        rows.append(_row("helper", "Update helper", helper, OK))

    # (3) the commands
    missing = [c for c in COMMANDS if not os.access(root + f"{pa['bin']}/{c}", os.X_OK)]
    rows.append(_row("commands", "Commands", pa["bin"], MISSING if missing else OK, ", ".join(missing)))

    # (4) the service
    unit = pa["unit"]
    if not there(unit):
        rows.append(_row("service", "Service", unit, MISSING, "Missing"))
    else:
        enabled, active = _systemctl("is-enabled", "boreasd.service"), _systemctl("is-active", "boreasd.service")
        ok = enabled == "enabled" and active == "active"
        rows.append(_row("service", "Service", unit, OK if ok else WARNING,
                         f"{enabled or '?'}, {active or '?'}"))

    # (5) the running service's version
    if status is None:
        rows.append(_row("running", "Running service version", "", WARNING, "The service is not reachable"))
    else:
        running = status.get("version")
        if version is not None and (running is None or update.version_key(running) != update.version_key(version)):
            rows.append(_row("running", "Running service version", running or "?", DIFFERS,
                             "Restart the service to use the new version"))
        else:
            rows.append(_row("running", "Running service version", running or "?", OK, running or ""))

    # (6) the sleep hook
    sleep = pa["sleep"]
    if not there(sleep):
        rows.append(_row("sleep", "Sleep hook", sleep, MISSING, "Missing"))
    else:
        rows.append(_row("sleep", "Sleep hook", sleep, OK))

    # (7) the menu entry and the icon
    lost = [p for p in (pa["desktop"], pa["icon"]) if not there(p)]
    rows.append(_row("desktop", "Desktop entry and icon", ", ".join(lost) or pa["desktop"],
                     MISSING if lost else OK, "Missing" if lost else ""))

    # (8) the settings file
    cfg = "/etc/boreas/config.json"
    notice = (status or {}).get("notice") or ""
    unreadable = "Settings file unreadable" in notice  # the service's load_error notice
    if there(cfg) and not os.access(root + cfg, os.R_OK):
        state = OK  # root's file, 0600: the window cannot read it and does not need to
    else:
        state = OK if there(cfg) else INFO
    rows.append(_row("config", "Settings file", cfg, WARNING if unreadable else state,
                     notice if unreadable else ""))

    # (9) the hand-over to Boreas
    try:
        needed = setup.needed()
    except Exception:
        needed = False
    running_others = [u for u in OTHERS if _systemctl("is-active", u) == "active"]
    if needed:
        rows.append(_row("handover", "Hand-over of the laptop controls", setup.SETUP, WARNING, "Enable Boreas"))
    elif running_others:
        rows.append(_row("handover", "Hand-over of the laptop controls", "", WARNING, ", ".join(running_others)))
    else:
        rows.append(_row("handover", "Hand-over of the laptop controls", "", OK))
    try:
        with open(root + setup.MASKED, encoding="utf-8") as f:
            masked = [" ".join(line.split()) for line in f if line.strip()]
    except OSError:
        masked = []
    if masked:
        rows.append(_row("masked", "Hand-over of the laptop controls", setup.MASKED, INFO, "; ".join(masked)))

    # (10) the CPU temperature module, where it was chosen
    if there("/etc/boreas/smu") or there("/sys/module/boreas_smu"):
        loaded = there("/sys/module/boreas_smu")
        conf = there("/etc/modules-load.d/boreas-smu.conf")
        # a module that is not loaded, or not loaded again at the next boot
        missing = [p for p, there_ in (("/sys/module/boreas_smu", loaded),
                                      ("/etc/modules-load.d/boreas-smu.conf", conf)) if not there_]
        rows.append(_row("smu", "CPU temperature module", ", ".join(missing) or "/sys/module/boreas_smu",
                         WARNING if missing else OK, "Missing" if missing else ""))

    # (11) what older versions left
    for path in LEFTOVERS:
        if there(path) or os.path.islink(root + path):
            rows.append(_row("leftover", "Leftovers", path, INFO, "Not used any more, can be removed"))

    # (12) how it was installed
    owner = update.packaged()
    rows.append(_row("kind", "Installed by a package: {owner}" if owner else "Installed with install.sh",
                     owner or "", INFO))
    return rows


def problems(rows: list[dict]) -> list[dict]:
    return [r for r in rows if r["state"] in (MISSING, DIFFERS, WARNING)]
