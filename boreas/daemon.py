"""boreasd: the single service running as root (replaces asusd + supergfxd).

The UI sends one JSON request per line over /run/boreas.sock.
The service stores the settings and applies them again at boot, after sleep, on a mode
change (including Fn+F5 and the KDE power profile) and when the charger is plugged in or out.
"""

from __future__ import annotations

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

from . import aura, fans, games, gpu, gpu_cardwire, hw, keylayout, keys, thermal
from .config import (BUILTIN, FAN_LED_VALUES, KEY_ACTIONS, MAX_GAME_PROFILES, MAX_KBD_PROFILES, Config,
                     check_mode_fields, effective_power, normalize_game_match, sanitize_aura, valid_profile_name)

SOCKET = os.environ.get("BOREAS_SOCKET", "/run/boreas.sock")
SOCKET_GROUP = "wheel"
MAX_REQUEST = 64 * 1024  # bytes per request line; a fully populated mode update is under 1 KiB
MAX_CLIENTS = 16
REQUEST_TIMEOUT = 10  # seconds to finish a request once its first byte arrives
POLL_SECONDS = 1.0
GAME_POLL_SECONDS = 2.0
# seconds a connection may sit without sending a request
IDLE_TIMEOUT = 30
KEY_WAIT_MAX = 25.0
# the watcher missed this many seconds of temperature control: another thread steps in
THERMAL_STALL = 3 * POLL_SECONDS
ECO_RETRY_TICKS = 15
AURA_FOLLOW_STEP = 8  # a follow mode rewrites the keyboard color once a channel has moved this far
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


