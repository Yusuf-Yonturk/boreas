# Installing Boreas

## Requirements

- A systemd-based distribution.
- A kernel with the asus-wmi and asus-armoury drivers.
- Python 3.11 or newer.
- PySide6 with Qt SVG, for the window.
- Qt's Wayland plugin, for a sharp window on Wayland.
- For refresh rate control, the display tool of your desktop: `kscreen-doctor` on KDE, `gdctl` on GNOME 48 or newer,
  `hyprctl` on Hyprland, `wlr-randr` on sway and other wlroots desktops, `xrandr` in X11 sessions.
- PipeWire, for the virtual microphone. Its noise suppression needs `noise-suppression-for-voice` or
  `deepfilternet-ladspa`, its voice pitch `swh-plugins`.
- Your user in the `wheel` group.

Install Python and PySide6 with your distribution's package manager. On Arch or CachyOS:

```bash
sudo pacman -S --needed python pyside6 qt6-svg qt6-wayland
```

The window and `boreasctl` talk to the service over a socket. Only root and the `wheel` group can open it.
Debian and Ubuntu have no `wheel` group. Create it and add your user:

```bash
sudo groupadd wheel && sudo usermod -aG wheel $USER
```

Then log in again. The installer warns if the group is missing or your user is not in it.

## Install from the repository

```bash
git clone https://github.com/Yusuf-Yonturk/boreas.git
cd boreas
sudo ./install.sh
```

Then open **Boreas** from the application menu, or run `boreas`.

### Another place than /usr

```bash
sudo ./install.sh --prefix /opt/boreas
```

- Boreas then lives under that folder: the programs in `bin`, the code in `lib/boreas`, the menu entry and icons in `share`.
- The service files go to `/etc/systemd/system`, and `/etc/boreas/prefix` records the place.
- A later `sudo ./install.sh` without `--prefix` updates Boreas where it is. So does the in-app update.
- To move Boreas to another place, run `sudo ./uninstall.sh` first.
- The folder, the folders Boreas uses in it and every folder above them must belong to root, and only root may be able to write to them. The installer stops otherwise, before it writes anything: the service runs programs from there as root.
  `/usr/local` on Debian and Ubuntu can be written by the `staff` group, so it is refused there. Use `/opt/boreas`.

### Read-only systems (Fedora Atomic and similar)

- On a system where `/usr` cannot be written, the installer uses `/usr/local` by itself. You do not need `--prefix`.
- The CPU temperature ceiling module is not built there, because DKMS does not fit an image-based system. The CPU temperature target still works, through the software method.
  [packaging/fedora/](../packaging/fedora/) has an akmods spec for the module.
- After sleep, `boreas-resume.service` applies your settings again. An install under `/usr` uses a systemd sleep hook for that.

