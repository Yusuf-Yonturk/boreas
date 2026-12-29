"""Live sensor samples for the monitor window and ``boreasctl monitor`` (stdlib only, runs in the root service).

One ``Sampler`` lives in the service. Every reading goes through hw.read / hw.p, so the fake sysfs root of the
tests covers /proc and /sys/class/powercap too. Values that need two readings (CPU package power, CPU load) are
taken against the previous sample; a gap longer than MAX_GAP_S gives None instead of an average over minutes.
A sample is reused for CACHE_S, so several clients asking at once cannot produce tiny time steps; this also
limits how often the socket can make the service read the sensors.

The dGPU is never woken: the service decides the GPU state from sysfs and the last GPU state it saw, and
nvidia-smi only runs when the state is "ok" (see Daemon.monitor_gpu_state).
"""

from __future__ import annotations

import contextlib
import glob
import math
import os
import re
import subprocess
import threading
import time

from . import hw

CACHE_S = 0.5        # a second request inside this time gets the same sample
MAX_GAP_S = 5.0      # a delta over a longer gap is not a live value
SETTLE_S = 0.5       # one-shot clients (boreasctl): the time between the two readings
GPU_EVERY_S = 2.0    # at most one nvidia-smi call per this time
GPU_STALE_S = 5.0    # the first nvidia-smi sample after a longer pause is thrown away
GPU_RETRY_S = 1.0    # after a thrown away sample, ask again this soon
NVSMI_TIMEOUT = 3
GPU_WAIT_S = 1.0     # a request waits this long for nvidia-smi, then answers without it
NVSMI_STUCK_S = 2 * NVSMI_TIMEOUT + 1  # still running after both timeouts: it cannot be killed, nobody waits for it

POWERCAP = "/sys/class/powercap"
PROC_STAT = "/proc/stat"
PROC_MEMINFO = "/proc/meminfo"
CPU_DIR = "/sys/devices/system/cpu"

# power.draw can hold a bogus first reading (588 W seen on an idle RTX 4060 Laptop): only the
# averaged and the instant fields are asked for, with power.draw only on drivers without them.
NVSMI_FIELDS = ("power.draw.average", "power.draw.instant", "power.max_limit", "utilization.gpu",
                "memory.used", "memory.total", "clocks.sm", "temperature.gpu", "pstate")
NVSMI_LEGACY = ("power.draw", "power.max_limit", "utilization.gpu",
                "memory.used", "memory.total", "clocks.sm", "temperature.gpu", "pstate")

GPU_STATES = ("ok", "asleep", "off", "battery", "missing", "error", "skipped", "unknown")
GPU_KEYS = ("load", "mem_used_mb", "mem_total_mb", "clock_mhz", "pstate")


def _num(text) -> float | None:
    """A number from sysfs or nvidia-smi; N/A, [N/A], Not Supported and junk are None."""
    try:
        v = float(str(text).strip())
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


# ---- host readings ------------------------------------------------------------

def rapl_package() -> str | None:
    """The first powercap zone named package-N (Intel, and AMD through the same intel-rapl driver)."""
    for d in sorted(glob.glob(hw.p(POWERCAP + "/intel-rapl:*"))):
        base = os.path.basename(d)
        if base.count(":") != 1:
            continue  # a subzone (core, uncore, dram)
        path = d[len(hw.ROOT):]
        if (hw.read(path + "/name") or "").startswith("package"):
            return path
    return None


def cpu_jiffies() -> tuple[int, int] | None:
    """(busy, total) from the first line of /proc/stat. Only user..steal are summed: guest and
    guest_nice are already counted in user and nice."""
    text = hw.read(PROC_STAT)
    if not text:
        return None
    first = text.splitlines()[0].split()
    if not first or first[0] != "cpu":
        return None
    try:
        vals = [int(x) for x in first[1:9]]
    except ValueError:
        return None
    if len(vals) < 5:
        return None
    total = sum(vals)
    idle = vals[3] + vals[4]  # idle + iowait
    return total - idle, total


