"""boreasd socket client and the boreasctl command line."""

from __future__ import annotations

import json
import re
import socket
import sys
import time

from . import diagnostics, firmware, sysinfo
from .config import FAN_LED_VALUES, KEY_ACTIONS, normalize_game_match
from .daemon import SOCKET
from .keyactions import CLI_NAMES
from .keylayout import LAYOUTS
from .ryzen import LIMIT_KINDS


class DaemonError(Exception):
    pass


def call(cmd: str, timeout: float = 30, *, _stop=None, **kw) -> dict:
    # wait_key uses timeout as the server's wait duration; leave time to send its answer.
    if cmd == "wait_key":
        kw["timeout"] = timeout
        timeout = min(timeout, 25) + 5
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(min(timeout, 0.2) if _stop is not None else timeout)
        try:
            s.connect(SOCKET)
        except OSError as e:
            raise DaemonError(f"Could not connect to boreasd ({e}). Is the service running?") from e
        try:
            s.sendall((json.dumps({"cmd": cmd, **kw}) + "\n").encode())
            buf = b""
            deadline = time.monotonic() + timeout
            if _stop is not None:
                s.settimeout(0.2)
            while not buf.endswith(b"\n"):
                if _stop is not None and _stop.is_set():
                    raise DaemonError("Request cancelled")
                try:
                    chunk = s.recv(65536)
                except socket.timeout:
                    if _stop is None or time.monotonic() >= deadline:
                        raise
                    continue
                if not chunk:
                    break
                buf += chunk
        except OSError as e:  # a timeout or a reset while the service is busy or restarting
            raise DaemonError(f"Could not connect to boreasd ({e}). Is the service running?") from e
    try:
        resp = json.loads(buf or b"{}")
    except ValueError as e:  # the service went away in the middle of its answer
        raise DaemonError(f"Could not connect to boreasd ({e}). Is the service running?") from e
    if not isinstance(resp, dict):
        raise DaemonError("unknown error")
    if not resp.pop("ok", False):
        raise DaemonError(resp.get("error", "unknown error"))
    return resp


