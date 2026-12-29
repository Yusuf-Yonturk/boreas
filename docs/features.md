# Features

The last column shows what Boreas uses on Linux for each feature.

| Feature | Boreas | Linux interface |
|---|---|---|
| Silent / Balanced / Turbo | ✓ | `platform_profile` |
| Custom modes (Custom 1, 2, ...) | ✓ | based on a built-in mode (same `platform_profile` unless the mode picks another) |
| Per-mode fan curves | ✓ (CPU, GPU, mid; hold Shift to drag all points together) | `asus_custom_fan_curve` hwmon |
| Fan response: ramp up / ramp down speed (per mode) | ✓ (off by default, see notes) | raw ASUS WMI device `0x00110034` through debugfs `asus-nb-wmi` |
| CPU Boost mode (per mode) | ✓ (see notes) | `cpufreq/boost`, `energy_performance_preference` |
| Power profile (per mode) | ✓ (see notes) | `cpufreq/scaling_governor` |
| Energy preference (per mode, apart from CPU Boost) | ✓ (see notes) | `energy_performance_preference` |
| ASUS profile of a mode (per mode) | ✓ (see notes) | `platform_profile` |
| Active CPU threads (per mode) | ✓ (see notes) | `/sys/devices/system/cpu/cpuN/online` |
| Run a command when a mode starts (per mode) | ✓ (see notes) | `/bin/sh -c` in the window or tray process, as the desktop user |
| Rewrite power limits and fan curves at an interval | ✓ (off by default, see notes) | asus-armoury `ppt_*` / `nv_*`, `asus_custom_fan_curve` hwmon |
| Power limits (SPL/SPPT/FPPT) | ✓ (per mode, separate limits on AC and battery) | asus-armoury `ppt_*` |
| NVIDIA Dynamic Boost / temp target | ✓ | asus-armoury `nv_*` |
| NVIDIA TGP limit and base TGP (on models whose firmware has them) | ✓ (see notes) | asus-armoury `nv_tgp`, `nv_base_tgp` (read only) |
| GPU clock offsets, clock limits and power limit (per mode) | ✓ (off by default, see notes) | NVML, in a separate helper process |
| Live GPU status: clocks, power, temperature, load, VRAM, throttle reason | ✓ (while the dGPU is awake, on AC) | NVML |
| dGPU power state (active, asleep, off, not found) and recovery | ✓ (see notes) | `power/runtime_status`, `power_state`, PCI rescan |
| CPU temperature target (75-95 °C, per mode) | ✓ | Software feedback through asus-armoury |
| The CPU's own temperature ceiling (SMU, AMD Ryzen) | ✓ (see notes) | Boreas's own `boreas_smu` kernel module (DKMS) |
| Auto mode on battery / AC | ✓ | `power_supply` |
| GPU modes | ✓ (see notes) | `dgpu_disable`, `gpu_mux_mode`, cardwire D-Bus |
| Processes using the dGPU: list, close, Switch now | ✓ (see notes) | `fuser` / `/proc`, pidfd signals sent by the service |
| PCI backend: Eco without `dgpu_disable` (opt-in) | ✓ (untested on real hardware) | PCI `remove` and `rescan` |
| Run a program on the dGPU (`boreasctl dgpu`, `boreas --dgpu`) | ✓ | PRIME offload variables, `cardwire launch` |
| Refresh rate: lowest, max or Auto | ✓ (KDE, GNOME 48+, Hyprland, sway/wlroots, X11) | `kscreen-doctor`, `gdctl`, `hyprctl`, `wlr-randr`, `xrandr` (X11 only) |
| Panel overdrive | ✓ | `panel_overdrive` |
| Display brightness slider | ✓ (see notes) | KDE powerdevil D-Bus; else the service writes `/sys/class/backlight` |
| Keyboard Aura effects | ✓ (see notes) | hidraw, report 0x5D (output report) |
| Per-key keyboard colors (Strix G713 / G733P layout) | ✓ | Aura USB HID, `0x5D 0xBC` direct packets |
| Keyboard color that follows the CPU temperature, GPU mode or battery | ✓ | hidraw, written by the service |
| Keyboard colors that follow the screen (Screen colors) | ✓ (while the window or tray runs; untested on hardware) | screen capture in the user session (Qt Multimedia, desktop portal); the service writes the colors |
| Keyboard color on TUF models without an Aura USB device | ✓ (one color, no zones) | `asus::kbd_backlight/kbd_rgb_mode` |
| Keyboard brightness | ✓ | `asus::kbd_backlight` |
| Separate keyboard brightness on AC and battery (`boreasctl kbd-battery`) | ✓ | `asus::kbd_backlight`, written when the power source changes |
| Keep the keyboard lit while the screen is off (off by default, `boreasctl kbd-keep-lit`) | ✓ (see notes) | `/sys/class/drm/*/dpms`, `asus::kbd_backlight` |
| Keyboard light states: boot, awake, sleep, shutdown, battery (`boreasctl kbd-power`) | ✓ (see notes) | Aura USB HID report `0x5D 0xBD`; `asus::kbd_backlight/kbd_rgb_state` on TUF |
| Random color button, random colors for selected keys | ✓ | the effect's color; black asks the keyboard for random colors in Star, Highlight, Laser, Ripple |
| Gradient and zone test effects (`boreasctl aura gradient`, `boreasctl aura zonetest`) | ✓ (see notes) | Aura USB HID direct packets; four zone colors on four-zone keyboards |
| ROG key: configurable (open Boreas, next mode, mute microphone or speakers, camera, touchpad, overdrive, refresh rate, keyboard brightness, next effect) | ✓ | evdev `KEY_PROG1` from the N-KEY HID device; `KEY_PROG3` from asus-nb-wmi |
| Aura key (Fn+F4): the same actions as the ROG key | ✓ (off by default) | evdev `KEY_PROG3` from the N-KEY HID device; `KEY_PROG4` from asus-nb-wmi; `wpctl`/`pactl`; `kscreen-doctor`; `panel_od`; `asus::kbd_backlight` |
| Fan key: next mode when the kernel does not switch it | ✓ | evdev `KEY_PROG4` from the N-KEY HID device; `KEY_FN_F5` from asus-nb-wmi |
| Fan key color follows performance mode with static, per-key and sensor-driven lighting | ✓ (supported per-key layouts) | Aura USB HID direct packets |
| Fn lock (hotkeys with or without Fn; `boreasctl fn-lock on\|off\|auto`) | Not yet tested on hardware (N-KEY keyboard 0B05:19B6; Boreas leaves it alone until you set it) | HID feature report `0x5A 0xD0 0x4E` on the N-KEY hidraw node, same as hid-asus; re-applied after sleep and when the keyboard comes back; Fn+Esc should be followed |
| Boot sound | ✓ | asus-armoury `boot_sound` (legacy `asus-nb-wmi/boot_sound`), kept by the firmware |
| Camera on/off (stays off after a reboot) | ✓ | USB port `disable` of the built-in camera |
| Touchpad and touchscreen on/off (back on after a reboot) | ✓ | input `inhibited` |
| Status LEDs on/off | opt-in, untested (see notes) | asus-wmi debugfs DSTS/DEVS `0x000600C2` |
| Charge limit | ✓ | `charge_control_end_threshold` |
| One-time full charge (back to the limit when full or unplugged; `boreasctl charge full`) | ✓ | `charge_control_end_threshold`, not saved |
| Battery details: health, Wh, cycles, time left | ✓ (what the firmware reports) | `power_supply` `energy_*` / `charge_*`, `cycle_count` |
| Live monitor: temperature, fan, power, load, memory and CPU core clock graphs of the last 5 minutes (`boreasctl monitor` prints one sample) | ✓ (see notes) | hwmon, `powercap` RAPL, `/proc/stat`, `/proc/meminfo`, `cpufreq`, `nvidia-smi` only while the dGPU is awake |
| Battery voltage, manufacturer, technology and live watts | ✓ (what the firmware reports) | `power_supply` `voltage_now`, `manufacturer`, `technology`, `power_now` / `current_now` |
| Charge limit presets 60 / 80 / 100 % | ✓ (Fans and power page) | `charge_control_end_threshold` |
| Sleep type (s2idle / deep) | ✓ (see notes) | `/sys/power/mem_sleep` |
| Keep running with the lid closed | ✓ (see notes) | logind `handle-lid-switch` inhibitor (`systemd-inhibit`) |
| Stop nvidia-powerd on battery | ✓ (see notes) | `systemctl stop/start nvidia-powerd.service` |
| Separate mode on a USB-C charger | ✓ (see notes) | `charge_mode`, `power_supply` type `USB` |
| Game mode: performance mode while a bound game runs (per game or one default) | ✓ | the bound process in `/proc`; a manual mode choice wins until the game exits |
| Game rules: any game (Steam, Heroic, Lutris, Proton), one Steam app id, one program path (`boreasctl game list`, `boreasctl game add any`, `boreasctl game remove`) | ✓ | `/proc/PID/environ` (launcher variables only) and `/proc/PID/exe`; a rule for one game wins over Any game; a program path matches a program as the system sees it, so not inside Flatpak, an AppImage or the Steam runtime container (use a Steam app id there) |
| Keyboard profile while a game runs (per game or one default) | ✓ | hidraw, never stored in the keyboard |
| Keyboard profile on battery | ✓ | hidraw; game lighting has priority, a manual lighting change wins until the power source changes |
| Fn+F5 | ✓ | the service watches `platform_profile` and re-applies the mode's settings |
| Re-apply after sleep | ✓ | systemd-sleep hook |
| Temperatures in Fahrenheit (window and tray only) | ✓ | display setting; the service and `boreasctl` stay in Celsius |
| Keep the window on top | ✓ (X11/XWayland, KDE Wayland) | Qt window flag; a KWin script on Wayland |
| Notification when the mode changes outside the window | ✓ (can be switched off) | tray notification (`org.freedesktop.Notifications`) |
| Start in the tray at login, or with the window open | ✓ | `~/.config/autostart/boreas.desktop` |
| Tray icon: colored, white or black | ✓ | tray icon (StatusNotifierItem) |
| CPU and GPU temperature in the tray | ✓ (off by default) | extra tray icons from the service status |
| System information window and `boreasctl sysinfo` | ✓ | `/sys`, `/proc`, `/etc/os-release`, read as the user |
| Diagnostics text for bug reports (`boreasctl diagnostics`) | ✓ (scrubbed, shown before it is shared, nothing is sent) | service log, kernel log, sysfs |
| BIOS list from ASUS (`boreasctl bios`) | ✓ (the download opens in the browser) | ASUS support web API, model code only |
| Beta update channel | ✓ (opt-in, install.sh copies only) | GitHub prereleases `vX.Y.Z-beta.N` |
| System files status | ✓ (read only) | file checks, `systemctl is-enabled` / `is-active` |

