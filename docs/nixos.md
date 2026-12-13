# Boreas on NixOS

The repository is a flake. It has a package, a NixOS module and an overlay.

## Install

Add the flake to your system flake and import the module:

```nix
{
  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
  inputs.boreas.url = "github:Yusuf-Yonturk/boreas";
  inputs.boreas.inputs.nixpkgs.follows = "nixpkgs";

  outputs = { nixpkgs, boreas, ... }: {
    nixosConfigurations.laptop = nixpkgs.lib.nixosSystem {
      system = "x86_64-linux";
      modules = [
        ./configuration.nix
        boreas.nixosModules.default
      ];
    };
  };
}
```

This follows the main branch. To stay on a release, put its tag in the address, for example
`inputs.boreas.url = "github:Yusuf-Yonturk/boreas/v0.1.18";`, and change the tag when a new release comes out.

Then switch Boreas on in `configuration.nix`:

```nix
services.boreas.enable = true;
users.users.<you>.extraGroups = [ "wheel" ];
```

Run `sudo nixos-rebuild switch`, log in again and open **Boreas** from the application menu.

## Options

| Option | Default | What it does |
| --- | --- | --- |
| `services.boreas.enable` | `false` | Installs the window and `boreasctl`, starts `boreasd` at boot and reapplies the settings after sleep. |
| `services.boreas.socketGroup` | `"wheel"` | Members of this group can use the window and `boreasctl`. |
| `services.boreas.smu.enable` | `false` | Builds the `boreas_smu` kernel module for your kernel, loads it at boot and writes `/etc/boreas/smu`. Boreas then holds the CPU temperature ceiling through the SMU. See [cpu-smu.md](cpu-smu.md). |
| `services.boreas.language` | `null` (English) | The window's language for every user, for example `"tr"`. Each user can still change it from the globe button. |
| `services.boreas.package` | built from this flake with your system's nixpkgs | The Boreas package. |

Turn `smu.enable` on only on the AMD Ryzen CPUs listed in [cpu-smu.md](cpu-smu.md). On another CPU the module does not load.
With Secure Boot on, the kernel loads the module only if it is signed with a key the kernel trusts.
The option does not set that key up. Without it Boreas keeps the software target.

## Conflicts

asusd, supergfxd and power-profiles-daemon write to the same hardware as Boreas. On other systems
`boreas-setup enable` masks them. On NixOS the build stops with a message until you turn them off:

```nix
services.asusd.enable = false;
services.supergfxd.enable = false;
services.power-profiles-daemon.enable = false;
```

GNOME and KDE Plasma turn power-profiles-daemon on by default, so the last line is often needed.

## Not supported

- The in-app update. Update Boreas with `nix flake update boreas` and `nixos-rebuild switch`; with a release tag in the address, change the tag first.
- `boreas-setup` and the **Enable Boreas** prompt. The module does their work.
- `install.sh` and `uninstall.sh`. To remove Boreas, take the module out and rebuild. Your settings stay in `/etc/boreas`.

## Without the module

`nix run github:Yusuf-Yonturk/boreas` starts the window only. The window needs `boreasd`, which needs the module.
