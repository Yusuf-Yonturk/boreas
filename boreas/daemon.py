"""boreasd: the single service running as root (replaces asusd + supergfxd).

The UI sends one JSON request per line over /run/boreas.sock.
The service stores the settings and applies them again at boot, after sleep, on a mode
change (including Fn+F5 and the KDE power profile) and when the charger is plugged in or out.
"""

from __future__ import annotations

import collections
import contextlib
import copy
import errno
import grp
import json
import math
import os
import socketserver
import signal
import subprocess
import sys
import threading
import time
import traceback

from . import __version__, aura, diagnostics, fans, fnlock, games, gpu, gpu_cardwire, gpu_holders, gpu_tune, hw, keylayout, keys, monitor, ryzen, thermal, tuning
from .keyactions import GUI_ACTIONS
from .syspolicy import SystemPolicy
from .config import (BUILTIN, FAN_LED_VALUES, KEY_ACTIONS, MAX_GAME_PROFILES, MAX_KBD_PROFILES, Config,
                     check_mode_fields, effective_power, normalize_game_match, sanitize_aura, valid_profile_name,
                     valid_reapply_seconds)
from .config import HYST_KEYS
from .config import kbd_power_table

SOCKET = os.environ.get("BOREAS_SOCKET", "/run/boreas.sock")
# CPUs Boreas took offline this boot: /run is emptied at every boot, so a service that was killed
# (no clean stop) still knows which offline CPUs are its own after systemd starts it again.
CPUS_OFFLINED = "/run/boreas-cpus-offlined"
# The group whose members may use the socket (the NixOS module sets it from services.boreas.socketGroup)
SOCKET_GROUP = os.environ.get("BOREAS_SOCKET_GROUP") or "wheel"
MAX_REQUEST = 64 * 1024  # bytes per request line; a fully populated mode update is under 1 KiB
MAX_CLIENTS = 16
REQUEST_TIMEOUT = 10  # seconds to finish a request once its first byte arrives
POLL_SECONDS = 1.0
GAME_POLL_SECONDS = 2.0
# seconds a connection may sit without sending a request
IDLE_TIMEOUT = 30
KEY_WAIT_MAX = 25.0
FN_LOCK_CACHE_SECONDS = 60.0  # status runs every 2 s; the HID descriptors are read at most once a minute
FN_LOCK_WRITE_DELAY = 0.2  # after Fn+Esc, let the firmware or hid-asus flip first, then write Boreas's state
KEY_EVENTS_KEPT = 16  # key events the tray app has not fetched yet; older ones are dropped
KEY_LABELS = {"rog": "ROG", "fan": "fan", "aura": "Aura"}
DEVICE_NAMES = ("camera", "touchpad", "touchscreen")
# the watcher missed this many seconds of temperature control: another thread steps in
THERMAL_STALL = 3 * POLL_SECONDS
ECO_RETRY_TICKS = 15
MONITOR_INIT_LOCK = threading.Lock()
GPU_TEMP_RECENT_S = 15.0  # status() shows the last dGPU temperature this long while nvidia-smi runs
MONITOR_GPU_STATE_S = 2  # the live monitor reuses the cardwire GPU state status() saw for at most this long
AURA_FOLLOW_STEP = 8  # a follow mode rewrites the keyboard color once a channel has moved this far
# Screen colors (aura_frame): at most one keyboard write this often. The firmware path of a TUF laptop is
# a WMI call per write, so it is written less often than an Aura USB keyboard.
AMBIENT_MIN_GAP = 0.08
AMBIENT_MIN_GAP_TUF = 0.25
AMBIENT_GAP_SLACK = 0.005  # a retry sent after exactly "retry" seconds is not refused for a rounding error
# High temperature log: 95 °C, or 5 °C above a lowered limit. Not every second:
# two lines per episode (start + end, with the peak) go to the journal, and one more when a
# lowered limit is not held for HOT_NOTICE_AFTER seconds: that one is also shown in the window.
HOT_TEMP = 95
HOT_NOTICE_AFTER = 60
HOT_OVER_LIMIT = 5
HOT_HYSTERESIS = 3
# A mode's own settings that are not power limits: written whether or not "Apply power limits" is on.
ALWAYS_ATTRS = ("nv_temp_target",)
GPU_TARGETS = (gpu.ECO, gpu.STANDARD, gpu.OPTIMIZED, gpu.ULTIMATE, gpu.SMART)
MIGRATION_NOTICE = ("The built-in eBPF GPU engine was removed. eBPF GPU switching now uses cardwire: "
                    "install cardwire and pick it as the GPU backend.")


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def game_scan_order(bindings: list[dict], effects: dict) -> list[dict]:
    """The order games.scan gets the bindings in: the first running one wins. A binding that changes
    something goes first, "Any game" after the specific ones, a binding that changes nothing last."""
    return sorted(bindings, key=lambda b: (effects[b["match"]] is None, b["match"] == games.ANY))


def wait_for_hardware(timeout: float = 20) -> bool:
    """asus_wmi / asus_armoury can be loaded late by udev (~5 s at boot); wait until they appear."""
    deadline = time.monotonic() + timeout
    while not (hw.exists(hw.PLATFORM_PROFILE) and hw.exists(hw.NB_WMI)):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.25)
    # armoury loads right after asus_wmi; older kernels may not have it at all
    deadline = min(deadline, time.monotonic() + 3)
    while not hw.exists(hw.ARMOURY) and time.monotonic() < deadline:
        time.sleep(0.25)
    return True


