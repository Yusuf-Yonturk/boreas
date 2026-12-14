# GPU backends

Boreas has three GPU backends: firmware (the default), cardwire for eBPF GPU switching, and an opt-in PCI backend for laptops without `dgpu_disable` (untested on real hardware).

## Firmware

Firmware uses the ASUS GPU controls. It is the default backend.

- Switching to or from **Ultimate** changes the MUX and needs a reboot.
- **Eco --> Standard** works right away, without a reboot.
- **Standard --> Eco** can freeze the system if `dgpu_disable` is written while the dGPU
  driver is bound. So the service first stops nvidia-persistenced and nvidia-powerd,
  unloads the NVIDIA modules and removes the PCI device.
- If the dGPU is in use, for example by KWin, a game or CUDA, Eco is postponed. The
  service retries every 15 s. On boot it applies Eco before the display manager starts.
- On KDE Plasma under Wayland, KWin keeps the dGPU open for the whole session. There Eco
  is applied on the next boot.
- If the NVIDIA module cannot be unloaded, or Eco fails for another reason, the service
  stops retrying. It tries again when you choose Eco again or reboot.

Eco and Optimized need an NVIDIA dGPU. The steps above only know how to let go of an
NVIDIA dGPU. With a Radeon dGPU, for example on the 2022 ROG Zephyrus G14, Eco and
Optimized are not shown and the service refuses them. Writing `dgpu_disable` while
amdgpu is bound can freeze the system. Standard and Ultimate work as usual. A saved Eco
or Optimized falls back to Standard with a notice.

## cardwire backend (D-Bus)

