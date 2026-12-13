# The boreas_smu kernel module (CPU temperature ceiling on AMD Ryzen), built for one kernel.
# Called from module.nix with config.boot.kernelPackages.callPackage, which supplies the kernel.
{
  lib,
  stdenv,
  kernel,
  kernelModuleMakeFlags ? kernel.makeFlags or [ ],
}:

stdenv.mkDerivation {
  pname = "boreas-smu";
  version = "1-${kernel.version}";

  src = ../smu;

  nativeBuildInputs = kernel.moduleBuildDependencies;
  makeFlags = kernelModuleMakeFlags ++ [
    "KDIR=${kernel.dev}/lib/modules/${kernel.modDirVersion}/build"
    "INSTALL_MOD_PATH=${placeholder "out"}"
    "INSTALL_MOD_DIR=extra"
    "DEPMOD=true"
  ];
  # The build folder ends up in the debug info the build ID is taken from. Without the sandbox it
  # is a new folder each time, so the same source gave a different module and signature.
  preBuild = ''
    makeFlagsArray+=("KCFLAGS=-ffile-prefix-map=$NIX_BUILD_TOP=/build")
  '';

  # kbuild's own install: on a nixpkgs that signs out-of-tree modules it also writes the
  # boreas_smu.ko.cer certificate that the NixOS module tree expects next to each module
  installFlags = [
    "-C"
    "${kernel.dev}/lib/modules/${kernel.modDirVersion}/build"
    "M=$(PWD)"
  ];
  installTargets = [ "modules_install" ];

  meta = {
    description = "Kernel module that sets the CPU temperature ceiling on AMD Ryzen laptops for Boreas";
    homepage = "https://github.com/Yusuf-Yonturk/boreas";
    license = lib.licenses.gpl2Only;
    platforms = [ "x86_64-linux" ];
  };
}