class Daemon(SystemPolicy):
    # Defaults for the runtime state added with game mode, the battery profile and the one-time
    # full charge, so a Daemon built without __init__ (as some tests do) still works.
    game_active = None
    game_override = None
    game_seen = None
    game_mode_id = None
    game_mode_overridden = False
    battery_override = None
    battery_kbd_ok = None  # a keyboard Boreas can color is there; None = not asked since the last re-evaluation
    full_once = False
    full_once_restore = None
    key_seq = 0
    key_events = None
    status_led_state = None  # the status LEDs as last read or written; read once after the opt-in
    status_led_probed = False
    # live monitor: built on first use (tests build a Daemon without __init__)
    monitor_sampler: monitor.Sampler | None = None
    tuning_warned: frozenset = frozenset()  # the offsets the core error notice was shown for
    ryzenadj_dismissed = 0  # the pid the user closed the notice for
    ryzenadj_seen = 0
    gpu_temp_lock = threading.Lock()  # the two fields below and the store of a finished query
    gpu_temp_epoch = 0        # +1 whenever the dGPU may not be queried: a query from before is not shown
    gpu_temp_paused = False   # the cached None means "not queried", not "the query failed"
    gpu_state_seen: tuple[float, dict | None] | None = None  # (monotonic, gpu.state()) from status()
    fan_hyst_supported = None  # fan response device answered; None = not probed since it was turned on
    fan_hyst_written = None    # (up, down) Boreas last wrote since the service started
    fan_hyst_notice = False    # the "not available" notice was shown for the last failed probe
    limits_checked_at = 0.0  # when the power limits and fan curves were last checked (reapply_seconds)
    limits_rewrites = 0      # values found changed by the firmware and written again since the start
    epp_fallback_logged = None  # the chosen EPP last reported as not offered by the CPU
    gpu_tuner = None  # GPU tuning (gpu_tune.Tuner); None in tests that build a Daemon without __init__
    gpu_crash_notice = ""  # set by the Tuner when the last run ended in a crash soon after a GPU write
    powerd_pending = False  # nvidia-powerd waits for the dGPU to wake up before it is restarted

    def __init__(self, config: Config | None = None):
        self.cfg = config or Config()
        migrated = self.cfg["gpu_backend"] == "ebpf"
        if migrated:
            self.cfg["gpu_backend"] = "cardwire" if gpu_cardwire.installed() else "firmware"
            if self.cfg["gpu_backend"] == "firmware" and self.cfg["gpu_target"] in (gpu.ECO, gpu.OPTIMIZED):
                self.cfg["gpu_target"] = gpu.STANDARD
            self.cfg.save()
        if os.environ.get("BOREAS_GPU_BACKEND") == "ebpf":
            log("BOREAS_GPU_BACKEND=ebpf is retired; using cardwire")
        gpu.gpu_engine.set_config_backend(self.cfg.data.get("gpu_backend"))
        self.lock = threading.RLock()
        # The temperature controller has its own lock, always taken after self.lock: a GPU switch
        # or a hung systemctl can hold self.lock for tens of seconds, and the CPU limit must not
        # go unattended that long (see cover_stalled_tick).
        self.cpu_lock = threading.RLock()
        self.watch_tick_at = time.monotonic()  # the watcher's last pass, not the controller's
        self.stopping = False
        self.key_condition = threading.Condition()
        self.open_counter = 0
        self.key_seq = 0  # key events for the tray app (actions that run in the user's session, notifications)
        self.key_events = collections.deque(maxlen=KEY_EVENTS_KEPT)
        self.key_last_press = {}
        self.fan_presses = []
        self.fn_lock_cache: tuple[float, bool] | None = None  # (when, available)
        self.key_listener = keys.Listener(self.key_pressed, self.poll_keys, log,
                                         self.next_key_deadline, on_device=self.key_device_found)
        self.last_profile = hw.get_profile()
        self.last_ac = hw.ac_online()
        # the mode for the power source could not be written at the last plug or unplug
        self.source_mode_pending = False
        self.custom_power = False
        self.eco_stuck = False  # the driver did not let go: retry only on request or at boot
        self.gpu_retry = None
        self.notice = ""
        self.thermal_notice_for = ""  # the controller error the current notice reports
        self.gpu_temp_cache: tuple[float, int | None] = (float("-inf"), None)
        self.gpu_temp_call = monitor.SlowCall()
        self.apply_errors: dict[str, str] = {}  # the parts of the running mode the hardware refused
        self.ticks = 0
        self.aura_shown: tuple[int, int, int] | None = None  # the color a follow mode last wrote
        self.aura_fan_shown: tuple[int, int, int] | None = None
        self.aura_follow_error = ""
        self.aura_probed: str | None = None  # None = not asked yet, "" = asked, no answer
        self.aura_direct = False  # direct colors applied since the last boot/resume or effect
        # Screen colors: what the last aura_frame wrote, when, and when the window last sent one.
        # Without frames the keyboard keeps the last colors; status reports the age. The window sends the
        # latest colors again every few seconds, so after the saved color is put back (show_ambient_fallback)
        # the screen colors return on a still screen too.
        self.ambient_shown: list[tuple[int, int, int]] | None = None
        self.ambient_last = 0.0
        self.ambient_frame_at: float | None = None
        self.game_active: dict | None = None  # temporary lighting; never persisted
        self.game_override: tuple[dict | None, int | None] | None = None
        self.game_seen: str | None = None  # the bound game last found running, even one that changes nothing
        self.game_mode_id: int | None = None  # the mode the running game asks for
        self.game_mode_overridden = False  # the user chose a mode since the game started
        # the lighting the user chose while the battery profile was shown (until the source changes)
        self.battery_override: tuple[dict | None, int | None] | None = None
        self.full_once = False  # charge to 100 % once; never persisted
        self.full_once_restore: int | None = None  # the limit the hardware held when it started
        self.kbd_awake_level: int | None = None  # the keyboard level last read while the screen was on
        self.screen_was_awake: bool | None = None
        self.kbd_fn_off = False  # the Fn keys put the light out while the screen was on
        self.kbd_keys_seen: int | None = -1  # brightness_hw_changed last read (-1: not read yet)
        self.kbd_ac_level: int | None = None  # the level before unplugging, when no plugged-in level is saved
        self.kbd_power_sent: bytes | None = None  # the light states last sent since the service started
        self.cpu = thermal.Controller()
        bridge_warning = self.cpu.opt_in_warning()
        if bridge_warning:
            log(bridge_warning)
        # one bridge (one lock, one latch) for the ceiling and the CPU tuning
        self.tuner = tuning.Tuner(self.cpu.bridge)
        self.tuning_notice_for = ""
        try:
            self.tuner.start()
        except OSError as e:
            log(f"tuning: could not read the state files: {e}")
        self.log_tuning_events()
        if self.tuner.crashed:
            self._background(self.check_last_boot)
        # Firmware fan curves by (mode base, fan). Reading one resets the fans, so it is done once.
        self.factory_curves: dict[tuple[int, str], list[int]] = {}
        self.limits_checked_at = 0.0
        self.limits_rewrites = 0
        self.written_curves: dict[str, list[int] | None] = {}
        self.cpus_offlined: set[int] = self.load_cpus_offlined()  # the only ones it brings back
        self.epp_fallback_logged: str | None = None
        self.hot: dict | None = None  # the ongoing high temperature episode
        self.temp_peak: dict | None = None  # highest since the service started
        if self.cfg.load_error:
            # the unreadable file is kept next to the new one as config.json.corrupt
            self.set_notice(f"Settings file unreadable, started from the current hardware state: {self.cfg.load_error}")
        if self.cfg.fresh:
            self.import_current()
        # Kept apart from self.notice, so the notices that replace or clear themselves (a GPU apply
        # at boot, a retry that succeeds) cannot hide it; it goes when the user dismisses the notice.
        self.migration_notice = MIGRATION_NOTICE if migrated else ""
        self.gpu_tuner = gpu_tune.Tuner(self)
        self.system_init()

    def import_current(self) -> None:
        """First start: keep the values asusd left behind, adopt the current mode and GPU mode."""
        c = self.cfg
        c["charge_limit"] = hw.battery_info().get("limit")
        c["kbd_brightness"] = hw.kbd_brightness()[0]
        od = hw.get_attr("panel_overdrive")
        c["overdrive"] = od.current if od else None
        base = hw.BASE_BY_PROFILE.get(hw.get_profile() or "", hw.BALANCED)
        c["mode"] = c[self.source_key()] = base
        if gpu.supported():
            # Eco is only read back from the hardware as dgpu_disable=1, where it is always allowed
            current = gpu.state()["mode"]
            c["gpu_target"] = current if current in GPU_TARGETS else None
        c.save()
        log(f"first start: adopted current settings (charge {c['charge_limit']}%, GPU {c['gpu_target']})")

    # ---- helpers ---------------------------------------------------------------

    def source_key(self, ac: bool | None = None) -> str:
        ac = self.last_ac if ac is None else ac
        # the USB-C slot follows the cached charger type, which only tick and reapply update
        if ac and self.usbc_active and self.cfg["mode_usbc"] is not None:
            return "mode_usbc"
        return "mode_ac" if ac else "mode_battery"

    def game_mode_in_force(self) -> int | None:
        """The mode of the running game, until the user picks another one."""
        if self.game_active and not self.game_mode_overridden and self.game_mode_id is not None:
            return self.game_mode_id
        return None

    def wanted_mode(self) -> int:
        """The mode that should run now: the game's, else the one stored for the power source."""
        forced = self.game_mode_in_force()
        return forced if forced is not None and self.cfg.has_mode(forced) else self.cfg[self.source_key()]

    def override_game_mode(self) -> None:
        """A manual mode choice wins until this game exits."""
        if self.game_mode_in_force() is not None:
            self.game_mode_overridden = True
            log("game mode: overridden by a manual choice")

    def switch_source_mode(self) -> OSError | None:
        """Apply the mode that is wanted now: the one stored for the current power source, or the
        running game's. If the firmware refuses the profile
        write (EBUSY right at the plug or unplug), the switch is tried again every
        ECO_RETRY_TICKS ticks, with one log line, until it lands or another mode is applied.
        Return the write error so startup can report it while the retry is pending."""
        try:
            self.apply_mode(self.wanted_mode())
        except OSError as e:
            if not self.source_mode_pending:
                log(f"could not switch the mode for the power source, will retry: {e}")
            self.source_mode_pending = True
            # Some firmware changes the profile itself at the plug or unplug. Take that as the
            # baseline, or the next tick reads it as Fn+F5 and stores it over the source's mode.
            self.last_profile = hw.get_profile()
            return e
        if self.source_mode_pending:
            log("mode for the power source applied on a retry")
        self.source_mode_pending = False

    def shown_notice(self) -> str:
        """The notice clients see: the one-time eBPF migration notice first, then the current one."""
        return " ".join(m for m in (getattr(self, "migration_notice", ""), getattr(self, "gpu_crash_notice", ""),
                                    self.notice) if m)

    def set_notice(self, msg: str) -> None:
        self.notice = msg
        log(msg)

    def write_failed(self, part: str, msg: str) -> None:
        """The hardware refused a part of the running mode. Until it takes it, the reply to Apply names it,
        and an Apply without an edit writes the whole mode again."""
        self.set_notice(msg)
        self.apply_errors[part] = msg

    # ---- performance mode ------------------------------------------------------

    def apply_mode(self, mode_id: int, write_profile: bool = True,
                   external_profile: bool = False, gpu_explicit: bool = False) -> None:
        """Write order: profile --> fans --> power."""
        with self.lock, self.cpu_lock:
            if self.stopping:
                return  # shutdown() gave everything back: a late tick or request writes nothing
            if not self.cfg.has_mode(mode_id):
                mode_id = hw.BALANCED
            m = self.cfg.mode(mode_id)
            profile = hw.effective_profile(m)
            refused = self.apply_errors
            # a run without the profile write cannot make up for one that was refused; with an external
            # change the profile is already in force
            self.apply_errors = ({} if write_profile or external_profile else
                                 {k: v for k, v in refused.items() if k == "profile"})

            running_target, running_error = self.cpu.target, self.cpu.error
            self.cpu.stop(restore=not external_profile, handover=True)
            restore_error = self.cpu.error
            # the profile is written every time; even the same value makes the firmware
            # rerun the throttle policy and reset the custom power limits
            if write_profile:
                previous_profile = hw.get_profile()
                try:
                    hw.set_profile(profile)
                except OSError as e:
                    self.apply_errors = refused  # still what the running mode lacks
                    if mode_id == self.cfg["mode"]:
                        self.apply_errors["profile"] = str(e)
                    # Nothing of the new mode was written. The mode that keeps running gets its
                    # temperature target back instead of silently losing it.
                    if running_target is not None and self.cfg.has_mode(self.cfg["mode"]):
                        self.apply_cpu_temp(running_target, self.cfg.mode(self.cfg["mode"]))
                    elif running_error:
                        self.cpu.fail(running_error)  # its target was not in force before either
                    raise
                # Every Boreas write becomes the baseline for waiting fan presses. Preserve
                # external changes, including one seen just before our write overwrote it.
                current_profile = hw.get_profile()
                self.fan_presses = [(at, current_profile, changed or previous_profile != before)
                                    for at, before, changed in self.fan_presses]
                time.sleep(0.1)
            self.last_profile = hw.get_profile()
            self.cfg["mode"] = mode_id
            if (write_profile or external_profile) and mode_id == self.cfg[self.source_key()]:
                # Only the source's stored mode landing completes its pending switch. Reapplying
                # the old running mode after an edit or a fan curve read does not replace it.
                self.source_mode_pending = False
                if self.notice.startswith("Could not apply the startup performance mode"):
                    self.notice = ""
            self.custom_power = False
            target = m.get("cpu_temp")
            thermal_on = target is not None and target < thermal.DEFAULT_TEMP
            force_fans = (m["power_apply"] or thermal_on) and not m["fans_apply"] and hw.fan_required()
            thermal_ready = not restore_error
            if thermal_on and hw.fan_required() and not fans.available_fans():
                self.cpu.fail("Required ASUS fan curve interface unavailable")
                thermal_ready = False
            # Reading a firmware curve (enable=3) makes asus-wmi send the throttle policy again,
            # which switches every custom curve off: all of them are read before any is written.
            needs_factory = force_fans or (thermal_on and hw.fan_required())
            factory = {}
            for fan in fans.available_fans():
                if needs_factory and not m.get(f"fan_{fan}"):
                    try:
                        factory[fan] = self.factory_curves.get((hw.effective_base(m), fan)) or fans.factory_curve(fan)
                    except OSError:
                        pass  # apply_fan reads again and reports the failure
            for fan in fans.available_fans():
                try:
                    self.apply_fan(fan, m, factory.get(fan))
                except (OSError, ValueError) as e:
                    self.write_failed(f"fan_{fan}", f"Could not write the {fan} fan curve: {e}")
                    if thermal_on and hw.fan_required():
                        self.cpu.fail(str(e))
                        thermal_ready = False
            self.apply_fan_response(m)

            wanted, battery_values = self.wanted_power(m)
            battery_written = False
            nv_changed = False
            if wanted:
                time.sleep(0.5)
                for name, value in wanted.items():
                    try:
                        before = self._nv_value(name)
                        if not hw.set_attr(name, int(value)):
                            log(f"{name}: firmware offers no adjustable range right now, skipped")
                            continue
                        # read back: set_attr clamps, so a stored value outside the range is no change
                        nv_changed = nv_changed or self._nv_value(name) != before
                        if not self.last_ac and battery_values.get(name) is not None:
                            battery_written = True
                        if name not in ALWAYS_ATTRS:
                            self.custom_power = True
                    except (OSError, ValueError) as e:
                        self.write_failed(name, f"Could not write {name}: {e}")
                        if thermal_on and name in thermal.POWER_ATTRS:
                            self.cpu.fail(str(e))
                            thermal_ready = False

            if nv_changed:
                self.refresh_powerd_later()
            self.tune_gpu(m, explicit=gpu_explicit)

            # The mode's CPU policy is the ladder's baseline, so it lands before the target starts.
            boost_mode = m.get("cpu_boost") or "default"
            governor = m.get("cpu_governor") or "default"
            self.apply_cpu_policy(m)

            if thermal_ready:
                self.apply_cpu_temp(target, m)
            elif thermal_on:
                self.cpu.release_handover()
                self.report_thermal_error()
            # after the ceiling: its first write must not wait behind the tuning writes
            self.apply_tuning(m)
            floor = m.get("cpu_temp_floor_w")

            log(f"mode: {m['name']} ({profile})"
                f"{' +fan' if m['fans_apply'] else ''}{' +power' if self.custom_power else ''}"
                f"{' +battery limits' if battery_written else ''}"
                f"{f' +governor {governor}' if governor != 'default' else ''}"
                f"{f' +boost {boost_mode}' if boost_mode != 'default' else ''}"
                f"{f' +cpu target {self.cpu.target}°C' if self.cpu.target is not None else ''}"
                f"{f' +floor {floor}W' if self.cpu.target is not None and floor else ''}")

    def wanted_power(self, m: dict, quiet: bool = False) -> tuple[dict, dict]:
        """(the power attributes mode m writes on the current power source, its battery values).
        Shared by apply_mode and the periodic check, so the two cannot disagree."""
        ppt, nv = effective_power(m, self.last_ac)
        values = {**ppt, **nv}
        wanted = {n: v for n, v in values.items()
                  if v is not None and (m["power_apply"] or n in ALWAYS_ATTRS)}
        battery = m.get("battery") or {}
        battery_values = {**battery.get("ppt", {}), **battery.get("nv", {})}
        if self.last_ac:
            # A profile write may leave battery-only limits in place: restore their defaults.
            for name, value in battery_values.items():
                if value is None or values.get(name) is not None or not (m["power_apply"] or name in ALWAYS_ATTRS):
                    continue
                attr = hw.get_attr(name)
                if attr is None or attr.default is None:
                    if not quiet:
                        log(f"{name}: firmware default unknown, skipped AC restore")
                else:
                    wanted[name] = attr.default
        return wanted, battery_values

    @staticmethod
    def _nv_value(name: str) -> int | None:
        """The current value of an nv_* attribute (None for the other attributes)."""
        if name not in hw.NV_ATTRS:
            return None
        a = hw.get_attr(name)
        return a.current if a else None

    # ---- dGPU: nvidia-powerd, tuning, recovery --------------------------------------

    def _background(self, fn) -> None:
        """Slow GPU work (a driver call, a service restart) runs outside the service lock."""
        threading.Thread(target=fn, name="boreas-gpu", daemon=True).start()

    def refresh_powerd_later(self) -> None:
        """nvidia-powerd reads the TGP limits only when it starts: restart it after a real change.
        With the dGPU asleep (or held by cardwire's Eco/Smart) it waits until the dGPU wakes up."""
        if gpu_tune.dgpu_awake():
            self.powerd_pending = False
            self._background(self.restart_powerd)
        else:
            self.powerd_pending = True

    def restart_powerd(self) -> None:
        if gpu.refresh_powerd():
            log("nvidia-powerd restarted for the new GPU limits")

    def tune_gpu(self, m: dict, explicit: bool = False) -> None:
        tuner = self.gpu_tuner
        if tuner is None or self.stopping or not ((m.get("gpu_apply") and m.get("gpu_tune")) or tuner.written):
            return
        self._background(lambda: tuner.apply(m, explicit=explicit))

    def on_dgpu_wake(self) -> None:
        if self.stopping:
            return
        if self.gpu_tuner is not None:
            self.gpu_tuner.wake(self.cfg.mode(self.cfg["mode"]))
        if self.powerd_pending:
            self.powerd_pending = False
            self.restart_powerd()

    def watch_dgpu(self) -> None:
        if self.gpu_tuner is not None and self.gpu_tuner.watch(self.ticks):
            self._background(self.on_dgpu_wake)

    def recover_dgpu(self) -> dict:
        """The dGPU was switched on but is not on the PCI bus: wake the empty ports and rescan."""
        if gpu.gpu_engine.selected():
            raise ValueError("dGPU recovery needs the firmware GPU engine")
        eco = hw.get_attr("dgpu_disable")
        before = gpu.dgpu_power(None, eco.current if eco else None)
        if not (before and before["missing"]):
            raise ValueError("Nothing to recover: the dGPU is present")
        try:
            gpu.set_eco(False)
        except gpu.DgpuSlow as e:
            log(f"dGPU recovery: {e}")
        gpu._driver_cache = None
        eco = hw.get_attr("dgpu_disable")
        after = gpu.dgpu_power(None, eco.current if eco else None)
        recovered = gpu.internal_nvidia_present()
        log(f"dGPU recovery: {'the dGPU is back' if recovered else 'the dGPU is still missing'}")
        return {"recovered": recovered, "state": after}

    def apply_fan(self, fan: str, m: dict, factory: list | None = None) -> None:
        """One fan's curve for mode m. factory: the firmware curve when the caller has just read it."""
        target = m.get("cpu_temp")
        thermal_on = target is not None and target < thermal.DEFAULT_TEMP
        force_fans = (m["power_apply"] or thermal_on) and not m["fans_apply"] and hw.fan_required()
        written = self.__dict__.setdefault("written_curves", {})  # fan --> the curve written last
        written.pop(fan, None)  # before anything can fail: the old mode's curve must not be rewritten
        curve = m.get(f"fan_{fan}")
        if not curve and (force_fans or (thermal_on and hw.fan_required())):
            # the model keeps its power limits only with a curve; a selected custom one may not be saved yet
            curve = factory or fans.factory_curve(fan)
            if not curve and thermal_on:
                raise ValueError("Required ASUS fan curve unavailable")
        if (m["fans_apply"] or force_fans) and curve:
            fans.write_curve(fan, curve)
            written[fan] = fans.fix_curve(curve)
        elif fans.is_enabled(fan):
            fans.disable_curve(fan)

    # ---- fan response (hysteresis), opt-in ----------------------------------------

    def probe_fan_response(self) -> bool:
        """Ask the firmware once whether it has the fan response device. The first answer ever seen is
        kept as the firmware's own value and never captured again (later reads may be Boreas's writes)."""
        found = fans.fan_hysteresis_read()
        self.fan_hyst_supported = found is not None
        if found is not None and self.cfg["fan_response_default"] is None:
            self.cfg["fan_response_default"] = list(found)
            self.cfg.save()
            log(f"fan response: firmware value up {found[0]} down {found[1]}")
        elif (found is not None and self.fan_hyst_written is None
                and tuple(found) != tuple(self.cfg["fan_response_default"])):
            # a value Boreas wrote before a restart (the EC may keep it): the way back must still work
            self.fan_hyst_written = tuple(found)
        if found is None and self.cfg["fan_response"] and not self.fan_hyst_notice:
            self.fan_hyst_notice = True
            self.set_notice("Fan response is not available on this device")
        elif found is not None:
            self.fan_hyst_notice = False
        return self.fan_hyst_supported

    def fan_response_ready(self) -> bool:
        if not self.cfg["fan_response"]:
            return False
        if not self.fan_hyst_supported:
            # not probed yet, or the last probe failed (debugfs not ready at boot): ask again
            self.probe_fan_response()
        return bool(self.fan_hyst_supported) and self.cfg["fan_response_default"] is not None

    def write_fan_response(self, up: int, down: int) -> None:
        try:
            result = fans.fan_hysteresis_write(up, down)
        except (OSError, ValueError) as e:
            self.write_failed("fan_response", f"Could not write fan hysteresis: {e}")
            return
        self.fan_hyst_written = (up, down)
        log(f"fan hysteresis: up {up} down {down} (DEVS {result})")

    def apply_fan_response(self, m: dict) -> None:
        """The mode's ramp up/down. Saved values are written at every apply (the firmware may reset
        them with the profile); a mode without values gets the firmware's own value back only when
        Boreas changed it. Off or unsupported: nothing is touched."""
        self.apply_errors.pop("fan_response", None)
        if not self.fan_response_ready():
            return
        default = tuple(self.cfg["fan_response_default"])
        up, down = m.get("hyst_up"), m.get("hyst_down")
        if up is None and down is None:
            if self.fan_hyst_written is None or self.fan_hyst_written == default:
                return
            up, down = default
        self.write_fan_response(default[0] if up is None else up, default[1] if down is None else down)

    def set_fan_response(self, on) -> dict:
        if not isinstance(on, bool):
            raise ValueError("Invalid fan response setting")
        c = self.cfg
        if on:
            c["fan_response"] = True
            self.fan_hyst_supported = None
            self.fan_hyst_notice = True  # a refusal is the reply here, not a notice
            if not self.fan_response_ready():
                c["fan_response"] = False
                c.save()
                raise ValueError("Fan response is not available on this device")
            c.save()
            self.apply_fan_response(c.mode(c["mode"]))
        else:
            # the way back: the firmware's own value, if Boreas ever changed it
            default = c["fan_response_default"]
            if c["fan_response"] and self.fan_hyst_supported is None and default is not None:
                self.probe_fan_response()  # learns a value left from before a restart
            if (self.fan_hyst_supported and default is not None and self.fan_hyst_written is not None
                    and self.fan_hyst_written != tuple(default)):
                self.write_fan_response(*default)
            # off: no longer a part of the mode, a refused way back stays in the notice only
            self.apply_errors.pop("fan_response", None)
            c["fan_response"] = False
            self.fan_hyst_written = None
            c.save()
        return {"fan_response": self.fan_response_status()}

    def fan_response_status(self) -> dict:
        """No debugfs read here: the status is polled."""
        enabled = bool(self.cfg["fan_response"])
        default = self.cfg["fan_response_default"] or [None, None]
        written = self.fan_hyst_written or (None, None)
        return {"enabled": enabled, "supported": enabled and bool(self.fan_hyst_supported),
                "default_up": default[0], "default_down": default[1], "up": written[0], "down": written[1]}

    def apply_cpu_policy(self, m: dict) -> None:
        """CPU governor ("power profile") first, then boost/EPP: under the performance governor
        the EPP is fixed by the kernel, so a governor change must land before the EPP write.
        The number of online CPUs comes before both: a CPU brought back gets a fresh cpufreq
        policy, which the writes below then set like the others."""
        for part in ("cpu_governor", "cpu_boost", "cpu_cores"):
            self.apply_errors.pop(part, None)
        self.apply_cpu_cores(m)
        epp = m.get("cpu_epp") or "auto"
        if hw.cpu_governor_choices():
            try:
                hw.set_cpu_governor(m.get("cpu_governor") or "default")
            except (OSError, ValueError) as e:
                self.write_failed("cpu_governor", f"Could not write CPU governor: {e}")
        if hw.cpu_boost_supported():
            try:
                if epp == "auto":
                    hw.set_cpu_boost(m.get("cpu_boost") or "default", m["base"])
                else:
                    hw.set_cpu_boost(m.get("cpu_boost") or "default", m["base"], epp=epp)
            except (OSError, ValueError) as e:
                self.write_failed("cpu_boost", f"Could not write CPU boost: {e}")
            self.log_epp_fallback(epp)
        self.cpu.set_baseline(thermal.Baseline(m.get("cpu_boost") or "default",
                                               m.get("cpu_governor") or "default", m["base"], epp))

    def log_epp_fallback(self, epp: str) -> None:
        """A chosen EPP the CPU does not offer is written as the nearest one (hw.set_epp): say so once."""
        choices = hw.cpu_epp_choices()
        if epp == "auto" or not choices or epp in choices:
            return
        if self.epp_fallback_logged != epp:
            self.epp_fallback_logged = epp
            log(f"EPP {epp} not offered, wrote {hw.cpu_epp()}")

    def apply_cpu_cores(self, m: dict) -> None:
        """Keep the mode's number of CPU threads online; nothing on a machine without CPU hotplug."""
        if self.stopping or hw.cpu_threads_info() is None:
            return
        try:
            self.set_cpu_threads(m.get("cpu_cores"))
        except (OSError, ValueError) as e:
            self.write_failed("cpu_cores", f"Could not change the number of CPU threads: {e}")

    def set_cpu_threads(self, count: int | None) -> None:
        """count None touches only the CPUs Boreas took offline itself (nothing when there are
        none): a CPU switched off by maxcpus=, a script or by hand stays off."""
        offlined = self.__dict__.setdefault("cpus_offlined", set())
        if count is None and not offlined:
            return
        before = hw.online_hotplug_cpus()
        try:
            if count is None:
                hw.set_cpus_online(offlined)
            else:
                hw.set_online_cpus(count)
        finally:
            after = hw.online_hotplug_cpus()
            self.cpus_offlined = (offlined | (before - after)) - after
            if self.cpus_offlined != offlined:
                self.save_cpus_offlined()

    @staticmethod
    def load_cpus_offlined() -> set[int]:
        """The CPUs an earlier service of this boot took offline and that are still offline."""
        saved = hw.read(CPUS_OFFLINED)
        if not saved or hw.cpu_threads_info() is None:
            return set()
        ids = {int(w) for w in saved.split() if w.isdigit()}
        return (ids & set(hw.cpu_hotplug_ids())) - hw.online_hotplug_cpus()

    def save_cpus_offlined(self) -> None:
        try:
            if self.cpus_offlined:
                os.makedirs(os.path.dirname(hw.p(CPUS_OFFLINED)), exist_ok=True)
                hw.write(CPUS_OFFLINED, " ".join(str(i) for i in sorted(self.cpus_offlined)))
            elif os.path.exists(hw.p(CPUS_OFFLINED)):
                os.unlink(hw.p(CPUS_OFFLINED))
        except OSError as e:
            log(f"could not save the CPUs taken offline: {e}")

    @staticmethod
    def check_cpu_fields(data: dict) -> None:
        """Range checks for the firmware profile, EPP and CPU thread fields of an update_mode."""
        if "fw_profile" in data:
            fw = data["fw_profile"]
            if fw is not None and not (isinstance(fw, str) and fw in hw.profile_choices_normalized()):
                raise ValueError(f"Invalid firmware profile: {fw}")
        if "cpu_epp" in data:
            e = data["cpu_epp"]
            if not (isinstance(e, str) and e in ("auto", *hw.EPP_NAMES)):
                raise ValueError(f"Invalid CPU energy preference: {e}")
        if "cpu_cores" in data:
            n = data["cpu_cores"]
            if n is not None:
                info = hw.cpu_threads_info()
                lo, hi = (info["min"], info["total"]) if info else (hw.CORES_MIN, hw.CORES_MIN)
                if info is None or type(n) is not int or not lo <= n <= hi:
                    raise ValueError(f"CPU threads must be {lo}..{hi}")

    def report_thermal_error(self) -> None:
        # One notice per distinct controller error: a dismissed one is not raised again.
        if self.cpu.error and self.cpu.error != self.thermal_notice_for:
            self.thermal_notice_for = self.cpu.error
            self.set_notice(f"Could not apply the CPU temperature limit: {self.cpu.error}")

    def log_thermal_events(self) -> None:
        for line in self.cpu.drain_events():
            log(line)

    def apply_cpu_temp(self, temp: int | None, m: dict | None = None) -> bool:
        m = m or {}
        ppt, _nv = effective_power(m, self.last_ac)
        user_caps = {n: int(v) for n, v in ppt.items()
                     if v is not None and n in thermal.POWER_ATTRS} if m.get("power_apply") else {}
        with self.cpu_lock:
            if self.stopping:
                return False
            self.cpu.start(temp, floor_w=m.get("cpu_temp_floor_w"), user_caps=user_caps)
            self.log_thermal_events()
            self.report_thermal_error()
            if not self.cpu.error:
                if self.notice.startswith("Could not apply the CPU temperature limit:"):
                    self.notice = ""
                self.thermal_notice_for = ""
            return not self.cpu.error

    def apply_tuning(self, m: dict) -> bool:
        """The mode's SMU limits and Curve Optimizer offset when CPU tuning is on; True when a
        limit the SMU held was removed (only a profile write gives the firmware value back)."""
        tuner = getattr(self, "tuner", None)
        if tuner is None or self.stopping:
            return False
        enabled = self.tuning_enabled()
        if not enabled and not (tuner.held or tuner.co_applied is not None or tuner.active):
            return False  # never switched on: not a single call to the bridge
        removed = tuner.apply(m.get("smu_limits") or {}, m.get("co_all"), enabled)
        if enabled and tuner.applied:
            log(f"tuning: {tuning.describe(tuner.applied)}"
                f"{f' CO {tuner.co_applied}' if tuner.co_applied is not None else ''} (mode {m['name']})")
        elif enabled and tuner.co_applied is not None:
            log(f"tuning: CO {tuner.co_applied} (mode {m['name']})")
        self.log_tuning_events()
        return removed

    def tuning_enabled(self) -> bool:
        try:
            return self.cfg["cpu_tuning"] is True
        except KeyError:
            return False

    def tuning_error(self, fields: set) -> str:
        """Why the CPU tuning of the running mode is not in force; empty while tuning is off or paused."""
        tuner = getattr(self, "tuner", None)
        if tuner is None or not fields & {"smu_limits", "co_all"} or not self.tuning_enabled() or tuner.suspended:
            return ""
        m = self.cfg.mode(self.cfg["mode"])
        if not (m.get("smu_limits") or m.get("co_all") is not None or tuner.held or tuner.co_applied is not None):
            return ""  # nothing wanted and nothing left on the hardware
        return tuner.error

    def mode_error(self, fields: set) -> str:
        """The first thing of the running mode the hardware refused, for the reply to Apply."""
        if self.apply_errors:
            return next(iter(self.apply_errors.values()))
        if self.cpu.error and (self.cfg.mode(self.cfg["mode"]).get("cpu_temp") or thermal.DEFAULT_TEMP) < thermal.DEFAULT_TEMP:
            return f"Could not apply the CPU temperature limit: {self.cpu.error}"
        return self.tuning_error(fields)

    def log_tuning_events(self) -> None:
        tuner = getattr(self, "tuner", None)
        if tuner is None:
            return
        for line in tuner.drain_events():
            log(line)
        if tuner.error and tuner.error != self.tuning_notice_for:
            self.tuning_notice_for = tuner.error
            self.set_notice(tuner.error)  # "Could not apply CPU tuning: ..." or the CO read-back
        elif not tuner.error:
            self.tuning_notice_for = ""
        # a warning lasts as long as a mode asks for its offset, also while another mode runs
        tuner.warned &= {e.get("co_all") for e in list(self.cfg["modes"].values())}
        if tuner.warned - self.tuning_warned:
            self.set_notice(tuning.CORE_ERROR)
        elif not tuner.warned and self.notice == tuning.CORE_ERROR:
            self.notice = ""
        self.tuning_warned = frozenset(tuner.warned)

    def check_last_boot(self) -> None:
        """The computer stopped with an undervolt on: did a core report an error?"""
        boot, co, since = self.tuner.crashed
        cpus = tuning.last_boot_errors(boot, since)
        with self.cpu_lock:
            if cpus:
                self.tuner.core_error(cpus, co, " in the previous boot")
            self.log_tuning_events()

    def check_ryzenadj(self) -> None:
        """ryzenadj.service writes the same limits as the temperature target and the CPU tuning."""
        with self.lock:
            tuner = getattr(self, "tuner", None)
            target = self.cfg.mode(self.cfg["mode"]).get("cpu_temp") or thermal.DEFAULT_TEMP
            wanted = target < thermal.DEFAULT_TEMP or bool(tuner is not None and tuner.active and tuner.wanted)
        pid = ryzen.ryzenadj_pid() if wanted else 0  # without the lock: systemd may be slow
        if pid is None:
            return
        with self.lock:
            if not pid:
                if self.notice.startswith("ryzenadj is also writing"):
                    self.notice = ""
                if wanted:  # it stopped; a mode without a limit does not ask
                    self.ryzenadj_dismissed = self.ryzenadj_seen = 0
                return
            self.ryzenadj_seen = pid
            if pid == self.ryzenadj_dismissed or self.notice:  # another notice stays: asked again later
                return
            self.set_notice(f"ryzenadj is also writing the CPU limit (pid {pid}): the two overwrite each other's limit. Disable ryzenadj.service.")

    def maintain_cpu_temp(self) -> None:
        with self.cpu_lock:
            if self.stopping:
                return
            self.cpu.tick()
            self.log_thermal_events()
            self.report_thermal_error()

    def cover_stalled_tick(self) -> bool:
        """One controller step when the watcher has been kept waiting on self.lock.

        Runs on its own thread and takes cpu_lock only. While the watcher ticks normally this
        does nothing. Once the watcher is stalled it steps on every call, at the watcher's own
        pace, until the watcher is back."""
        if self.stopping or time.monotonic() - self.watch_tick_at < THERMAL_STALL:
            return False
        self.maintain_cpu_temp()
        return True

    def thermal_watch(self) -> None:
        while True:
            time.sleep(POLL_SECONDS)
            try:
                self.cover_stalled_tick()
            except Exception:
                log(traceback.format_exc())

    def _later(self, delay: float, fn) -> None:
        t = threading.Timer(delay, fn)
        t.daemon = True
        t.start()

    def set_mode(self, mode_id: int) -> None:
        with self.lock:
            key = self.source_key()
            previous = self.cfg[key]
            self.cfg[key] = mode_id
            try:
                self.apply_mode(mode_id)
            except OSError:
                self.cfg[key] = previous  # a later save must not store a mode that never ran
                raise
            self.override_game_mode()
            self.cfg.save()

    # ---- GPU -------------------------------------------------------------------

    def set_gpu_backend(self, backend: str, start_cardwired=False) -> dict:
        if backend not in ("firmware", "cardwire", "pci"):
            raise ValueError("GPU backend must be 'firmware' or 'cardwire'")
        if os.environ.get("BOREAS_GPU_BACKEND") is not None:
            raise ValueError("Remove the BOREAS_GPU_BACKEND systemd override and restart boreasd to use the backend switch")
        c = self.cfg
        previous = c["gpu_backend"]
        target = c["gpu_target"]
        next_target = gpu.STANDARD if backend == "cardwire" and target == gpu.OPTIMIZED else target
        self.gpu_retry = None
        if backend == previous:
            return {"backend": backend}
        if previous == "cardwire" and backend == "firmware":
            gpu_cardwire.release_required()
        if backend == "cardwire":
            if not gpu.supported():
                raise ValueError("GPU switching is not supported on this device")
            mux = hw.get_attr("gpu_mux_mode")
            if (mux and mux.current == 0) or target == gpu.ULTIMATE:
                raise ValueError("Leave Ultimate and reboot before selecting cardwire")
            eco = hw.get_attr("dgpu_disable")
            if eco and eco.current == 1:
                raise ValueError("Leave firmware Eco and reboot before selecting cardwire")
        if backend == "pci" and not gpu.pci_available():
            raise ValueError(gpu.PCI_NEEDS)
        if previous == "pci":
            # Leaving the PCI backend: bring the dGPU back on the bus first (nothing else does).
            gpu.set_eco_pci(False)
        switched = previous_released = False
        service_change = False
        unit_state = None
        try:
            if backend == "cardwire":
                if not gpu_cardwire.installed():
                    raise ValueError("cardwire is not running: install it and enable cardwired.service")
                if start_cardwired and not gpu_cardwire.service_active():
                    unit_state = gpu_cardwire.service_state()
                    if not unit_state[0]:  # Never take over a service someone else just started.
                        service_change = True
                        gpu_cardwire.change_service("enable", now=True)
                        gpu_cardwire.wait_ready()
                        gpu_cardwire.clear_caches()
                if not gpu_cardwire.available(fresh=True):
                    if not gpu_cardwire.cached_service_active():
                        raise ValueError("cardwire is not running: install it and enable cardwired.service, or let Boreas start it (boreasctl gpu-backend cardwire --start-cardwired)")
                    raise ValueError("cardwire is not running: install it and enable cardwired.service")
                if 0 not in gpu_cardwire.Client().available_modes(fresh=True):
                    raise ValueError("cardwire does not offer Integrated mode on this device")
                gpu_cardwire.Client().preflight(eco=next_target == gpu.ECO)
            if previous == "cardwire" and target == gpu.SMART:
                next_target = gpu.STANDARD
            if backend == "pci":
                next_target = gpu.STANDARD  # Eco through PCI removal is chosen afterwards, on purpose
            if backend == "firmware":
                # Changing the backend must never change the MUX or request a reboot.
                mux = hw.get_attr("gpu_mux_mode")
                next_target = gpu.ULTIMATE if (mux and mux.current == 0) or target == gpu.ULTIMATE else gpu.STANDARD
            if previous == "cardwire":
                # Even a saved backend with no client yet must release Integrated.
                gpu.gpu_engine.get()
                gpu.gpu_engine.reset()
                previous_released = True
            gpu.gpu_engine.set_config_backend(backend)
            switched = True
            result = self.apply_gpu_target(next_target, explicit=True) if backend == "cardwire" else {}
            if result.get("deferred") or result.get("reboot"):
                raise OSError("Backend transition could not be applied immediately")
            c["gpu_backend"] = backend
            c["gpu_target"] = next_target
            c.save()
        except Exception as exc:
            c["gpu_backend"] = previous
            c["gpu_target"] = target
            try:
                try:
                    try:
                        if switched and backend == "cardwire":
                            engine = gpu.gpu_engine._instance
                            if isinstance(engine, gpu_cardwire.Client) and not engine.mode_written:
                                gpu.gpu_engine.reset(release=False)
                            else:
                                gpu.gpu_engine.reset()
                    finally:
                        if service_change:
                            _, enabled = unit_state
                            gpu_cardwire.change_service("stop" if enabled else "disable", now=not enabled)
                finally:
                    gpu.gpu_engine.set_config_backend(previous)
                # Restore only the old cardwire policy after a rejected switch.
                if (switched or previous_released) and previous == "cardwire":
                    mux = hw.get_attr("gpu_mux_mode")
                    if target == gpu.ULTIMATE or (mux and mux.current == 0):
                        gpu.gpu_engine.get().set_eco(False)
                    else:
                        self.apply_gpu_target(target, explicit=True)
            except Exception as restore_error:
                detail = str(restore_error)
                self.set_notice(f"Backend rollback failed: {detail}")
                raise OSError(f"{exc}; rollback failed: {detail}") from exc
            raise
        return {"backend": backend}

    def apply_gpu_target(self, target: str | None, explicit: bool = False) -> dict:
        """explicit: chosen by the user. Only then is the MUX written (needs a reboot)."""
        if explicit:
            self.gpu_retry = None
        optimized_fallback = target == gpu.OPTIMIZED and gpu.gpu_engine.backend() == "cardwire"
        if optimized_fallback:
            target = gpu.STANDARD
            self.cfg["gpu_target"] = target
            self.cfg.save()
            self.set_notice("Optimized is not available with the cardwire backend. The GPU mode was set to Standard.")
        if target == gpu.SMART and gpu.gpu_engine.backend() != "cardwire":
            target = gpu.STANDARD
            self.cfg["gpu_target"] = target
            self.cfg.save()
            self.set_notice("Smart mode needs the cardwire backend. The GPU mode was set to Standard.")
        if not target or not gpu.supported():
            return {}
        st = gpu.state()
        # cardwire keeps no fault state. An explicit choice or the stale Optimized
        # fallback can replace Manual directly, without resetting it to Hybrid first.
        if st.get("backend_error") and not ((explicit or optimized_fallback) and gpu.gpu_engine.backend() == "cardwire"):
            self._gpu_apply_failed(target, st["backend_error"], explicit)
            if explicit:
                raise OSError(st["backend_error"])
            return {}
        with self.lock:
            if (not explicit and gpu.gpu_engine.backend() == "cardwire" and st["mode"] == gpu.SMART
                    and target == gpu.ULTIMATE):
                return {}
            if (not explicit and not optimized_fallback and gpu.gpu_engine.backend() == "cardwire"
                    and st["mode"] == gpu.SMART and target in (gpu.ECO, gpu.STANDARD)):
                target = gpu.SMART
                self.cfg["gpu_target"] = target
                self.cfg.save()
                log("GPU mode adopted from cardwire: smart")
            reason = gpu.eco_refusal(st) if target in (gpu.ECO, gpu.OPTIMIZED) else None
            if reason:
                if explicit:
                    raise ValueError(reason)
                if reason == gpu.NEEDS_NVIDIA and st["mux"] != 0 and gpu.nvidia_dgpu_expected():
                    # an NVIDIA dGPU that has not come back on the bus yet (after leaving Eco):
                    # keep the saved choice, but write nothing until the dGPU is seen again
                    log(f"GPU mode {target} not applied now: {reason}")
                    return {}
                # A saved Eco/Optimized target on a dGPU the Eco path cannot switch off (a Radeon
                # dGPU, or the config came from another machine): fall back to Standard once.
                # In Ultimate the MUX adoption below picks the target instead.
                target = gpu.STANDARD
                if st["mux"] != 0:
                    self.cfg["gpu_target"] = target
                    self.cfg.save()
                    self.set_notice(f"{reason}. The GPU mode was set to Standard.")
            ultimate = st["mux"] == 0
            if st["has_mux"] and (target == gpu.ULTIMATE) != ultimate:
                if explicit:
                    gpu.set_mux(target == gpu.ULTIMATE)
                    return {"reboot": True}
                # if the MUX was changed elsewhere (BIOS etc.), adopt the hardware state
                if not st["pending_reboot"]:
                    self.cfg["gpu_target"] = st["mode"]
                    self.cfg.save()
                    log(f"GPU mode adopted from hardware: {st['mode']}")
                return {}
            if ultimate:
                return {}
            want_eco = target == gpu.ECO or (target == gpu.OPTIMIZED and not hw.ac_online())
            self.eco_stuck = False
            try:
                if target == gpu.SMART:
                    gpu.gpu_engine.get().request("smart")
                else:
                    with self.no_nvidia_smi() if want_eco else contextlib.nullcontext():
                        gpu.set_eco(want_eco)
            except gpu.GpuBusy as e:
                self.eco_stuck = e.hard
                self.set_notice(f"Eco postponed, dGPU in use: {', '.join(e.users)}. "
                                + ("It will be applied after a reboot." if e.hard else
                                   "It will be applied automatically when the dGPU is free (usually after a reboot)."))
                return {"busy": e.users, "deferred": True}
            except (OSError, ValueError, subprocess.SubprocessError) as e:
                # the firmware rejected the request, Eco is not offered or systemctl hung; do not let
                # it crash the service at boot (and keep the display manager waiting). If the user
                # chose the mode, pass the error on to them.
                self._gpu_apply_failed(target, f"Could not change the GPU mode: {e}", explicit)
                if explicit:
                    raise
                return {}
            retry = getattr(self, "gpu_retry", None)
            if retry and self.notice == retry["message"]:
                self.notice = ""
            self.gpu_retry = None
            return {}

    def _gpu_apply_failed(self, target, message, explicit):
        retry = getattr(self, "gpu_retry", None)
        if not retry or retry.get("message") != message:
            self.set_notice(message)
        if retry:
            retry["message"] = message
        if not explicit and gpu.gpu_engine.backend() == "cardwire" and not retry:
            now = time.monotonic()
            self.gpu_retry = {"target": target, "until": now + 120, "next": now + 5,
                              "message": message}

    def retry_cardwire(self):
        retry = getattr(self, "gpu_retry", None)
        if not retry:
            return
        now = time.monotonic()
        if (gpu.gpu_engine.backend() != "cardwire" or self.cfg["gpu_target"] != retry["target"]
                or now >= retry["until"]):
            self.gpu_retry = None
        elif now >= retry["next"]:
            retry["next"] = now + 5
            gpu_cardwire.clear_caches()
            self.apply_gpu_target(retry["target"])

    def gpu_holder_command(self, cmd: str, req: dict) -> dict:
        """The dGPU processes window. The scan and the signals run outside self.lock (like
        "processes"); only the final mode change takes it. The caller's uid comes from the socket
        (SO_PEERCRED, set by Handler); a request without it closes nothing."""
        caller = req.get("_uid")
        if cmd == "gpu_holders":
            current, complete = gpu_holders.holders()
            backend = gpu.gpu_engine.backend()
            stuck = gpu_holders.blockers(current, caller)
            # cardwire switches without closing anything: its state (D-Bus) is not asked here
            st = gpu.state() if backend in ("firmware", "pci") and gpu.supported() else {}
            for h in current:
                h["closable"] = gpu_holders.may_close(h, caller)
                h["foreign"] = not h["protected"] and not h["closable"]
                del h["uids"]
            return {"holders": current, "complete": complete, "backend": backend, "blockers": stuck,
                    "can_switch_now": (backend in ("firmware", "pci") and bool(st.get("has_eco"))
                                       and st.get("mux") != 0 and not stuck)}
        if cmd == "gpu_kill":
            return gpu_holders.kill(req.get("pid"), req.get("start"), req.get("force", False), caller)
        target = req.get("target")
        if target not in (gpu.ECO, gpu.OPTIMIZED):
            raise ValueError("Invalid value for target")
        if gpu.gpu_engine.backend() not in ("firmware", "pci"):
            raise ValueError(gpu_holders.FIRMWARE_ONLY)
        if type(caller) is not int:
            raise ValueError(gpu_holders.CANNOT_CLOSE)
        st = gpu.state() if gpu.supported() else {}
        reason = gpu.eco_refusal(st) if st else gpu.NO_ECO
        if reason:
            raise ValueError(reason)
        if self.switch_now_closes(target, st):
            gpu_holders.close_all(caller)
        return self.handle({"cmd": "set_gpu", "target": target})

    def switch_now_closes(self, target: str, st: dict) -> bool:
        """Closing the apps only helps when the dGPU would really be switched off and the apps are
        what keeps it on. Otherwise Switch now only saves the choice (set_gpu), which gives the
        usual answer, and no app is closed for nothing: Optimized on AC keeps the dGPU on, Eco is
        already active, a driver module that could not be unloaded (eco_stuck) or a display on the
        dGPU with the PCI backend still refuses after the apps are gone."""
        if st.get("mode") == gpu.ECO:
            return False
        if target == gpu.OPTIMIZED and hw.ac_online():
            return False
        if self.eco_stuck:
            return False
        if gpu.gpu_engine.backend() == "pci" and gpu._dgpu_output_connected():
            return False
        return True

    def eco_pending(self) -> bool:
        """Eco is wanted but could not be applied yet because the dGPU is busy."""
        if gpu.gpu_engine.selected():
            return False  # cardwire reports errors directly instead of deferring a busy dGPU.
        target = self.cfg["gpu_target"]
        if target not in (gpu.ECO, gpu.OPTIMIZED) or self.eco_stuck or not gpu.supported():
            return False
        if target == gpu.OPTIMIZED and self.last_ac:
            return False
        st = gpu.state()
        return st["has_eco"] and st["mux"] != 0 and st["mode"] != gpu.ECO

    def gpu_temp(self, state: dict | None = None) -> int | None:
        """nvidia-smi only runs when the dGPU is already awake (so it does not wake it up).

        Never queried on battery in hybrid mode: every query delays the dGPU going to sleep.
        With cardwire its status (``state["engine"]``) decides: only in the
        standard policy with the device active. In eco/smart the device nodes are hidden and the
        dGPU must stay asleep, so nothing is probed.
        """
        ts, val = self.gpu_temp_cache
        if time.monotonic() - ts < 5:
            return val
        ultimate = (hw.get_attr("gpu_mux_mode") or hw.Attr("", None)).current == 0
        awake, _reason = self.dgpu_awake(state, ultimate)
        if not awake or not (ultimate or hw.ac_online()):
            with self.gpu_temp_lock:
                self.gpu_temp_epoch += 1
                self.gpu_temp_paused = True
                self.gpu_temp_cache = (time.monotonic(), None)
            return None
        # status() holds self.lock: with a recent answer (a value, or a query that failed) it does not wait,
        # the next status has the new one
        recent = time.monotonic() - ts < GPU_TEMP_RECENT_S and (val is not None or not self.gpu_temp_paused)
        if self.gpu_temp_call.run(self.read_gpu_temp, 0 if recent else monitor.NVSMI_TIMEOUT + 0.5):
            return self.gpu_temp_cache[1]
        return val if recent else None

    @contextlib.contextmanager
    def no_nvidia_smi(self):
        """Around the switch to Eco: Boreas's own nvidia-smi would count as a user of the dGPU and postpone
        it. The monitor runs outside self.lock, so no new query may start until the switch is over."""
        with self.gpu_temp_call.hold(), self.sampler().smi.hold():
            for call in (self.gpu_temp_call, self.sampler().smi):
                call.join(monitor.NVSMI_TIMEOUT + 0.5)
            yield

    def read_gpu_temp(self) -> None:
        val, epoch = None, self.gpu_temp_epoch
        try:
            r = subprocess.run(["nvidia-smi", "--query-gpu=temperature.gpu",
                                "--format=csv,noheader,nounits"],
                               capture_output=True, text=True, timeout=3)
            val = round(float(r.stdout.strip().splitlines()[0]))  # newer drivers print decimals
        except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
            pass
        with self.gpu_temp_lock:
            if epoch == self.gpu_temp_epoch:
                self.gpu_temp_paused = False
                self.gpu_temp_cache = (time.monotonic(), val)

    @staticmethod
    def dgpu_awake(state: dict | None, ultimate: bool) -> tuple[bool, str]:
        """(awake, reason) from sysfs and the given gpu.state(); never wakes the dGPU.
        reason: ok | off | asleep | missing | unknown (the monitor's GPU states)."""
        if gpu.gpu_engine.selected() and not ultimate:
            engine = (state or {}).get("engine") or {}
            device = engine.get("device")
            # nvidia-smi knows nothing about a Radeon dGPU cardwire drives: not queried there
            if isinstance(device, dict) and device.get("vendor") == "amd":
                return False, "missing"
            if not engine:
                return False, "unknown"
            if engine.get("policy") == "eco":
                return False, "off"
            if engine.get("policy") != "standard" or engine.get("runtime_status") != "active":
                return False, "asleep"
            return True, "ok"
        status = gpu.dgpu_runtime_status()
        if status == "active":
            return True, "ok"
        eco = hw.get_attr("dgpu_disable")
        if eco is not None and eco.current == 1:
            return False, "off"
        return False, "missing" if status is None else "asleep"

    def monitor_gpu_state(self) -> str:
        """The monitor's GPU state, answered outside self.lock. With cardwire it uses the gpu.state() that
        status() last saw; when that is old, it asks only if self.lock is free, so a GPU switch in progress
        never holds up the graphs and the cardwire client is never touched without the lock."""
        ultimate = (hw.get_attr("gpu_mux_mode") or hw.Attr("", None)).current == 0
        state = None
        if gpu.gpu_engine.selected() and not ultimate:
            seen = self.gpu_state_seen
            if seen is not None and 0 <= time.monotonic() - seen[0] < MONITOR_GPU_STATE_S:
                state = seen[1]
            elif self.lock.acquire(blocking=False):
                try:
                    state = gpu.state() if gpu.supported() else None
                    self.gpu_state_seen = (time.monotonic(), state)
                except (OSError, ValueError, KeyError, TypeError):
                    state = None
                finally:
                    self.lock.release()
            else:
                return "unknown"
        awake, reason = self.dgpu_awake(state, ultimate)
        if awake and gpu.gpu_engine.selected() and not ultimate:
            # the cardwire state can be up to MONITOR_GPU_STATE_S old: sysfs has the last word (a read
            # that never wakes the card), so a dGPU that went to sleep since then gets no nvidia-smi call
            status = gpu.dgpu_runtime_status()
            if status != "active":
                return "missing" if status is None else "asleep"
        if awake and not ultimate and not hw.ac_online():
            return "battery"  # every nvidia-smi call delays the dGPU's sleep in hybrid on battery
        return reason

    def sampler(self) -> monitor.Sampler:
        with MONITOR_INIT_LOCK:
            if self.monitor_sampler is None:
                self.monitor_sampler = monitor.Sampler()
            return self.monitor_sampler

    def monitor_sample(self, gpu_wanted: bool = True, fresh: bool = False) -> dict:
        out = self.sampler().sample(self.monitor_gpu_state() if gpu_wanted else "skipped", fresh=fresh)
        if out["gpu_temp"] is not None:
            # the same reading serves status(): no second nvidia-smi call while the window is open
            self.gpu_temp_cache = (time.monotonic(), round(out["gpu_temp"]))
        return out

    # ---- apply all settings ----------------------------------------------------

    def apply_extras(self) -> None:
        self.aura_direct = False  # boot/resume resets the keyboard's direct mode
        self.aura_fan_shown = None
        c = self.cfg
        steps = [
            ("charge_limit", lambda v: hw.set_charge_limit(v)),
            ("kbd_brightness", lambda v: hw.set_kbd_brightness(v)),
            ("overdrive", lambda v: hw.set_attr("panel_overdrive", v)),
            # the light states before the lighting: sent once per service start (and when they change)
            ("kbd_power", lambda _v: self.apply_kbd_power(relight=False)),
            # a game or battery profile shown at this moment stays out of the keyboard's storage (see apply_aura)
            ("aura", lambda a: self.apply_aura(a, keep=not self.lighting_shown())),
            # USB ports come back switched on after a resume; False only switches remembered ports back on
            ("camera_off", self.apply_camera_off),
            ("status_led", lambda v: self.write_status_led(v) if c["status_led_control"] else None),
        ]
        for key, fn in steps:
            value = (self.effective_aura() if key == "aura" else
                     self.effective_brightness() if key == "kbd_brightness" else
                     self.wanted_charge_limit() if key == "charge_limit" else c[key])
            if value is None:
                continue
            try:
                fn(value)
            except (OSError, ValueError, KeyError) as e:
                self.set_notice(f"Could not apply {key}: {e}")
        self.apply_mem_sleep()

    def reapply(self, at_boot: bool = False) -> None:
        with self.lock:
            ac = hw.ac_online()
            if ac != getattr(self, "last_ac", ac):     # tests build a Daemon without __init__
                self.battery_override = None
            self.battery_kbd_ok = None
            if not ac:
                self.end_full_once("the charger is unplugged")
            self.last_ac = ac
            self.system_reapply(ac)
            self.apply_extras()
            error = self.switch_source_mode()
            if at_boot and self.source_mode_pending:
                self.set_notice(f"Could not apply the startup performance mode: {error}")
            if at_boot or gpu.gpu_engine.backend() == "cardwire":
                # Restore cardwire's saved policy on resume, independently of the charger.
                self.apply_gpu_target(self.cfg["gpu_target"])
            elif self.cfg["gpu_target"] == gpu.OPTIMIZED:
                # The charger may have changed during sleep on firmware.
                self.apply_gpu_target(gpu.OPTIMIZED)
            self.write_fn_lock()

    # ---- watcher ---------------------------------------------------------------

    def aura_kind(self) -> str | None:
        """Cache the kind; only an explicit keys apply retries an unanswered probe."""
        if self.aura_probed is None and aura.find_device() is not None:
            self.aura_probed = aura.probe() or ""
            log(f"keyboard: {self.aura_probed or 'kind unknown'}")
        elif self.aura_probed is None and aura.tuf_available():
            self.aura_probed = aura.TUF
            log("keyboard: tuf (firmware path)")
        return self.aura_probed or None

    def fan_led_color(self, layout: str | None) -> tuple[int, int, int] | None:
        if self.cfg["fan_led"] == "mode" and aura.has_fan_key(layout):
            return aura.FAN_KEY_COLORS[self.cfg.mode(self.cfg["mode"])["base"]]
        return None

    def apply_direct_aura(self, a: dict, layout: str, fan_color: tuple[int, int, int] | None,
                          *, follow_color: tuple[int, int, int] | None = None) -> None:
        fill = None
        extra = {}
        if a["mode"] == aura.KEYS:
            colors = a.get("keys", {})
        elif a["mode"] in aura.PAINT_MODES:
            colors, led_colors, fill = aura.paint_colors(a["mode"], layout, a["color"], a.get("color2"))
            if led_colors:
                extra["led_colors"] = led_colors
        else:
            color = follow_color if follow_color is not None else a["color"]
            fill = list(color)               # every slot, also the ones no key of the drawing maps to
            colors = dict.fromkeys(keylayout.LAYOUTS[layout]["leds"], fill)
        if fan_color is not None:
            colors = {**colors, "fan": list(fan_color)}
        initialize = not self.aura_direct
        self.aura_direct = False  # a partial write must initialize again on retry
        aura.apply_keys(colors, layout, initialize=initialize, fill=fill, **extra)
        self.aura_direct = True
        self.aura_fan_shown = fan_color

    def apply_paint_aura(self, a: dict, keep: bool = True) -> None:
        """Gradient and zone test: four zone colors on a four-zone keyboard, else direct colors key by key."""
        mode = a["mode"]
        kind = self.aura_kind()
        if kind == aura.ZONES:
            self.aura_direct = False
            aura.apply_zones(aura.paint_zones(mode, a["color"], a.get("color2")), keep=keep)
            return
        layout = aura.layout_for(kind)
        if layout is None:
            raise ValueError("this keyboard has no gradient or zone test")
        # the zone test keeps its own colors on the Fan key too
        self.apply_direct_aura(a, layout, self.fan_led_color(layout) if mode == aura.GRADIENT else None)

    def apply_aura(self, a: dict, *, follow_fallback=None, keep: bool = True) -> None:
        """Apply the requested effect now, refreshing any cached colors.

        keep=False does not store the effect in the keyboard: game lighting changes whenever a
        process appears or exits, which any user can cause, so it must not wear the keyboard's
        storage. Direct per-key colors and the follow modes are never stored anyway."""
        self.aura_shown = None
        self.aura_fan_shown = None
        mode = a["mode"]
        if mode in aura.FOLLOW_MODES:
            self.follow_aura(a, fallback=follow_fallback)
            return
        if mode == aura.AMBIENT:
            self.show_ambient_fallback(a)
            return

        if (mode == aura.KEYS or mode in aura.PAINT_MODES) and self.aura_probed == "":
            self.aura_probed = None
        if mode in aura.PAINT_MODES:
            self.apply_paint_aura(a, keep=keep)
            return
        layout = (aura.layout_for(self.aura_kind())
                  if mode == aura.KEYS or (mode == "static" and self.cfg["fan_led"] == "mode") else None)
        if mode == aura.KEYS and layout is None:
            raise ValueError("per-key colors are not supported on this keyboard")
        fan_color = self.fan_led_color(layout)
        if layout is not None and (mode == aura.KEYS or fan_color is not None):
            self.apply_direct_aura(a, layout, fan_color)
            return

        self.aura_direct = False
        if mode == aura.ZONES:
            aura.apply_zones(a["zones"], keep=keep)
        else:
            aura.apply(mode, tuple(a["color"]), tuple(a["color2"]) if a.get("color2") else None,
                       a.get("speed", "normal"), keep=keep)

    def show_ambient_fallback(self, a: dict) -> None:
        """Screen colors start from the saved color, which stays while no frame arrives. Never stored."""
        self.ambient_shown = None
        self.ambient_last = 0.0
        self.ambient_frame_at = None
        layout = aura.layout_for(self.aura_kind())
        if layout is not None:
            self.apply_direct_aura(a, layout, self.fan_led_color(layout))
            return
        self.aura_direct = False
        aura.show(tuple(a["color"]))

    def ambient_frame(self, cols) -> dict:
        """A few screen colors from the window, left to right. Written only while the lighting in use is
        "ambient"; otherwise the answer tells the window to stop capturing. Called with self.lock."""
        cols = aura.check_screen_colors(cols)
        a = self.effective_aura()
        if not a or a["mode"] != aura.AMBIENT:
            return {"active": False}
        now = time.monotonic()
        self.ambient_frame_at = now
        kind = self.aura_kind()
        gap = AMBIENT_MIN_GAP_TUF if kind == aura.TUF else AMBIENT_MIN_GAP
        wait = self.ambient_last + gap - now
        if wait > AMBIENT_GAP_SLACK:   # not written: the window sends these colors again after "retry" seconds
            return {"active": True, "written": False, "retry": round(wait, 3)}
        layout = aura.layout_for(kind)
        fan_color = self.fan_led_color(layout)
        shown = self.ambient_shown
        if shown is not None and len(shown) == len(cols) and fan_color == self.aura_fan_shown and all(
                max(abs(x - y) for x, y in zip(c, s)) < AURA_FOLLOW_STEP for c, s in zip(cols, shown)):
            return {"active": True, "written": True}   # already shown; a new Fan key color is written next frame
        mean = aura.mean_color(cols)
        self.ambient_shown = None  # a failed write is written again with the next frame
        if layout is None:
            self.aura_direct = False
            aura.show(mean)
            self.aura_fan_shown = None
        else:
            colors = aura.screen_key_colors(cols, layout)
            if fan_color is not None:
                colors["fan"] = list(fan_color)
            initialize = not self.aura_direct
            self.aura_direct = False
            aura.apply_keys(colors, layout, initialize=initialize, fill=list(mean))
            self.aura_direct = True
            self.aura_fan_shown = fan_color
        self.ambient_shown = cols
        self.ambient_last = now
        return {"active": True, "written": True}

    def ambient_status(self) -> dict:
        a = self.effective_aura()
        active = bool(a) and a["mode"] == aura.AMBIENT
        at = self.ambient_frame_at
        return {"ambient_active": active,
                "ambient_age": round(time.monotonic() - at, 1) if active and at is not None else None}

    def follow_aura(self, a: dict | None = None, *, fallback=None) -> None:
        """Refresh changing base colors and the Fan key on the effective lighting."""
        a = a if a is not None else self.effective_aura()
        if not a or a["mode"] not in aura.FAN_LED_MODES:
            return
        mode = a["mode"]
        layout = aura.layout_for(self.aura_kind()) if self.cfg["fan_led"] == "mode" else None
        fan_color = self.fan_led_color(layout)
        fan_changed = fan_color != self.aura_fan_shown
        if mode not in aura.FOLLOW_MODES:
            if layout is not None and fan_color is not None and fan_changed:
                self.apply_direct_aura(a, layout, fan_color)
            return

        color = aura.follow_color(
            mode,
            hw.temps().get("cpu") if mode == "heatmap" else None,
            hw.battery_info().get("capacity") if mode == "battery" else None,
            (gpu.state()["mode"] if gpu.supported() else "standard") if mode == "gpu" else None) or fallback
        shown = self.aura_shown
        if shown is not None and (color is None or max(abs(x - y) for x, y in zip(color, shown)) < AURA_FOLLOW_STEP):
            if not fan_changed:
                return
            color = shown
        if color is None:
            return
        if layout is not None and fan_color is not None:
            self.apply_direct_aura(a, layout, fan_color, follow_color=color)
        else:
            self.aura_direct = False
            aura.show(color)
            self.aura_fan_shown = None
        self.aura_shown = color

    def game_layer(self) -> bool:
        """A running game carries a keyboard profile (its own, or the game default)."""
        return bool(self.game_active and self.game_active.get("profile") is not None)

    def battery_layer(self) -> bool:
        """On battery with a keyboard profile set for it, on a keyboard Boreas can color."""
        if self.last_ac or self.cfg["battery_kbd_profile"] not in self.cfg["kbd_profiles"]:
            return False
        if self.battery_kbd_ok is None:  # a hidraw scan: asked once per re-evaluation, not once per tick
            self.battery_kbd_ok = aura.available()
        return self.battery_kbd_ok

    def lighting_layered(self) -> bool:
        """A temporary profile (game or battery) is in charge of the keyboard, or was until the user
        chose lighting by hand: persistent lighting edits must not interrupt either state."""
        return self.game_layer() or self.battery_layer()

    def effective_aura(self) -> dict | None:
        if self.game_layer():
            if not self.game_active.get("overridden"):
                return self.cfg["kbd_profiles"][self.game_active["profile"]]["aura"]
            return self.game_override[0] if self.game_override else self.cfg["aura"]
        if self.battery_layer():
            if self.battery_override is None:
                return self.cfg["kbd_profiles"][self.cfg["battery_kbd_profile"]]["aura"]
            return self.battery_override[0]
        return self.cfg["aura"]

    def source_brightness(self) -> int | None:
        """The user's own keyboard level for the power source: the battery level while unplugged, if one is set."""
        battery = None if self.last_ac else self.cfg["kbd_brightness_battery"]
        return battery if battery is not None else self.cfg["kbd_brightness"]

    def effective_brightness(self) -> int | None:
        if self.game_layer():
            if not self.game_active.get("overridden"):
                value = self.cfg["kbd_profiles"][self.game_active["profile"]]["brightness"]
                if value is not None:
                    return value
            return self.game_override[1] if self.game_override else self.cfg["kbd_brightness"]
        if self.battery_layer():
            if self.battery_override is None:
                value = self.cfg["kbd_profiles"][self.cfg["battery_kbd_profile"]]["brightness"]
                if value is not None:
                    return value
                return self.source_brightness()
            return self.battery_override[1]
        return self.source_brightness()

    def game_lighting_shown(self) -> bool:
        """The keyboard shows a game profile, not the user's own lighting."""
        return bool(self.game_layer() and not self.game_active.get("overridden"))

    def battery_lighting_shown(self) -> bool:
        """The keyboard shows the battery profile (a game profile, if any, has priority)."""
        return bool(not self.game_layer() and self.battery_layer() and self.battery_override is None)

    def lighting_shown(self) -> bool:
        return self.game_lighting_shown() or self.battery_lighting_shown()

    def lighting_key(self) -> tuple[str, str] | None:
        """Which temporary profile the keyboard shows right now; None = the user's own lighting."""
        if self.game_lighting_shown():
            return ("game", self.game_active["profile"])
        if self.battery_lighting_shown():
            return ("battery", self.cfg["battery_kbd_profile"])
        return None

    def override_game_lighting(self) -> None:
        """Explicit lighting edits win until this game exits (or, for the battery profile, until the
        power source changes), including after resume."""
        battery_shown = self.battery_lighting_shown()
        if self.game_layer():
            self.game_active["overridden"] = True
            self.game_override = (copy.deepcopy(self.cfg["aura"]), self.cfg["kbd_brightness"])
        # the battery profile is only overridden when it was shown (or already overridden): a game's
        # profile in charge meanwhile does not count, so the battery profile returns after the game
        if not self.last_ac and (self.battery_override is not None or battery_shown):
            self.battery_override = (copy.deepcopy(self.cfg["aura"]), self.cfg["kbd_brightness"])

    def refresh_lighting(self, before: tuple[str, str] | None, force: bool = False) -> None:
        """Write the lighting that should show now when the temporary profile in charge changed.
        before: lighting_key() from before the change. force: rewrite even if the key is the same."""
        after = self.lighting_key()
        if after == before and not force:
            return
        if after is not None:
            profile = self.cfg["kbd_profiles"][after[1]]
            lighting, brightness = profile["aura"], profile["brightness"]
            if brightness is None and after[0] == "battery":
                brightness = self.cfg["kbd_brightness_battery"]
        else:
            lighting, brightness = self.effective_aura(), self.effective_brightness()
        label = "game" if "game" in (before and before[0], after and after[0]) else "battery"
        self.apply_game_lighting(lighting, brightness, label)

    def active_game_binding(self) -> dict | None:
        """The public binding excludes memory-only override state."""
        return ({"match": self.game_active["match"], "profile": self.game_active["profile"],
                 "mode": self.game_mode_in_force()}
                if self.game_active else None)

    def effective_game(self, match) -> dict | None:
        """The running game's settings: its binding, with the game defaults filling what it leaves open."""
        binding = next((b for b in self.cfg["game_profiles"] if b["match"] == match), None) \
            if isinstance(match, str) else None
        if binding is None:
            return None
        profile = binding["profile"] if binding["profile"] is not None else self.cfg["game_profile"]
        if profile not in self.cfg["kbd_profiles"]:
            profile = None
        mode = binding.get("mode") if binding.get("mode") is not None else self.cfg["game_mode"]
        if mode is not None and not self.cfg.has_mode(mode):
            mode = None
        if profile is None and mode is None:
            return None  # a bound game that changes nothing counts as no game
        return {"match": binding["match"], "profile": profile, "mode": mode}

    def reevaluate_game(self) -> bool:
        """A binding or a game default changed: the running game takes the new settings at once.
        True when that wrote a mode."""
        return self.follow_game(self.game_seen)

    def follow_game(self, found_match: str | None | games.ScanResult) -> bool:
        """Called under self.lock after a procfs scan; the current bindings remain authoritative.
        True when the change wrote a mode."""
        if found_match is games.INCOMPLETE:
            return False
        target = self.effective_game(found_match)
        self.game_seen = found_match if any(b["match"] == found_match for b in self.cfg["game_profiles"]) else None
        current = ({"match": self.game_active["match"], "profile": self.game_active["profile"],
                    "mode": self.game_mode_id} if self.game_active else None)
        if target == current:
            return False
        lighting_before = self.lighting_key()
        mode_before = self.game_mode_in_force()
        had_layer = self.game_layer()
        # Record even a failed write, so a disconnected keyboard is not retried every scan.
        same_game = bool(target and current and target["match"] == current["match"])
        if target:
            kept = {key: self.game_active[key] for key in ("overridden",) if same_game and key in self.game_active}
            self.game_active = {"match": target["match"], "profile": target["profile"], **kept}
            self.game_mode_id = target["mode"]
            if not same_game:
                self.game_override = None
                self.game_mode_overridden = False
            log(f"game: {target['match']} (keyboard profile {target['profile']}, mode {target['mode']})")
        else:
            self.game_active = None
            self.battery_kbd_ok = None  # the game is over: ask the keyboard again
            self.game_override = None
            self.game_mode_id = None
            self.game_mode_overridden = False
            log("game: ended, restored persistent settings")
        self.refresh_lighting(lighting_before, force=had_layer and not self.game_layer())
        mode_after = self.game_mode_in_force()
        if mode_after is not None and mode_after != mode_before:
            try:
                self.apply_mode(mode_after)
                return True
            except OSError as e:
                self.set_notice(f"Could not apply the game performance mode: {e}")
        elif mode_after is None and mode_before is not None:
            return self.switch_source_mode() is None
        return False

    def apply_game_lighting(self, lighting: dict | None, brightness: int | None, label: str = "game") -> None:
        if label == "battery" and hw.kbd_brightness()[0] is None:
            brightness = None  # no backlight level to set: nothing to show, nothing to report
        for value, apply in ((lighting, lambda a: self.apply_aura(a, keep=False)),
                             (brightness, hw.set_kbd_brightness)):
            if value is not None:
                try:
                    apply(value)
                except (OSError, ValueError, KeyError) as e:
                    self.set_notice(f"Could not apply the {label} keyboard profile: {e}")

    def watch(self) -> None:
        next_game_scan = 0.0
        game_scan_stuck = False
        while True:
            try:
                self.settle_sleep(POLL_SECONDS)
            except Exception:
                log(traceback.format_exc())
            try:
                self.tick()
                if self.ticks % 30 == 1:
                    self.check_ryzenadj()
            except Exception:
                log(traceback.format_exc())
            try:
                with self.lock:
                    bindings = copy.deepcopy(self.cfg["game_profiles"])
                    effects = {b["match"]: self.effective_game(b["match"]) for b in bindings}
                    if not bindings and (self.game_active or self.game_seen):
                        self.follow_game(None)
                now = time.monotonic()
                if bindings and now >= next_game_scan:
                    next_game_scan = now + GAME_POLL_SECONDS
                    # bounded: one process can make its /proc entry block the read for ever
                    # games.scan answers with the first running match in list order: bindings that
                    # change something go first, so one that changes nothing (steam) cannot hide them.
                    ordered = game_scan_order(bindings, effects)
                    found = games.scan_bounded([b["match"] for b in ordered])
                    stuck = games.scan_bounded.stuck is True
                    if stuck != game_scan_stuck:
                        game_scan_stuck = stuck
                        log("game scan: a process entry does not answer, game profiles wait for it" if stuck
                            else "game scan: answering again")
                    with self.lock:
                        # A socket command may have removed/rebound a game during the scan.
                        if bindings == self.cfg["game_profiles"]:
                            self.follow_game(found)
            except Exception:
                log(traceback.format_exc())

    def settle_sleep(self, seconds: float) -> None:
        """The feedback controller runs at most once per second."""
        time.sleep(seconds)

    # ---- one-time full charge --------------------------------------------------

    def wanted_charge_limit(self) -> int | None:
        """The limit every rewrite uses: 100 during a one-time full charge, else the saved one."""
        return 100 if self.full_once else self.cfg["charge_limit"]

    def end_full_once(self, reason: str) -> None:
        """Back to the saved limit (or, with none saved, the one the hardware held before)."""
        if not self.full_once:
            return
        self.full_once = False
        limit = self.cfg["charge_limit"] if self.cfg["charge_limit"] is not None else self.full_once_restore
        self.full_once_restore = None
        log(f"one-time full charge ended: {reason}")
        if limit is not None:
            try:
                hw.set_charge_limit(limit)
            except (OSError, ValueError) as e:
                self.set_notice(f"Could not restore the charge limit: {e}")

    def maintain_full_once(self, ac: bool) -> None:
        if not self.full_once:
            return
        info = hw.battery_info()
        if not ac:
            self.end_full_once("the charger is unplugged")
        elif info.get("status") == "Full" or (info.get("capacity") or 0) >= 100:
            self.end_full_once("the battery is full")

    def tick(self) -> None:
        self.system_tick()
        ac = hw.ac_online()
        if ac != self.last_ac:
            # wait until the power source settles (at least 2 s);
            # some models also change the profile themselves on AC. Wait outside the lock.
            time.sleep(2)
            if hw.ac_online() != ac:
                return
        elif self.usbc_tick(ac):  # barrel <--> USB-C without an AC change
            return
        with self.lock:
            self.maintain_full_once(ac)
            if ac != self.last_ac:
                log(f"power source: {'AC' if ac else 'battery'}")
                limit = self.wanted_charge_limit()
                if ac and limit is not None:
                    try:
                        hw.set_charge_limit(limit)
                    except (OSError, ValueError) as e:
                        log(f"could not reapply charge_limit on AC: {e}")
                lighting_before = self.lighting_key()
                if not ac and self.cfg["kbd_brightness"] is None:
                    self.kbd_ac_level = hw.kbd_brightness()[0]   # what to give back when plugged in again
                self.last_ac = ac
                self.system_source_changed(ac)
                self.battery_override = None
                self.battery_kbd_ok = None
                try:   # On battery replaces Awake while unplugged; first, so the lighting is written once
                    power_sent = self.apply_kbd_power(relight=False)
                except (OSError, ValueError, KeyError) as e:
                    power_sent = False
                    log(f"could not apply the keyboard light states: {e}")
                lighting_changes = self.lighting_key() != lighting_before
                self.refresh_lighting(lighting_before)
                if power_sent and not lighting_changes:
                    self.relight_after_power()
                self.follow_source_brightness(lighting_before)
                self.switch_source_mode()
                self.powerd_kick()
                if gpu.gpu_engine.backend() != "cardwire" and self.cfg["gpu_target"] == gpu.OPTIMIZED:
                    self.apply_gpu_target(gpu.OPTIMIZED)
                self.cfg.save()
                return

            self.ticks += 1
            self.retry_cardwire()
            if self.ticks % ECO_RETRY_TICKS == 0 and self.eco_pending():
                try:
                    with self.no_nvidia_smi():
                        gpu.set_eco(True)
                    self.set_notice("The postponed Eco mode has been applied.")
                except gpu.GpuBusy:
                    pass
                except (OSError, ValueError, subprocess.SubprocessError) as e:
                    # not a busy dGPU: retrying every 15 s would only repeat the error
                    self.eco_stuck = True
                    self.set_notice(f"Could not apply the postponed Eco mode: {e}")

            profile = hw.get_profile()
            if profile and profile != self.last_profile:
                # changed by Fn+F5 (kernel) or KDE / power-profiles-daemon
                mode_id, exact = self.cfg.mode_for_profile(profile, self.cfg["mode"])
                log(f"profile changed externally: {profile}")
                self.cfg[self.source_key()] = mode_id
                self.override_game_mode()
                # No mode uses that profile: the next mode in the Fn+F5 order writes its own.
                self.apply_mode(mode_id, write_profile=not exact, external_profile=exact)
                self.cfg.save()
            # after the Fn+F5 check: a key press in the same second is the newer choice
            if self.source_mode_pending and self.ticks % ECO_RETRY_TICKS == 0:
                self.switch_source_mode()
                if not self.source_mode_pending:
                    self.cfg.save()

            self.maintain_cpu_temp()
            self.maintain_limits()
            self.watch_tick_at = time.monotonic()
            tuner = getattr(self, "tuner", None)
            # switched off, there is work left only until the CPU has taken the offset back
            left = tuner is not None and (tuner.active or tuner.pending_since is not None)
            if tuner is not None and (self.tuning_enabled() or left) and not self.stopping:
                self.tuner.tick()
                self.log_tuning_events()
            self.track_temp()
            self.watch_dgpu()
            try:
                self.follow_aura()
            except (OSError, ValueError, KeyError) as e:
                if self.aura_follow_error != str(e):  # an unplugged keyboard is reported once, not every second
                    self.aura_follow_error = str(e)
                    log(f"keyboard color: {e}")
            else:
                self.aura_follow_error = ""
            try:
                self.maintain_kbd_light()
            except (OSError, ValueError) as e:
                log(f"keyboard light: {e}")

    # ---- keyboard light: power source, screen off, light states -----------------

    def follow_source_brightness(self, lighting_before) -> None:
        """After a plug or unplug: the user's own level for the new source (item: battery level), when no
        temporary profile decides it (refresh_lighting wrote that one)."""
        if (self.cfg["kbd_brightness_battery"] is None or lighting_before is not None
                or self.lighting_key() is not None or self.game_layer()):
            return
        level = self.effective_brightness()
        if level is None and self.last_ac:
            level = getattr(self, "kbd_ac_level", None)
        if level is None:
            return
        try:
            hw.set_kbd_brightness(level)
        except (OSError, ValueError) as e:
            log(f"could not apply the keyboard brightness: {e}")

    def maintain_kbd_light(self) -> None:
        """Keep the keyboard lit while the screen is off (kbd_keep_lit). The level to give back is the last
        one above 0 read while the screen was on: KDE puts the light out while the screen still says On
        (dimming, and just before the screen goes off), so a 0 read then is not the user's choice. A light
        put out with the Fn keys stays out where the LED reports key changes (brightness_hw_changed)."""
        if not self.cfg["kbd_keep_lit"]:
            self.screen_was_awake = None      # nothing is read while the option is off
            return
        awake = hw.screen_awake()
        level = hw.kbd_brightness()[0]
        was = getattr(self, "screen_was_awake", None)      # tests build a Daemon without __init__
        self.screen_was_awake = awake
        if level is None or awake is None:
            return
        woke = awake is True and was is False
        if awake is True and not woke:
            keys = hw.kbd_hw_changed()
            if level > 0:
                self.kbd_awake_level = level   # never a level read on the waking tick or written while off
                self.kbd_fn_off = False
            elif keys == 0 and keys != getattr(self, "kbd_keys_seen", -1):
                self.kbd_fn_off = True         # the keys themselves just put it out
            self.kbd_keys_seen = keys
        if level == 0 and (awake is False or woke) and not getattr(self, "kbd_fn_off", False):
            want = getattr(self, "kbd_awake_level", None)
            if want is None:                   # the service started with the screen off
                want = self.effective_brightness()
            if want:
                hw.set_kbd_brightness(want)

    def kbd_power_zones(self) -> list[str]:
        return aura.power_zones(self.aura_kind())

    def apply_kbd_power(self, relight: bool = True) -> bool:
        """Send the stored light states when they differ from the ones last sent: they are kept in the
        keyboard, so they are not rewritten at every wake. True when they were sent."""
        table = self.cfg["kbd_power"]
        if table is None or not self.kbd_power_zones():
            return False
        message = aura.power_message(table, self.last_ac)
        if message == getattr(self, "kbd_power_sent", None):
            return False
        aura.apply_power(table, self.last_ac)
        self.kbd_power_sent = message
        self.aura_direct = False   # the report drops the keyboard's direct colors
        if relight:
            self.relight_after_power()
        return True

    def relight_after_power(self) -> None:
        """A light state change drops the keyboard's direct colors: show the lighting again (not stored)."""
        self.aura_direct = False
        a = self.effective_aura()
        if a is None:
            return
        try:
            self.apply_aura(a, keep=False)
        except (OSError, ValueError, KeyError) as e:
            log(f"keyboard color: {e}")

    def maintain_limits(self) -> None:
        """Every reapply_seconds: write the mode's power limits and fan curves again where the
        firmware has changed them. Off (0) by default."""
        every = self.cfg.data.get("reapply_seconds") or 0
        if not every or self.stopping or self.source_mode_pending:
            return
        now = time.monotonic()
        if now - self.limits_checked_at < every:
            return
        self.limits_checked_at = now
        n = self.reapply_limits()
        if n:
            self.limits_rewrites += n
            log(f"limits rewritten: {n} value(s) had been changed by the firmware")

    def controller_owns_power(self) -> bool:
        """The temperature controller is moving the CPU power limits itself (power-feedback)."""
        return (self.cpu.target is not None and self.cpu.state in ("active", "limited")
                and self.cpu.active_backend != "smu-bridge")

    def reapply_limits(self) -> int:
        """Rewrite what differs from what the running mode wrote; the number of values rewritten.
        The firmware profile is never written here: that write itself resets the power limits."""
        n = 0
        with self.cpu_lock:
            m = self.cfg.mode(self.cfg["mode"])
            for fan in fans.available_fans():
                wanted = self.__dict__.get("written_curves", {}).get(fan)
                if not wanted:
                    continue  # the firmware's own curve runs: nothing of Boreas's to restore
                try:
                    if fans.is_enabled(fan) and fans.read_points(fan) == fans.curve_points(wanted):
                        continue
                    fans.write_curve(fan, wanted)
                    n += 1
                except (OSError, ValueError) as e:
                    log(f"limit check: {fan} fan curve: {e}")
            wanted, _battery = self.wanted_power(m, quiet=True)
            owned = self.controller_owns_power()
            for name, value in wanted.items():
                if owned and name in thermal.POWER_ATTRS:
                    continue  # the temperature controller holds these and re-asserts them itself
                try:
                    a = hw.get_attr(name)
                    if a is None or a.current is None:
                        continue
                    if a.min is not None and a.max is not None and a.min == a.max and not a.choices:
                        continue  # no adjustable range right now (hw.set_attr skips it too)
                    value = int(value)
                    if a.min is not None:
                        value = max(value, a.min)
                    if a.max is not None:
                        value = min(value, a.max)
                    if a.current == value:
                        self.apply_errors.pop(name, None)
                        continue
                    if hw.set_attr(name, value):
                        self.apply_errors.pop(name, None)
                        n += 1
                        if name not in ALWAYS_ATTRS:
                            self.custom_power = True
                except (OSError, ValueError) as e:
                    log(f"limit check: {name}: {e}")
        return n

    def shutdown(self) -> None:
        """Give the CPU controller's power limits back for good: the watcher, the fallback and
        requests still in flight must not start the controller again after this. CPU tuning puts
        the Curve Optimizer offset back to 0; SMU power limits it wrote cannot be reset without a
        profile write and stay until the restart (kept in the tuner's HELD file, so the next
        start of the service still knows them; docs/cpu-smu.md)."""
        with self.lock, self.cpu_lock:
            self.stopping = True
            self.key_listener.stop()
            self.fan_presses.clear()
            with self.key_condition:
                self.key_condition.notify_all()
            self.cpu.stop()
            self.log_thermal_events()
            self.report_thermal_error()
            self.system_shutdown()
            if hw.cpu_threads_info() is not None:
                try:
                    self.set_cpu_threads(None)  # a stopped service never leaves its own CPUs offline
                except OSError as e:
                    log(f"could not bring every CPU back online: {e}")
            tuner = getattr(self, "tuner", None)
            if tuner is not None:
                tuner.shutdown()
                self.log_tuning_events()
            if self.gpu_tuner is not None:
                self.gpu_tuner.clean_stop()

    def cpu_temp_status(self) -> dict | None:
        with self.cpu_lock:
            return self.cpu.status() if self.cpu.supported() or self.cpu.error else None

    def track_temp(self) -> None:
        t = hw.temps().get("cpu")
        if t is None:
            return
        m = self.cfg.mode(self.cfg["mode"])
        if self.temp_peak is None or t > self.temp_peak["max"]:
            self.temp_peak = {"max": t, "at": time.strftime("%d.%m %H:%M:%S"), "mode": m["name"]}
        limit = m.get("cpu_temp")
        lowered = limit is not None and thermal.MIN_TEMP <= limit < thermal.DEFAULT_TEMP
        threshold = min(HOT_TEMP, limit + HOT_OVER_LIMIT) if lowered else HOT_TEMP
        if self.hot is not None and self.hot["threshold"] != threshold:
            # The mode or its target changed: the episode was measured against the old threshold.
            # Close it, so the new one is judged (and logged) on its own.
            log(f"high temperature ended: peak {self.hot['max']}°C, "
                f"{time.monotonic() - self.hot['start']:.0f} s (threshold changed to {threshold})")
            self.end_hot_notice()
            self.hot = None
        now = time.monotonic()
        noticed_limit = limit if lowered else None
        if self.hot is None:
            if t >= threshold:
                self.hot = {"threshold": threshold, "max": t, "start": now,
                            "limit": noticed_limit, "since": now}
                fans_rpm = ", ".join(f"{k} {v}" for k, v in hw.fan_rpms().items())
                log(f"high temperature: CPU {t}°C (threshold {threshold}, mode {m['name']}, "
                    f"limit {limit if lowered else 'default'}, fan {fans_rpm or '?'} rpm)")
            return
        self.hot["max"] = max(self.hot["max"], t)
        if self.hot["limit"] != noticed_limit:
            # Another limit with the same threshold (90-95 °C, or none): the episode goes on, but the
            # notice names a limit, so its minute starts again and the old one comes down.
            self.end_hot_notice()
            self.hot.update(limit=noticed_limit, since=now, noticed=False)
        if t <= self.hot["threshold"] - HOT_HYSTERESIS:
            log(f"high temperature ended: peak {self.hot['max']}°C, "
                f"{now - self.hot['start']:.0f} s")
            self.end_hot_notice()
            self.hot = None
        elif (lowered and t >= threshold and not self.hot.get("noticed") and self.notice == ""
              and now - self.hot["since"] >= HOT_NOTICE_AFTER):
            # Once per episode, and never over another notice: a dismissed one stays dismissed.
            self.hot["noticed"] = True
            self.set_notice(f"CPU at {int(round(t))} °C: this mode's {int(limit)} °C limit is not being held")

    def end_hot_notice(self) -> None:
        """Take the 'limit not held' notice down when its episode is over; other notices stay."""
        if self.notice.startswith("CPU at ") and self.notice.endswith(" limit is not being held"):
            self.notice = ""

    # ---- status ----------------------------------------------------------------

    def battery_status(self) -> dict:
        info = hw.battery_info()
        if info:
            info["full_once"] = self.full_once
        return info

    def status(self) -> dict:
        c = self.cfg
        attrs = {}
        for name in (*hw.PPT_ATTRS, *hw.NV_ATTRS, *hw.NV_READONLY, "panel_overdrive", "charge_mode", "boot_sound"):
            a = hw.get_attr(name)
            if a is not None:
                attrs[name] = a.to_dict()
        kb, kb_max = hw.kbd_brightness()
        t = hw.temps()
        g = gpu.state() if gpu.supported() else None
        self.gpu_state_seen = (time.monotonic(), g)
        gt = self.gpu_temp(g)
        if gt is not None:
            t["gpu"] = gt
        devices = self.device_status()
        aura_device = aura.available()
        return {
            "version": __version__,
            "mode": c["mode"],
            "modes": [{"id": i, "name": c.mode(i)["name"], "base": c.mode(i)["base"],
                       "builtin": i in BUILTIN, "fw_profile": c.mode(i).get("fw_profile")} for i in c.mode_list()],
            "profile_choices": hw.profile_choices_normalized(),
            "mode_ac": c["mode_ac"],
            "mode_battery": c["mode_battery"],
            "profile": hw.get_profile(),
            "ac": hw.ac_online(),
            "battery": self.battery_status(),
            "fans": hw.fan_rpms(),
            "fan_curves": fans.available_fans(),
            "temps": t,
            "gpu": g,
            "gpu_target": c["gpu_target"],
            "kbd": {"brightness": kb, "max": kb_max},
            "aura": c["aura"],
            "kbd_profile_active": c["kbd_profile_active"],
            # Canonical decimal IDs sort numerically without an integer conversion size limit.
            "kbd_profiles": [{"id": key, "name": p["name"], "brightness": p["brightness"],
                              "mode": p["aura"]["mode"]}
                             for key, p in sorted(c["kbd_profiles"].items(), key=lambda item: (len(item[0]), item[0]))],
            "game_profiles": copy.deepcopy(c["game_profiles"]),
            "game_mode": c["game_mode"],
            "game_profile": c["game_profile"],
            "game_rules": True,     # this service takes @any, @steam: and @path: rules
            "battery_kbd_profile": c["battery_kbd_profile"],
            "game_active": self.active_game_binding(),
            "aura_device": aura_device,
            "aura_modes": aura.modes_for(self.aura_kind()),
            "aura_layout": aura.layout_for(self.aura_kind()),
            "aura_one_color": self.aura_kind() == aura.TUF,
            "attrs": attrs,
            "custom_power": self.custom_power,
            "cpu_boost_supported": hw.cpu_boost_supported(),
            "cpu_governors": hw.cpu_governor_choices(),
            "cpu_policy": {"governor": hw.cpu_governor(), "epp": hw.cpu_epp(), "boost": hw.cpu_boost_enabled()},
            "cpu_epp_choices": hw.cpu_epp_choices(),
            "cpu_threads": hw.cpu_threads_info(),
            "reapply_seconds": c["reapply_seconds"],
            "limits_rewrites": self.limits_rewrites,
            "cpu_temp": self.cpu_temp_status(),
            "tuning": self.tuner.status(self.tuning_enabled()) if getattr(self, "tuner", None) else None,
            "temp_peak": self.temp_peak,
            "notice": self.shown_notice(),
            "rog_key": c["rog_key"],
            "fan_key": c["fan_key"],
            "aura_key": c["aura_key"],
            "fan_led": c["fan_led"],
            "fan_response": self.fan_response_status(),
            "keys_listening": self.key_listener.listening,
            "gpu_tune": self.gpu_tuner.status() if self.gpu_tuner is not None else None,
            **self.ambient_status(),
            "fn_lock": {"available": self.fn_lock_available(), "value": c["fn_lock"]},
            "key_actions": self.service_key_actions(attrs, kb, aura_device, devices),
            "devices": devices,
            "status_led": self.status_led_status(),
            "status_led_control": c["status_led_control"],
            "backlight": hw.backlight(),
            **self.system_status(attrs),
            **self.keyboard_light_status(),
        }

    def screen_awake_cached(self) -> bool | None:
        """hw.screen_awake() read at most every 10 s: status is asked for every second."""
        at, value = getattr(self, "screen_awake_cache", (None, None))
        now = time.monotonic()
        if at is None or now - at >= 10:
            value = hw.screen_awake()
            self.screen_awake_cache = (now, value)
        return value

    def keyboard_light_status(self) -> dict:
        c = self.cfg
        return {
            "kbd_keep_lit": c["kbd_keep_lit"],
            "screen_awake": self.screen_awake_cached(),   # None: the screen does not say, the option cannot work
            # never set in Boreas: on battery, the level from before unplugging (what plugging in gives back)
            "kbd_brightness_ac": c["kbd_brightness"] if c["kbd_brightness"] is not None or self.last_ac
            else getattr(self, "kbd_ac_level", None),
            "kbd_brightness_battery": c["kbd_brightness_battery"],
            "kbd_power": copy.deepcopy(c["kbd_power"]) or aura.default_power_table(),
            "kbd_power_zones": self.kbd_power_zones(),
        }

    # ---- hardware switches -----------------------------------------------------

    def device_status(self) -> dict:
        """None for a device that is not there (the UI hides its switch)."""
        return {"camera": hw.camera_enabled(self.cfg["camera_ports"]),
                "touchpad": hw.input_enabled("touchpad"),
                "touchscreen": hw.input_enabled("touchscreen")}

    def apply_camera_off(self, off: bool) -> None:
        c = self.cfg
        if off:
            ports = self.kept_camera_ports(hw.set_camera(False, c["camera_ports"]))
            if ports != c["camera_ports"]:
                c["camera_ports"] = ports
                c.save()
        elif c["camera_ports"]:
            hw.set_camera(True, c["camera_ports"])

    @staticmethod
    def kept_camera_ports(ports: list[str]) -> list[str]:
        """The ports just written: the ones found now and the usable ones remembered from before (a second
        camera already off stays in the list, so switching on reaches it too)."""
        return [port for port in ports if hw.valid_camera_port(port)][:hw.MAX_CAMERA_PORTS]

    def set_device(self, name, enabled) -> None:
        if not isinstance(name, str) or name not in DEVICE_NAMES:
            raise ValueError("Invalid device name")
        if type(enabled) is not bool:
            raise ValueError("Invalid device setting")
        c = self.cfg
        if name != "camera":
            # not stored: a touchpad left off after a reboot with no mouse attached would strand the user
            hw.set_input_enabled(name, enabled)
            return
        ports = hw.set_camera(enabled, c["camera_ports"])
        c["camera_off"] = not enabled
        c["camera_ports"] = [] if enabled else self.kept_camera_ports(ports)
        c.save()

    def status_led_status(self) -> bool | None:
        """Only after the opt-in, and read from the firmware once: every status poll would be an ACPI call."""
        if not self.cfg["status_led_control"]:
            return None
        if not self.status_led_probed:
            self.status_led_probed = True
            self.status_led_state = hw.status_led()
        return self.status_led_state

    def write_status_led(self, on: bool) -> None:
        try:
            hw.set_status_led(on)
        finally:
            self.status_led_probed = False  # read again on the next status
        self.status_led_state = on
        self.status_led_probed = True

    def set_status_led_control(self, value) -> None:
        """The opt-in. Turning it off puts the LEDs back on if Boreas switched them off, and forgets them."""
        if type(value) is not bool:
            raise ValueError("Invalid status LED setting")
        c = self.cfg
        if not value and c["status_led_control"] and c["status_led"] is False:
            try:
                hw.set_status_led(True)
            except (OSError, ValueError) as e:
                log(f"status LEDs: could not switch them back on: {e}")
        c["status_led_control"] = value
        if not value:
            c["status_led"] = None
        self.status_led_probed = False
        self.status_led_state = None
        c.save()

    def handle_device_command(self, cmd: str, req: dict) -> dict:
        """Called with self.lock held."""
        c = self.cfg
        value = req.get("value")
        if cmd == "set_boot_sound":
            if type(value) is not int or value not in (0, 1):
                raise ValueError("Invalid boot sound setting")
            hw.set_attr("boot_sound", value)
            a = hw.get_attr("boot_sound")
            if a is None or a.current != value:
                raise OSError("The firmware did not accept the boot sound setting")
            return {}
        if cmd == "set_device":
            self.set_device(req.get("name"), req.get("enabled"))
            return {}
        if cmd == "set_status_led_control":
            self.set_status_led_control(value)
            return {}
        if cmd == "set_status_led":
            if type(value) is not bool:
                raise ValueError("Invalid status LED setting")
            if not c["status_led_control"]:
                raise ValueError("Status LED control is not enabled")
            self.write_status_led(value)
            c["status_led"] = value
            c.save()
            return {}
        if cmd == "set_backlight":
            hw.set_backlight_percent(req.get("percent"))
            return {}
        raise ValueError(f"Unknown command: {cmd}")

    # ---- keys ------------------------------------------------------------------

    def service_key_actions(self, attrs: dict, kb, aura_device: bool, devices: dict) -> list[str]:
        """The key actions the service can run on this laptop now (the UI hides the others)."""
        out = ["open", "next_mode", "none"]
        if "panel_overdrive" in attrs:
            out.append("overdrive")
        if kb is not None:
            out.append("kbd_brightness")
        if aura_device:
            out.append("next_effect")
        out += [name for name in ("camera", "touchpad") if devices.get(name) is not None]
        return out

    def emit_key_event(self, action: str, **data) -> None:
        """Hand a key action (or its result, for a notification) to the tray app's wait_key."""
        if self.key_events is None:
            return
        with self.key_condition:
            self.key_seq += 1
            self.key_events.append({"seq": self.key_seq, "action": action, **data})
            self.key_condition.notify_all()

    def run_key_action(self, action: str, label: str) -> None:
        """Called with self.lock held, from the key listener: an error is logged, never raised."""
        c = self.cfg
        try:
            if action == "overdrive":
                a = hw.get_attr("panel_overdrive")
                if a is None or a.current is None:
                    log(f"{label} key: panel overdrive is not available")
                    return
                new = 0 if a.current else 1
                self.handle({"cmd": "set_overdrive", "value": new})
                self.emit_key_event(action, value=new)
            elif action == "kbd_brightness":
                cur, mx = hw.kbd_brightness()
                if cur is None or not mx:
                    log(f"{label} key: no keyboard backlight")
                    return
                new = 0 if cur >= mx else cur + 1
                self.handle({"cmd": "set_kbd", "brightness": new})
                self.emit_key_event(action, value=new, max=mx)
            elif action == "next_effect":
                cycle = [m for m in aura.modes_for(self.aura_kind())
                         if m not in (aura.KEYS, aura.ZONES, aura.AMBIENT, *aura.FOLLOW_MODES, *aura.PAINT_MODES)]
                if not aura.available() or not cycle:
                    log(f"{label} key: no keyboard lighting")
                    return
                cur = self.effective_aura() or c["aura"] or {}
                i = cycle.index(cur["mode"]) if cur.get("mode") in cycle else -1
                mode = cycle[(i + 1) % len(cycle)]
                self.handle({"cmd": "set_aura", "mode": mode, "color": list(cur.get("color") or [255, 0, 0]),
                             "color2": cur.get("color2"), "speed": cur.get("speed", "normal")})
                self.emit_key_event(action, value=mode)
            elif action in ("camera", "touchpad"):
                on = (hw.camera_enabled(c["camera_ports"]) if action == "camera"
                      else hw.input_enabled("touchpad"))
                if on is None:
                    log(f"{label} key: no {action}")
                    return
                self.set_device(action, not on)
                self.emit_key_event(action, value=not on)
            elif action in GUI_ACTIONS:
                self.emit_key_event(action)
            else:
                return
            log(f"{label} key: {action}")
        except (OSError, ValueError, KeyError, TypeError) as e:
            self.set_notice(f"Could not apply {action}: {e}")

    def key_pressed(self, kind: str) -> None:
        if kind == "fnesc":
            self.fn_esc_pressed()
            return
        with self.lock:
            if kind + "_key" not in self.cfg.data:  # a key with no setting (yet)
                return
            action = self.cfg[kind + "_key"]
            now = time.monotonic()
            if (self.stopping or action == "none"
                    or now - self.key_last_press.get(kind, float("-inf")) < keys.DEBOUNCE_SECONDS):
                return
            self.key_last_press[kind] = now
            if kind == "fan" and action == "next_mode":
                profile = hw.get_profile()
                self.fan_presses.append((now + keys.FAN_WAIT_SECONDS, profile,
                                        profile != self.last_profile))
            elif action == "open":
                with self.key_condition:
                    self.open_counter += 1
                    self.key_condition.notify_all()
                log(f"{KEY_LABELS.get(kind, kind)} key: open window")
            elif action == "next_mode":
                self.cycle_key_mode(KEY_LABELS.get(kind, kind))
            else:
                self.run_key_action(action, KEY_LABELS.get(kind, kind))

    # ---- Fn lock ---------------------------------------------------------------

    def fn_lock_available(self) -> bool:
        """Whether the keyboard has an Fn lock Boreas can set; the descriptors are read once a minute."""
        now = time.monotonic()
        cached = getattr(self, "fn_lock_cache", None)
        if cached is None or now - cached[0] >= FN_LOCK_CACHE_SECONDS:
            cached = (now, fnlock.find_device() is not None)
            self.fn_lock_cache = cached
        return cached[1]

    def write_fn_lock(self) -> None:
        """Make the keyboard match the saved Fn lock. Never raises: the keyboard may be absent."""
        with self.lock:
            value = self.cfg["fn_lock"]
            if value is None or self.stopping:
                return
            try:
                fnlock.write(value)
            except (OSError, ValueError) as e:
                log(f"Fn lock: {e}")

    def fn_esc_pressed(self) -> None:
        """Fn+Esc flips the lock. Not debounced: every press is one flip, in the firmware (or hid-asus) too.
        Boreas flips its own copy and writes it, so the keyboard always ends at the state Boreas saved."""
        with self.lock:
            if self.stopping or self.cfg["fn_lock"] is None:
                return
            self.cfg["fn_lock"] = not self.cfg["fn_lock"]
            self.cfg.save()
            log(f"Fn+Esc: Fn lock {'on' if self.cfg['fn_lock'] else 'off'}")
        timer = threading.Timer(FN_LOCK_WRITE_DELAY, self.write_fn_lock)
        timer.daemon = True
        timer.start()

    def key_device_found(self, kind: str) -> None:
        """A keyboard that comes back (resume, re-plug) starts with the firmware's own Fn lock state."""
        if kind == "nkey" and self.cfg["fn_lock"] is not None:
            threading.Thread(target=self.write_fn_lock, daemon=True).start()

    def cycle_key_mode(self, label: str) -> None:
        # Called with self.lock, just like a cycle_mode socket request.
        self.set_mode(self.cfg.next_mode(self.cfg["mode"]))
        log(f"{label} key: next mode -> {self.cfg.mode(self.cfg['mode'])['name']}")

    def next_key_deadline(self) -> float | None:
        with self.lock:
            return self.fan_presses[0][0] if self.fan_presses else None

    def poll_keys(self) -> None:
        if not self.fan_presses:
            return
        with self.lock:
            profile = hw.get_profile()
            self.fan_presses = [(at, before, changed or profile != before)
                                for at, before, changed in self.fan_presses]
            while self.fan_presses and self.fan_presses[0][0] <= time.monotonic():
                _, _, changed = self.fan_presses.pop(0)
                if self.stopping or self.cfg["fan_key"] != "next_mode":
                    continue
                if changed:
                    log("fan key: kernel switched profile")
                    continue
                self.cycle_key_mode("fan")

    def wait_key(self, since, timeout, since_seq=None) -> dict:
        """since_seq (optional): also wake for key events newer than it, and return them. Without it the
        reply is the old {"open": n}."""
        if type(since) is not int or since < 0:
            raise ValueError("since must be a non-negative integer")
        if since_seq is not None and (type(since_seq) is not int or since_seq < 0):
            raise ValueError("since_seq must be a non-negative integer")
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout < 0:
            raise ValueError("timeout must be a non-negative number")
        with self.key_condition:
            self.key_condition.wait_for(
                lambda: (self.open_counter > since or self.stopping
                         or (since_seq is not None and self.key_seq != since_seq)),
                timeout=min(timeout, KEY_WAIT_MAX))
            if since_seq is None:
                return {"open": self.open_counter}
            events = [dict(e) for e in (self.key_events or ()) if e["seq"] > since_seq]
            return {"open": self.open_counter, "seq": self.key_seq, "events": events}

    # ---- commands --------------------------------------------------------------

    def game_mode_value(self, value, allow_none: bool = True) -> int | None:
        """A mode id from a request: None (when allowed) or an existing mode."""
        if value is None and allow_none:
            return None
        if type(value) is not int or not self.cfg.has_mode(value):
            raise ValueError(f"No such mode: {value}")
        return value

    def keyboard_profile_name(self, name, exclude: str | None = None) -> str:
        if not valid_profile_name(name):
            raise ValueError("Invalid keyboard profile name")
        name = name.strip()
        if any(key != exclude and p["name"].strip().casefold() == name.casefold()
               for key, p in self.cfg["kbd_profiles"].items()):
            raise ValueError("A keyboard profile with this name already exists")
        return name

    def next_keyboard_profile_id(self) -> str:
        profiles = self.cfg["kbd_profiles"]
        if len(profiles) >= MAX_KBD_PROFILES:
            raise ValueError("Too many keyboard profiles")
        largest = max(profiles, key=lambda k: (len(k), k), default="0")
        # Decimal increment also handles hand-edited IDs above Python's int digit limit.
        prefix = largest.rstrip("9")
        key = (prefix[:-1] + str(int(prefix[-1]) + 1)) if prefix else "1"
        return key + "0" * (len(largest) - len(prefix))

    def remember_base_lighting(self) -> None:
        """Called before a profile takes over from "No profile": keep what to go back to."""
        c = self.cfg
        if c["kbd_profile_active"] is None:
            c["kbd_base"] = ({"aura": copy.deepcopy(c["aura"]), "brightness": c["kbd_brightness"]}
                             if c["aura"] is not None else None)

    def leave_keyboard_profile(self, passive: bool = False) -> None:
        """ "No profile": back to the lighting from before. Unknown (older settings): leave it as it is.
        passive: not the user's own choice (the profile was deleted): while a game or battery profile is
        shown, only the saved lighting changes; the keyboard keeps showing the temporary profile."""
        c = self.cfg
        base = c["kbd_base"] if c["kbd_profile_active"] is not None else None
        c["kbd_profile_active"] = None
        if base:
            c["aura"] = copy.deepcopy(base["aura"])
            if base["brightness"] is not None:
                c["kbd_brightness"] = base["brightness"]
        c.save()
        if base and not (passive and self.lighting_shown()):
            # an explicit choice wins over a shown game or battery profile, like any lighting edit
            layered = self.lighting_layered()
            self.apply_aura(c["aura"])
            if base["brightness"] is not None:
                hw.set_kbd_brightness(c["kbd_brightness"])
            if layered:
                self.override_game_lighting()

    def apply_keyboard_profile(self, key: str) -> None:
        c = self.cfg
        profile = c["kbd_profiles"][key]
        self.remember_base_lighting()
        c["kbd_profile_active"] = key
        c["aura"] = copy.deepcopy(profile["aura"])
        if profile["brightness"] is not None:
            c["kbd_brightness"] = profile["brightness"]
        c.save()
        # An explicit choice wins over a shown game or battery profile, like any lighting edit.
        layered = self.lighting_layered()
        self.apply_aura(c["aura"])
        if profile["brightness"] is not None:
            hw.set_kbd_brightness(c["kbd_brightness"])
        if layered:
            self.override_game_lighting()

    def kbd_level_value(self, value, allow_none: bool) -> int | None:
        """A keyboard level from a request: 0..max (at most 3, what the settings file keeps), or None when allowed."""
        if value is None and allow_none:
            return None
        top = min(3, hw.kbd_brightness()[1] or 3)
        if type(value) is not int or not 0 <= value <= top:
            raise ValueError("Invalid brightness")
        return value

    def keyboard_light_command(self, cmd: str, req: dict) -> dict:
        """Called with self.lock: screen-off relight, plugged-in and battery levels, light states."""
        c = self.cfg
        if cmd == "set_kbd_keep_lit":
            value = req.get("value")
            if type(value) is not bool:
                raise ValueError("Invalid value for kbd_keep_lit")
            c["kbd_keep_lit"] = value
            c.save()
            return {}
        if cmd == "set_kbd_battery":
            c["kbd_brightness_battery"] = self.kbd_level_value(req.get("brightness"), allow_none=True)
            c.save()
            if not self.last_ac and not self.lighting_layered():
                level = self.effective_brightness()
                if level is None:      # no plugged-in level saved: the one from before unplugging
                    level = getattr(self, "kbd_ac_level", None)
                if level is not None:
                    hw.set_kbd_brightness(level)
            return {}
        if cmd == "set_kbd_ac":
            # the Plugged in level, also while unplugged: written to the keyboard only when it is in use
            level = self.kbd_level_value(req.get("brightness"), allow_none=False)
            c["kbd_brightness"] = level
            if c["kbd_profile_active"] is not None:
                c["kbd_profiles"][c["kbd_profile_active"]]["brightness"] = level
            c.save()
            if self.effective_brightness() == level and not self.lighting_layered():
                hw.set_kbd_brightness(level)
            return {}
        # set_kbd_power: {"table": {zone: {state: bool}}} or None (all on again), or one cell
        # {"zone", "state", "on"} changed in the stored table here (no status read and write race)
        zones = self.kbd_power_zones()
        if not zones:
            raise ValueError("keyboard light states are not supported on this keyboard")
        if "zone" in req:
            zone, state, on = req.get("zone"), req.get("state"), req.get("on")
            if zone not in zones or state not in aura.POWER_STATES or type(on) is not bool:
                raise ValueError("invalid keyboard light states")
            table = kbd_power_table({zone: {state: on}}, strict=True, base=c["kbd_power"])
        elif req.get("table") is None:
            table = None
        else:
            value = req["table"]
            if isinstance(value, dict) and any(zone not in zones for zone in value):
                raise ValueError("invalid keyboard light states")
            table = kbd_power_table(value, strict=True, base=c["kbd_power"])
        if table is not None and all(all(states.values()) for states in table.values()):
            table = None
        sent = table or aura.default_power_table()
        aura.apply_power(sent, self.last_ac)          # first: a keyboard that refuses leaves nothing saved
        self.kbd_power_sent = aura.power_message(sent, self.last_ac)
        c["kbd_power"] = table
        c.save()
        self.relight_after_power()
        return {}

    def handle(self, req: dict) -> dict:
        cmd = req.get("cmd")
        c = self.cfg
        if cmd == "wait_key":
            return self.wait_key(req.get("since", 0), req.get("timeout", KEY_WAIT_MAX), req.get("since_seq"))
        if cmd == "processes":
            found = games.candidates_bounded()
            return {"processes": [] if found is games.INCOMPLETE else found}
        if cmd in ("gpu_holders", "gpu_kill", "gpu_switch_now"):
            return self.gpu_holder_command(cmd, req)
        if cmd == "monitor":
            # outside self.lock: a slow apply never stalls the graphs
            return self.monitor_sample(gpu_wanted=req.get("gpu") is not False, fresh=req.get("fresh") is True)
        if cmd == "diagnostics":
            # journalctl and dmesg can take seconds: only the status snapshot is taken under the lock
            with self.lock:
                snapshot = self.status()
            return {"text": diagnostics.build(snapshot, journal=req.get("journal") is not False)}
        if cmd == "gpu_live":
            # not under the lock: a slow driver must not hold up the other requests
            return self.gpu_tuner.live(hw.ac_online()) if self.gpu_tuner is not None else {"awake": False}
        with self.lock:
            if cmd in ("set_kbd", "set_aura") and "profile" in req and req["profile"] != c["kbd_profile_active"]:
                raise ValueError("The keyboard profile changed")
            if cmd == "status":
                return self.status()
            if cmd == "aura_frame":
                return self.ambient_frame(req.get("cols"))
            if cmd == "kbd_profile_save":
                name = req.get("name")
                if not valid_profile_name(name):
                    raise ValueError("Invalid keyboard profile name")
                if "id" in req and not isinstance(req["id"], str):
                    raise ValueError("Invalid keyboard profile id")
                # Lighting never set through Boreas: the window sends what its card shows.
                shown = None
                if c["aura"] is None:
                    if "aura" not in req:
                        raise ValueError("No keyboard lighting to save")
                    check = {"aura": dict(req["aura"]) if isinstance(req["aura"], dict) else None}
                    sanitize_aura(check)
                    if check["aura"] is None:
                        raise ValueError("invalid keyboard lighting settings")
                    shown = check["aura"]
                profiles = c["kbd_profiles"]
                key = req.get("id")
                new_key = key not in profiles
                if new_key:
                    name = self.keyboard_profile_name(name)
                    key = self.next_keyboard_profile_id()
                else:
                    name = self.keyboard_profile_name(name, exclude=key)
                if new_key:
                    self.remember_base_lighting()
                if shown is not None:
                    self.apply_aura(shown)          # first: a keyboard that refuses leaves nothing saved
                    c["aura"] = shown
                    self.override_game_lighting()
                if new_key:
                    c["kbd_profile_active"] = key
                profiles[key] = {"name": name.strip(), "aura": copy.deepcopy(c["aura"]),
                                 "brightness": c["kbd_brightness"]}
                c.save()
                if self.lighting_key() and self.lighting_key()[1] == key:
                    self.apply_game_lighting(profiles[key]["aura"], profiles[key]["brightness"],
                                             self.lighting_key()[0])
                return {"id": key}
            if cmd == "kbd_profile_apply" and "id" in req and req["id"] is None:
                self.leave_keyboard_profile()
                return {}
            if cmd in ("kbd_profile_apply", "kbd_profile_delete", "kbd_profile_rename", "kbd_profile_duplicate"):
                key = req.get("id")
                if not isinstance(key, str) or key not in c["kbd_profiles"]:
                    raise ValueError("Unknown keyboard profile")
                if cmd == "kbd_profile_apply":
                    self.apply_keyboard_profile(key)
                elif cmd == "kbd_profile_rename":
                    name = self.keyboard_profile_name(req.get("name"), exclude=key)
                    c["kbd_profiles"][key]["name"] = name
                    c.save()
                elif cmd == "kbd_profile_duplicate":
                    name = self.keyboard_profile_name(req.get("name"))
                    new_key = self.next_keyboard_profile_id()
                    c["kbd_profiles"][new_key] = {**copy.deepcopy(c["kbd_profiles"][key]), "name": name}
                    self.apply_keyboard_profile(new_key)
                    return {"id": new_key}
                else:
                    lighting_before = self.lighting_key()
                    del c["kbd_profiles"][key]
                    # a binding keeps its mode; it only loses the profile
                    for binding in c["game_profiles"]:
                        if binding["profile"] == key:
                            binding["profile"] = None
                    for name in ("game_profile", "battery_kbd_profile"):
                        if c[name] == key:
                            c[name] = None
                    if c["kbd_profile_active"] == key:
                        self.leave_keyboard_profile(passive=True)       # saves
                    else:
                        c.save()
                    if self.game_active and self.game_active["profile"] == key:
                        self.reevaluate_game()
                    elif lighting_before is not None and lighting_before[1] == key:
                        self.refresh_lighting(lighting_before)
                return {}
            if cmd in ("game_bind", "game_unbind"):
                match = normalize_game_match(req.get("match"))
                bindings = c["game_profiles"]
                if cmd == "game_bind":
                    key = req.get("profile")
                    if key is not None and (not isinstance(key, str) or key not in c["kbd_profiles"]):
                        raise ValueError("Unknown keyboard profile")
                    mode = self.game_mode_value(req.get("mode"))
                    binding = next((b for b in bindings if b["match"] == match), None)
                    if binding is not None:
                        binding["profile"], binding["mode"] = key, mode
                    else:
                        if len(bindings) >= MAX_GAME_PROFILES:
                            raise ValueError("Too many game profiles")
                        bindings.append({"match": match, "profile": key, "mode": mode})
                else:
                    c["game_profiles"] = [b for b in bindings if b["match"] != match]
                c.save()
                if (self.game_active and self.game_active["match"] == match) or self.game_seen == match:
                    self.reevaluate_game()     # also a running game that changed nothing until now
                return {}
            if cmd == "set_game_defaults":
                key = req.get("profile")
                if key is not None and (not isinstance(key, str) or key not in c["kbd_profiles"]):
                    raise ValueError("Unknown keyboard profile")
                c["game_mode"], c["game_profile"] = self.game_mode_value(req.get("mode")), key
                c.save()
                self.reevaluate_game()
                return {}
            if cmd == "set_battery_kbd_profile":
                key = req.get("profile")
                if key is not None and (not isinstance(key, str) or key not in c["kbd_profiles"]):
                    raise ValueError("Unknown keyboard profile")
                lighting_before = self.lighting_key()
                c["battery_kbd_profile"] = key
                self.battery_override = None
                self.battery_kbd_ok = None
                c.save()
                self.refresh_lighting(lighting_before)
                return {}
            if cmd == "set_source_mode":
                source = req.get("source")
                if source not in ("ac", "battery", "usbc"):
                    raise ValueError("Power source must be 'ac', 'battery' or 'usbc'")
                # None only for USB-C: the same mode as on AC
                mode = self.game_mode_value(req.get("mode"), allow_none=source == "usbc")
                key = "mode_" + source
                previous, slot_before, usbc_before = c[key], self.source_key(), self.usbc_active
                c[key] = mode
                if source == "usbc":
                    self.usbc_active = self.read_usbc(self.last_ac)
                slot = self.source_key()
                # apply when the slot that runs now changed, or its own mode did
                if (key == slot or slot != slot_before) and self.game_mode_in_force() is None:
                    try:
                        self.apply_mode(c[slot])
                    except OSError:
                        c[key] = previous  # a later save must not store a mode that never ran
                        self.usbc_active = usbc_before
                        raise
                c.save()
                return {}
            if cmd == "set_mode":
                if not c.has_mode(int(req["mode"])):
                    raise ValueError(f"No such mode: {req['mode']}")
                self.set_mode(int(req["mode"]))
                return {}
            if cmd == "cycle_mode":
                self.set_mode(c.next_mode(c["mode"], bool(req.get("back"))))
                return {"mode": c["mode"]}
            if cmd in ("set_rog_key", "set_fan_key", "set_aura_key"):
                key = cmd.removeprefix("set_")
                value = req.get("value")
                if not isinstance(value, str) or value not in KEY_ACTIONS[key]:
                    raise ValueError(f"Invalid value for {key}")
                c[key] = value
                if key == "fan_key" and value != "next_mode":
                    self.fan_presses.clear()
                c.save()
                return {}
            if cmd == "set_fn_lock":
                value = req.get("value")
                if value is not None and type(value) is not bool:
                    raise ValueError("Invalid Fn lock value")
                if value is not None:
                    try:
                        fnlock.write(value)  # a failure is raised and nothing is saved
                    except OSError as e:  # unplugged or refused: one log line, not a traceback
                        raise ValueError(f"Could not write Fn lock: {e.strerror or e}") from e
                c["fn_lock"] = value
                c.save()
                return {}
            if cmd == "set_fan_led":
                value = req.get("value")
                if value not in FAN_LED_VALUES:
                    raise ValueError("Invalid fan key color setting")
                previous = c["fan_led"]
                if value == previous:
                    c.save()
                    return {}
                a = self.effective_aura()
                c["fan_led"] = value
                try:
                    if a and a["mode"] in aura.FAN_LED_MODES and aura.has_fan_key(aura.layout_for(self.aura_kind())):
                        self.apply_aura(a, follow_fallback=self.aura_shown, keep=not self.lighting_shown())
                except (OSError, ValueError, KeyError):
                    c["fan_led"] = previous
                    raise
                c.save()
                return {}
            if cmd == "set_fan_response":
                return self.set_fan_response(req.get("on"))
            if cmd in ("get_mode", "update_mode") and not c.has_mode(int(req["mode"])):
                raise ValueError(f"No such mode: {req['mode']}")
            if cmd == "get_mode":
                return {"mode": c.mode(int(req["mode"]))}
            if cmd == "update_mode":
                mode_id = int(req["mode"])
                entry = c.mode(mode_id)
                check_mode_fields(req["data"])
                tune = req["data"].get("gpu_tune")
                if tune is not None:
                    gpu_tune.validate(tune, self.gpu_tuner.info if self.gpu_tuner is not None else None,
                                      entry.get("gpu_tune"))
                t = req["data"].get("cpu_temp")
                if t is not None and (type(t) is not int or not thermal.MIN_TEMP <= t <= thermal.DEFAULT_TEMP):
                    raise ValueError(f"CPU temperature limit must be {thermal.MIN_TEMP}..{thermal.DEFAULT_TEMP}")
                b = req["data"].get("cpu_boost")
                if b is not None and b not in hw.CPU_BOOST_MODES:
                    raise ValueError(f"Invalid CPU boost mode: {b}")
                g = req["data"].get("cpu_governor")
                if g is not None and g not in hw.CPU_GOVERNORS:
                    raise ValueError(f"Invalid CPU governor: {g}")
                self.check_cpu_fields(req["data"])
                f = req["data"].get("cpu_temp_floor_w")
                if f is not None:
                    a = hw.get_attr(thermal.POWER_ATTRS[0])
                    lo, hi = (a.min, a.max) if a and a.min is not None and a.max is not None else (1, 300)
                    if type(f) is not int or not lo <= f <= hi:
                        raise ValueError(f"CPU power floor must be {lo}..{hi} W")
                if "smu_limits" in req["data"]:
                    req["data"]["smu_limits"] = tuning.check_limits(req["data"]["smu_limits"])
                if "co_all" in req["data"]:
                    req["data"]["co_all"] = tuning.check_co(req["data"]["co_all"])
                # every curve is checked before the first field is stored
                curves = {k: fans.fix_curve(v) for k, v in req["data"].items() if k.startswith("fan_") and v}
                changed = set()
                for k, v in req["data"].items():
                    if k in entry and k != "base":
                        value = curves.get(k, v)
                        if entry[k] != value:
                            changed.add(k)
                        entry[k] = value
                c.save()
                written = set(req["data"]) - {"name"}  # a new name alone writes nothing

                def reply() -> dict:
                    # stored either way; "error" says what the hardware refused
                    error = self.mode_error(written) if mode_id == c["mode"] and written else ""
                    return {"mode": entry, **({"error": error} if error else {})}
                # An apply that failed has stored its fields, so the same request again changes nothing:
                # it is the user's retry and writes the whole mode.
                retry = bool(written) and not changed and bool(self.apply_errors)
                tuning_retry = bool(self.tuning_error(written))
                # Applying the GPU tuning is the user's own act: it also lifts the crash guard.
                gpu_explicit = bool({"gpu_apply", "gpu_tune"} & set(req["data"])) and (
                    bool(changed & {"gpu_apply", "gpu_tune"}) or (
                        self.gpu_tuner is not None and bool(self.gpu_tuner.blocked or self.gpu_tuner.error)))
                if mode_id == c["mode"] and (retry or not (changed == {"battery"} and self.last_ac)):
                    if self.last_ac:
                        changed.discard("battery")
                    # The UI also sends the unchanged fields. When only temperature, floor, boost or
                    # governor was edited, do not reset the profile and disturb the fan/power settings.
                    if retry or changed - {"cpu_temp", "cpu_temp_floor_w", "cpu_boost", "cpu_governor", "name",
                                  *HYST_KEYS, "cpu_epp", "cpu_cores", "smu_limits", "co_all",
                                  "gpu_apply", "gpu_tune"}:
                        if gpu_explicit:
                            self.apply_mode(mode_id, gpu_explicit=True)
                        else:
                            self.apply_mode(mode_id)
                        gpu_explicit = False  # apply_mode wrote the tuning
                    else:
                        if changed & {"smu_limits", "co_all"} or tuning_retry:
                            # a removed limit can only go back to the firmware's through a profile write
                            if self.apply_tuning(entry):
                                if gpu_explicit:
                                    self.apply_mode(mode_id, gpu_explicit=True)
                                else:
                                    self.apply_mode(mode_id)
                                return reply()
                        if changed & set(HYST_KEYS):
                            self.apply_fan_response(entry)
                        if changed & {"cpu_boost", "cpu_governor", "cpu_epp", "cpu_cores"}:
                            with self.cpu_lock:
                                self.apply_cpu_policy(entry)
                        if changed & {"cpu_temp", "cpu_temp_floor_w"} or not changed:
                            target = entry.get("cpu_temp")
                            enabled = target is not None and target < thermal.DEFAULT_TEMP
                            if enabled != (self.cpu.target is not None):
                                # Enabling/disabling may require or release a factory fan curve.
                                self.apply_mode(mode_id)
                            else:
                                self.apply_cpu_temp(target, entry)
                                if changed & {"cpu_temp", "cpu_temp_floor_w"}:
                                    floor = entry.get("cpu_temp_floor_w")
                                    log(f"cpu target: {target if enabled else 'default'}"
                                        f"{'°C' if enabled else ''} (mode {entry['name']})"
                                        f"{f' +floor {floor}W' if enabled and floor else ''}")
                    if gpu_explicit:
                        self.tune_gpu(entry, explicit=True)
                return reply()
            if cmd == "default_curve":
                fan = req["fan"]
                if fan not in fans.FANS:
                    raise ValueError(f"No such fan: {fan}")
                base = hw.effective_base(c.mode(int(req.get("mode", c["mode"]))))
                curve = self.factory_curves.get((base, fan))
                if not curve and base == hw.effective_base(c.mode(c["mode"])):
                    try:
                        # The read makes asus-wmi send the throttle policy again, which switches every
                        # custom curve off and resets the power limits: the whole mode has to be put
                        # back. The curve is a firmware constant per profile, so it is read once and
                        # opening the page again does not disturb a running mode.
                        curve = fans.factory_curve(fan)
                        self.apply_mode(c["mode"], write_profile=False)
                        if curve:
                            self.factory_curves[(base, fan)] = curve
                    except OSError:
                        curve = None
                if not curve:
                    curve = fans.DEFAULTS[base].get(fan, fans.DEFAULTS[base]["cpu"])
                return {"curve": curve}
            if cmd == "add_mode":
                new = c.add_mode(int(req.get("source", c["mode"])))
                c.save()
                return {"mode": new}
            if cmd == "remove_mode":
                c.remove_mode(int(req["mode"]))
                c.save()
                if not self.reevaluate_game():     # a game that asked for this mode no longer does
                    self.apply_mode(self.wanted_mode())
                return {}
            if cmd == "set_gpu":
                if req["target"] not in GPU_TARGETS:
                    raise ValueError(f"GPU mode must be one of {', '.join(GPU_TARGETS)}")
                if req["target"] == gpu.OPTIMIZED and gpu.gpu_engine.backend() == "cardwire":
                    raise ValueError("Optimized is not available with the cardwire backend")
                if req["target"] == gpu.SMART:
                    if gpu.gpu_engine.backend() != "cardwire":
                        raise ValueError("Smart mode needs the cardwire backend")
                    if 3 not in gpu.gpu_engine.get().available_modes(fresh=True):
                        raise ValueError("cardwire does not offer Smart mode on this device")
                if req["target"] in (gpu.ECO, gpu.OPTIMIZED) and not gpu.gpu_engine.selected():
                    # checked before saving: a refused target must not come back at the next boot
                    reason = gpu.eco_refusal(gpu.state())
                    if reason:
                        raise ValueError(reason)
                saved = c["gpu_target"]
                c["gpu_target"] = req["target"]
                c.save()
                try:
                    result = self.apply_gpu_target(req["target"], explicit=True)
                    self.powerd_after_gpu()  # leaving Eco starts nvidia-powerd again, also on battery
                    return result
                except Exception:
                    # A refused mode must not stay saved: a backend switch and the next
                    # boot would apply it. A postponed Eco returns normally and stays.
                    if c["gpu_target"] == req["target"]:
                        c["gpu_target"] = saved
                        c.save()
                    raise
            if cmd == "set_gpu_backend":
                return self.set_gpu_backend(req.get("backend"),
                                            start_cardwired=req.get("start_cardwired") is True)
            if cmd == "set_charge_limit":
                c["charge_limit"] = hw.set_charge_limit(int(req["value"]))
                self.full_once = False     # the new limit replaces the one-time full charge
                self.full_once_restore = None
                c.save()
                return {}
            if cmd == "charge_full_once":
                on = req.get("on")
                if type(on) is not bool:
                    raise ValueError("Invalid value for on")
                if on and not self.last_ac:
                    raise ValueError("Connect the charger first")    # the next tick would end it
                if on and not self.full_once:
                    limit = hw.battery_info().get("limit")
                    if limit is None:
                        raise ValueError("Charge limit is not supported on this device")
                    hw.set_charge_limit(100)
                    self.full_once, self.full_once_restore = True, limit
                    log("one-time full charge started")
                elif not on:
                    self.end_full_once("cancelled")
                return {}
            if cmd in ("set_kbd_keep_lit", "set_kbd_battery", "set_kbd_ac", "set_kbd_power"):
                return self.keyboard_light_command(cmd, req)
            if (cmd == "set_kbd" and not self.last_ac and c["kbd_brightness_battery"] is not None
                    and "profile" not in req and not self.lighting_layered()):
                # on battery with a battery level of its own, the slider sets that level
                c["kbd_brightness_battery"] = min(3, hw.set_kbd_brightness(int(req["brightness"])))
                c.save()
                return {}
            if cmd == "set_kbd":
                c["kbd_brightness"] = hw.set_kbd_brightness(int(req["brightness"]))
                if c["kbd_profile_active"] is not None:
                    c["kbd_profiles"][c["kbd_profile_active"]]["brightness"] = c["kbd_brightness"]
                c.save()
                self.override_game_lighting()
                if self.lighting_layered():
                    if c["aura"] is not None:
                        self.apply_aura(c["aura"])
                return {}
            if cmd == "set_aura":
                previous = c["aura"] or {}
                fields = {"color": [255, 0, 0], **previous, **req} if req["mode"] == aura.KEYS else req
                a = {"mode": req["mode"], "color": list(fields["color"]),
                     "color2": list(fields["color2"]) if fields.get("color2") else None,
                     "speed": fields.get("speed", "normal"),
                     "zones": [list(z) for z in fields["zones"]] if fields.get("zones") else None}
                if a["mode"] == aura.GRADIENT and not a["color2"]:
                    raise ValueError("gradient needs two colors")
                if "keys" in req:
                    aura.check_keys(req["keys"], "strix17")
                if "keys" in req or "keys" in previous or a["mode"] == aura.KEYS:
                    # Partial updates let the CLI change keys without a status/read/write race.
                    a["keys"] = {**previous.get("keys", {}), **req.get("keys", {})}
                check = {"aura": dict(a)}
                sanitize_aura(check)
                if check["aura"] is None:
                    raise ValueError("invalid keyboard lighting settings")
                self.apply_aura(a)
                c["aura"] = a
                if c["kbd_profile_active"] is not None:
                    c["kbd_profiles"][c["kbd_profile_active"]]["aura"] = copy.deepcopy(a)
                c.save()
                self.override_game_lighting()
                if self.lighting_layered():
                    if c["kbd_brightness"] is not None:
                        hw.set_kbd_brightness(c["kbd_brightness"])
                return {}
            if cmd == "set_reapply":
                value = req.get("value")
                if not valid_reapply_seconds(value):
                    raise ValueError("Invalid reapply interval")
                c["reapply_seconds"] = value
                self.limits_checked_at = 0.0  # the first check comes with the next tick
                c.save()
                return {}
            if cmd == "set_overdrive":
                hw.set_attr("panel_overdrive", int(req["value"]))
                c["overdrive"] = int(req["value"])
                c.save()
                return {}
            if cmd in ("set_boot_sound", "set_device", "set_status_led", "set_status_led_control", "set_backlight"):
                return self.handle_device_command(cmd, req)
            if cmd == "reapply":
                self.reapply(at_boot=bool(req.get("boot")))
                return {}
            if cmd == "tuning_enable":
                enabled = req.get("enabled")
                if not isinstance(enabled, bool):
                    raise ValueError("Invalid value for enabled")
                if enabled:
                    if self.tuner.bridge.caps() == 0 and self.tuner.bridge.module_old:
                        raise ValueError(tuning.MODULE_OLD)
                    if not self.tuner.supported():
                        raise ValueError(tuning.NOT_SUPPORTED)
                    c["cpu_tuning"] = True
                    c.save()
                    log("tuning: on")
                    self.apply_tuning(c.mode(c["mode"]))
                else:
                    c["cpu_tuning"] = False
                    c.save()
                    log("tuning: off")
                    if self.tuner.release():
                        self.apply_mode(c["mode"])
                    self.log_tuning_events()
                return {}
            if cmd == "tuning_resume":
                if not c["cpu_tuning"]:
                    raise ValueError("CPU tuning is off")
                self.tuner.resume()
                log("tuning: turned on again after a pause")
                self.apply_tuning(c.mode(c["mode"]))
                return {}
            if cmd == "gpu_recover":
                return self.recover_dgpu()
            if cmd == "clear_notice":
                if self.notice.startswith("ryzenadj is also writing"):
                    self.ryzenadj_dismissed = self.ryzenadj_seen
                self.notice = ""
                self.migration_notice = ""
                self.gpu_crash_notice = ""
                return {}
            reply = self.handle_system(cmd, req)
            if reply is not None:
                return reply
        raise ValueError(f"Unknown command: {cmd}")