## Desktop extras

These run in your own session (the window, the tray app and your user units), not in the root service.
Their choices are kept in the app's own settings file (`~/.config/boreas/boreas.conf`), not in the service config.

| Feature | Boreas | Linux interface |
|---|---|---|
| Dictation: speech typed into the focused window (off by default) | ✓ (see notes) | `pw-record`, `whisper-cli` (whisper.cpp), xdg-desktop-portal RemoteDesktop and GlobalShortcuts |
| On-screen keyboard (letters, symbols, PC keys; US and Turkish labels) | ✓ (see notes) | a virtual keyboard through `/dev/uinput`, a separate process on XWayland |
| Gamepad navigation in the Boreas windows (off by default) | ✓ | evdev, read without grabbing the device |
| Virtual microphone: noise suppression, equalizer, echo, reverb, voice pitch, output gain | ✓ (off by default) | PipeWire `filter-chain` module, run by the user unit `boreas-mic.service` |

## Notes

**CPU Boost mode.** The policies are:

- Default
- Disabled
- Efficient
- Balanced
- Aggressive
- Max

**Power profile.** The choices are Default, Power saver and Performance.
It sets the CPU frequency governor.
The desktop power menu did this before Boreas masked power-profiles-daemon.

**Energy preference.** Follow CPU Boost by default, which is the pairing above. Any preference the
CPU offers can be chosen instead (Default, Fastest, Leaning to speed, Leaning to battery, Least battery),
for example boost off with Leaning to battery. Under the Performance power profile the kernel fixes it.