def meminfo() -> tuple[int | None, int | None]:
    """(total kB, available kB)."""
    text = hw.read(PROC_MEMINFO) or ""
    found = {}
    for line in text.splitlines():
        key, _sep, rest = line.partition(":")
        if key in ("MemTotal", "MemAvailable"):
            parts = rest.split()
            if parts and parts[0].isdigit():
                found[key] = int(parts[0])
    return found.get("MemTotal"), found.get("MemAvailable")


def cpu_clocks() -> dict[int, int]:
    """scaling_cur_freq in kHz by CPU number, over the cpuN directories (cpufreq and cpuidle are not CPUs)."""
    clocks = {}
    for d in glob.glob(hw.p(CPU_DIR + "/cpu[0-9]*")):
        number = os.path.basename(d)[3:]
        if not number.isdigit():
            continue
        v = hw.read_int(d[len(hw.ROOT):] + "/cpufreq/scaling_cur_freq")
        if v is not None and v > 0:
            clocks[int(number)] = v
    return clocks


def cpu_mhz(clocks: dict[int, int]) -> int | None:
    """The mean over every CPU."""
    return round(sum(clocks.values()) / len(clocks) / 1000) if clocks else None


def core_mhz(clocks: dict[int, int]) -> list[list[int]]:
    """[CPU number, MHz] of every physical core. The threads of one core share its clock, so a core is
    one entry: its lowest CPU number and its fastest thread (an idle thread can report a lower value)."""
    cores: dict = {}
    for cpu, khz in sorted(clocks.items()):
        topology = f"{CPU_DIR}/cpu{cpu}/topology/"
        core = hw.read_int(topology + "core_id")
        key = (hw.read_int(topology + "physical_package_id"), core) if core is not None else ("cpu", cpu)
        first, top = cores.get(key, (cpu, 0))
        cores[key] = (first, max(top, khz))
    return [[cpu, round(khz / 1000)] for cpu, khz in sorted(cores.values())]


def amdgpu_hwmon() -> str | None:
    """The iGPU's amdgpu hwmon. A hwmon whose PCI device is not runtime-active is skipped, so a
    sleeping Radeon dGPU is never read (a read can wake it on some kernels). The boot VGA device
    (the iGPU on a hybrid laptop) comes first."""
    found = []
    for d in sorted(glob.glob(hw.p("/sys/class/hwmon/hwmon*"))):
        path = d[len(hw.ROOT):]
        if hw.read(path + "/name") != "amdgpu":
            continue
        rs = hw.read(path + "/device/power/runtime_status")
        if rs is not None and rs != "active":
            continue
        found.append((hw.read(path + "/device/boot_vga") != "1", path))
    return min(found)[1] if found else None


def cpu_temp() -> int | None:
    """The CPU part of hw.temps() (k10temp, then coretemp), without its amdgpu read."""
    for name in ("k10temp", "coretemp"):
        d = hw.hwmon_by_name(name)
        v = hw.read_int(d + "/temp1_input") if d else None
        if v is not None:
            return v // 1000
    return None


