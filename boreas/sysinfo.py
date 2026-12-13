"""System information: what the laptop, the system and Boreas are, read from world readable files.

Runs in the window and in boreasctl as the user (no root, no service command). Everything goes through
hw.read(), so BOREAS_SYSFS_ROOT fake trees work for /sys, /proc, /etc and /usr alike.

Never read here: serial numbers, UUIDs, /etc/machine-id, the host name, MAC or IP addresses.
Never run lspci, nvidia-smi or rocm-smi, and never read a PCI device's config space: they can wake a
runtime-suspended dGPU, which is what Eco and Optimized keep off. The vendor and device ids under
/sys/class/drm are cached by the kernel and read without touching the device.
"""

from __future__ import annotations

import getpass
import glob
import ipaddress
import os
import re
import socket

from . import __version__, hw, update

# English labels; the window translates them, the copied text keeps them in English
SECTIONS = (("system", "System"), ("cpu", "Processor"), ("memory", "Memory"), ("graphics", "Graphics"),
            ("storage", "Storage"), ("network", "Network"), ("audio", "Audio"), ("battery", "Battery"),
            ("boreas", "Boreas"))
LABELS = ("Model", "Board", "Manufacturer", "BIOS", "Kernel", "Distribution", "Desktop", "Session",
          "Cores", "Threads", "Frequency", "Governor", "Total", "Used", "Available", "Swap", "Driver",
          "Power", "Charge", "Charge limit", "Health", "Voltage", "Technology", "Boreas version",
          "Service version", "Installed as", "Mode", "Graphics card", "Keyboard lighting",
          "CPU temperature module")
PCI_IDS = ("/usr/share/hwdata/pci.ids", "/usr/share/misc/pci.ids")
DMI = "/sys/class/dmi/id"
# block devices that are not disks
SKIP_BLOCK = ("loop", "ram", "zram", "dm-", "sr", "md", "nbd")

_pci_names: dict | None = None


def _txt(value) -> str:
    return " ".join(str(value).split())


def _add(rows: list, label: str, value) -> None:
    if value is None:
        return
    value = _txt(value)
    if value:
        rows.append((label, value))


def _gib(kib: int) -> str:
    return f"{kib / 1024 / 1024:.1f} GiB"


# ---- pci.ids ------------------------------------------------------------------

def parse_pci_ids(text: str) -> dict:
    """{('10de', '28e0'): 'NVIDIA Corporation AD107M ...', ('10de', None): 'NVIDIA Corporation'}"""
    out: dict = {}
    vendor = None
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        if line.startswith("C "):  # the device classes follow: no more vendors
            break
        if not line.startswith("\t"):
            m = re.match(r"([0-9a-fA-F]{4})\s+(.+)", line)
            vendor = m.group(1).lower() if m else None
            if vendor:
                out[(vendor, None)] = m.group(2).strip()
        elif vendor and not line.startswith("\t\t"):
            m = re.match(r"\t([0-9a-fA-F]{4})\s+(.+)", line)
            if m:
                out[(vendor, m.group(1).lower())] = m.group(2).strip()
    return out


def _pci_table() -> dict:
    global _pci_names
    if _pci_names is None:
        _pci_names = {}
        for path in PCI_IDS:
            try:
                with open(hw.p(path), encoding="utf-8", errors="replace") as f:
                    _pci_names = parse_pci_ids(f.read())
                break
            except OSError:
                continue
    return _pci_names


def forget_pci_table() -> None:
    """Drops the cached table: the service calls it after a dump, so boreasd does not keep megabytes."""
    global _pci_names
    _pci_names = None


def _hex_id(value: str | None) -> str | None:
    """sysfs writes '0x10de'; pci.ids has '10de'."""
    if not value:
        return None
    value = value.strip().lower()
    value = value[2:] if value.startswith("0x") else value
    return value if re.fullmatch(r"[0-9a-f]{4}", value) else None


def pci_name(vendor: str | None, device: str | None, table: dict | None = None) -> str | None:
    vendor, device = _hex_id(vendor), _hex_id(device)
    if not vendor or not device:
        return None
    names = _pci_table() if table is None else table
    dev = names.get((vendor, device))
    ven = names.get((vendor, None))
    if dev:
        return f"{ven} {dev}" if ven else dev
    return f"{vendor}:{device}"


def _driver(path: str) -> str | None:
    try:
        return os.path.basename(os.readlink(hw.p(path)))
    except OSError:
        return None


# ---- sections -----------------------------------------------------------------

def _os_release() -> str | None:
    for path in ("/etc/os-release", "/usr/lib/os-release"):
        text = hw.read(path)
        if not text:
            continue
        fields = {}
        for line in text.splitlines():
            key, sep, value = line.partition("=")
            if sep:
                fields[key.strip()] = value.strip().strip("\"'")
        return fields.get("PRETTY_NAME") or fields.get("NAME")
    return None


