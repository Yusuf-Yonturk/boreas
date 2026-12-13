"""Run a program on the dGPU: `boreasctl dgpu <program> [args]` or `boreas --dgpu <program> [args]`.

A user process: no root and no service command. With the cardwire backend the program is started
through `cardwire launch --gpu <discrete id>` (cardwire then allows it in Smart mode); otherwise the
standard PRIME render offload variables are set and the program replaces this process.
"""

from __future__ import annotations

import glob
import os
import re
import shutil
import subprocess
import sys

from . import hw

USAGE = "usage: boreasctl dgpu [--] <program> [args...]   (or: boreas --dgpu <program> [args...])"
NVIDIA_ENV = {"__NV_PRIME_RENDER_OFFLOAD": "1", "__GLX_VENDOR_LIBRARY_NAME": "nvidia",
              "__VK_LAYER_NV_optimus": "NVIDIA_only"}
VENDORS = {"0x10de": "nvidia", "0x1002": "amd", "0x8086": "intel"}


def normalize_vendor(vendor) -> str | None:
    """"0x10de" (PCI id, sysfs) and "nvidia" (cardwire status) mean the same vendor."""
    if not isinstance(vendor, str):
        return None
    vendor = vendor.strip().lower()
    return VENDORS.get(vendor, vendor or None)


def build_env(environ, vendor) -> dict:
    env = dict(environ)
    if normalize_vendor(vendor) == "nvidia":
        env.update(NVIDIA_ENV)
        env.pop("__NV_PRIME_RENDER_OFFLOAD_PROVIDER", None)  # a stale provider would pick another GPU
        env.pop("DRI_PRIME", None)
    else:
        env["DRI_PRIME"] = "1"
    return env


def sysfs_dgpu() -> dict | None:
    """The built-in display device that is not the boot display: {"vendor", "pci"}. NVIDIA first; another
    vendor only when it says boot_vga 0 next to a second display device (the iGPU)."""
    displays = []
    for d in sorted(glob.glob(hw.p("/sys/bus/pci/devices/*"))):
        device = d[len(hw.ROOT):]
        if not (hw.read(device + "/class") or "").startswith("0x03"):
            continue
        vendor = hw.read(device + "/vendor")
        if vendor and hw.read(device + "/removable") != "removable":
            displays.append({"vendor": vendor, "pci": os.path.basename(device),
                             "boot_vga": hw.read(device + "/boot_vga")})
    nvidia = [x for x in displays if x["vendor"] == "0x10de" and x["boot_vga"] != "1"]
    others = [x for x in displays if x["vendor"] != "0x10de" and x["boot_vga"] == "0"]
    pick = nvidia[0] if nvidia else others[0] if len(displays) >= 2 and len(others) == 1 else None
    return {"vendor": pick["vendor"], "pci": pick["pci"]} if pick else None


def _status() -> dict | None:
    try:
        from .client import call
        return call("status", timeout=3).get("gpu")
    except Exception:  # noqa: BLE001 - the service is optional here: fall back to sysfs
        return None


def _eco(g: dict | None) -> bool:
    if g is not None:
        return g.get("mode") == "eco"
    eco = hw.get_attr("dgpu_disable")
    return eco is not None and eco.current == 1


def cardwire_gpu_id(pci: str | None) -> str | None:
    """The id `cardwire list` gives the dGPU: the row with its PCI address, else the DISCRETE (*) row."""
    try:
        out = subprocess.run(["cardwire", "list"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    lines = out.splitlines()
    header = next((line for line in lines if line.split()[:1] == ["ID"]), None)
    rows = [line for line in lines if line.split()[:1] and line.split()[0].isdigit()]
    if pci:
        for line in rows:
            if pci.lower() in line.lower().split():
                return line.split()[0]
    if header and "DISCRETE" in header.split():
        # columns are two or more spaces apart ("( )" and the GPU name hold single spaces)
        col = header.split().index("DISCRETE")
        for line in rows:
            fields = re.split(r"\s{2,}", line.strip())
            if len(fields) > col and fields[col] == "(*)":
                return fields[0]
    return None


def run(argv: list[str]) -> int:
    program = list(argv)
    if program[:1] == ["--"]:
        program = program[1:]
    if not program or program[0].startswith("-"):
        print(USAGE, file=sys.stderr)
        return 2
    g = _status()
    if _eco(g):
        print("error: the dGPU is off (Eco); choose Standard first", file=sys.stderr)
        return 1
    engine = (g or {}).get("engine") or {}
    device = engine.get("device") or {}
    vendor = device.get("vendor")
    pci = device.get("pci")
    if not vendor:
        found = sysfs_dgpu()
        if found is None:
            print("error: no dGPU found", file=sys.stderr)
            return 1
        vendor, pci = found["vendor"], pci or found["pci"]
    env = build_env(os.environ, vendor)
    try:
        if (g or {}).get("backend") == "cardwire" and shutil.which("cardwire"):
            gpu_id = cardwire_gpu_id(pci)
            os.execvpe("cardwire", ["cardwire", "launch", *(["--gpu", gpu_id] if gpu_id else []), *program], env)
        os.execvpe(program[0], program, env)
    except OSError as e:
        print(f"boreasctl dgpu: cannot run {program[0]}: {e.strerror or e}", file=sys.stderr)
        return 127
    return 0  # not reached: exec replaces this process
