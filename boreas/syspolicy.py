"""The service side of the System settings: sleep type, the lid, nvidia-powerd on battery and the USB-C
charger slot. A mixin of daemon.Daemon; it uses self.cfg, self.lock, self.set_notice and the mode helpers."""

from __future__ import annotations

import subprocess
import sys
import threading
import time
import traceback

from . import gpu, hw, syspower

LID_QUICK_EXIT = 5.0  # seconds: an inhibitor that ends sooner did not start properly
LID_MAX_QUICK = 3  # quick exits in a row before Boreas stops starting it again (until a command or resume)
POWERD_EVERY = 15  # ticks between two policy checks while the option or a pending start needs one
LOGIND_CACHE = 30.0  # seconds


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


class SystemPolicy:
    # Defaults, so a Daemon built without __init__ (as some tests do) still works.
    lid_proc = None
    lid_started = 0.0
    lid_quick = 0
    lid_gave_up = False
    lid_present = False
    lid_logind: tuple[float, str | None] = (float("-inf"), None)
    usbc_active = False
    usbc_can: bool | None = None
    mem_sleep_boot: str | None = None
    powerd_running = False
    powerd_again = False
    powerd_thread = None
    powerd_stop_failed = False
    sys_ticks = 0
    _lid_lock = threading.Lock()
    _powerd_flag = threading.Lock()

    def system_init(self) -> None:
        self._lid_lock = threading.Lock()
        self._powerd_flag = threading.Lock()
        self.lid_present = syspower.has_lid()
        # what the kernel chose at this boot before Boreas wrote anything: "Default" goes back to it
        self.mem_sleep_boot = syspower.mem_sleep_boot()
        self.usbc_can = syspower.usbc_possible()
        self.usbc_active = self.read_usbc(self.last_ac)

    def _setting(self, key, default=None):
        data = getattr(self.cfg, "data", None)
        return data.get(key, default) if isinstance(data, dict) else default

    # ---- sleep type ----

    def apply_mem_sleep(self) -> None:
        """Boot and resume: the kernel resets mem_sleep at every boot. A stored type the firmware no longer
        offers is only logged: the Settings row stays visible while it is stored, so it can be cleared."""
        value = self._setting("mem_sleep")
        if value is None:
            return
        try:
            if syspower.mem_sleep_current() != value:
                syspower.set_mem_sleep(value)
        except ValueError as e:
            log(f"Could not apply mem_sleep: {e}")
        except OSError as e:
            self.set_notice(f"Could not apply mem_sleep: {e}")

    def set_mem_sleep_command(self, value) -> dict:
        if value is not None and not isinstance(value, str):
            raise ValueError("Invalid value for sleep type")
        c = self.cfg
        if value is None:
            c["mem_sleep"] = None
            c.save()
            boot = self.mem_sleep_boot
            if boot and boot in syspower.mem_sleep_options() and syspower.mem_sleep_current() != boot:
                try:
                    syspower.set_mem_sleep(boot)
                except (OSError, ValueError) as e:
                    log(f"sleep type: could not go back to {boot}: {e}")
            return {}
        syspower.set_mem_sleep(value)  # ValueError for a type the firmware does not list
        c["mem_sleep"] = value
        c.save()
        log(f"sleep type: {value}")
        return {}

    # ---- lid ----

    def lid_sync(self) -> None:
        """Hold the inhibitor while the setting is on; respawn a dead one, but stop after a few quick exits."""
        with self._lid_lock:
            want = bool(self._setting("lid_keep_awake")) and self.lid_present
            proc = self.lid_proc
            if not want:
                self.lid_quick = 0
                self.lid_gave_up = False
                if proc is not None:
                    self.lid_proc = None
                    syspower.stop_process(proc)
                    log("lid: inhibitor released")
                return
            if proc is not None:
                code = proc.poll()
                if code is None:
                    return
                self.lid_proc = None
                quick = time.monotonic() - self.lid_started < LID_QUICK_EXIT
                self.lid_quick = self.lid_quick + 1 if quick else 0
                if self.lid_quick >= LID_MAX_QUICK:
                    self.lid_gave_up = True
                    self.set_notice(f"Could not keep the lid from sleeping: systemd-inhibit exited with {code}")
                    return
                log(f"lid: systemd-inhibit exited ({code}), starting it again")
            if self.lid_gave_up:
                return
            try:
                self.lid_proc = syspower.start_lid_inhibitor()
                self.lid_started = time.monotonic()
            except (OSError, subprocess.SubprocessError) as e:
                self.lid_gave_up = True
                self.set_notice(f"Could not keep the lid from sleeping: {e}")

    def lid_restart(self) -> None:
        """A command or a resume: try again even after giving up."""
        with self._lid_lock:
            self.lid_quick = 0
            self.lid_gave_up = False
        self.lid_sync()

    def lid_held(self) -> bool:
        proc = self.lid_proc
        return proc is not None and proc.poll() is None

    def logind_lid(self) -> str | None:
        at, value = self.lid_logind
        now = time.monotonic()
        if now - at >= LOGIND_CACHE:
            value = syspower.logind_lid_action()
            self.lid_logind = (now, value)
        return value

    def set_lid_command(self, on) -> dict:
        if type(on) is not bool:
            raise ValueError("Invalid value for lid setting")
        self.cfg["lid_keep_awake"] = on
        self.cfg.save()
        log(f"lid: keep running with the lid closed {'on' if on else 'off'}")
        self.lid_restart()
        return {}

    # ---- nvidia-powerd ----

    def powerd_kick(self) -> None:
        """Run the policy in a worker: systemctl can hang and must not hold self.lock while it does.
        A kick while the worker runs makes it run once more (no lost wake-up)."""
        with self._powerd_flag:
            self.powerd_again = True
            if self.powerd_running:
                return
            self.powerd_running = True
        t = threading.Thread(target=self._powerd_worker, name="boreas-powerd", daemon=True)
        self.powerd_thread = t
        t.start()

    def powerd_wait(self, timeout: float = 10) -> None:
        t = self.powerd_thread
        if t is not None:
            t.join(timeout)

    def _powerd_worker(self) -> None:
        while True:
            with self._powerd_flag:
                if not self.powerd_again:
                    self.powerd_running = False
                    return
                self.powerd_again = False
            try:
                self.apply_powerd_policy()
            except Exception:
                log(traceback.format_exc())

    def powerd_gpu_ready(self) -> bool:
        """The dGPU is on and usable (called with self.lock). In Eco the unit would only fail to start."""
        if not gpu.internal_nvidia_present():
            return False
        mux = hw.get_attr("gpu_mux_mode")
        if mux is not None and mux.current == 0:
            return True  # Ultimate: the dGPU drives the panel and is always on (cardwire is not asked then)
        if gpu.gpu_engine.selected():
            engine = gpu.state().get("engine") or {}
            return engine.get("policy") == "standard"
        eco = hw.get_attr("dgpu_disable")
        return not (eco is not None and eco.current == 1)

    def apply_powerd_policy(self) -> None:
        if not syspower.powerd_installed():
            return
        c = self.cfg
        with self.lock:
            if not self.powerd_gpu_ready():
                return
            want_stop = bool(c["powerd_battery_stop"]) and not hw.ac_online()
            owed = bool(c["powerd_stopped"])
        if want_stop:
            if not syspower.powerd_active():
                return  # already stopped (by Boreas, or the user, who owes nothing back)
            stopped = syspower.powerd_set(False)
            with self.lock:
                if stopped:
                    self.powerd_stop_failed = False
                    log("nvidia-powerd stopped (on battery)")
                    if not c["powerd_stopped"]:
                        c["powerd_stopped"] = True
                        c.save()
                else:
                    self.powerd_stop_failed = True  # the periodic check does not retry; the next plug or command does
                    if self.notice != "Could not stop nvidia-powerd":
                        self.set_notice("Could not stop nvidia-powerd")
            return
        if not owed:
            return
        # is-enabled and reset-failed run outside the lock; each systemctl can take up to 15 s.
        enabled = syspower.powerd_enabled()  # never start a unit the user disabled
        if enabled:
            syspower.powerd_reset_failed()
        # Only the start is held under the lock, on purpose: a GPU switch takes this lock too, so the start
        # can never land in the middle of the Eco detach (its open /dev/nvidia would stop the module from
        # unloading).
        with self.lock:
            if not c["powerd_stopped"]:
                return
            if enabled and self.powerd_gpu_ready():
                started = syspower.powerd_set(True)
                log("nvidia-powerd started again" if started else "could not start nvidia-powerd again")
            c["powerd_stopped"] = False
            c.save()

    def powerd_after_gpu(self) -> None:
        """After a GPU mode change: _attach_dgpu starts the enabled NVIDIA services, also on battery."""
        if self._setting("powerd_battery_stop") or self._setting("powerd_stopped"):
            self.powerd_kick()

    def set_powerd_command(self, on) -> dict:
        if type(on) is not bool:
            raise ValueError("Invalid value for nvidia-powerd setting")
        self.cfg["powerd_battery_stop"] = on
        self.cfg.save()
        self.powerd_stop_failed = False
        self.powerd_kick()
        return {}

    # ---- USB-C charger slot ----

    def read_usbc(self, ac) -> bool:
        """Only a USB-C charger is connected and a USB-C mode is stored. The charger type is read only then
        (on armoury every read is a firmware call)."""
        if not ac or self._setting("mode_usbc") is None:
            return False
        return syspower.charger_kind() == "usbc"

    def usbc_tick(self, ac: bool) -> bool:
        """The charger changed between barrel and USB-C without an AC change. True when the tick is used up."""
        if ac != self.last_ac:
            return False
        now = self.read_usbc(ac)
        if now == self.usbc_active:
            return False
        time.sleep(2)  # settle outside the lock, like a plug or unplug
        if hw.ac_online() != ac or self.read_usbc(ac) != now:
            return True
        with self.lock:
            if self.last_ac != ac:
                return True
            self.usbc_active = now
            log(f"charger: {'USB-C' if now else 'barrel'}")
            self.switch_source_mode()
            self.cfg.save()
        return True

    # ---- hooks from the daemon ----

    def system_tick(self) -> None:
        """Called at the start of every tick, outside self.lock."""
        self.sys_ticks += 1
        try:
            self.lid_sync()
        except Exception:
            log(traceback.format_exc())
        if ((self._setting("powerd_battery_stop") or self._setting("powerd_stopped"))
                and not self.powerd_stop_failed and self.sys_ticks % POWERD_EVERY == 0):
            self.powerd_kick()

    def system_source_changed(self, ac: bool) -> None:
        """After a plug or unplug, with self.lock, after last_ac was updated."""
        self.usbc_can = syspower.usbc_possible()  # a USB-C port's supply can appear after the service starts
        self.usbc_active = self.read_usbc(ac)

    def system_reapply(self, ac: bool) -> None:
        """Boot and resume, with self.lock."""
        self.usbc_can = syspower.usbc_possible()
        self.usbc_active = self.read_usbc(ac)
        self.lid_restart()
        self.powerd_stop_failed = False
        if self._setting("powerd_battery_stop") or self._setting("powerd_stopped"):
            self.powerd_kick()

    def system_shutdown(self) -> None:
        with self._lid_lock:
            proc, self.lid_proc = self.lid_proc, None
        if proc is not None:
            syspower.stop_process(proc, wait=True)

    def system_status(self, attrs: dict | None = None) -> dict:
        """attrs: the status' firmware attributes, so charge_mode is not read a second time."""
        out = {}
        options = syspower.mem_sleep_options()
        wanted = self._setting("mem_sleep")
        if len(options) >= 2 or wanted is not None:
            out["mem_sleep"] = {"options": options, "current": syspower.mem_sleep_current(), "wanted": wanted,
                                "supported": len(options) >= 2}
        out["lid"] = {"present": self.lid_present, "keep_awake": bool(self._setting("lid_keep_awake")),
                      "held": self.lid_held(), "logind": self.logind_lid() if self.lid_present else None}
        if syspower.powerd_installed():
            out["powerd"] = {"installed": True, "stop_on_battery": bool(self._setting("powerd_battery_stop")),
                             "stopped": bool(self._setting("powerd_stopped"))}
        out["mode_usbc"] = self._setting("mode_usbc")
        if attrs is not None:
            out["charger"] = syspower.charger_kind((attrs.get("charge_mode") or {}).get("current"))
        else:
            out["charger"] = syspower.charger_kind()
        if self.usbc_can is None:
            self.usbc_can = syspower.usbc_possible()
        out["usbc_possible"] = self.usbc_can
        return out

    def handle_system(self, cmd, req: dict) -> dict | None:
        """The System card's commands (called with self.lock); None for any other command."""
        if cmd == "set_mem_sleep":
            return self.set_mem_sleep_command(req.get("value"))
        if cmd == "set_lid_keep_awake":
            return self.set_lid_command(req.get("value"))
        if cmd == "set_powerd_battery":
            return self.set_powerd_command(req.get("value"))
        return None