**ASUS profile** (the firmware profile). Automatic by default: the profile of the mode's base, shown
in brackets, for example Automatic (Balanced). Another profile gives the mode that profile's
own fan curve and power limits before the mode's settings are applied. Fn+F5 cycles the three firmware
profiles and picks the first mode that uses the new one (Silent, Balanced, Turbo, then the custom modes);
a profile no mode uses is skipped. The fan key color and the tray color still follow the mode's base.

**Active CPU threads.** All by default. A limit turns the SMT sibling threads off first (the
highest-numbered first), then whole cores; cpu0 always stays on and at least 2 threads stay on. A mode
without a limit, and stopping the service, turns back on the threads Boreas turned off; a CPU switched
off by something else (`maxcpus=`, a script) is left alone unless a mode sets a limit.

**Run a command when a mode starts.** Set in the Power card for each mode and kept in your own settings,
not in the service's file. It runs as your user with `/bin/sh -c` on every switch to the mode, including
a switch by the charger, a key or a game; `BOREAS_MODE`, `BOREAS_MODE_NAME` and `BOREAS_MODE_BASE`
describe the mode. The Boreas window or tray icon must be running. A switch that is undone within one
status poll (2-5 s) may be missed. A command that switches the mode itself is paused for 30 s when the
mode bounces straight back 3 times, or after 12 runs in 30 s; going round the modes by hand is not held back.