class Handler(socketserver.StreamRequestHandler):
    # a client that connects and then sends nothing does not keep its thread forever
    timeout = IDLE_TIMEOUT

    def _read_request(self):
        line = bytearray()
        deadline = None
        while True:
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("Request timed out")
            if not self.pending:
                left = self.timeout if deadline is None else deadline - time.monotonic()
                if left is not None and left <= 0:
                    raise TimeoutError("Request timed out")
                self.connection.settimeout(left)
                self.pending = self.connection.recv(min(65536, MAX_REQUEST + 1 - len(line)))
                if not self.pending:
                    return bytes(line)
                if deadline is not None and time.monotonic() >= deadline:
                    raise TimeoutError("Request timed out")
            if deadline is None:
                deadline = time.monotonic() + REQUEST_TIMEOUT
            newline = self.pending.find(b"\n")
            take = len(self.pending) if newline < 0 else newline + 1
            take = min(take, MAX_REQUEST + 1 - len(line))
            line.extend(self.pending[:take])
            self.pending = self.pending[take:]
            if line.endswith(b"\n") or len(line) > MAX_REQUEST:
                return bytes(line)

    def handle(self):
        self.pending = b""
        while True:
            try:
                line = self._read_request()
                self.connection.settimeout(self.timeout)
            except OSError:  # idle/total request timeout, or the connection was reset
                return
            if not line:
                return
            if len(line) > MAX_REQUEST:
                self.wfile.write((json.dumps({"ok": False, "error": "Request too large"}) + "\n").encode())
                return
            req = None
            try:
                req = json.loads(line)
                if isinstance(req, dict):
                    # Only the kernel says who is calling: a client-sent "_uid" never survives.
                    req.pop("_uid", None)
                    uid = peer_uid(self.connection)
                    if uid is not None:
                        req["_uid"] = uid
                resp = {"ok": True, **(self.server.daemon_obj.handle(req) or {})}
            except ValueError as e:
                # A refused or malformed request is an answer, not a fault: one line, no traceback.
                cmd = req.get("cmd") if isinstance(req, dict) else None
                log(f"refused {cmd if isinstance(cmd, str) else 'request'}: {e}")
                resp = {"ok": False, "error": str(e)}
            except Exception as e:
                log(traceback.format_exc())
                resp = {"ok": False, "error": str(e)}
            try:
                self.wfile.write((json.dumps(resp) + "\n").encode())
                self.wfile.flush()
            except OSError:  # the window can cancel a wait_key request while quitting
                return