def ccd_temps() -> list[list[int]]:
    """[number, °C] of every CPU die k10temp names (Tccd1, Tccd2); empty on CPUs without them."""
    d = hw.hwmon_by_name("k10temp")
    found = []
    for path in glob.glob(hw.p(d + "/temp*_label")) if d else ():
        path = path[len(hw.ROOT):]
        label = hw.read(path) or ""
        v = hw.read_int(path.removesuffix("label") + "input")
        if label.startswith("Tccd") and label[4:].isdigit() and v is not None:
            found.append([int(label[4:]), v // 1000])
    return sorted(found)


def battery_watts() -> float | None:
    """Watts drawn from the battery, only while it discharges (hw.battery_info, then current x voltage)."""
    info = hw.battery_info()
    if not info or info.get("status") != "Discharging":
        return None
    if info.get("power_w"):
        return abs(info["power_w"])
    d = hw.battery_dir()
    cur, volt = hw.read_int(d + "/current_now"), hw.read_int(d + "/voltage_now")
    if cur and volt:
        return round(abs(cur) * volt / 1e12, 1)  # uA x uV
    return None


# ---- nvidia-smi -----------------------------------------------------------------

def gpu_block(state: str, **values) -> dict:
    out = {"state": state, **{k: None for k in GPU_KEYS}, "temp": None, "power_w": None}
    out.update(values)
    return out


def parse_nvsmi(line: str, fields: tuple) -> dict | None:
    parts = [p.strip() for p in line.split(",")]
    if len(parts) != len(fields):
        return None
    raw = dict(zip(fields, parts))
    num = {k: _num(v) for k, v in raw.items()}
    power = num.get("power.draw.average")
    if power is None:
        power = num.get("power.draw.instant")
    if power is None:
        power = num.get("power.draw")
    cap = max(num.get("power.max_limit") or 0, 100) * 1.25
    if power is not None and not 0 <= power <= cap:
        power = None  # the 588 W reading: far above any limit this dGPU can draw
    load = num.get("utilization.gpu")
    pstate = raw.get("pstate", "")
    return {
        "power_w": round(power, 1) if power is not None else None,
        "load": load if load is not None and 0 <= load <= 100 else None,
        "mem_used_mb": num.get("memory.used"),
        "mem_total_mb": num.get("memory.total"),
        "clock_mhz": num.get("clocks.sm"),
        "temp": num.get("temperature.gpu"),
        "pstate": pstate if re.fullmatch(r"P\d{1,2}", pstate) else None,
    }


class SlowCall:
    """Runs one slow call at a time in its own thread; whoever asks meanwhile joins the running one.

    subprocess.run() waits without a limit for a killed process that hangs in the driver. Here only this
    thread waits then: no lock and no client slot is held, and no second process is started."""

    def __init__(self):
        self.lock = threading.Lock()
        self.done: threading.Event | None = None
        self.started = 0.0
        self.held = 0

    def run(self, fn, wait: float) -> bool:
        """Start fn unless a call is still running. True when the call finished within wait seconds.
        While held nothing is started or waited for."""
        with self.lock:
            if self.held:
                return False
            if self.done is None or self.done.is_set():
                done = threading.Event()

                def work():
                    try:
                        fn()
                    finally:
                        done.set()
                threading.Thread(target=work, name="boreas-nvidia-smi", daemon=True).start()
                self.done, self.started = done, time.monotonic()
            done = self.done
            left = self.started + NVSMI_STUCK_S - time.monotonic()
        return done.wait(max(0.0, min(wait, left)))

    @contextlib.contextmanager
    def hold(self):
        """No new call starts inside this block; one that already runs goes on (see join)."""
        with self.lock:
            self.held += 1
        try:
            yield
        finally:
            with self.lock:
                self.held -= 1

    def join(self, wait: float) -> None:
        """Wait for a running call to end; not for a stuck one."""
        with self.lock:
            done, left = self.done, self.started + NVSMI_STUCK_S - time.monotonic()
        if done is not None:
            done.wait(max(0.0, min(wait, left)))

    def stuck(self) -> bool:
        with self.lock:
            return (self.done is not None and not self.done.is_set()
                    and time.monotonic() - self.started >= NVSMI_STUCK_S)


class Sampler:
    def __init__(self, clock=time.monotonic, wall=time.time, sleep=time.sleep):
        self.clock, self.wall, self.sleep = clock, wall, sleep
        self.lock = threading.Lock()
        self.gpu_lock = threading.Lock()
        self._host: dict | None = None
        self._host_ts = float("-inf")
        self._prev: tuple | None = None   # (time, energy_uj, (busy, total))
        self._gpu: dict | None = None
        self._gpu_ts = float("-inf")
        self._last_smi = float("-inf")
        self._was_ok = False
        self._discard_next = False   # the next good reading follows an error: thrown away too
        self._discarded = False      # the cached block is a thrown away reading (no values)
        self.fields = NVSMI_FIELDS
        self.smi = SlowCall()

    # -- host side --

    def _counters(self) -> tuple:
        zone = rapl_package()
        energy = hw.read_int(zone + "/energy_uj") if zone else None
        span = hw.read_int(zone + "/max_energy_range_uj") if zone else None
        jiff = cpu_jiffies()
        return energy, span, jiff

    def settle(self, wait: bool = False) -> None:
        """For a one-shot client: if there is no recent previous reading, take one and wait a moment,
        so the sample after it carries real power and load numbers. wait=True always waits (a thrown
        away dGPU reading needs a second query)."""
        with self.lock:
            fresh = self._prev is not None and 0 <= self.clock() - self._prev[0] <= MAX_GAP_S
            if not fresh:
                energy, _span, jiff = self._counters()
                self._prev = (self.clock(), energy, jiff)
        if not fresh or wait:
            self.sleep(SETTLE_S)

    def host(self) -> dict:
        with self.lock:
            now = self.clock()
            if self._host is not None and 0 <= now - self._host_ts < CACHE_S:
                return dict(self._host)
            energy, span, jiff = self._counters()
            cpu_w = cpu_load = None
            prev = self._prev
            if prev is not None:
                dt = now - prev[0]
                if 0 < dt <= MAX_GAP_S:
                    if energy is not None and prev[1] is not None:
                        delta = energy - prev[1]
                        if delta < 0 and span:
                            delta += span  # the counter wrapped once (the gap is too short for more)
                        if delta >= 0:
                            cpu_w = round(delta / 1e6 / dt, 1)
                    if jiff and prev[2]:
                        busy, total = jiff[0] - prev[2][0], jiff[1] - prev[2][1]
                        if total > 0 and 0 <= busy <= total:
                            cpu_load = round(busy * 100 / total, 1)
            self._prev = (now, energy, jiff)
            src = "rapl" if energy is not None else None
            amd = amdgpu_hwmon()
            if energy is None:
                # No readable RAPL: the APU's PPT figure. Not verified to be the package number,
                # so the window names it by its source.
                ppt = hw.read_int(amd + "/power1_input") if amd else None
                if ppt is not None:
                    cpu_w, src = round(ppt / 1e6, 1), "amdgpu"
            sclk = hw.read_int(amd + "/freq1_input") if amd else None
            total_kb, avail_kb = meminfo()
            clocks = cpu_clocks()
            igpu_t = hw.read_int(amd + "/temp1_input") if amd else None
            sample = {
                "t": self.wall(),
                "cpu_temp": cpu_temp(),
                "ccd_temps": ccd_temps(),
                # the same hwmon as the PPT and clock figures: a sleeping Radeon dGPU is never read
                "igpu_temp": igpu_t // 1000 if igpu_t is not None else None,
                "fans": hw.fan_rpms(),
                "cpu_w": cpu_w,
                "cpu_w_src": src,
                "battery_w": battery_watts(),
                "ram_used_kb": total_kb - avail_kb if total_kb is not None and avail_kb is not None else None,
                "ram_total_kb": total_kb,
                "cpu_load": cpu_load,
                "cpu_mhz": cpu_mhz(clocks),
                "core_mhz": core_mhz(clocks),
                "igpu_mhz": round(sclk / 1e6) if sclk else None,
            }
            self._host, self._host_ts = sample, now
            return dict(sample)

    # -- dGPU side --

    def _query(self) -> tuple[str, str, int]:
        r = subprocess.run(["nvidia-smi", "--query-gpu=" + ",".join(self.fields),
                            "--format=csv,noheader,nounits"],
                           capture_output=True, text=True, timeout=NVSMI_TIMEOUT)
        return r.stdout or "", r.stderr or "", r.returncode

    def gpu(self, state: str, retry: bool = False, wait: float = GPU_WAIT_S) -> dict:
        """The dGPU block for a state the service decided. nvidia-smi runs only in "ok", outside this thread:
        a slow one never holds back the other readings of the sample.
        retry=True: a cached thrown away reading does not wait for GPU_RETRY_S (one-shot clients)."""
        with self.gpu_lock:
            if state != "ok":
                self._was_ok = False
                return gpu_block(state if state in GPU_STATES else "unknown")
            if (self._gpu is not None and self._was_ok and 0 <= self.clock() - self._gpu_ts < GPU_EVERY_S
                    and not (retry and self._discarded)):
                return dict(self._gpu)
        done = self.smi.run(self._refresh, wait)
        with self.gpu_lock:
            # not after a pause while it ran: that query began before the dGPU slept, the next one starts fresh
            if self._was_ok and self._gpu is not None and (done or 0 <= self.clock() - self._last_smi < GPU_STALE_S):
                return dict(self._gpu)
        return gpu_block("error" if self.smi.stuck() else "ok")

    def _refresh(self) -> None:
        """One nvidia-smi reading into the cache (runs in the SlowCall thread, one at a time)."""
        with self.gpu_lock:
            now = self.clock()
            stale = not self._was_ok or self._discard_next or now - self._last_smi > GPU_STALE_S
            if stale:
                self._gpu = None  # too old to be shown while this query runs
            self._was_ok = True
        try:
            out, err, rc = self._query()
            if rc != 0 and self.fields is NVSMI_FIELDS and "not a valid field" in (out + err).lower():
                self.fields = NVSMI_LEGACY  # an older driver: remembered for this service run
                out, err, rc = self._query()
            lines = out.strip().splitlines()
            values = parse_nvsmi(lines[0], self.fields) if rc == 0 and lines else None
        except (OSError, subprocess.SubprocessError, ValueError):
            values = None
        with self.gpu_lock:
            self._last_smi = self.clock()
            self._discarded = False
            if values is None:
                # from now, not from the start: a query that timed out is not asked again at once
                self._gpu, self._gpu_ts = gpu_block("error"), self._last_smi
                self._discard_next = True  # errors come at transitions (wake, driver load)
                return
            self._discard_next = False
            if stale:
                # The first reading after a wake, a pause or an error can be left over from long ago.
                self._gpu, self._gpu_ts = gpu_block("ok"), now - GPU_EVERY_S + GPU_RETRY_S
                self._discarded = True
                return
            self._gpu, self._gpu_ts = gpu_block("ok", **values), now

    @staticmethod
    def _empty(block: dict) -> bool:
        return block["state"] == "ok" and all(v is None for k, v in block.items() if k != "state")

    def sample(self, gpu_state: str, fresh: bool = False) -> dict:
        retry = False
        if fresh:
            if gpu_state == "ok":
                # a one-shot client: the first nvidia-smi reading may be thrown away, so it is taken
                # before the wait and asked again after it
                retry = self._empty(self.gpu(gpu_state, wait=NVSMI_STUCK_S))
            self.settle(wait=retry)
        out = self.host()
        block = self.gpu(gpu_state, retry=retry, wait=NVSMI_STUCK_S if fresh else GPU_WAIT_S)
        if retry and self._empty(block):
            # it had joined a query from before a pause: only now was its own first reading thrown away
            self.sleep(SETTLE_S)
            block = self.gpu(gpu_state, retry=True, wait=NVSMI_STUCK_S)
        out["gpu_temp"] = block.pop("temp")
        out["gpu_w"] = block.pop("power_w")
        out["gpu"] = block
        return out