**Rewrite power limits and fan curves.** Settings --> Rewrite power and fan limits, or
`boreasctl reapply-every 0|5..3600` (seconds). At that interval the service compares the mode's power
limits and fan curves with the hardware and writes back only what the firmware changed. It never writes
the firmware profile. While the CPU temperature target is active it leaves SPL/SPPT/FPPT to that controller.

**The CPU's own temperature ceiling.** It is on by default.
It needs `\_SB.AM00` in the BIOS, except on Renoir, Lucienne and Cezanne (Ryzen 4000 and 5000 mobile).
There the BIOS writes the SMU mailbox without a lock, so the module uses its own lock only.

**CPU tuning (not yet measured on hardware).** SMU power limits (STAPM, slow/fast PPT, their time
constants, TDC) and the AMD Curve Optimizer (all cores, -30..0). Not in the table above until it is
measured. Off until you switch it on in the CPU tuning card (Fans and power page) or with
`boreasctl tuning on`. Then each mode can carry SMU power limits and a Curve Optimizer offset
(`boreasctl smu-limit`, `boreasctl co`). Only Dragon Range / Raphael (family 0x19 model 0x61) for now.
The values are lost at restart. If the computer stops while they are on and within two minutes of a
new value or of waking from sleep, Boreas pauses CPU tuning at the next start. See [cpu-smu.md](cpu-smu.md#power-limits-and-curve-optimizer).

**GPU modes.** Eco, Standard, Optimized and Ultimate. cardwire adds Smart.

- The chosen GPU mode, Eco included, is applied again at every start of the service. After sleep it is
  applied again with cardwire; with the firmware backend only Optimized is (Eco stays as the firmware left it).
- Firmware Eco and Optimized need an NVIDIA dGPU.
- cardwire has no Optimized.
- Radeon with cardwire is untested.
- The PCI backend is for laptops without `dgpu_disable`; it is off until chosen.
  See [GPU backends](gpu-engine.md#pci-backend-opt-in).
- The dGPU processes window never closes the desktop session, system services or
  another user's processes. See [GPU backends](gpu-engine.md#processes-using-the-dgpu).

**Fan response.** How fast the firmware ramps the fans up and down, five levels each way.
There is no kernel attribute for it, so the service uses the raw ASUS WMI files in
`/sys/kernel/debug/asus-nb-wmi`. It stays off until you turn on **Fan response** under the fan
curves (or run `boreasctl fan-response on`). The service then asks the firmware once whether the
device is there and keeps the firmware's own values; the levels appear only when it answers.
A mode without its own levels keeps the firmware's values. Turning the switch off writes the
firmware's values back. `boreasctl fan-response <up> <down>` sets the active mode's levels,
`boreasctl fan-response default` clears them. Needs debugfs mounted; untested on real hardware.

**System card (Settings).** Every row shows only where the laptop offers it, and every one is off until chosen.

- Sleep type: shown only when the firmware offers more than one type. Default leaves the kernel's choice
  (and goes back to it at once; the choice made at boot is kept in /run, so a service restart does not lose it). The kernel resets the type at every boot; Boreas writes the chosen one
  again at boot and after sleep. `boreasctl sleep-type deep|s2idle|default`. Untested on a laptop with
  `deep`: on firmware with a broken S3, resume can fail and need the power button.
- Keep running with the lid closed: the service holds a logind lid inhibitor while it runs. KDE handles the
  lid itself (PowerDevil) and may still sleep on lid close: set it in System Settings --> Power Management.
  Do not put the laptop in a bag while it is on. `boreasctl lid awake|default`.
- Stop nvidia-powerd on battery: stopped on unplug, started again on the charger only if Boreas stopped it
  and the unit is enabled. Nothing happens in Eco; in Ultimate the dGPU is always on, so it works there. `boreasctl powerd-battery stop|keep`.
- USB-C charger: a mode for when only a USB-C charger is connected (`charge_mode` 2). "Same as on AC" by
  default. Untested on real USB-C charging. `boreasctl usbc-mode silent|balanced|turbo|<id>|same`.

**TGP limit.** The GPU TGP limit row appears only where the firmware exposes `nv_tgp`. Base TGP is shown,
never written. After a change to an `nv_*` value Boreas restarts nvidia-powerd (`systemctl try-restart`),
because it reads the limits only when it starts. With the dGPU asleep the restart waits until it wakes up.

**GPU tuning.** Core and memory clock offsets, core and memory clock limits, and the GPU power limit.
See [GPU tuning](gpu-tuning.md). It is off until you turn on **Apply GPU tuning** for a mode.

- Offsets are limited to ±250 MHz (core) and ±500 MHz (memory), inside the driver's own range.
- The power limit row appears only where the driver lets you change it. Otherwise the card shows the limit
  the firmware sets.
- `boreasctl gpu-tune` shows and edits the active mode's values.

**dGPU power state.** The GPU card and the tray show whether the dGPU is active, asleep, off or not found.
If the dGPU was switched on but does not come back on the PCI bus, Boreas offers to wake the PCIe port and
scan the bus again (`boreasctl gpu recover`). This needs the firmware GPU engine.

**Refresh rate.** Auto also turns panel overdrive on and off with AC.

- Boreas uses the display tool of the desktop it runs on: `kscreen-doctor` on KDE, `gdctl` on GNOME 48 or newer, `hyprctl` (or `wlr-randr`) on Hyprland, `wlr-randr` on sway, river, Wayfire and labwc, `xrandr` in X11 sessions. Without one, the row is hidden.
- Only the KDE path is tested on real hardware. The GNOME, Hyprland, wlroots and X11 paths are tested with recorded tool output.
- `xrandr` is never used under Wayland: there it talks to XWayland, which does not show the panel's real rates.
- The panel is found by its name (`eDP` or `LVDS`). An X11 driver that gives it another name is not supported yet.
- GNOME: the change is not saved by Mutter, and every screen is given again as it is, only the panel's mode changes. When Boreas cannot read the layout, it changes nothing. GNOME before 48 has no `gdctl`.
- Hyprland: the change lasts until `hyprland.conf` is reloaded. It keeps the position, scale and rotation; `vrr`, bit depth and mirror settings from `hyprland.conf` are not carried over until the reload.
- wlr-randr 0.4 or newer is needed (JSON output). niri and COSMIC are not supported yet.

**Keyboard Aura effects.**

- All keyboards: static, breathe with two colors, cycle and strobe.
- Rainbow: all keyboards except single-zone ones.
- Per-key keyboards also get Star, Rain, Highlight, Laser, Ripple, Comet and Flash.
- Four-zone keyboards: a color for each zone.

**Per-key keyboard colors.** On a per-key controller with the Strix 17 (G713 / G733P)
body, choose **Per-key colors**, then **Edit key colors…**. Select keys, choose a
color or Off, and press Apply; the editor stays open. Unset keys are off. Backspace,
Enter, right Shift, Space, right Alt and the lightbar each control all their LED segments together.
Brightness stays under the existing keyboard brightness control. Colors are restored at
boot and after sleep. Other bodies need their own verified layout before this mode is offered.

`boreasctl aura-key esc '#ff0000' w '#ffffff'` sets individual keys and switches to
per-key colors. Additional key/color pairs update the saved colors; `off` turns a key
off. `boreasctl aura keys` switches to the saved colors. Key IDs are in
[`boreas/keylayout.py`](../boreas/keylayout.py). Quote hex colors so the shell does
not treat `#` as a comment.

**Screen colors.** The Boreas window or tray icon captures the screen in your session (on Wayland the
desktop asks once for screen sharing and shows its sharing indicator while it runs). Each frame is reduced
to 16 average colors of the upper three quarters of the screen, about 10 times a second; only these
colors go to the service, which writes them to the keyboard. Per-key keyboards take the column above each
key and the lightbar takes the average; other keyboards, TUF included, take the average color. The
color button sets the color shown until the first frame arrives. Nothing is stored in the keyboard.
Capture stops when another lighting takes over (a game or battery profile, another effect), when you quit
Boreas, and while the screen is off; without new frames the keyboard keeps the last colors. There is no
`boreasctl` command for it. It needs Qt Multimedia with its FFmpeg backend (on Arch `qt6-multimedia-ffmpeg`).

**Keep the keyboard lit while the screen is off.** Off by default. When the screen reports Off and the
keyboard light is out, the service lights it again with the last level above 0 it had while the screen was
on (KDE puts the light out while the screen still reports On, so a 0 read then is not taken as a choice). A
light put out with the Fn keys stays out where the keyboard reports key changes (`brightness_hw_changed`);
elsewhere it is lit again. Nothing is read while the option is off. It needs a screen that reports its
power state through DRM `dpms`; otherwise the option is greyed out.

**Keyboard light states.** Nothing is sent until a box is changed: the keyboard's own default is all on.
The states are kept in the keyboard, so Boreas sends them when they change (and once after the service
starts), not at every wake. The On battery column replaces Awake while unplugged. Restore defaults sends
all on again. The lightbar row appears on bodies whose layout has a lightbar.

**Gradient and zone test.** Per-key keyboards with a known layout and four-zone keyboards. The gradient runs
from the first color on the left to the second on the right. The zone test paints eight colors from left to
right (four on a four-zone keyboard) to show how the zones and the lightbar are wired. Neither is stored
in the keyboard: the service draws them again after boot and sleep.

**Keyboard color on TUF models.** Without an Aura USB device, Boreas uses the firmware path.
It offers static, breathe, cycle and strobe with one color, and the colors that follow the machine.

**Window and tray.** These are per-user choices in Settings, stored in `~/.config/boreas/boreas.conf`.
Keep the window on top uses the Qt window flag on X11 and XWayland. On Wayland it needs KDE: a small
KWin script keeps the Boreas windows above the others and is unloaded when Boreas quits. Other Wayland
desktops have no way to do it, so the switch is greyed out there. The mode notification appears when
the mode changes from a key, Fn+F5, a game or the charger while no Boreas window has the focus. The
temperature icons show "--" for a sleeping dGPU; Boreas does not wake it to read the temperature.

**ROG, fan and Aura keys.** Choose their actions in the Keys card of the Settings window, or use
`boreasctl key rog|aura ACTION` (open, next, none, mic-mute, speaker-mute, camera, touchpad, overdrive,
refresh-rate, kbd-brightness, next-effect) and `boreasctl key fan next|none`. `boreasctl rog-key` and
`boreasctl fan-key` still work. The fan key keeps Next mode and Nothing: the kernel switches the firmware
profile on Fn+F5 by itself, so any other action would change the mode as well. The fan key waits one
second and switches modes only if the kernel has left `platform_profile` unchanged. The Aura key does
nothing until an action is chosen. The service runs overdrive, keyboard brightness, next effect, camera
and touchpad itself. Open Boreas, mute microphone, mute speakers and next refresh rate run in the tray app,
including when it was started with `boreas --hidden`; keep the tray app running (Start at login) to use
them. The tray app shows a short notification for each action. Which device sends Fn+F4 differs between
models: both are handled. The service finds input devices again after reconnect or resume and leaves the
keys available to the desktop.

**Hardware switches.** The Settings window shows a switch for each one this laptop has; `boreasctl
boot-sound|camera|touchpad|touchscreen on|off` does the same. The camera is switched off at its internal
USB port, for every app; an external webcam is never touched. Boreas keeps it off after a reboot or
resume. The touchpad and touchscreen are not stored: they come back on after a reboot, so a laptop
without a mouse cannot be left without a pointer. On KDE the desktop's own touchpad setting is a separate
switch.

**Status LEDs.** This uses a raw firmware call that has not been tested on a real laptop yet, so it is
off until you allow it: `boreasctl status-led enable`. Then the switch appears in the Settings window
(only when the firmware reports the LEDs) and `boreasctl status-led on|off` works. `boreasctl status-led
disable` turns the LEDs back on and stops all status LED calls. It needs debugfs (not available with
kernel lockdown).

**Display brightness.** The slider in the Built-in display card goes from 5 to 100 percent, never to a
black panel. On KDE it goes through powerdevil, so KDE's own slider stays in step. Elsewhere, and with
`boreasctl brightness 5..100`, the service writes the kernel backlight. Nothing is stored: the desktop
keeps its own level. Gamma is not offered: KDE Wayland has no interface for it.

**Dictation.** Turn it on in Settings, in the Dictation card. It needs `whisper-cli` (the `whisper-cpp`
package) and a model: Base (148 MB) or Small (488 MB), downloaded from Hugging Face only when you press
Download and checked against its SHA-256. The model is stored in `~/.local/share/boreas/asr`. Boreas binds
a shortcut through the GlobalShortcuts portal (suggested: Meta+Alt+D; the desktop may ask once). Hold to
talk records while the key is held; Press to start and stop also stops after 1.5 s of silence. The tray
menu and the Dictation card have a Dictate button as well (press to start, press again to stop); it is the
way left when the desktop has no shortcut portal or refuses it, and the card then says so. The recording stays in memory; whisper-cli reads it from a private temporary
file that is deleted right after. The text is typed through the RemoteDesktop portal, so letters such as
ğ and ş do not depend on the keyboard layout. The desktop asks once for permission and remembers it.
Test records 3 s and only shows the text. Audio and text are never logged.

**On-screen keyboard.** Settings, Desktop: Show opens it, the tray menu has it too, and a second click closes it.
It types through a virtual keyboard on `/dev/uinput`, so the user needs write access to that device
(a `uaccess` udev rule or the group that owns it); without it the Show button is disabled and the reason is shown.
Boreas never changes that permission. The compositor applies your own layout to the keys; the labels follow
the desktop layout (KDE's current layout, then `XKB_DEFAULT_LAYOUT`, `~/.config/kxkbrc`, the system layout)
and show US QWERTY for layouts other than US and Turkish. On Wayland the keyboard window runs on XWayland
so it does not take the focus. If KDE still gives it the focus, the Fix focus on KDE switch adds one window
rule of Boreas's own to `~/.config/kwinrulesrc` after you agree; turning it off removes only that rule.
Typed keys are never logged.

**Gamepad navigation.** Off by default. While a Boreas window is the active one, the D-pad or left stick moves
the focus, A presses, B goes back, X (or Y) opens the on-screen keyboard and the right stick scrolls.
It does nothing while another app is in front, and games keep the gamepad.
The fan curve editor cannot be edited with a gamepad yet.

**Live monitor.** The window asks the service for one sample a second while it is shown and stops when it is
hidden or paused. The service reads the sensors, because CPU package power (RAPL `energy_uj`) is readable only by
root; without RAPL the APU's PPT figure from the amdgpu hwmon is shown, named PPT. The dGPU is never woken for a
graph: nvidia-smi runs only when the dGPU is already awake (with cardwire, its GPU state is at most 2 seconds
old and the PCI runtime status in sysfs must also say active), never on battery in hybrid mode and never in Eco,
at most once every 2 seconds. The first nvidia-smi reading after a wake, a pause or a failed query is thrown
away, and a power figure above 1.25 times the dGPU's power limit, or above 125 W when the limit is lower than
100 W or unknown, is dropped (some drivers report a bogus first reading). `boreasctl monitor` waits half a
second between two readings, so its one sample carries real power, load and dGPU figures. A sample is shared
for half a second between clients. Click a legend entry to hide that line.
Turn the wheel over a graph to zoom the time axis of every graph, down to the last 15 seconds; while the
monitor is paused, the zoom follows the pointer. Scroll sideways or hold Shift to move, and double click to
show the 5 minutes again.
The CPU core clocks card draws one line per physical core (the faster of its two threads), named after the
core's first CPU number. One core at full boost can heat the CPU while the average load and clock stay low.

**System information.** Settings --> System information shows the model, BIOS, kernel, distribution,
processor, memory, graphics cards with their drivers, disks, network devices, sound cards, the battery
and Boreas itself. Copy puts the same text, in English, on the clipboard. It never reads serial numbers,
UUIDs, MAC or IP addresses, and it never runs `lspci` or `nvidia-smi`, which can wake a sleeping dGPU.

**Diagnostics.** System information --> Diagnostics, or `boreasctl diagnostics`, collects the service
status, settings, firmware attributes, kernel modules, service and kernel logs in one text. Game and
keyboard profile names (also in the service log), process names, the host name, the user name, the
home folder, UUIDs, MAC and IP addresses and serial numbers are replaced. A host named like the
distribution or the model is kept, so those names stay readable. Read it before sharing: the scrubbing
is pattern based. If the running service is older than the window (not restarted after an update),
only the system part is shown with a note to restart the service.
Report a bug copies the text (at most 60,000 characters; Save writes all of it) and opens GitHub's
bug form with the model, system and version filled in. Boreas sends nothing itself. Run
`boreasctl diagnostics` as yourself, not with sudo, so your own names are the ones replaced.

**BIOS list.** Settings --> Updates and files asks ASUS for the BIOS builds of this model when the
window opens (a list younger than a day is reused) or on Refresh. Only the model code from the BIOS
version (for example `G713PV`) is sent, to rog.asus.com. Each build shows whether it is newer than the
installed one, a legend explains the dot colors, and the newest build of each group is marked. Download opens the file in the browser; Boreas never installs a BIOS. Windows-only
installers from the same list are not shown. The endpoint is not an official API and can change.

**Beta channel.** Updates and files --> Receive beta versions also offers GitHub prereleases tagged
`vX.Y.Z-beta.N`. A beta comes before its final release, so turning the switch off later offers the
final release as soon as it is out, but never an older one. Copies installed by a package are updated
by the package manager and do not show the switch. See [install.md](install.md#beta-versions).

**System files.** Updates and files lists the program files, the update helper, the commands, the
service, the sleep hook, the menu entry, the settings file, the hand-over from asusd / supergfxd /
power-profiles-daemon, the CPU temperature module and files older versions left. It changes nothing;
to repair, run `sudo ./install.sh` again or reinstall the package.

**Virtual microphone.** Settings --> Virtual microphone turns it on; **Settings...** opens the chain.
Applications then see a new input called "Boreas Microphone".

- The equalizer (five bands), echo, reverb and output gain use PipeWire's own filters and need nothing else.
- Noise suppression needs `noise-suppression-for-voice` (RNNoise) or `deepfilternet-ladspa` (DeepFilterNet).
- Voice pitch needs `swh-plugins`.
- A box whose plugin is missing stays disabled and names the package. Boreas installs nothing itself.
  A plugin installed while Boreas runs is found the next time the microphone window opens.
- A value change reaches the running chain at once. Turning a part on or off, or choosing another input,
  restarts the chain, and the input disappears for a second or two.
- **Listen** plays the virtual microphone on your output. **Test** records three seconds of it and plays
  them back. Wear headphones to avoid feedback.
- The status says "Running" only after the chain's input has appeared in PipeWire. A chain that does not
  come up (for example a plugin that fails to load) is stopped and reported as not started.
- **Start at login** enables the unit, so the microphone is there before Boreas starts. Boreas then uses
  the running chain as it is and does not restart it. The unit also comes back when PipeWire restarts;
  without Start at login, opening the microphone window starts it again.
- The chain is written to `~/.config/boreas/mic/boreas-mic.conf` and the unit to
  `~/.config/systemd/user/boreas-mic.service`. **Reset** puts every effect back to its default.
- Uninstalling Boreas leaves both files in place, and an enabled unit keeps starting at login.
  Turn the microphone off before you uninstall. Afterwards, remove it as your own user (not with sudo):
  `systemctl --user disable --now boreas-mic.service`, then delete those two files and run
  `systemctl --user daemon-reload`.
- Rules in your own PipeWire configuration (for example `pipewire-pulse` quirks for an application)
  apply to Boreas Microphone like any other input.

## Languages

The interface comes in English and 10 core languages: Turkish, Simplified Chinese, Hindi, Spanish, Arabic
(right to left), French, Brazilian Portuguese, Russian, German and Japanese. They live in
`boreas/translations.py`. More languages live as one file each in `boreas/locales/`. Those files are machine
translated drafts, and corrections from native speakers are welcome (see [CONTRIBUTING.md](../CONTRIBUTING.md#translations)).

- The language is chosen at install, or later with the globe button or in Settings. `BOREAS_LANG` overrides it.
  The system locale is not followed on its own.
- Locale names are understood: `zh_TW.UTF-8` and `zh_HK` mean Traditional Chinese, `nn_NO` and `no` mean
  Norwegian Bokmål, `tl` means Filipino. A text without a translation is shown in English.
- Qt's own texts (Yes/No, the color dialog) follow the language where Qt ships a catalog. Qt 6 ships none for
  Hindi, Thai, Vietnamese, Indonesian, Greek, Romanian, Malay, Bengali, Nepali, Filipino, Serbian, Slovenian,
  Lithuanian, Macedonian or Norwegian Bokmål, so those texts stay in English.
- A long language list scrolls in the window's language menu.

## Not yet

- AniMe/Slash matrix
- AMD Ryzen CPU undervolt (Curve Optimizer) and SMU power limits: written, off by default, waiting
  for the measurements on hardware (see the CPU tuning note)
- peripherals (mouse, headset)
- remapping single F keys

## How it is built

Boreas is written from scratch for Linux in Python and Qt, with a small C kernel module.
The optional cardwire backend uses the official daemon over D-Bus. Boreas does not bundle cardwire code.
Hardware references from other projects are listed in the [third-party notices](../THIRD_PARTY_NOTICES.md).