def peer_uid(connection) -> int | None:
    """The uid of the process on the other end of the Unix socket (SO_PEERCRED: pid, uid, gid)."""
    import socket
    import struct
    try:
        raw = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        return struct.unpack("3i", raw)[1]
    except (AttributeError, OSError, struct.error, TypeError):
        return None


# said to a client over MAX_CLIENTS before the connection is closed, so it does not read as a crash
TOO_MANY_CLIENTS = (json.dumps({"ok": False, "error": "Too many connections to boreasd, try again"}) + "\n").encode()


class Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def __init__(self, *args, **kwargs):
        self.client_slots = threading.BoundedSemaphore(MAX_CLIENTS)
        self.last_accept_warning = None
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        if not self.client_slots.acquire(blocking=False):
            try:
                request.sendall(TOO_MANY_CLIENTS)
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.client_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.client_slots.release()

    def get_request(self):
        try:
            return super().get_request()
        except OSError as exc:
            if exc.errno in (errno.EMFILE, errno.ENFILE):
                now = time.monotonic()
                if self.last_accept_warning is None or now - self.last_accept_warning >= 5:
                    log(f"Could not accept connection: {exc}")
                    self.last_accept_warning = now
                time.sleep(0.1)
            raise


def main() -> None:
    if not wait_for_hardware():
        log("asus-nb-wmi / platform_profile not found, starting anyway")
    d = Daemon()
    log(f"boreasd starting, profile={d.last_profile}, ac={d.last_ac}")
    # From the first write on: a stop during the (possibly long) boot application must also
    # give the power limits back and close the GPU client.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    server = None
    key_thread = None
    try:
        d.reapply(at_boot=True)

        try:
            os.unlink(SOCKET)
        except FileNotFoundError:
            pass
        server = Server(SOCKET, Handler)
        server.daemon_obj = d
        try:
            os.chown(SOCKET, 0, grp.getgrnam(SOCKET_GROUP).gr_gid)
            os.chmod(SOCKET, 0o660)
        except (KeyError, PermissionError):
            os.chmod(SOCKET, 0o600)
            log(f"group '{SOCKET_GROUP}' not found, socket is root-only")

        threading.Thread(target=d.watch, daemon=True).start()
        threading.Thread(target=d.thermal_watch, daemon=True).start()
        key_thread = threading.Thread(target=d.key_listener.run, name="boreas-keys", daemon=True)
        key_thread.start()
        sd_notify("READY=1")
        server.serve_forever()
    finally:
        d.shutdown()
        if key_thread is not None:
            key_thread.join(timeout=2)
        if gpu.gpu_engine._instance is not None:
            gpu.gpu_engine._instance.close()
        if server is not None:
            server.server_close()


def sd_notify(msg: str) -> None:
    """Type=notify: the display manager starts after the GPU mode has been applied."""
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    import socket
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
        s.sendto(msg.encode(), addr)


if __name__ == "__main__":
    main()
