# Boreas for Nix: the tree install.sh --files-only stages, moved from /usr to $out.
# The NixOS module (module.nix) does what boreas-setup and the sleep hook do on other systems,
# so those two are left out, and the in-app update is off (the packaged mark says "nix").
{
  lib,
  stdenv,
  python3,
  qt6,
}:

let
  pythonEnv = python3.withPackages (ps: [ ps.pyside6 ]);
  initLines = lib.splitString "\n" (builtins.readFile ../boreas/__init__.py);
  version = lib.head (
    lib.concatMap (
      line:
      let
        m = builtins.match ''__version__ = "(.*)"'' line;
      in
      if m == null then [ ] else m
    ) initLines
  );
in
stdenv.mkDerivation {
  pname = "boreas";
  inherit version;

  src = lib.fileset.toSource {
    root = ../.;
    # bytecode a local test run left in __pycache__ stays out
    fileset = lib.fileset.difference (lib.fileset.unions [
      ../boreas
      ../data
      ../install.sh
      ../smu # a test compares the CPU table in ryzen.py with the module's
      ../tests
      ../THIRD_PARTY_NOTICES.md
      ../README.md
      ../CHANGELOG.md
      ../LICENSE
    ]) (lib.fileset.fileFilter (file: file.hasExt "pyc") ../.);
  };

  nativeBuildInputs = [ qt6.wrapQtAppsHook ];
  # Qt plugins the window needs: SVG icons, and the Wayland platform
  buildInputs = [
    qt6.qtbase
    qt6.qtsvg
    qt6.qtwayland
  ];
  # only the window is a Qt program; the service and boreasctl stay plain Python
  dontWrapQtApps = true;
  dontConfigure = true;
  dontBuild = true;

  installPhase = ''
    runHook preInstall

    stage="$TMPDIR/stage"
    DESTDIR="$stage" BOREAS_PACKAGED=nix sh ./install.sh --files-only
    mkdir -p "$out"
    cp -r "$stage/usr/." "$out/"

    # The NixOS module declares the service and the resume unit, and keeps asusd, supergfxd and
    # power-profiles-daemon off by configuration: boreas-setup (systemctl mask) and the root side
    # of the in-app update have nothing to do here, and the sleep hook folder is not read on NixOS.
    rm "$out/bin/boreas-setup" "$out/lib/boreas/boreas-update"
    rm -r "$out/lib/systemd/system-sleep"
    install -Dm644 data/boreas-resume.service "$out/lib/systemd/system/boreas-resume.service"
    install -Dm644 -t "$out/share/doc/boreas" README.md CHANGELOG.md

    substituteInPlace "$out/bin/boreas" \
      --replace-fail '#!/usr/bin/python3' '#!${pythonEnv.interpreter}' \
      --replace-fail '"/usr/lib/boreas"' "\"$out/lib/boreas\""
    for prog in boreasd boreasctl; do
      substituteInPlace "$out/bin/$prog" \
        --replace-fail '#!/usr/bin/python3' '#!${python3.interpreter}' \
        --replace-fail '"/usr/lib/boreas"' "\"$out/lib/boreas\""
    done
    substituteInPlace "$out/lib/systemd/system/boreasd.service" \
      --replace-fail 'ExecStart=/usr/bin/boreasd' "ExecStart=$out/bin/boreasd"
    substituteInPlace "$out/lib/systemd/system/boreas-resume.service" \
      --replace-fail 'ExecStart=-/usr/bin/boreasctl' "ExecStart=-$out/bin/boreasctl"

    # bytecode now: the store is read-only, so Python could not write it at the first start
    ${pythonEnv.interpreter} -m compileall -q "$out/lib/boreas"

    runHook postInstall
  '';

  postFixup = ''
    wrapQtApp "$out/bin/boreas"
  '';

  # The tests the Arch package runs: a fake sysfs tree, no root, no display, no network
  doInstallCheck = true;
  installCheckPhase = ''
    runHook preInstallCheck
    ${python3.interpreter} -m unittest tests.test_boreas tests.test_thermal tests.test_cpu_boost
    test "$(cat "$out/lib/boreas/packaged")" = nix
    runHook postInstallCheck
  '';

  meta = {
    description = "Control panel for ASUS ROG and TUF laptops: performance modes, fan curves, GPU modes, Aura lighting, charge limit";
    homepage = "https://github.com/Yusuf-Yonturk/boreas";
    license = lib.licenses.gpl3Only;
    mainProgram = "boreas";
    platforms = [ "x86_64-linux" ];
  };
}