def _system(status) -> list:
    rows: list = []
    product, board = hw.model(), hw.read(DMI + "/board_name")
    _add(rows, "Model", product)
    if board and board not in (product or ""):
        _add(rows, "Board", board)
    _add(rows, "Manufacturer", hw.read(DMI + "/sys_vendor"))
    bios, date = hw.read(DMI + "/bios_version"), hw.read(DMI + "/bios_date")
    if bios:
        _add(rows, "BIOS", f"{bios} ({date})" if date else bios)
    _add(rows, "Kernel", hw.read("/proc/sys/kernel/osrelease"))
    _add(rows, "Distribution", _os_release())
    _add(rows, "Desktop", os.environ.get("XDG_CURRENT_DESKTOP"))
    _add(rows, "Session", os.environ.get("XDG_SESSION_TYPE"))
    return rows


def _cpu(status) -> list:
    rows: list = []
    text = hw.read("/proc/cpuinfo") or ""
    model, threads, cores, fallback_cores = None, 0, set(), None
    phys = core = None
    for line in text.splitlines() + [""]:
        key, sep, value = line.partition(":")
        key, value = key.strip(), value.strip()
        if not line.strip():
            if core is not None:
                cores.add((phys, core))
            phys = core = None
            continue
        if key == "processor":
            threads += 1
        elif key == "model name" and model is None:
            model = value
        elif key == "physical id":
            phys = value
        elif key == "core id":
            core = value
        elif key == "cpu cores" and fallback_cores is None:
            fallback_cores = value
    _add(rows, "Model", model)
    _add(rows, "Cores", len(cores) if cores else fallback_cores)
    _add(rows, "Threads", threads or None)
    freq = "/sys/devices/system/cpu/cpu0/cpufreq"
    lo, hi = hw.read_int(freq + "/cpuinfo_min_freq"), hw.read_int(freq + "/cpuinfo_max_freq")
    if hi:
        _add(rows, "Frequency", f"{lo / 1e6:.2f}-{hi / 1e6:.2f} GHz" if lo else f"{hi / 1e6:.2f} GHz")
    policy = (status or {}).get("cpu_policy") or {}
    governor = policy.get("governor") if status else hw.read(freq + "/scaling_governor")
    epp = policy.get("epp") if status else hw.read(freq + "/energy_performance_preference")
    if governor:
        _add(rows, "Governor", f"{governor} ({epp})" if epp else governor)
    return rows


def _memory(status) -> list:
    rows: list = []
    info = {}
    for line in (hw.read("/proc/meminfo") or "").splitlines():
        m = re.match(r"(\w+):\s+(\d+)", line)
        if m:
            info[m.group(1)] = int(m.group(2))
    total, avail = info.get("MemTotal"), info.get("MemAvailable")
    if total:
        _add(rows, "Total", _gib(total))
        if avail is not None:
            _add(rows, "Used", _gib(total - avail))
            _add(rows, "Available", _gib(avail))
    swap = info.get("SwapTotal")
    if swap:
        free = info.get("SwapFree", swap)
        _add(rows, "Swap", f"{_gib(swap - free)} / {_gib(swap)}")
    return rows


def _graphics(status) -> list:
    rows: list = []
    seen = set()
    for card in sorted(glob.glob(hw.p("/sys/class/drm/card*"))):
        name = os.path.basename(card)
        if not re.fullmatch(r"card\d+", name):  # card1-eDP-1 and the like are connectors
            continue
        dev = f"/sys/class/drm/{name}/device"
        try:
            real = os.path.realpath(hw.p(dev))
        except OSError:
            continue
        if real in seen:
            continue
        seen.add(real)
        vendor, device = hw.read(dev + "/vendor"), hw.read(dev + "/device")
        label = pci_name(vendor, device)
        if not label:
            continue
        _add(rows, "Model", label)
        driver = _driver(dev + "/driver")
        if driver == "nvidia":
            version = hw.read("/sys/module/nvidia/version")
            driver = f"nvidia {version}" if version else driver
        _add(rows, "Driver", driver)
        _add(rows, "Power", hw.read(dev + "/power/runtime_status"))
    return rows


def _size(sectors: int) -> str:
    size = sectors * 512
    return f"{size / 1e12:.2f} TB" if size >= 1e12 else f"{size / 1e9:.0f} GB"