cardwire is Boreas's eBPF backend. It talks to the official `cardwired` daemon over
system D-Bus. Boreas does not bundle or link cardwire code.
The [official cardwire repository](https://github.com/OpenGamingCollective/cardwire)
is maintained by its creator, luytan.

Upstream cardwire supports Wayland only. X11 is not supported.

### Selection and installation

Install `cardwire` from your distribution's packages: CachyOS or the AUR, or Terra
on Fedora. Bazzite includes cardwire in its image. See the official repository for
upstream installation instructions. For example, on CachyOS:

```sh
sudo pacman -S cardwire
sudo systemctl enable --now cardwired
```

Boreas does not install or mask `cardwired`. It can enable and start the service
after you confirm (see Backend transitions). Select **cardwire** in the
**GPU engine** row of the GPU mode card (**Firmware / cardwire**), or run:

```sh
boreasctl gpu-backend cardwire
```

The cardwire choice appears when cardwire is installed (the `cardwired.service` unit
exists), also while the service is stopped. If already selected, it remains visible
when the service is unavailable.
Selection requires cardwire to offer Integrated mode. First leave firmware Eco or
Ultimate, select Standard and reboot if required. The backend choice is saved in
`/etc/boreas/config.json` after the transition succeeds.

A `BOREAS_GPU_BACKEND` environment override takes precedence over the config.
While it is set, the UI/CLI backend switch refuses to save an ineffective preference.
To remove an old systemd override, remove that setting with
`sudo systemctl edit boreasd`, then run `sudo systemctl daemon-reload` and
`sudo systemctl restart boreasd`. See the history note below for the retired `ebpf` value.

### Modes and ownership

| Boreas mode | cardwire mode |
|---|---|
| Eco | Integrated |
| Standard | Hybrid |
| Smart | Smart |

With this backend the GPU mode card shows cardwire's modes, and Optimized is not one
of them: the button is hidden, `boreasctl gpu optimized` is refused, and a saved
Optimized becomes Standard when you select cardwire. Boreas never changes cardwire's
mode because of the power source. For "off on battery, on when plugged in" use
cardwire's own setting, `cardwire config battery-auto-switch` (not tested with Boreas).
Keep cardwire's external-display switching disabled; it is disabled by default.
Ultimate still uses Boreas's firmware MUX path and requires a reboot.

cardwire manages `nvidia-powerd`: it stops it in Integrated and starts it in Hybrid.
Boreas does not manage that service in this backend.

Smart is offered only with this backend and only when cardwire lists it (laptops with
one integrated and one discrete GPU). Boreas writes cardwire's Smart mode and then
leaves every decision to cardwire: it does not follow the power source and writes
nothing more while cardwire stays in Smart. In cardwire 0.12 Smart keeps the dGPU
blocked, like Integrated, until an app is allowed in cardwire (its app list, a
`CARDWIRE_*` environment variable, `cardwire launch <program>` or `boreasctl dgpu <program>`); games are not
detected automatically. Because the dGPU is blocked, Boreas refuses Smart while a
display is connected to the dGPU, as it does for Eco.

If cardwire is switched to Smart with its own tool, Boreas does not write over it: at
the next start or resume it saves Smart as its own mode. Choosing Eco or
Standard in Boreas replaces Smart. Manual is not offered: choosing a mode
in Boreas replaces it. When you leave cardwire for firmware, a saved Smart
becomes Standard.

### Backend transitions

If `cardwired` is stopped, selecting cardwire asks to enable and start it.
Boreas runs `systemctl enable --now cardwired.service`, waits up to 15 seconds for
D-Bus, and selects cardwire when it answers. From the command line:

```sh
boreasctl gpu-backend cardwire --start-cardwired
```

Without the flag, selecting cardwire while the service is stopped is refused.
If the switch fails after starting the service, Boreas restores its previous active
and enabled state, backend and GPU mode. A failed rollback is reported in the notice.

Only `cardwired.service` can be enabled or started by this request. It goes through
`/run/boreas.sock` (root:wheel, mode 0660). Every member of `wheel` can request it
without a password, like other Boreas settings.

Choosing firmware does not stop or disable `cardwired`.
To return from cardwire to firmware while cardwired is running, select firmware
directly:

```sh
boreasctl gpu-backend firmware
```

Boreas writes Hybrid before releasing cardwire. Backend selection does not change
the MUX or request a reboot; Ultimate and a pending Ultimate request are preserved.
If cardwired is already stopped or removed, Boreas can still leave this backend
without writing a mode over D-Bus. If the stopped unit is still enabled with
Integrated saved, Boreas asks you to start cardwired so it can write Hybrid, or
disable the unit before leaving. Otherwise cardwire would hide the dGPU again at
its next start.

### Shutdown and startup

Stopping Boreas leaves cardwire's mode unchanged. cardwire restores its own saved
mode on boot. `boreasd.service` orders itself after `cardwired.service` without a
Wants or Requires dependency; this ordering does not start cardwired. If cardwired
arrives late at startup, Boreas retries the saved target every few seconds for up
to two minutes.

### Limits and test status

Eco is refused if a display is connected to the dGPU. An unreadable connector
status also prevents entering Eco. Choose Standard before connecting a dGPU
display; Boreas does not provide automatic display-triggered switching here.
The client must be able to identify one NVIDIA or AMD dGPU.

The status line shows `cardwire · <policy> · <power_state> / <runtime_status>` and a
summary of processes holding the dGPU; the tooltip lists the processes. Missing
power or runtime readings appear as `?`. Eco policy alone does not prove the GPU
is asleep. For an NVIDIA dGPU, the status line also shows RTD3 when the driver
reports it as disabled or not supported. Unreadable RTD3 data is omitted.

Radeon dGPUs and cardwire 0.13 have not been tested on hardware. Allowing an app in
Smart and how long the dGPU stays awake on battery in Smart are also untested.
Unit tests cover display refusal, AMD discovery and the 0.13 reply format with a
fake D-Bus. These are not hardware tests.

Tested on 29 November 2026 with cardwire 0.12.3 (CachyOS package) on an ASUS ROG
Strix G713PV (RTX 4060), with `cardwired` running and Boreas 0.1.12 plus this backend:

- Selecting cardwire through `boreasctl gpu-backend cardwire` and in the GPU engine row.
- Eco: cardwire switched to Integrated, nvidia-powerd stopped, the dGPU's PCI device and
  `/dev/nvidia0` were hidden, and the dGPU reached D3cold within about 15 seconds.
- Standard: cardwire switched back to Hybrid, the dGPU and nvidia-powerd came back.
- Eco while cardwire was in Smart mode: Boreas went through Hybrid to Integrated.
- Leaving cardwire for firmware while in Eco: Boreas wrote Hybrid first.
- Smart: from Standard, cardwire switched to Smart, nvidia-powerd stopped and the dGPU
  reached D3cold about 25 seconds later. Choosing Smart again and a reapply wrote nothing.
  Smart to Eco, Eco to Smart and Smart to Standard worked. With Standard saved in Boreas,
  `cardwire set smart` followed by a reapply made Boreas save Smart without a write.
- Smart and the power source: unplugging the charger and plugging it back in left cardwire
  in Smart and Boreas wrote nothing. The dGPU woke to D0 when the charger was unplugged
  and was back in D3cold about 10 seconds after it was plugged in again.
- Reboot in Smart with `cardwired` enabled: cardwire restored Smart itself, `boreasd`
  started after it and reported Smart with no error, and the dGPU was in D3cold.
- Reboot in Eco with `cardwired` enabled: cardwire restored Integrated itself, `boreasd`
  started after it, Boreas reported Eco with no error and the dGPU was in D3cold.
- `cardwired` coming up late: `boreasd` was started with `cardwired` stopped and cardwire
  left in Hybrid. `boreasd` started normally and showed the D-Bus error as a notice. When
  `cardwired` came up 12 seconds later, Boreas wrote Integrated about 3 seconds after it,
  cleared the notice, and the dGPU reached D3cold about 10 seconds later.
- A display on the dGPU: with a TV on the HDMI port (which the dGPU drives), Eco was
  refused with "A display is connected to the dGPU; refusing Eco", cardwire stayed in
  Hybrid and the dGPU stayed on.

## PCI backend (opt-in)

For laptops whose firmware has no Eco switch (no `dgpu_disable`), for example some muxless
TUF and Vivobook models. It is offered only when there is no `dgpu_disable`, the MUX does
not put the panel on the dGPU, and a built-in NVIDIA dGPU that is not the boot display sits
next to another built-in display device (the iGPU). It is off until chosen with the **PCI**
segment of the GPU engine row or `boreasctl gpu-backend pci`; selecting it changes nothing
by itself.

Eco then runs the same detach step as firmware Eco: stop `nvidia-persistenced` and
`nvidia-powerd`, unload the NVIDIA modules and remove the dGPU's PCI functions. A busy
dGPU postpones Eco exactly like firmware Eco, and Eco is refused while a display is
connected to the dGPU. Standard scans the PCI bus again (with the empty PCIe port kept
awake) and loads the driver. Boreas writes `/etc/boreas/gpu-pci-eco` while the dGPU is
off the bus.

The dGPU comes back with every boot. boreasd starts before the display manager and takes
it off again when the saved mode is Eco. Boreas writes no modprobe blacklist and no udev
rule: a blacklist does not reach a driver that the initramfs loads, and a vendor-wide
udev rule would also remove an NVIDIA eGPU. Leaving the backend brings the dGPU back.
Removal hides the dGPU from the system; whether the dGPU then reaches its lowest power
state depends on the laptop's ACPI and is not measured. The backend is untested on real
hardware.

## Processes using the dGPU

**dGPU processes** in the GPU card (`boreasctl gpu-users`) lists the processes that hold
the dGPU's device files, with PID, user and systemd unit. **Close app** sends SIGTERM,
**Force close** SIGKILL, each after a confirmation (`boreasctl gpu-kill <pid> [--force]`).
The service checks every request again: the process must still hold the dGPU with the same
start time, it must belong to the caller (the uid of the socket peer), and the desktop
session (compositor, Xwayland, systemd, logind), system services and boreasd itself are
never closed. Child processes are closed with it only when they pass the same checks.

When Eco is postponed because the dGPU is busy, the window opens with **Switch now**
(`boreasctl gpu eco --now`). It is offered only with the firmware and PCI backends and
only when every holder can be closed; it closes them (SIGTERM, then SIGKILL after 3 s)
and applies Eco. It closes nothing when that would not turn the dGPU off: Optimized on AC
(the dGPU stays on there, the choice is only saved), Eco already active, a driver module
that could not be unloaded, or a display wired to the dGPU with the PCI backend. On a Wayland desktop the compositor usually holds the dGPU, so Switch
now is rarely offered there: Eco then still waits for the next boot.

## Running a program on the dGPU

`boreasctl dgpu <program> [args]` (or `boreas --dgpu <program> [args]`) starts a program
on the dGPU. With the cardwire backend it runs `cardwire launch --gpu <id>` with the
dGPU's id from `cardwire list`, so cardwire also allows it in Smart mode. Otherwise it
sets the PRIME render offload variables (`__NV_PRIME_RENDER_OFFLOAD=1`,
`__GLX_VENDOR_LIBRARY_NAME=nvidia`, `__VK_LAYER_NV_optimus=NVIDIA_only`; `DRI_PRIME=1`
for other vendors) and runs the program. It refuses while the dGPU is off (Eco) and
exits with 127 when the program cannot be started.

## History: the built-in eBPF engine

The built-in eBPF engine was retired in favour of the official cardwire daemon.
Its helper, bundled cardwire sources, build instructions and protocol are no longer used.
Their documentation and the helper's validation records, including the Radeon details that older
release notes point to, are in [the v0.1.12 version of this page](https://github.com/Yusuf-Yonturk/boreas/blob/v0.1.12/docs/gpu-engine.md).

At daemon startup, a saved `gpu_backend: "ebpf"` is migrated once and saved:

- If cardwire is installed, the backend becomes `cardwire`. The GPU target is kept,
  except that Optimized uses the existing fallback to Standard with a notice.
- Otherwise the backend becomes `firmware`. Eco and Optimized become Standard;
  other GPU targets are kept.

Both paths show this one-time notice, translated for the selected language. It stays until you
dismiss it; other notices (for example the Optimized fallback, or cardwired not answering yet)
follow it in the same line:

> The built-in eBPF GPU engine was removed. eBPF GPU switching now uses cardwire: install cardwire and pick it as the GPU backend.

Old systemd overrides with `BOREAS_GPU_BACKEND=ebpf` now select cardwire.
At daemon startup, stderr reports `BOREAS_GPU_BACKEND=ebpf is retired; using cardwire`.
This alias does not install or start cardwire.

The installer removes old managed helper files and their license notice.
An administrator's `/etc/boreas/boreas-gpu-engine` and the copies an older installer kept in
`/etc/boreas/preserved-gpu-engines/` are left in place but are no longer used.
`BOREAS_GPU_ENGINE=none` is ignored. Releases still carry retirement placeholders named
`boreas-gpu-engine` and `boreas-gpu-engine.sha256` so older updaters can offer the release.
They are not a working helper and the new installer does not download them.

### Historical transition checks

These checks used the retired backend. Its commands and service-stop behaviour below
are historical test results, not instructions for the current version.

- Confirmed switching between eBPF and cardwire (Boreas stops or starts `cardwired`), on
  battery, through `boreasctl` and with the service state read from systemd after each step:
  - Firmware to eBPF with `--stop-cardwired`: took 1.3 seconds, `cardwired` ended inactive
    and disabled, eBPF was selected, and Eco then put the dGPU in D3cold in 12 seconds
    without a reboot.
  - eBPF to cardwire with `--start-cardwired`: took 1.1 seconds, `cardwired` ended active
    and enabled, cardwire was selected in Hybrid. Smart then reached D3cold in 13 seconds,
    and Eco and Smart again worked.
  - cardwire to eBPF with `--stop-cardwired` from Standard (1.2 seconds) and from Smart
    (3.2 seconds; cardwire logged "Switched to Hybrid" before it stopped and the saved
    target became Standard). After the switch from Standard, eBPF Eco reached D3cold in
    7 seconds.
  - Without the flag: `boreasctl gpu-backend ebpf` while `cardwired` was active was refused
    from cardwire and from Firmware with "Stop cardwired first ...", and
    `boreasctl gpu-backend cardwire` while it was stopped was refused with "cardwire is not
    running ..."; nothing changed in either case.
  - cardwire to Firmware left `cardwired` active and enabled.
  - Both confirmation dialogs in the GPU engine row were used once each way (eBPF, cardwire,
    eBPF again); the journal showed `cardwired` stopping, starting and stopping.
  - A failed switch, forced by moving the eBPF helper away so the eBPF start failed after
    `cardwired` had been stopped: from Firmware, `cardwired` was started again about one
    second later (active and enabled) and Firmware and Standard stayed selected; from
    cardwire in Eco, Boreas wrote Hybrid, stopped `cardwired`, started it again after the
    failure and wrote Integrated back, and the dGPU was in D3cold again 18 seconds later.
    With cardwire put in Integrated outside Boreas while Firmware was selected, the switch
    was refused before the service was touched ("The eBPF engine needs an NVIDIA dGPU"),
    because Integrated hides the dGPU.
  - eBPF in Eco to cardwire with `--start-cardwired`: Boreas first sets the eBPF engine to
    Standard, because eBPF Eco blocks the dGPU's device nodes and `cardwired` looks for GPUs
    only when it starts (without this step cardwire did not see the dGPU and did not offer
    Integrated; Boreas refused and put everything back). With the step the switch took 2.6
    seconds and cardwire went to Integrated. The dGPU reached D3cold about 50 seconds later:
    `cardwired` woke it while starting, so this is slower than Eco with `cardwired` already
    running.
  - A reboot right after a switch: after eBPF in Eco with `cardwired` stopped and disabled,
    the machine came up with eBPF in Eco, `cardwired` did not start and the dGPU was in
    D3cold. After cardwire in Standard with `cardwired` enabled, it came up with
    `cardwired` running, cardwire in Hybrid and cardwire selected in Boreas, with no notice.
  - A display on the dGPU during a switch: with a TV on the HDMI port and Standard selected,
    cardwire to eBPF took 1.3 seconds and eBPF to cardwire 1.1 to 1.4 seconds; the picture
    stayed on and Standard was kept. Eco was refused by both engines ("A display is
    connected to the dGPU; refusing Eco"). Before a fix, the refused Eco stayed saved, so
    the next switch to cardwire asked cardwire for Eco and was refused (Boreas put
    everything back); a refused mode now leaves the saved mode as it was. Smart with the TV
    connected was refused the same way ("A display is connected to the dGPU; refusing
    Smart"), cardwire stayed in Hybrid and Standard stayed saved.

The rollback that had to write an earlier cardwire mode back after selecting the
retired backend from Firmware was not tested on hardware.