USAGE = """usage: boreasctl COMMAND
  status                  status (JSON)
  monitor                 one live sensor sample (JSON)
  mode silent|balanced|turbo|next|prev|<id>
  gpu eco|standard|optimized|ultimate|smart
  gpu eco|optimized --now  close the apps holding the dGPU, then switch (firmware or PCI backend)
  gpu recover             bring back a dGPU that did not return to the PCI bus
  gpu-backend firmware|cardwire [--start-cardwired]
  gpu-backend pci         Eco by removing the dGPU from the PCI bus (laptops without dgpu_disable)
  gpu-users               processes using the dGPU
  gpu-kill <pid> [--force]  close a process of yours that uses the dGPU
  dgpu [--] <program> [args]  run a program on the dGPU
  charge 40..100          charge limit
  charge full             charge to 100 % once (back to the limit when full or unplugged)
  kbd 0..3                keyboard backlight
  aura keys               use saved per-key colors
  aura gradient <#rrggbb> <#rrggbb>   left to right color gradient
  aura zonetest           eight colors left to right, to check the zones
  aura-key list           list valid key ids
  aura-key <id> <#rrggbb|off> [<id> <#rrggbb|off> ...]
  rog-key open|next|none  ROG key action
  fan-key next|none       fan key action
  fan-led mode|off        fan key color
  fn-lock on|off|auto     keyboard Fn lock (auto: Boreas leaves it alone)
  key rog|fan|aura ACTION what the ROG, fan or Aura (Fn+F4) key does: open, next, none, mic-mute,
                          speaker-mute, camera, touchpad, overdrive, refresh-rate, kbd-brightness,
                          next-effect (the fan key: next or none)
  boot-sound on|off       ASUS sound at power on
  camera on|off           built-in camera (stays off after a reboot)
  touchpad on|off         touchpad (back on after a reboot)
  touchscreen on|off      touchscreen (back on after a reboot)
  brightness 5..100       display backlight in percent (written by the service)
  status-led enable|disable  allow the status LED switch (raw firmware call; disable restores the LEDs)
  status-led on|off       status LEDs on the laptop body (after enable)
  sleep-type <type>|default  sleep type the firmware offers (s2idle, deep)
  lid awake|default       keep running with the lid closed
  powerd-battery stop|keep  stop nvidia-powerd on battery
  usbc-mode silent|balanced|turbo|<id>|same  mode with only a USB-C charger
  kbd-battery 0..3|same   keyboard backlight on battery (same = as plugged in)
  kbd-keep-lit on|off     light the keyboard again while the screen is off
  kbd-power keyboard|lightbar boot|awake|sleep|shutdown|battery on|off
  kbd-power reset         keyboard light states back to all on
  cputemp 75..95|default  CPU temperature target of the active mode
  cpufloor <W>|min        sustained power floor (SPL) of the active mode's target
  fan-response on|off     fan ramp up/down control (raw ASUS WMI through debugfs; off by default)
  fan-response <up> <down>|default
                          ramp up and ramp down 1..5 for the active mode; default = firmware value
  tuning on|off|resume    CPU tuning (SMU limits, Curve Optimizer); off by default
  smu-limit stapm_w|ppt_slow_w|ppt_fast_w|stapm_time_s|slow_time_s|tdc_a <value>|default
                          one SMU limit of the active mode (needs tuning on)
  co -30..0|default       Curve Optimizer all-core offset of the active mode (needs tuning on)
  gpu-tune                GPU tuning of the active mode and the driver's ranges (JSON)
  gpu-tune on|off|reset   write the tuning to the NVIDIA driver / stop / clear the values
  gpu-tune core-offset <MHz> | mem-offset <MHz>
  gpu-tune core-lock <MHz>|off | mem-lock <MHz>|off | power-limit <W>|default
  reapply [--boot]        re-apply all settings
  game list               game rules (JSON)
  game add <game> [--mode <id>]   game: any | steam:<appid> | path:/abs/program | <executable>
  game remove <game>
  sysinfo                 system information (text for bug reports)
  diagnostics [--no-journal]
                          diagnostics text for a bug report (scrubbed; read it before you share it)
  bios [--json]           BIOS builds ASUS offers for this model (sends the model code to rog.asus.com)
  reapply-every 0|5..3600 seconds between checks of the power limits and fan curves (0 = off)
"""

FN_LOCK_VALUES = {"on": True, "off": False, "auto": None}


def print_gpu_users(r: dict) -> None:
    rows = r.get("holders") or []
    if not rows:
        print("No process is using the dGPU.")
    for h in rows:
        note = ("protected: " + h["protected"]) if h.get("protected") else ("other user" if h.get("foreign") else "")
        print(f"{h['pid']:>8}  {h['comm']:<16} {h['user']:<12} {h.get('unit') or '-':<28} {note}".rstrip())
    if not r.get("complete", True):
        print("(the scan did not finish; the list may be incomplete)")


def _status_or_none() -> dict | None:
    try:
        return call("status", timeout=5)
    except DaemonError:
        return None


def sysinfo_text() -> str:
    return sysinfo.to_text(sysinfo.collect(_status_or_none()))


def print_diagnostics(journal: bool = True) -> int:
    """Scrubbed with this user's names: under sudo that is root, so run it as yourself."""
    try:
        text, rc = call("diagnostics", timeout=40, journal=journal)["text"], 0
    except DaemonError as e:
        print(f"error: {e}", file=sys.stderr)
        note = diagnostics.SERVICE_OLD if diagnostics.service_too_old(e) else diagnostics.SERVICE_DOWN
        text, rc = diagnostics.build_local(note=note), 1
    print(sysinfo.scrub(text), end="" if text.endswith("\n") else "\n")
    return rc