For eBPF GPU switching, install cardwire separately. Boreas uses its official `cardwired` daemon.
Setup and limits are in [the cardwire backend](gpu-engine.md#cardwire-backend-d-bus).

## Language and fonts

The installer asks for the interface language.
Enter keeps the previous choice. On a first install that is English.
To skip the question, set the language up front:

```bash
sudo BOREAS_LANG=de ./install.sh
```

The menu numbers every language. You can type the number or the language code (`de`, `zh_TW`).
Each user can change the language later with the globe button in the window.

These languages need a font that not every system has. The installer warns when fontconfig finds none.

| Language | Arch/CachyOS | Fedora |
|---|---|---|
| Chinese (Simplified and Traditional), Japanese, Korean | `noto-fonts-cjk` | `google-noto-sans-cjk-fonts` |
| Hindi, Nepali | `noto-fonts` | `google-noto-sans-devanagari-fonts` |
| Arabic | `noto-fonts` | `google-noto-sans-arabic-fonts` |
| Thai | `noto-fonts` | `google-noto-sans-thai-fonts` |
| Bengali | `noto-fonts` | `google-noto-sans-bengali-fonts` |

## Dictation

Dictation is off until you turn it on in Settings. It needs these packages:

| Package | Used for |
|---|---|
| `whisper-cpp` | `whisper-cli`, which turns speech into text on this computer |
| `pipewire` | `pw-record`, which records the microphone |
| `xdg-desktop-portal` and your desktop's portal (`xdg-desktop-portal-kde` on KDE) | the shortcut and typing the text |

The speech model is downloaded from the Dictation card the first time.

## Arch and CachyOS package

Boreas has its own signed pacman repository. The first three commands trust its key, the fourth adds the repository to `/etc/pacman.conf`:

```bash
curl -O https://yusuf-yonturk.github.io/boreas-repo/boreas.asc
sudo pacman-key --add boreas.asc
sudo pacman-key --lsign-key 56E3711BFF6CA4A3C98354812B6971F1FB47207B
printf '\n[boreas]\nServer = https://yusuf-yonturk.github.io/boreas-repo/$arch\n' | sudo tee -a /etc/pacman.conf
sudo pacman -Sy boreas
```

The package only puts the files in place.
To hand the laptop to Boreas, open Boreas and choose **Enable Boreas**, or run `sudo boreas-setup enable`. It makes the same service changes as the installer.
`sudo boreas-setup disable` gives the laptop back.
After `disable`, Boreas stays off through updates until you run `enable` again.

The package has no in-app update. It updates with the rest of the system: `sudo pacman -Syu`.

To remove it, run `sudo pacman -R boreas boreas-smu-dkms`. This runs the disable step for you. Your settings stay in `/etc/boreas`.

### Building the package yourself

The repository carries PKGBUILDs in `packaging/aur/`. `boreas-git` builds the latest code on `main`:

```bash
git clone https://github.com/Yusuf-Yonturk/boreas.git
cd boreas/packaging/aur/boreas-git
makepkg -si
```

To update, run `git pull` in the repository. Then run `makepkg -si` in the same folder again.

### The CPU ceiling module as a package

With a package install, the `boreas_smu` kernel module is the package `boreas-smu-dkms`. The Boreas package depends on it.
Build it first when you build the packages yourself:

```bash
cd boreas/packaging/aur/boreas-smu-dkms
makepkg -si
```

The module is built for every installed kernel that has its headers.
Boreas switches it on by itself on the Ryzen CPUs the module knows. On any other CPU the module is never loaded.
There it is loaded as soon as it is built.

`BOREAS_SMU` has no effect on a package. To keep the module off, create `/etc/boreas/smu-off` and remove `/etc/boreas/smu`. More in [cpu-smu.md](cpu-smu.md).

With Secure Boot on, the module must be signed. See [Secure Boot](cpu-smu.md#secure-boot).

## NixOS

The repository is a flake with a NixOS module. See [nixos.md](nixos.md).

## What the installer changes

- It masks `asusd`, `asus-shutdown`, `supergfxd` and `power-profiles-daemon`. It enables `boreasd`.
- These services write the same sysfs files as Boreas. So only one of Boreas and asusctl can run at a time.
- A plain `disable` is not enough. A udev rule starts asusd on every boot. The desktop starts power-profiles-daemon over D-Bus.
- After that, the power profile menu in the KDE battery applet or GNOME quick settings is empty. Use Boreas to change the mode.
- On first start the service takes over the current charge limit, keyboard brightness, panel overdrive, mode and GPU mode.
- Fan curves and power limits set by another tool are not taken over. The mode starts with the firmware fan curves, the firmware power limits and the default CPU Boost policy.
- `boreasd` runs as root. It listens on `/run/boreas.sock`, which belongs to the `wheel` group.
- The service makes no network connections. The tray app asks GitHub for the latest release. Updates and files sends the model code to rog.asus.com for the BIOS list, and Dictation downloads its model from Hugging Face only when you press Download. To turn the update check off, see [Updating](#updating).
- Settings live in `/etc/boreas/config.json`.

## Handing the power profile back to the desktop

To give the power profile back to the desktop for a while:

```bash
sudo systemctl stop boreasd && sudo systemctl unmask power-profiles-daemon && sudo systemctl start power-profiles-daemon
```

To give it back to Boreas:

```bash
sudo systemctl mask --now power-profiles-daemon && sudo systemctl start boreasd
```

Do not run both at the same time. The mask does not come back by itself, so run the second command when you are done.

While the desktop has the power profile, turn off one of these two:

- KDE's power profiles per AC and battery, in KDE Settings > Power Management.
- Boreas's automatic mode on battery or AC.

## Uninstall

```bash
sudo ./uninstall.sh
```

This removes Boreas and the masks the installer added. Those services come back.
It also removes a copy installed with `--prefix` or under `/usr/local`.
A service you had masked or disabled yourself before Boreas stays that way.
If you first installed Boreas 0.1.7 or older, uninstall also unmasks services you masked yourself.
Your settings stay in `/etc/boreas`.
If you used the virtual microphone, turn it off in Boreas first. It runs as your own user unit, which
`uninstall.sh` does not touch; afterwards run `systemctl --user disable --now boreas-mic.service`
as your user (see [features](features.md)).

## Updating

Boreas checks GitHub 10 seconds after it starts, then once a day.
Each check only asks GitHub for the latest published release.

When a newer version is out, the window shows **Update · Release notes · Hide**.

- **Update** asks for your administrator password through pkexec. Boreas's helper downloads that release from GitHub and installs it as root. The app then restarts.
- **Release notes** opens [CHANGELOG.md](../CHANGELOG.md).

The helper installs only a release newer than the installed one.
From 0.1.10 on, releases on GitHub are immutable. Once published, the source and the attachments cannot be swapped.

To update by hand:

```bash
cd boreas
git pull
sudo ./install.sh
```

Then press **Quit** in the window and start `boreas` again.

To turn the check off, use **Check for updates** in the tray menu. Or start Boreas with `BOREAS_NO_UPDATE_CHECK=1`.

### Beta versions

Settings --> Updates and files --> **Receive beta versions** also offers test builds. It is off by default
and is not shown for a copy installed by a package.

- A beta is a GitHub prerelease tagged `vX.Y.Z-beta.N` (for example `v0.1.18-beta.2`), and its
  `boreas/__init__.py` says `__version__ = "0.1.18-beta.2"`. It is made with
  `gh release create --prerelease`; other prerelease tags are ignored.
- A beta sorts after the release before it and before its own final release:
  0.1.17 < 0.1.18-beta.1 < 0.1.18-beta.2 < 0.1.18.
- It installs through the same helper and password prompt as a normal update. **Release notes** opens
  the release page on GitHub, because a beta has no CHANGELOG entry yet.
- Turning the switch off offers the final release as soon as it is out. The helper never installs an
  older version, so going back from a beta to the previous final release means installing it by hand.
- The first beta can only be installed by a copy whose helper already knows the beta tag form, that is
  a copy updated to the stable release that brought this switch. Older copies update to that stable
  release first.
- The `boreas-git` package (`packaging/aur/boreas-git`) turns a beta version into `0.1.18beta2` for pacman, which sorts before
  `0.1.18`.

### System files

Settings --> Updates and files --> **System files** checks the installed files and the service: program
files and their version, the update helper, the commands, the service and its state, the sleep hook, the
menu entry and icon, the settings file, the hand-over from asusd / supergfxd / power-profiles-daemon,
the CPU temperature module and files older versions left. The list opens by itself when something is
wrong. It only reads; to repair, run `sudo ./install.sh` in the Boreas folder again, or reinstall the
package.
