![Boreas: ASUS ROG and TUF control app for Linux](docs/banner.png)

**The ASUS Linux app:** control your ASUS laptop on Linux from one small window.

**English** · [Türkçe](README.tr.md) · [Website](https://yusufyonturk.com/boreas/)

<p align="center">
  <img src="docs/demo.gif" alt="Boreas main window in different themes, and the Fans and power page going through its tabs: Power, Processor and Graphics card.">
</p>

## What it is

Boreas is an Armoury Crate alternative for ASUS laptops on Linux.
It is free and open source.
It runs on the kernel's asus-wmi and asus-armoury drivers. Developers from [asus-linux.org](https://asus-linux.org) extended asus-wmi and wrote asus-armoury.
Boreas is one system service (`boreasd`) and a tray app (`boreas`). It replaces asusd, supergfxd and rog-control-center.
On AMD Ryzen it adds a small kernel module of its own.
If you used [G-Helper](https://github.com/seerge/g-helper) on Windows, the window will look familiar.

## Install

You need:

- a systemd-based distribution
- a kernel with the asus-wmi and asus-armoury drivers
- Python 3.11 or newer, with PySide6 and Qt SVG
- your user in the `wheel` group

```bash
git clone https://github.com/Yusuf-Yonturk/boreas.git
cd boreas
sudo ./install.sh
```

Then open **Boreas** from the application menu.

The installer masks asusd, supergfxd and power-profiles-daemon. Only one of Boreas and asusctl can run at a time. See [what the installer changes](docs/install.md#what-the-installer-changes).

On a read-only system such as Fedora Atomic the installer puts Boreas under `/usr/local`.
`sudo ./install.sh --prefix DIR` picks another place. Only root may be able to write to it. Updates stay in the place you chose.

To remove Boreas, run `sudo ./uninstall.sh`. Your settings stay in `/etc/boreas`.

Full requirements, languages and fonts are in [docs/install.md](docs/install.md).

### Arch, CachyOS and other pacman distributions

```bash
curl -O https://yusuf-yonturk.github.io/boreas-repo/boreas.asc
sudo pacman-key --add boreas.asc
sudo pacman-key --lsign-key 56E3711BFF6CA4A3C98354812B6971F1FB47207B
printf '\n[boreas]\nServer = https://yusuf-yonturk.github.io/boreas-repo/$arch\n' | sudo tee -a /etc/pacman.conf
sudo pacman -Sy boreas
```

Then open **Boreas** from the application menu and choose **Enable Boreas**.

More in [docs/install.md](docs/install.md#arch-and-cachyos-package).

### NixOS

The repository is a flake with a NixOS module: add it to your system flake and set `services.boreas.enable = true;`. See [docs/nixos.md](docs/nixos.md).

## Features

- Silent, Balanced and Turbo modes, plus your own custom modes.
- Each mode keeps its own fan curves, power limits, CPU Boost, power profile and temperature target. Power limits can be set separately for battery.
- Custom fan curves for the CPU, GPU and mid fan.
- CPU power limits, NVIDIA Dynamic Boost and the GPU temperature target.
- A CPU temperature target of 75-95 °C for each mode, on supported laptops. On supported AMD Ryzen the CPU holds it itself (SMU).
- Automatic mode change on battery or AC.
- ROG key and Aura key (Fn+F4, off by default) actions: open Boreas, next mode, mute the microphone or speakers, camera, touchpad, overdrive, refresh rate, keyboard brightness, next effect. Fan key to change modes when the kernel does not.
- Switches for the camera, touchpad, boot sound, sleep type and keep running with the lid closed.
- GPU modes: Eco, Standard, Optimized and Ultimate. Smart with cardwire.
- Aura keyboard effects and brightness. One keyboard color on TUF models without Aura.
- Static per-key colors, for the Strix 17 (G713 / G733P) layout for now.
- Keyboard profiles: saved lighting you switch between.
- Games: a mode and a keyboard profile for one game or for every game (Steam, Heroic, Lutris, Proton). The earlier mode comes back when the game exits.
- A keyboard color that follows the CPU temperature, the GPU mode or the battery.
- Graphics card: live clocks, power, temperature and VRAM while the dGPU is awake; clock offsets and a power limit per mode (off by default); the apps that keep the dGPU awake, with a window to close them and switch at once.
- Battery charge limit, a one-time full charge, and the battery's health, cycles, watt-hours and time left.
- A live monitor with graphs of the last 5 minutes, a system information window and a scrubbed diagnostics text for bug reports.
- Refresh rate and panel overdrive. Refresh rate works on KDE, GNOME 48+, Hyprland, sway and other wlroots desktops, and X11.
- Dictation: hold a shortcut, speak, and the text is typed where you are writing. Recognition runs on your computer with whisper.cpp. Off until you turn it on.
- An on-screen keyboard (US and Turkish labels) and gamepad navigation in the window, both in Settings, Voice and desktop. The keyboard needs write access to `/dev/uinput`; Boreas does not change its permissions.
- A virtual microphone with noise suppression, an equalizer, echo, reverb and voice pitch, through PipeWire. Off until you turn it on.
- 11 core languages and 27 more machine-translated ones, 60 themes besides Light and Dark, and updates from inside the app.

The full table and the list of what is not done yet are in [docs/features.md](docs/features.md).

Guides: [Armoury Crate on Linux: what works and what does not](https://yusufyonturk.com/boreas/guides/armoury-crate-linux/) · [Custom fan curves on ASUS laptops](https://yusufyonturk.com/boreas/guides/asus-fan-curve-linux/)

## Themes

![The Boreas window in its 60 themes, side by side](docs/themes-wall.jpg)

Boreas comes with 60 themes besides Light and Dark: dark, light and colorful ones.
26 of them paint a scene behind the window, such as a pine forest, a glacier or a synthwave sunset.
Click the theme button in the header and choose **More themes...** to pick one. Boreas keeps your choice.

## Tested hardware

| Model | Distribution, kernel | Status |
|---|---|---|
| ROG Strix G713PV | CachyOS, kernel 7.3 (asus-armoury) | developed and tested here |
| TUF Gaming A15 FA506QM | Fedora 45, kernel 7.3 (asus-nb-wmi) | tested by a user ([#10](https://github.com/Yusuf-Yonturk/boreas/issues/10)): modes, keyboard color, Eco after a reboot, CPU temperature ceiling (SMU). This model has no power limits, custom fan curves or MUX |

Boreas uses standard kernel interfaces, not code written for one model. It hides controls your laptop does not have.

Have another model? Run Boreas and send a [hardware report](https://github.com/Yusuf-Yonturk/boreas/issues/new?template=hardware_report.yml). Send one whether everything worked or not.

## Usage

```bash
boreas                   # open the tray app
boreasctl status
boreasctl mode turbo     # silent, balanced, turbo, next, prev or a custom mode id
boreasctl rog-key next   # make the ROG key switch to the next mode
boreasctl gpu eco        # eco, standard, optimized, ultimate or smart (cardwire only)
boreasctl charge 80      # charge limit in percent
boreasctl kbd 2          # keyboard brightness, 0-3
boreasctl aura-key esc '#ff0000' w '#ffffff'
boreasctl cputemp 85     # target for the active mode, "default" turns it off
boreasctl cpufloor 45    # the target never lowers SPL below 45 W
```

Fan curves, power limits, CPU Boost, the power profile and keyboard effects are set in the window.

The window follows the system theme. The theme button in the header switches between Auto, Light and Dark, and **More themes...** opens the rest.

You can start the window with other settings:

```bash
BOREAS_THEME=dark boreas   # dark theme; a theme's id works too, for example tokyo-night
BOREAS_SCALE=1 boreas      # window size, default 0.78
BOREAS_LANG=ja boreas      # language
```

`BOREAS_THEME` works only while the theme button is on Auto.

The **Fans and power** button in the top right opens a page with the tabs Fans, Power, Processor and Graphics card. Press it again to go back. The other settings are in the **Settings** window.

## GPU modes

- **Firmware** is the default backend.
- **Ultimate** switches the MUX. It needs a reboot.
- On firmware, **Eco** and **Optimized** need an NVIDIA dGPU.
- Eco waits while an app uses the dGPU. On KDE Plasma under Wayland, Eco starts at the next boot.
- The optional **cardwire** backend gives Eco without a reboot and adds Smart. Install cardwire yourself. Bazzite already ships it.
- cardwire has no Optimized mode.
- cardwire works on Wayland only.
- The cardwire backend was tested only with cardwire 0.12.3 on one ROG Strix G713PV. cardwire 0.13 and Radeon dGPUs are untested.
- Old `ebpf` settings move to cardwire, or to firmware when cardwire is missing.

Details are in [docs/gpu-engine.md](docs/gpu-engine.md). Setup for cardwire is in [cardwire backend](docs/gpu-engine.md#cardwire-backend-d-bus).

## CPU temperature target

Each mode can have a target between 75 and 95 °C.
Boreas holds it in software by lowering the CPU power limits. The CPU can still go above it for a short time.
This software target is offered only where the laptop has bounded ASUS CPU power controls.
Do not run another power tuning service at the same time.

On supported AMD Ryzen laptops the CPU's own controller (SMU) can hold the ceiling itself. This uses Boreas's own `boreas_smu` kernel module.
The module is on by default and still new. It needs `dkms` and your kernel headers.
On a read-only system the installer does not build it. `packaging/fedora/` has an akmods spec for it.
It needs the `\_SB.AM00` lock in your BIOS, except on Ryzen 4000 and 5000 mobile. The check below tells you.
If the module is missing or fails, Boreas uses the software target.
In games, a low ceiling in a quiet mode can cost a lot of clock speed. See [docs/cpu-smu.md](docs/cpu-smu.md).
To turn the module off, run `sudo BOREAS_SMU=0 ./install.sh`. The choice stays across updates.

To check your laptop in 10 seconds without installing anything:

```bash
curl -LO https://raw.githubusercontent.com/Yusuf-Yonturk/boreas/main/tools/smu-check.sh
sudo sh smu-check.sh
```

More in [docs/cpu-temperature.md](docs/cpu-temperature.md) and [docs/cpu-smu.md](docs/cpu-smu.md).

## Updating

Boreas checks GitHub once a day. When a new release is out, the window shows **Update**.
**Update** asks for your password through pkexec, installs the release and restarts the app.
To update by hand, run `git pull` and `sudo ./install.sh` in the repository. Then quit and start `boreas` again.
To turn the check off, use **Check for updates** in the tray menu or set `BOREAS_NO_UPDATE_CHECK=1`.

Package installs have no in-app update. They update with the rest of the system: `sudo pacman -Syu`.

The full steps are in [docs/install.md](docs/install.md#updating).

## Contributing

Bug reports, translations and pull requests are welcome. Reports from other ASUS laptops help the most.
See [CONTRIBUTING.md](CONTRIBUTING.md) for the workflow, the tests and how to add a language.

### Running from source

You need Python 3.11 or newer and PySide6. To run the window from source, Boreas must already be installed and turned on.

```bash
git clone https://github.com/Yusuf-Yonturk/boreas.git
cd boreas
python3 -m unittest discover -s tests   # the tests use fake hardware files and never touch your laptop
python3 -m boreas.gui.app               # opens your version of the window; press Quit in the open one first
```

[CONTRIBUTING.md](CONTRIBUTING.md#running-from-source) explains each step, and how to try a change in the service.

## Acknowledgements

- [cardwire](https://github.com/OpenGamingCollective/cardwire), by luytan and contributors, for the GPU switching daemon. See [third-party notices](THIRD_PARTY_NOTICES.md).
- Serge and the [G-Helper](https://github.com/seerge/g-helper) community, for their open-source work on ASUS hardware.
- The [asus-linux.org](https://asus-linux.org) community, for their work on the asus-wmi driver, the asus-armoury driver and asusctl.
- [RyzenAdj](https://github.com/FlyGoat/RyzenAdj), [PawnIO.Modules](https://github.com/namazso/PawnIO.Modules) and [ryzen_smu](https://github.com/amkillam/ryzen_smu). Boreas wrote its own SMU module and checked it against their public work.
- The [Linux Hardware Project](https://github.com/linuxhw/ACPI), for its public ACPI tables.

## License

Copyright (C) 2026 Yusuf Yontürk. Licensed under [GPL-3.0](LICENSE), except the kernel module in `smu/`,
which is GPL-2.0-only. See [third-party notices](THIRD_PARTY_NOTICES.md) for hardware references.

ASUS, ROG, TUF and Armoury Crate are trademarks of ASUSTeK Computer Inc. This project is not affiliated with ASUS.