class Daemon:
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
        self.key_last_press = {}
        self.fan_presses = []
        self.key_listener = keys.Listener(self.key_pressed, self.poll_keys, log,
                                         self.next_key_deadline)
        self.last_profile = hw.get_profile()
        self.last_ac = hw.ac_online()
        # the mode for the power source could not be written at the last plug or unplug
        self.source_mode_pending = False
        self.custom_power = False
        self.eco_stuck = False  # the driver did not let go: retry only on request or at boot
        self.gpu_retry = None
        self.notice = ""
        self.thermal_notice_for = ""  # the controller error the current notice reports
        self.gpu_temp_cache: tuple[float, int | None] = (0.0, None)
        self.ticks = 0
        self.aura_shown: tuple[int, int, int] | None = None  # the color a follow mode last wrote
        self.aura_fan_shown: tuple[int, int, int] | None = None
        self.aura_follow_error = ""
        self.aura_probed: str | None = None  # None = not asked yet, "" = asked, no answer
        self.aura_direct = False  # direct colors applied since the last boot/resume or effect
        self.game_active: dict | None = None  # temporary lighting; never persisted
        self.game_override: tuple[dict | None, int | None] | None = None
        self.cpu = thermal.Controller()
        bridge_warning = self.cpu.opt_in_warning()
        if bridge_warning:
            log(bridge_warning)
        # Firmware fan curves by (mode base, fan). Reading one resets the fans, so it is done once.
        self.factory_curves: dict[tuple[int, str], list[int]] = {}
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
        return "mode_ac" if (self.last_ac if ac is None else ac) else "mode_battery"

    def switch_source_mode(self) -> OSError | None:
        """Apply the mode stored for the current power source. If the firmware refuses the profile
        write (EBUSY right at the plug or unplug), the switch is tried again every
        ECO_RETRY_TICKS ticks, with one log line, until it lands or another mode is applied.
        Return the write error so startup can report it while the retry is pending."""
        try:
            self.apply_mode(self.cfg[self.source_key()])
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
        return " ".join(m for m in (getattr(self, "migration_notice", ""), self.notice) if m)

    def set_notice(self, msg: str) -> None:
        self.notice = msg
        log(msg)

    # ---- performance mode ------------------------------------------------------

    def apply_mode(self, mode_id: int, write_profile: bool = True,
                   external_profile: bool = False) -> None:
        """Write order: profile → fans → power."""
        with self.lock, self.cpu_lock:
            if not self.cfg.has_mode(mode_id):
                mode_id = hw.BALANCED
            m = self.cfg.mode(mode_id)
            profile = hw.PROFILE_BY_BASE[m["base"]]

            running_target = self.cpu.target
            self.cpu.stop(restore=not external_profile, handover=True)
            restore_error = self.cpu.error
            # the profile is written every time; even the same value makes the firmware
            # rerun the throttle policy and reset the custom power limits
            if write_profile:
                previous_profile = hw.get_profile()
                try:
                    hw.set_profile(profile)
                except OSError:
                    # Nothing of the new mode was written. The mode that keeps running gets its
                    # temperature target back instead of silently losing it.
                    if running_target is not None and self.cfg.has_mode(self.cfg["mode"]):
                        self.apply_cpu_temp(running_target, self.cfg.mode(self.cfg["mode"]))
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
                        factory[fan] = self.factory_curves.get((m["base"], fan)) or fans.factory_curve(fan)
                    except OSError:
                        pass  # apply_fan reads again and reports the failure
            for fan in fans.available_fans():
                try:
                    self.apply_fan(fan, m, factory.get(fan))
                except (OSError, ValueError) as e:
                    self.set_notice(f"Could not write the {fan} fan curve: {e}")
                    if thermal_on and hw.fan_required():
                        self.cpu.fail(str(e))
                        thermal_ready = False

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
                        log(f"{name}: firmware default unknown, skipped AC restore")
                    else:
                        wanted[name] = attr.default
            battery_written = False
            if wanted:
                time.sleep(0.5)
                for name, value in wanted.items():
                    try:
                        if not hw.set_attr(name, int(value)):
                            log(f"{name}: firmware offers no adjustable range right now, skipped")
                            continue
                        if not self.last_ac and battery_values.get(name) is not None:
                            battery_written = True
                        if name not in ALWAYS_ATTRS:
                            self.custom_power = True
                    except (OSError, ValueError) as e:
                        self.set_notice(f"Could not write {name}: {e}")
                        if thermal_on and name in thermal.POWER_ATTRS:
                            self.cpu.fail(str(e))
                            thermal_ready = False

            # The mode's CPU policy is the ladder's baseline, so it lands before the target starts.
            boost_mode = m.get("cpu_boost") or "default"
            governor = m.get("cpu_governor") or "default"
            self.apply_cpu_policy(m)

            if thermal_ready:
                self.apply_cpu_temp(target, m)
            elif thermal_on:
                self.cpu.release_handover()
                self.report_thermal_error()
            floor = m.get("cpu_temp_floor_w")

            log(f"mode: {m['name']} ({profile})"
                f"{' +fan' if m['fans_apply'] else ''}{' +power' if self.custom_power else ''}"
                f"{' +battery limits' if battery_written else ''}"
                f"{f' +governor {governor}' if governor != 'default' else ''}"
                f"{f' +boost {boost_mode}' if boost_mode != 'default' else ''}"
                f"{f' +cpu target {self.cpu.target}°C' if self.cpu.target is not None else ''}"
                f"{f' +floor {floor}W' if self.cpu.target is not None and floor else ''}")

    def apply_fan(self, fan: str, m: dict, factory: list | None = None) -> None:
        """One fan's curve for mode m. factory: the firmware curve when the caller has just read it."""
        target = m.get("cpu_temp")
        thermal_on = target is not None and target < thermal.DEFAULT_TEMP
        force_fans = (m["power_apply"] or thermal_on) and not m["fans_apply"] and hw.fan_required()
        curve = m.get(f"fan_{fan}")
        if not curve and (force_fans or (thermal_on and hw.fan_required())):
            # the model keeps its power limits only with a curve; a selected custom one may not be saved yet
            curve = factory or fans.factory_curve(fan)
            if not curve and thermal_on:
                raise ValueError("Required ASUS fan curve unavailable")
        if (m["fans_apply"] or force_fans) and curve:
            fans.write_curve(fan, curve)
        elif fans.is_enabled(fan):
            fans.disable_curve(fan)

    def apply_cpu_policy(self, m: dict) -> None:
        """CPU governor ("power profile") first, then boost/EPP: under the performance governor
        the EPP is fixed by the kernel, so a governor change must land before the EPP write."""
        if hw.cpu_governor_choices():
            try:
                hw.set_cpu_governor(m.get("cpu_governor") or "default")
            except (OSError, ValueError) as e:
                self.set_notice(f"Could not write CPU governor: {e}")
        if hw.cpu_boost_supported():
            try:
                hw.set_cpu_boost(m.get("cpu_boost") or "default", m["base"])
            except (OSError, ValueError) as e:
                self.set_notice(f"Could not write CPU boost: {e}")
        self.cpu.set_baseline(thermal.Baseline(m.get("cpu_boost") or "default",
                                               m.get("cpu_governor") or "default", m["base"]))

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
            self.cfg.save()

    # ---- GPU -------------------------------------------------------------------

    def set_gpu_backend(self, backend: str, start_cardwired=False) -> dict:
        if backend not in ("firmware", "cardwire"):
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
        val = None
        ultimate = (hw.get_attr("gpu_mux_mode") or hw.Attr("", None)).current == 0
        if gpu.gpu_engine.selected() and not ultimate:
            engine = (state or {}).get("engine") or {}
            device = engine.get("device")
            # nvidia-smi knows nothing about a Radeon dGPU cardwire drives: not queried there
            nvidia = not (isinstance(device, dict) and device.get("vendor") == "amd")
            awake = nvidia and engine.get("policy") == "standard" and engine.get("runtime_status") == "active"
        else:
            awake = gpu.dgpu_runtime_status() == "active"
        if awake and (ultimate or hw.ac_online()):
            try:
                r = subprocess.run(["nvidia-smi", "--query-gpu=temperature.gpu",
                                    "--format=csv,noheader,nounits"],
                                   capture_output=True, text=True, timeout=3)
                val = round(float(r.stdout.strip().splitlines()[0]))  # newer drivers print decimals
            except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
                pass
        self.gpu_temp_cache = (time.monotonic(), val)
        return val

    # ---- apply all settings ----------------------------------------------------

    def apply_extras(self) -> None:
        self.aura_direct = False  # boot/resume resets the keyboard's direct mode
        self.aura_fan_shown = None
        c = self.cfg
        steps = [
            ("charge_limit", lambda v: hw.set_charge_limit(v)),
            ("kbd_brightness", lambda v: hw.set_kbd_brightness(v)),
            ("overdrive", lambda v: hw.set_attr("panel_overdrive", v)),
            # a game profile shown at this moment stays out of the keyboard's storage (see apply_aura)
            ("aura", lambda a: self.apply_aura(a, keep=not self.game_lighting_shown())),
        ]
        for key, fn in steps:
            value = (self.effective_aura() if key == "aura" else
                     self.effective_brightness() if key == "kbd_brightness" else c[key])
            if value is None:
                continue
            try:
                fn(value)
            except (OSError, ValueError, KeyError) as e:
                self.set_notice(f"Could not apply {key}: {e}")

    def reapply(self, at_boot: bool = False) -> None:
        with self.lock:
            self.last_ac = hw.ac_online()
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
        if a["mode"] == aura.KEYS:
            colors = a.get("keys", {})
        else:
            color = follow_color if follow_color is not None else a["color"]
            fill = list(color)               # every slot, also the ones no key of the drawing maps to
            colors = dict.fromkeys(keylayout.LAYOUTS[layout]["leds"], fill)
        if fan_color is not None:
            colors = {**colors, "fan": list(fan_color)}
        initialize = not self.aura_direct
        self.aura_direct = False  # a partial write must initialize again on retry
        aura.apply_keys(colors, layout, initialize=initialize, fill=fill)
        self.aura_direct = True
        self.aura_fan_shown = fan_color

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

        if mode == aura.KEYS and self.aura_probed == "":
            self.aura_probed = None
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

    def effective_aura(self) -> dict | None:
        if self.game_active and not self.game_active.get("overridden"):
            return self.cfg["kbd_profiles"][self.game_active["profile"]]["aura"]
        return self.game_override[0] if self.game_active and self.game_override else self.cfg["aura"]

    def effective_brightness(self) -> int | None:
        if self.game_active and not self.game_active.get("overridden"):
            value = self.cfg["kbd_profiles"][self.game_active["profile"]]["brightness"]
            if value is not None:
                return value
        return self.game_override[1] if self.game_active and self.game_override else self.cfg["kbd_brightness"]

    def game_lighting_shown(self) -> bool:
        """The keyboard shows a game profile, not the user's own lighting."""
        return bool(self.game_active and not self.game_active.get("overridden"))

    def override_game_lighting(self) -> None:
        """Explicit lighting edits win until this game exits, including after resume."""
        if self.game_active:
            self.game_active["overridden"] = True
            self.game_override = (copy.deepcopy(self.cfg["aura"]), self.cfg["kbd_brightness"])

    def active_game_binding(self) -> dict | None:
        """The public binding excludes memory-only override state."""
        return ({key: self.game_active[key] for key in ("match", "profile")}
                if self.game_active else None)

    def follow_game(self, found_match: str | None | games.ScanResult) -> None:
        """Called under self.lock after a procfs scan; the current bindings remain authoritative."""
        if found_match is games.INCOMPLETE:
            return
        binding = next((b for b in self.cfg["game_profiles"] if b["match"] == found_match
                        and b["profile"] in self.cfg["kbd_profiles"]), None)
        if binding == self.active_game_binding():
            return
        # Record even a failed write, so a disconnected keyboard is not retried every scan.
        self.game_active = dict(binding) if binding else None
        self.game_override = None
        if binding:
            profile = self.cfg["kbd_profiles"][binding["profile"]]
            lighting, brightness = profile["aura"], profile["brightness"]
            log(f"game keyboard profile: {binding['match']} (profile {binding['profile']})")
        else:
            lighting, brightness = self.cfg["aura"], self.cfg["kbd_brightness"]
            log("game keyboard profile: restored persistent lighting")
        self.apply_game_lighting(lighting, brightness)

    def apply_game_lighting(self, lighting: dict | None, brightness: int | None) -> None:
        for value, apply in ((lighting, lambda a: self.apply_aura(a, keep=False)),
                             (brightness, hw.set_kbd_brightness)):
            if value is not None:
                try:
                    apply(value)
                except (OSError, ValueError, KeyError) as e:
                    self.set_notice(f"Could not apply the game keyboard profile: {e}")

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
            except Exception:
                log(traceback.format_exc())
            try:
                with self.lock:
                    bindings = copy.deepcopy(self.cfg["game_profiles"])
                    if not bindings and self.game_active:
                        self.follow_game(None)
                now = time.monotonic()
                if bindings and now >= next_game_scan:
                    next_game_scan = now + GAME_POLL_SECONDS
                    # bounded: one process can make its /proc entry block the read for ever
                    found = games.scan_bounded([b["match"] for b in bindings])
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

    def tick(self) -> None:
        ac = hw.ac_online()
        if ac != self.last_ac:
            # wait until the power source settles (at least 2 s);
            # some models also change the profile themselves on AC. Wait outside the lock.
            time.sleep(2)
            if hw.ac_online() != ac:
                return
        with self.lock:
            if ac != self.last_ac:
                log(f"power source: {'AC' if ac else 'battery'}")
                if ac and self.cfg["charge_limit"] is not None:
                    try:
                        hw.set_charge_limit(self.cfg["charge_limit"])
                    except (OSError, ValueError) as e:
                        log(f"could not reapply charge_limit on AC: {e}")
                self.last_ac = ac
                self.switch_source_mode()
                if gpu.gpu_engine.backend() != "cardwire" and self.cfg["gpu_target"] == gpu.OPTIMIZED:
                    self.apply_gpu_target(gpu.OPTIMIZED)
                self.cfg.save()
                return

            self.ticks += 1
            self.retry_cardwire()
            if self.ticks % ECO_RETRY_TICKS == 0 and self.eco_pending():
                try:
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
                base = hw.BASE_BY_PROFILE.get(profile, hw.BALANCED)
                cur = self.cfg["mode"]
                mode_id = cur if self.cfg.mode(cur)["base"] == base else base
                log(f"profile changed externally: {profile}")
                self.cfg[self.source_key()] = mode_id
                self.apply_mode(mode_id, write_profile=False, external_profile=True)
                self.cfg.save()
            # after the Fn+F5 check: a key press in the same second is the newer choice
            if self.source_mode_pending and self.ticks % ECO_RETRY_TICKS == 0:
                self.switch_source_mode()
                if not self.source_mode_pending:
                    self.cfg.save()

            self.maintain_cpu_temp()
            self.watch_tick_at = time.monotonic()
            self.track_temp()
            try:
                self.follow_aura()
            except (OSError, ValueError, KeyError) as e:
                if self.aura_follow_error != str(e):  # an unplugged keyboard is reported once, not every second
                    self.aura_follow_error = str(e)
                    log(f"keyboard color: {e}")
            else:
                self.aura_follow_error = ""

    def shutdown(self) -> None:
        """Give the power limits back for good: the watcher, the fallback and requests still
        in flight must not start the controller again after this."""
        with self.lock, self.cpu_lock:
            self.stopping = True
            self.key_listener.stop()
            self.fan_presses.clear()
            with self.key_condition:
                self.key_condition.notify_all()
            self.cpu.stop()
            self.log_thermal_events()
            self.report_thermal_error()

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

    def status(self) -> dict:
        c = self.cfg
        attrs = {}
        for name in (*hw.PPT_ATTRS, *hw.NV_ATTRS, "panel_overdrive", "charge_mode"):
            a = hw.get_attr(name)
            if a is not None:
                attrs[name] = a.to_dict()
        kb, kb_max = hw.kbd_brightness()
        t = hw.temps()
        g = gpu.state() if gpu.supported() else None
        gt = self.gpu_temp(g)
        if gt is not None:
            t["gpu"] = gt
        return {
            "mode": c["mode"],
            "modes": [{"id": i, "name": c.mode(i)["name"], "base": c.mode(i)["base"],
                       "builtin": i in BUILTIN} for i in c.mode_list()],
            "mode_ac": c["mode_ac"],
            "mode_battery": c["mode_battery"],
            "profile": hw.get_profile(),
            "ac": hw.ac_online(),
            "battery": hw.battery_info(),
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
            "game_active": self.active_game_binding(),
            "aura_device": aura.available(),
            "aura_modes": aura.modes_for(self.aura_kind()),
            "aura_layout": aura.layout_for(self.aura_kind()),
            "aura_one_color": self.aura_kind() == aura.TUF,
            "attrs": attrs,
            "custom_power": self.custom_power,
            "cpu_boost_supported": hw.cpu_boost_supported(),
            "cpu_governors": hw.cpu_governor_choices(),
            "cpu_policy": {"governor": hw.cpu_governor(), "epp": hw.cpu_epp(), "boost": hw.cpu_boost_enabled()},
            "cpu_temp": self.cpu_temp_status(),
            "temp_peak": self.temp_peak,
            "notice": self.shown_notice(),
            "rog_key": c["rog_key"],
            "fan_key": c["fan_key"],
            "fan_led": c["fan_led"],
            "keys_listening": self.key_listener.listening,
        }

    def key_pressed(self, kind: str) -> None:
        with self.lock:
            action = self.cfg[kind + "_key"]
            now = time.monotonic()
            if (self.stopping or action == "none"
                    or now - self.key_last_press.get(kind, float("-inf")) < keys.DEBOUNCE_SECONDS):
                return
            self.key_last_press[kind] = now
            if kind == "fan":
                profile = hw.get_profile()
                self.fan_presses.append((now + keys.FAN_WAIT_SECONDS, profile,
                                        profile != self.last_profile))
            elif action == "open":
                with self.key_condition:
                    self.open_counter += 1
                    self.key_condition.notify_all()
                log("ROG key: open window")
            else:
                self.cycle_key_mode("ROG")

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
                if self.stopping or self.cfg["fan_key"] == "none":
                    continue
                if changed:
                    log("fan key: kernel switched profile")
                    continue
                self.cycle_key_mode("fan")

    def wait_key(self, since, timeout) -> dict:
        if type(since) is not int or since < 0:
            raise ValueError("since must be a non-negative integer")
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout < 0:
            raise ValueError("timeout must be a non-negative number")
        with self.key_condition:
            self.key_condition.wait_for(lambda: self.open_counter > since or self.stopping,
                                        timeout=min(timeout, KEY_WAIT_MAX))
            return {"open": self.open_counter}

    # ---- commands --------------------------------------------------------------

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

    def leave_keyboard_profile(self) -> None:
        """ "No profile": back to the lighting from before. Unknown (older settings): leave it as it is."""
        c = self.cfg
        base = c["kbd_base"] if c["kbd_profile_active"] is not None else None
        c["kbd_profile_active"] = None
        if base:
            c["aura"] = copy.deepcopy(base["aura"])
            if base["brightness"] is not None:
                c["kbd_brightness"] = base["brightness"]
        c.save()
        if base and not self.game_active:
            self.apply_aura(c["aura"])
            if base["brightness"] is not None:
                hw.set_kbd_brightness(c["kbd_brightness"])

    def apply_keyboard_profile(self, key: str) -> None:
        c = self.cfg
        profile = c["kbd_profiles"][key]
        self.remember_base_lighting()
        c["kbd_profile_active"] = key
        c["aura"] = copy.deepcopy(profile["aura"])
        if profile["brightness"] is not None:
            c["kbd_brightness"] = profile["brightness"]
        c.save()
        # Selecting persistent lighting does not interrupt a running game's override.
        if not self.game_active:
            self.apply_aura(c["aura"])
            if profile["brightness"] is not None:
                hw.set_kbd_brightness(c["kbd_brightness"])

    def handle(self, req: dict) -> dict:
        cmd = req.get("cmd")
        c = self.cfg
        if cmd == "wait_key":
            return self.wait_key(req.get("since", 0), req.get("timeout", KEY_WAIT_MAX))
        if cmd == "processes":
            found = games.candidates_bounded()
            return {"processes": [] if found is games.INCOMPLETE else found}
        with self.lock:
            if cmd in ("set_kbd", "set_aura") and "profile" in req and req["profile"] != c["kbd_profile_active"]:
                raise ValueError("The keyboard profile changed")
            if cmd == "status":
                return self.status()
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
                if (self.game_active and self.game_active["profile"] == key
                        and not self.game_active.get("overridden")):
                    self.apply_game_lighting(profiles[key]["aura"], profiles[key]["brightness"])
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
                    del c["kbd_profiles"][key]
                    c["game_profiles"] = [b for b in c["game_profiles"] if b["profile"] != key]
                    if c["kbd_profile_active"] == key:
                        self.leave_keyboard_profile()       # saves
                    else:
                        c.save()
                    if self.game_active and self.game_active["profile"] == key:
                        self.follow_game(None)
                return {}
            if cmd in ("game_bind", "game_unbind"):
                match = normalize_game_match(req.get("match"))
                bindings = c["game_profiles"]
                if cmd == "game_bind":
                    key = req.get("profile")
                    if not isinstance(key, str) or key not in c["kbd_profiles"]:
                        raise ValueError("Unknown keyboard profile")
                    binding = next((b for b in bindings if b["match"] == match), None)
                    if binding is not None:
                        binding["profile"] = key
                    else:
                        if len(bindings) >= MAX_GAME_PROFILES:
                            raise ValueError("Too many game profiles")
                        bindings.append({"match": match, "profile": key})
                else:
                    c["game_profiles"] = [b for b in bindings if b["match"] != match]
                c.save()
                if cmd == "game_unbind" and self.game_active and self.game_active["match"] == match:
                    self.follow_game(None)
                return {}
            if cmd == "set_mode":
                if not c.has_mode(int(req["mode"])):
                    raise ValueError(f"No such mode: {req['mode']}")
                self.set_mode(int(req["mode"]))
                return {}
            if cmd == "cycle_mode":
                self.set_mode(c.next_mode(c["mode"], bool(req.get("back"))))
                return {"mode": c["mode"]}
            if cmd in ("set_rog_key", "set_fan_key"):
                key = cmd.removeprefix("set_")
                value = req.get("value")
                if value not in KEY_ACTIONS[key]:
                    raise ValueError(f"Invalid value for {key}")
                c[key] = value
                if key == "fan_key" and value == "none":
                    self.fan_presses.clear()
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
                        self.apply_aura(a, follow_fallback=self.aura_shown, keep=not self.game_lighting_shown())
                except (OSError, ValueError, KeyError):
                    c["fan_led"] = previous
                    raise
                c.save()
                return {}
            if cmd in ("get_mode", "update_mode") and not c.has_mode(int(req["mode"])):
                raise ValueError(f"No such mode: {req['mode']}")
            if cmd == "get_mode":
                return {"mode": c.mode(int(req["mode"]))}
            if cmd == "update_mode":
                mode_id = int(req["mode"])
                entry = c.mode(mode_id)
                check_mode_fields(req["data"])
                t = req["data"].get("cpu_temp")
                if t is not None and (type(t) is not int or not thermal.MIN_TEMP <= t <= thermal.DEFAULT_TEMP):
                    raise ValueError(f"CPU temperature limit must be {thermal.MIN_TEMP}..{thermal.DEFAULT_TEMP}")
                b = req["data"].get("cpu_boost")
                if b is not None and b not in hw.CPU_BOOST_MODES:
                    raise ValueError(f"Invalid CPU boost mode: {b}")
                g = req["data"].get("cpu_governor")
                if g is not None and g not in hw.CPU_GOVERNORS:
                    raise ValueError(f"Invalid CPU governor: {g}")
                f = req["data"].get("cpu_temp_floor_w")
                if f is not None:
                    a = hw.get_attr(thermal.POWER_ATTRS[0])
                    lo, hi = (a.min, a.max) if a and a.min is not None and a.max is not None else (1, 300)
                    if type(f) is not int or not lo <= f <= hi:
                        raise ValueError(f"CPU power floor must be {lo}..{hi} W")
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
                if mode_id == c["mode"] and not (changed == {"battery"} and self.last_ac):
                    if self.last_ac:
                        changed.discard("battery")
                    # The UI also sends the unchanged fields. When only temperature, floor, boost or
                    # governor was edited, do not reset the profile and disturb the fan/power settings.
                    if changed - {"cpu_temp", "cpu_temp_floor_w", "cpu_boost", "cpu_governor", "name"}:
                        self.apply_mode(mode_id)
                    else:
                        if changed & {"cpu_boost", "cpu_governor"}:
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
                return {"mode": entry}
            if cmd == "default_curve":
                fan = req["fan"]
                if fan not in fans.FANS:
                    raise ValueError(f"No such fan: {fan}")
                base = c.mode(int(req.get("mode", c["mode"])))["base"]
                curve = self.factory_curves.get((base, fan))
                if not curve and base == c.mode(c["mode"])["base"]:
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
                self.apply_mode(c[self.source_key()])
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
                    return self.apply_gpu_target(req["target"], explicit=True)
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
                c.save()
                return {}
            if cmd == "set_kbd":
                c["kbd_brightness"] = hw.set_kbd_brightness(int(req["brightness"]))
                if c["kbd_profile_active"] is not None:
                    c["kbd_profiles"][c["kbd_profile_active"]]["brightness"] = c["kbd_brightness"]
                c.save()
                self.override_game_lighting()
                if self.game_active:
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
                if self.game_active:
                    if c["kbd_brightness"] is not None:
                        hw.set_kbd_brightness(c["kbd_brightness"])
                return {}
            if cmd == "set_overdrive":
                hw.set_attr("panel_overdrive", int(req["value"]))
                c["overdrive"] = int(req["value"])
                c.save()
                return {}
            if cmd == "reapply":
                self.reapply(at_boot=bool(req.get("boot")))
                return {}
            if cmd == "clear_notice":
                self.notice = ""
                self.migration_notice = ""
                return {}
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