def print_bios(as_json: bool = False) -> int:
    model, build = firmware.identity()
    if model is None:
        print("error: the BIOS version does not name a model", file=sys.stderr)
        return 1
    try:
        entries = [e for e in firmware.fetch_bios(model) if not e["windows"]]
    except (OSError, ValueError) as e:
        print(f"error: Could not reach ASUS: {e}", file=sys.stderr)
        return 1
    for e in entries:
        e["state"] = firmware.state(e, build)
    if as_json:
        print(json.dumps({"model": model, "installed": build, "entries": entries}, indent=2, ensure_ascii=False))
        return 0
    print(f"{model}, installed build {build if build is not None else '?'}")
    if not entries:
        print("No BIOS list was found for this model.")
    else:
        print("* newest of its group")
    for e in entries:
        mark = "*" if e.get("latest") else " "
        print(f"{mark}{e['version']:>9}  {e['date']:<10}  {e['state']:<7}  {e['title']}\n{'':>12}{e['url']}")
    return 0
def hex_color(value: str) -> list[int] | None:
    """#rrggbb as [r, g, b]; None if it is not one."""
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", value):
        return None
    return [int(value[i:i + 2], 16) for i in (1, 3, 5)]


GPU_TUNE_KEYS = {"core-offset": "core_offset", "mem-offset": "mem_offset", "core-lock": "core_lock",
                 "mem-lock": "mem_lock", "power-limit": "power_limit_w"}
GPU_TUNE_UNSET = {"core_lock": "off", "mem_lock": "off", "power_limit_w": "default"}


def update_mode(mode: int, data: dict, **kw) -> int:
    """Edit a mode; exit code 1 when it was stored but the hardware refused a part of it."""
    error = (call("update_mode", mode=mode, data=data, **kw) or {}).get("error")
    if error:
        print(f"error: {error}", file=sys.stderr)
    return 1 if error else 0


def gpu_tune_command(args: list[str]) -> int:
    """boreasctl gpu-tune ...: edits the active mode's gpu_apply / gpu_tune through update_mode."""
    mode = call("status")["mode"]
    entry = call("get_mode", mode=mode)["mode"]
    if not args:
        print(json.dumps({"gpu_apply": entry.get("gpu_apply", False), "gpu_tune": entry.get("gpu_tune") or {},
                          "driver": call("status").get("gpu_tune")}, indent=2, ensure_ascii=False))
        return 0
    if args in (["on"], ["off"]):
        return update_mode(mode, {"gpu_apply": args[0] == "on"}, timeout=60)
    if args == ["reset"]:
        return update_mode(mode, {"gpu_apply": False, "gpu_tune": {}}, timeout=60)
    if len(args) != 2 or args[0] not in GPU_TUNE_KEYS:
        print(USAGE, file=sys.stderr)
        return 2
    key = GPU_TUNE_KEYS[args[0]]
    tune = dict(entry.get("gpu_tune") or {})
    try:
        tune[key] = None if args[1] == GPU_TUNE_UNSET.get(key) or (args[1] == "0" and key.endswith("offset")) \
            else int(args[1])
    except ValueError:
        print(f"error: '{args[1]}' is not a number\n\n{USAGE}", file=sys.stderr)
        return 2
    return update_mode(mode, {"gpu_tune": tune}, timeout=60)


NAMES = {"sessiz": 2, "silent": 2, "quiet": 2, "dengeli": 0, "balanced": 0, "turbo": 1, "performance": 1}


def game_match(spec: str) -> str:
    """The command line spelling of a game rule --> the match the service stores."""
    if spec == "any":
        return "@any"
    for prefix in ("steam:", "path:"):
        if spec.startswith(prefix):
            return "@" + spec
    return spec