def _storage(status) -> list:
    rows: list = []
    for path in sorted(glob.glob(hw.p("/sys/block/*"))):
        name = os.path.basename(path)
        if name.startswith(SKIP_BLOCK):
            continue
        base = f"/sys/block/{name}"
        sectors = hw.read_int(base + "/size")
        if not sectors:
            continue
        model = hw.read(base + "/device/model")
        rotational = hw.read_int(base + "/queue/rotational")
        if name.startswith("nvme"):
            kind = "NVMe SSD"
        elif name.startswith("mmcblk"):
            kind = "SD/eMMC"
        else:
            kind = "HDD" if rotational else "SSD"
            if hw.read_int(base + "/removable"):
                kind += ", removable"
        parts = [p for p in (model, _size(sectors), kind) if p]
        _add(rows, name, " · ".join(parts))
    return rows


def _network(status) -> list:
    rows: list = []
    for path in sorted(glob.glob(hw.p("/sys/class/net/*"))):
        name = os.path.basename(path)
        base = f"/sys/class/net/{name}"
        # only real hardware: virtual interfaces (lo, bridges, VPNs, containers) have no device
        if not hw.exists(base + "/device"):
            continue
        wifi = hw.exists(base + "/wireless") or hw.exists(base + "/phy80211")
        parts = ["Wi-Fi" if wifi else "Ethernet", _driver(base + "/device/driver"), hw.read(base + "/operstate")]
        _add(rows, name, " · ".join(p for p in parts if p))
    return rows


def _audio(status) -> list:
    rows: list = []
    for line in (hw.read("/proc/asound/cards") or "").splitlines():
        m = re.match(r"\s*\d+\s+\[([^\]]+)\]:\s*(.+)", line)
        if m:
            _add(rows, m.group(1).strip(), m.group(2))
    return rows


def battery_dir() -> str | None:
    """The laptop's own battery: type Battery, not a device's (a wireless mouse is scope Device)."""
    for path in sorted(glob.glob(hw.p("/sys/class/power_supply/*"))):
        base = path[len(hw.ROOT):]
        if hw.read(base + "/type") != "Battery" or hw.read(base + "/scope") == "Device":
            continue
        return base
    return None


def _battery(status) -> list:
    rows: list = []
    d = battery_dir()
    if d is None:
        return rows
    info = (status or {}).get("battery") if status else hw.battery_info()
    info = info or {}
    capacity, state = info.get("capacity"), info.get("status")
    if capacity is not None:
        _add(rows, "Charge", f"{capacity}% ({state})" if state else f"{capacity}%")
    if info.get("limit"):
        _add(rows, "Charge limit", f"{info['limit']}%")
    health, full, design, cycles = (info.get(k) for k in ("health", "energy_full_wh", "energy_design_wh", "cycles"))
    detail = []
    if full is not None and design is not None:
        detail.append(f"{full:.1f} / {design:.1f} Wh")
    if cycles:
        detail.append(f"{cycles} cycles")
    if health is not None:
        _add(rows, "Health", f"{health}% ({', '.join(detail)})" if detail else f"{health}%")
    volt = hw.read_int(d + "/voltage_now")
    if volt:
        _add(rows, "Voltage", f"{volt / 1e6:.2f} V")
    _add(rows, "Manufacturer", hw.read(d + "/manufacturer"))
    _add(rows, "Model", hw.read(d + "/model_name"))
    _add(rows, "Technology", hw.read(d + "/technology"))
    return rows


def install_kind() -> str:
    owner = update.packaged()
    return f"package ({owner})" if owner else "install.sh"


def _boreas(status) -> list:
    rows: list = []
    _add(rows, "Boreas version", __version__)
    _add(rows, "Installed as", install_kind())
    if not status:
        return rows
    _add(rows, "Service version", status.get("version") or "unknown")
    mode = next((m.get("name") for m in status.get("modes", []) if m.get("id") == status.get("mode")), None)
    _add(rows, "Mode", mode)
    g = status.get("gpu") or {}
    if g.get("mode"):
        _add(rows, "Graphics card", f"{g['mode']} ({g.get('backend') or 'firmware'})")
    if status.get("aura_layout"):
        light = f"per-key ({status['aura_layout']})"
    elif status.get("aura_one_color"):
        light = "one color"
    else:
        light = "found" if status.get("aura_device") else "not found"
    _add(rows, "Keyboard lighting", light)
    _add(rows, "asus-armoury", f"{len(status.get('attrs') or {})} attributes" if status.get("attrs") else "not found")
    _add(rows, "CPU temperature module", "loaded" if hw.exists("/sys/module/boreas_smu") else "not loaded")
    return rows


COLLECTORS = {"system": _system, "cpu": _cpu, "memory": _memory, "graphics": _graphics, "storage": _storage,
              "network": _network, "audio": _audio, "battery": _battery, "boreas": _boreas}


