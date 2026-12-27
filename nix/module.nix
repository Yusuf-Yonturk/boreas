# NixOS module: services.boreas.
# It declares what install.sh and boreas-setup set up on other systems: the boreasd service, the
# reapply after sleep, the socket group, the window with its desktop entry and icons, and with
# smu.enable the boreas_smu kernel module and /etc/boreas/smu.
{
  config,
  lib,
  pkgs,
  ...
}:

let
  cfg = config.services.boreas;
  inherit (lib)
    mkEnableOption
    mkIf
    mkOption
    optional
    types
    ;
  sleepTargets = [
    "suspend.target"
    "hibernate.target"
    "hybrid-sleep.target"
    "suspend-then-hibernate.target"
  ];
  # boreas-setup masks these on other systems: they write to the same hardware as boreasd
  conflicting = {
    asusd = config.services.asusd.enable or false;
    supergfxd = config.services.supergfxd.enable or false;
    power-profiles-daemon = config.services.power-profiles-daemon.enable or false;
  };
  nvidia = lib.elem "nvidia" (config.services.xserver.videoDrivers or [ ]);
  # the codes install.sh offers (boreas/i18n.py LANGUAGES)
  languages = [
    "en"
    "tr"
    "es"
    "fr"
    "pt"
    "ru"
    "de"
    "it"
    "pl"
    "nl"
    "uk"
    "cs"
    "sv"
    "hu"
    "fi"
    "da"
    "nb"
    "sk"
    "lv"
    "vi"
    "id"
    "el"
    "ro"
    "ms"
    "fil"
    "sr"
    "sl"
    "lt"
    "mk"
    "zh"
    "hi"
    "ja"
    "ko"
    "zh_TW"
    "th"
    "bn"
    "ne"
    "ar"
  ];
in
{
  options.services.boreas = {
    enable = mkEnableOption "Boreas, the control service and window for ASUS ROG and TUF laptops";

    package = mkOption {
      type = types.package;
      default = pkgs.callPackage ./package.nix { };
      defaultText = lib.literalExpression "pkgs.callPackage ./package.nix { }";
      description = "The Boreas package.";
    };

    socketGroup = mkOption {
      # a group name: boreasd falls back to wheel on an empty value
      type = types.strMatching "[a-z_][a-z0-9_-]*";
      default = "wheel";
      description = ''
        Members of this group can use the Boreas window and boreasctl: the service socket
        /run/boreas.sock is root:<group> with mode 0660. The group is created if it does not exist.
      '';
    };

    language = mkOption {
      type = types.nullOr (types.enum languages);
      default = null;
      example = "tr";
      description = ''
        The window's language for every user, what install.sh writes to
        /etc/xdg/boreas/boreas.conf. Each user can still change it from the globe button.
        null means English.
      '';
    };

    smu = {
      enable = mkOption {
        type = types.bool;
        default = false;
        description = ''
          Build and load the boreas_smu kernel module for the running kernel
          (config.boot.kernelPackages) and write /etc/boreas/smu, so Boreas holds the CPU
          temperature ceiling through the SMU of AMD Ryzen CPUs. Without it Boreas falls back to
          power limits. Only for x86_64 AMD CPUs the module knows (see docs/cpu-smu.md); on another
          CPU the module refuses to load and the boot log shows a failed module load. With Secure
          Boot the module must be signed with a key your kernel trusts (see docs/nixos.md).
        '';
      };

      package = mkOption {
        type = types.package;
        default = config.boot.kernelPackages.callPackage ./smu.nix { };
        defaultText = lib.literalExpression "config.boot.kernelPackages.callPackage ./smu.nix { }";
        description = "The boreas_smu module, built for the kernel in boot.kernelPackages.";
      };
    };
  };

  config = mkIf cfg.enable {
    assertions =
      lib.mapAttrsToList (name: on: {
        assertion = !on;
        message = ''
          services.boreas: ${name} writes to the same hardware as boreasd, so only one of them can run
          (boreas-setup masks it on other systems). Set services.${name}.enable = false;
        '';
      }) conflicting
      ++ [
        {
          assertion = !cfg.smu.enable || pkgs.stdenv.hostPlatform.isx86_64;
          message = "services.boreas.smu.enable: the boreas_smu module is only for x86_64 AMD CPUs.";
        }
      ];

    environment.systemPackages = [ cfg.package ];

    users.groups.${cfg.socketGroup} = { };

    # config.json and the service's own records live in /etc/boreas (written at run time)
    systemd.tmpfiles.rules = [ "d /etc/boreas 0755 root root -" ];

    # boreasd.service and boreas-resume.service come from the package, with its store paths
    systemd.packages = [ cfg.package ];

    systemd.services.boreasd = {
      wantedBy = [ "multi-user.target" ];
      environment.BOREAS_SOCKET_GROUP = cfg.socketGroup;
      # systemctl for the NVIDIA services and cardwire, busctl for cardwire, modprobe, rmmod and modinfo
      # for the GPU modes, fuser to find programs holding the dGPU, nvidia-smi for its temperature
      path = [
        pkgs.kmod
        config.systemd.package
        pkgs.psmisc
      ]
      ++ optional nvidia config.hardware.nvidia.package.bin;
      # Switching smu.enable off removes /etc/boreas/smu. The service must stop before that, while
      # it can still give the CPU its default ceiling back (install.sh stops it first too).
      restartTriggers = [ cfg.smu.enable ];
    };

    # The sleep hook of other systems: systemd on NixOS reads no hooks from the package
    systemd.services.boreas-resume.wantedBy = sleepTargets;

    boot.extraModulePackages = mkIf cfg.smu.enable [ cfg.smu.package ];
    boot.kernelModules = mkIf cfg.smu.enable [ "boreas_smu" ];
    # what "BOREAS_SMU=1 ./install.sh" writes: the user switched the ceiling on
    environment.etc."boreas/smu" = mkIf cfg.smu.enable { text = "user\n"; };

    environment.etc."xdg/boreas/boreas.conf" = mkIf (cfg.language != null) {
      text = "[General]\nlanguage=${cfg.language}\n";
    };
  };
}