def game(a: list[str]) -> int:
    if a == ["list"]:
        print(json.dumps(call("status").get("game_profiles", []), indent=2, ensure_ascii=False))
        return 0
    if len(a) == 2 and a[0] == "remove":
        call("game_unbind", match=game_match(a[1]))
        return 0
    if a[:1] == ["add"] and (len(a) == 2 or (len(a) == 4 and a[2] == "--mode")):
        mode = None
        if len(a) == 4:
            if not (a[3].isascii() and a[3].isdigit()):
                print(f"error: '{a[3]}' is not a number\n\n{USAGE}", file=sys.stderr)
                return 2
            mode = int(a[3])
        match = game_match(a[1])
        try:
            match = normalize_game_match(match)     # the spelling the service stores, to find a listed one
        except ValueError:
            pass                                    # the service refuses it with its own message
        # game_bind sets both fields: keep the keyboard profile a listed game already has
        listed = next((b for b in call("status").get("game_profiles", []) if b.get("match") == match), {})
        call("game_bind", match=match, profile=listed.get("profile"),
             mode=listed.get("mode") if mode is None else mode)
        return 0
    print(USAGE, file=sys.stderr)
    return 2


def main(argv: list[str] | None = None) -> int:
    a = sys.argv[1:] if argv is None else argv
    try:
        if not a or a[0] in ("-h", "--help"):
            print(USAGE)
            return 0
        if a[0] == "status":
            print(json.dumps(call("status"), indent=2, ensure_ascii=False))
        elif a[0] == "monitor" and len(a) == 1:
            # fresh: the service takes two readings, so power and load are real numbers
            print(json.dumps(call("monitor", fresh=True), indent=2, ensure_ascii=False))
        elif a[0] == "sysinfo" and len(a) == 1:
            print(sysinfo_text(), end="")
        elif a[0] == "diagnostics" and a[1:] in ([], ["--no-journal"]):
            return print_diagnostics(journal="--no-journal" not in a)
        elif a[0] == "bios" and a[1:] in ([], ["--json"]):
            return print_bios(as_json="--json" in a)
        elif a[0] in ("rog-key", "fan-key"):
            choices = ("open", "next", "none") if a[0] == "rog-key" else ("next", "none")
            if len(a) != 2 or a[1] not in choices:
                print(USAGE, file=sys.stderr)
                return 2
            call("set_" + a[0].replace("-", "_"), value="next_mode" if a[1] == "next" else a[1])
        elif a[0] == "key":
            action = CLI_NAMES.get(a[2]) if len(a) == 3 else None
            if len(a) != 3 or a[1] not in ("rog", "fan", "aura") or action not in KEY_ACTIONS[a[1] + "_key"]:
                print(USAGE, file=sys.stderr)
                return 2
            call(f"set_{a[1]}_key", value=action)
        elif a[0] in ("boot-sound", "camera", "touchpad", "touchscreen") and a[1:] in (["on"], ["off"]):
            if a[0] == "boot-sound":
                call("set_boot_sound", value=int(a[1] == "on"))
            else:
                call("set_device", name=a[0], enabled=a[1] == "on")
        elif a[0] == "status-led" and len(a) == 2 and a[1] in ("on", "off", "enable", "disable"):
            if a[1] in ("enable", "disable"):
                call("set_status_led_control", value=a[1] == "enable")
            else:
                call("set_status_led", value=a[1] == "on")
        elif a[0] == "brightness" and len(a) == 2:
            call("set_backlight", percent=int(a[1]))
        elif a[0] == "fan-led" and len(a) == 2 and a[1] in FAN_LED_VALUES:
            call("set_fan_led", value=a[1])
        elif a[0] == "fn-lock" and len(a) == 2 and a[1] in FN_LOCK_VALUES:
            call("set_fn_lock", value=FN_LOCK_VALUES[a[1]])
        elif a[0] == "sleep-type" and len(a) == 2:
            call("set_mem_sleep", value=None if a[1] == "default" else a[1])
        elif a[0] == "lid" and len(a) == 2 and a[1] in ("awake", "default"):
            call("set_lid_keep_awake", value=a[1] == "awake")
        elif a[0] == "powerd-battery" and len(a) == 2 and a[1] in ("stop", "keep"):
            call("set_powerd_battery", value=a[1] == "stop")
        elif a[0] == "usbc-mode" and len(a) == 2:
            name = a[1].lower()
            call("set_source_mode", source="usbc",
                 mode=None if name == "same" else NAMES[name] if name in NAMES else int(a[1]))
        elif a[0] == "mode" and len(a) > 1:
            if a[1] in ("next", "prev"):
                r = call("cycle_mode", back=a[1] == "prev")
                print(r["mode"])
            else:
                call("set_mode", mode=NAMES.get(a[1].lower(), a[1]))
        elif a[0] == "dgpu":
            from . import dgpu
            return dgpu.run(a[1:])
        elif a[0] == "gpu-users" and len(a) == 1:
            print_gpu_users(call("gpu_holders", timeout=30))
        elif a[0] == "gpu-kill" and len(a) in (2, 3) and a[2:] in ([], ["--force"]):
            pid = int(a[1])
            holder = next((h for h in call("gpu_holders", timeout=30)["holders"] if h["pid"] == pid), None)
            if holder is None:
                print("error: that process is not using the dGPU", file=sys.stderr)
                return 1
            r = call("gpu_kill", pid=pid, start=holder["start"], force=a[2:] == ["--force"], timeout=30)
            if not r.get("gone"):
                print("still running: " + ", ".join(str(p) for p in r.get("remaining") or [pid]))
                return 1
        elif a[0] == "gpu" and len(a) == 3 and a[2] == "--now" and a[1] in ("eco", "optimized"):
            r = call("gpu_switch_now", target=a[1], timeout=90)
            if r.get("deferred"):
                print("dGPU in use: " + ", ".join(r["busy"]))
        elif a[0] == "gpu" and a[1:] == ["recover"]:
            r = call("gpu_recover", timeout=90)
            print("The dGPU is back." if r.get("recovered") else "The dGPU is still missing. Restart the computer.")
            return 0 if r.get("recovered") else 1
        elif a[0] == "gpu-tune":
            return gpu_tune_command(a[1:])
        elif a[0] == "gpu" and len(a) > 1 and "--now" not in a[2:]:
            r = call("set_gpu", target=a[1], timeout=60)
            if r.get("reboot"):
                print("The GPU mode will take effect after a reboot.")
            if r.get("deferred"):
                print("dGPU in use: " + ", ".join(r["busy"]))
        elif a[0] == "gpu-backend" and len(a) > 1:
            backend, flags = a[1].lower(), {}
            if len(a) > 2:
                if a[2:] == ["--start-cardwired"] and backend == "cardwire":
                    flags["start_cardwired"] = True
                else:
                    print("error: invalid gpu-backend option", file=sys.stderr)
                    return 1
            r = call("set_gpu_backend", backend=backend, timeout=90, **flags)
            print(f"GPU backend: {r.get('backend')}")
        elif a[0] == "charge" and a[1:] == ["full"]:
            call("charge_full_once", on=True)
        elif a[0] == "charge" and len(a) > 1:
            call("set_charge_limit", value=int(a[1]))
        elif a[0] == "kbd" and len(a) > 1:
            call("set_kbd", brightness=int(a[1]))
        elif a[0] == "aura" and a[1:] == ["keys"]:
            call("set_aura", mode="keys")
        elif a[0] == "aura" and a[1:] == ["zonetest"]:
            call("set_aura", mode="zonetest", color=[255, 255, 255])
        elif a[0] == "aura" and len(a) == 4 and a[1] == "gradient":
            colors = [hex_color(v) for v in a[2:]]
            if None in colors:
                print(USAGE, file=sys.stderr)
                return 2
            call("set_aura", mode="gradient", color=colors[0], color2=colors[1])
        elif a[0] == "kbd-battery" and len(a) == 2:
            call("set_kbd_battery", brightness=None if a[1] == "same" else int(a[1]))
        elif a[0] == "kbd-keep-lit" and len(a) == 2 and a[1] in ("on", "off"):
            call("set_kbd_keep_lit", value=a[1] == "on")
        elif a[0] == "kbd-power" and a[1:] == ["reset"]:
            call("set_kbd_power", table=None)
        elif (a[0] == "kbd-power" and len(a) == 4 and a[1] in ("keyboard", "lightbar")
              and a[2] in ("boot", "awake", "sleep", "shutdown", "battery") and a[3] in ("on", "off")):
            call("set_kbd_power", zone=a[1], state=a[2], on=a[3] == "on")
        elif a[0] == "aura-key":
            key_ids = LAYOUTS["strix17"]["leds"]
            if a[1:] == ["list"]:
                print("\n".join(key_ids))
                return 0
            requested = [key.lower() for key in a[1::2]]
            if any(key not in key_ids for key in requested):
                print("Valid key ids:\n" + "\n".join(key_ids), file=sys.stderr)
                return 2
            colors = {}
            valid = len(a) >= 3 and len(a) % 2 == 1
            for key, value in zip(requested, a[2::2]):
                color = [0, 0, 0] if value == "off" else hex_color(value)
                if color is None:
                    valid = False
                    break
                colors[key] = color
            if not valid:
                print(USAGE, file=sys.stderr)
                return 2
            call("set_aura", mode="keys", keys=colors)
        elif a[0] == "cputemp" and len(a) > 1:
            mode = call("status")["mode"]
            temp = None if a[1] == "default" else int(a[1])
            return update_mode(mode, {"cpu_temp": temp})
        elif a[0] == "cpufloor" and len(a) > 1:
            mode = call("status")["mode"]
            floor = None if a[1] == "min" else int(a[1])
            return update_mode(mode, {"cpu_temp_floor_w": floor})
        elif a[0] == "fan-response" and a[1:] in (["on"], ["off"]):
            call("set_fan_response", on=a[1] == "on")
        elif a[0] == "fan-response" and (a[1:] == ["default"] or len(a) == 3):
            mode = call("status")["mode"]
            up, down = (None, None) if a[1] == "default" else (int(a[1]), int(a[2]))
            return update_mode(mode, {"hyst_up": up, "hyst_down": down})
        elif a[0] == "reapply-every":
            if len(a) != 2 or not (a[1].isascii() and a[1].isdigit()) or not (int(a[1]) == 0 or 5 <= int(a[1]) <= 3600):
                print(USAGE, file=sys.stderr)
                return 2
            call("set_reapply", value=int(a[1]))
        elif a[0] == "tuning" and a[1:] in (["on"], ["off"]):
            call("tuning_enable", enabled=a[1] == "on")
        elif a[0] == "tuning" and a[1:] == ["resume"]:
            call("tuning_resume")
        elif a[0] == "smu-limit" and len(a) == 3 and a[1] in LIMIT_KINDS:
            mode = call("status")["mode"]
            limits = dict(call("get_mode", mode=mode)["mode"].get("smu_limits") or {})
            if a[2] == "default":
                limits.pop(a[1], None)
            else:
                limits[a[1]] = int(a[2])
            return update_mode(mode, {"smu_limits": limits})
        elif a[0] == "co" and len(a) == 2:
            mode = call("status")["mode"]
            return update_mode(mode, {"co_all": None if a[1] == "default" else int(a[1])})
        elif a[0] == "reapply":
            call("reapply", boot="--boot" in a)
        elif a[0] == "game":
            return game(a[1:])
        else:
            print(USAGE, file=sys.stderr)
            return 2
    except DaemonError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except ValueError:
        print(f"error: '{a[-1]}' is not a number\n\n{USAGE}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
