{
  description = "Boreas: control panel for ASUS ROG and TUF laptops";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs =
    { self, nixpkgs }:
    let
      system = "x86_64-linux";
      pkgs = nixpkgs.legacyPackages.${system};
      boreas = pkgs.callPackage ./nix/package.nix { };

      # A minimal NixOS with Boreas and the SMU module on: building it shows module errors
      testSystem = nixpkgs.lib.nixosSystem {
        inherit system;
        modules = [
          self.nixosModules.boreas
          {
            services.boreas.enable = true;
            services.boreas.smu.enable = true;
            services.boreas.package = boreas;
            boot.loader.grub.enable = false;
            fileSystems."/" = {
              device = "/dev/disk/by-label/nixos";
              fsType = "ext4";
            };
            system.stateVersion = "25.11";
          }
        ];
      };
    in
    {
      packages.${system} = {
        inherit boreas;
        default = boreas;
      };

      overlays.default = final: prev: {
        boreas = final.callPackage ./nix/package.nix { };
      };

      nixosModules.boreas = ./nix/module.nix;
      nixosModules.default = self.nixosModules.boreas;

      checks.${system} = {
        package = boreas;
        nixos = testSystem.config.system.build.toplevel;
        # the kernel module alone, for the test system's kernel
        smu = testSystem.config.services.boreas.smu.package;
      };

      formatter.${system} = pkgs.nixfmt;
    };
}