def collect(status: dict | None = None) -> list[dict]:
    """[{'id', 'title', 'rows': [(label, value)]}] in SECTIONS order. A failing reader drops only its rows."""
    out = []
    for key, title in SECTIONS:
        try:
            rows = COLLECTORS[key](status)
        except Exception:  # one unreadable source must not hide the rest
            rows = []
        out.append({"id": key, "title": title, "rows": rows})
    return out


def to_text(sections: list[dict]) -> str:
    """Plain text in English, the same in every language: for issues and the clipboard."""
    lines = []
    for sec in sections:
        if not sec["rows"]:
            continue
        if lines:
            lines.append("")
        lines.append(f"== {sec['title']} ==")
        lines.extend(f"{label}: {value}" for label, value in sec["rows"])
    return "\n".join(lines) + "\n"


# ---- scrubbing ----------------------------------------------------------------

UUID_RX = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
MAC_RX = re.compile(r"(?<![0-9A-Fa-f:-])(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}(?![0-9A-Fa-f:-])")
# a network interface named after its MAC (enx00e04c680123, wlx7cdd90a1b2c3): udev's mac naming, also inside a
# kernel log line, so not anchored on a word boundary
MAC_NAME_RX = re.compile(r"((?:en|wl|ww|sl|ib)x)[0-9A-Fa-f]{12}(?![0-9A-Fa-f])")
IPV4_RX = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
# hex groups with colons; ipaddress decides: a PCI address (0000:01:00.0) or a time (19:44:34) is not one
# (not inside a word either: std::vector is C++, not an address)
IPV6_RX = re.compile(r"(?<![\w:.])(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}(?![\w:])")
SERIAL_RX = re.compile(r"(?i)\b(serial(?:[ _]?(?:number|no))?\s*[:=#]?\s*)[^\s,;)]+")
# names that are also ordinary words in a dump: replacing them would hide the dump, not a person
_COMMON = {"", "localhost", "linux", "boreas", "root", "user", "asus"}


def _ip4(m):
    try:
        ip = ipaddress.IPv4Address(m.group())
    except ValueError:
        return m.group()
    # a host never ends in .0 (that is a network or a version like 1.0.30.0): kept
    keep = ip.is_loopback or ip.is_unspecified or m.group().endswith(".0")
    return m.group() if keep else "<ip>"


def public_words() -> set:
    """Words of the distribution and model names: a host named "fedora" or "zephyrus" is no secret, and
    replacing it would cut those names out of the dump."""
    words = set()
    for text in (_os_release(), hw.read("/etc/os-release"), hw.model(), hw.read(DMI + "/product_family"),
                 hw.read(DMI + "/board_name")):
        words |= {w.lower() for w in re.findall(r"[\w-]+", text or "")}
    return words


def _ip6(m):
    text = m.group()
    if text.count(":") < 2 or ("::" not in text and text.count(":") != 7):
        return text
    try:
        ip = ipaddress.IPv6Address(text)
    except ValueError:
        return text
    return text if ip.is_loopback or ip.is_unspecified else "<ip>"


def scrub_ids(text: str, host: str | None = None, machine_id: str | None = None) -> str:
    """Machine identifiers out: host name, UUIDs, MAC and IP addresses, machine-id, serial numbers."""
    if host is None:
        host = socket.gethostname()
    if machine_id is None:
        machine_id = hw.read("/etc/machine-id")
    if machine_id and len(machine_id) >= 8:
        text = text.replace(machine_id, "<machine-id>")
    text = UUID_RX.sub("<uuid>", text)
    text = MAC_RX.sub("<mac>", text)
    text = MAC_NAME_RX.sub(r"\1<mac>", text)
    text = IPV6_RX.sub(_ip6, text)
    text = IPV4_RX.sub(_ip4, text)
    text = SERIAL_RX.sub(lambda m: m.group(1) + "<serial>", text)
    host = (host or "").split(".")[0]
    if len(host) >= 2 and host.lower() not in _COMMON and host.lower() not in public_words():
        text = re.sub(rf"(?<![\w-]){re.escape(host)}(?![\w-])", "<host>", text, flags=re.I)
    return text


def scrub(text: str, home: str | None = None, user: str | None = None, host: str | None = None) -> str:
    """The user's own names out, run by the window and boreasctl as that user: home folder, user name,
    host name (and the identifiers of scrub_ids)."""
    home = os.path.expanduser("~") if home is None else home
    if user is None:
        try:
            user = getpass.getuser()
        except (OSError, KeyError):
            user = ""
    text = scrub_ids(text, host=host)
    if home and home.rstrip("/") not in ("", "/root") and len(home) > 1:
        text = text.replace(home.rstrip("/"), "~")
    if user and len(user) >= 2 and user.lower() not in _COMMON:
        text = re.sub(rf"(?<![\w-]){re.escape(user)}(?![\w-])", "<user>", text)
    return text
