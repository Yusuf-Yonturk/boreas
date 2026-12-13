"""The Nix package and NixOS module: what they rely on in the Python code and the data files."""
import os
from pathlib import Path
import contextlib
import io
import re
import subprocess
import sys
import unittest

REPO = Path(__file__).resolve().parents[1]


def socket_group(value):
    env = {k: v for k, v in os.environ.items() if k != "BOREAS_SOCKET_GROUP"}
    if value is not None:
        env["BOREAS_SOCKET_GROUP"] = value
    r = subprocess.run([sys.executable, "-c", "from boreas import daemon; print(daemon.SOCKET_GROUP)"],
                       cwd=REPO, env=env, capture_output=True, text=True, timeout=60, check=True)
    return r.stdout.strip()


class SocketGroupTests(unittest.TestCase):
    def test_wheel_by_default(self):
        self.assertEqual(socket_group(None), "wheel")
        self.assertEqual(socket_group(""), "wheel")

    def test_the_module_can_choose_the_group(self):
        self.assertEqual(socket_group("boreas"), "boreas")

    def test_the_module_passes_its_option_to_the_service(self):
        module = (REPO / "nix/module.nix").read_text()
        self.assertIn("environment.BOREAS_SOCKET_GROUP = cfg.socketGroup;", module)


class PackageSubstitutionTests(unittest.TestCase):
    """package.nix replaces exact strings with --replace-fail: they must still be in the files."""

    def test_replaced_strings_exist(self):
        package = (REPO / "nix/package.nix").read_text()
        for prog in ("boreas", "boreasd", "boreasctl"):
            text = (REPO / "data/bin" / prog).read_text()
            self.assertTrue(text.startswith("#!/usr/bin/python3\n"), prog)
            self.assertIn('"/usr/lib/boreas"', text, prog)
        self.assertIn("ExecStart=/usr/bin/boreasd\n", (REPO / "data/boreasd.service").read_text())
        self.assertIn("ExecStart=-/usr/bin/boreasctl ", (REPO / "data/boreas-resume.service").read_text())
        for needle in ("'#!/usr/bin/python3'", "'\"/usr/lib/boreas\"'", "'ExecStart=/usr/bin/boreasd'",
                       "'ExecStart=-/usr/bin/boreasctl'"):
            self.assertIn(needle, package)

    def test_the_package_is_marked_so_the_in_app_update_is_off(self):
        package = (REPO / "nix/package.nix").read_text()
        self.assertIn("BOREAS_PACKAGED=nix sh ./install.sh --files-only", package)
        # the mark sits next to the boreas package folder, where update.packaged() reads it
        self.assertRegex((REPO / "install.sh").read_text(),
                         r'printf .%s\\n. "\$BOREAS_PACKAGED" > "\$D/usr/lib/boreas/packaged"')

    def test_removed_files_are_staged_by_install_sh(self):
        script = (REPO / "install.sh").read_text()
        for staged in ('"$D/usr/bin/boreas-setup"', '"$D/usr/lib/boreas/boreas-update"',
                       '"$D/usr/lib/systemd/system-sleep/boreas"'):
            self.assertIn(staged, script)


class ModuleTests(unittest.TestCase):
    def test_conflicting_services_match_boreas_setup(self):
        setup = (REPO / "data/boreas-setup").read_text()
        module = (REPO / "nix/module.nix").read_text()
        for unit in ("asusd", "supergfxd", "power-profiles-daemon"):
            self.assertIn(unit, setup)
            self.assertRegex(module, rf"\b{re.escape(unit)} = config\.services\.{re.escape(unit)}\.enable")

    def test_resume_unit_is_wanted_by_the_sleep_targets(self):
        module = (REPO / "nix/module.nix").read_text()
        unit = (REPO / "data/boreas-resume.service").read_text()
        wanted = re.search(r"^WantedBy=(.+)$", unit, re.M).group(1).split()
        for target in wanted:
            self.assertIn(f'"{target}"', module)

    def test_smu_choice_is_the_users(self):
        from boreas import ryzen
        module = (REPO / "nix/module.nix").read_text()
        self.assertEqual(ryzen.OPT_IN_FILE, "/etc/boreas/smu")
        self.assertEqual(ryzen.CHOICE_USER, "user\n")
        self.assertIn('environment.etc."boreas/smu" = mkIf cfg.smu.enable { text = "user\\n"; };', module)

    def test_switching_smu_off_restarts_the_service_first(self):
        # the running service gives the CPU its default ceiling back when it stops, while
        # /etc/boreas/smu is still there (install.sh stops it before removing the file)
        module = (REPO / "nix/module.nix").read_text()
        self.assertIn("restartTriggers = [ cfg.smu.enable ];", module)

    def test_socket_group_must_be_a_group_name(self):
        module = (REPO / "nix/module.nix").read_text()
        pattern = re.search(r'socketGroup = mkOption \{\s*#[^\n]*\n\s*type = types\.strMatching "([^"]+)";',
                            module).group(1)
        self.assertTrue(re.fullmatch(pattern, "wheel"))
        self.assertTrue(re.fullmatch(pattern, "boreas-users"))
        self.assertIsNone(re.fullmatch(pattern, ""))

    def test_languages_match_install_sh_and_the_window(self):
        from boreas import i18n
        module = (REPO / "nix/module.nix").read_text()
        block = re.search(r"languages = \[(.*?)\];", module, re.S).group(1)
        codes = re.findall(r'"([A-Za-z_]+)"', block)
        # install.sh reads its menu from i18n.install_cli("codes"); the module keeps the same list and order
        self.assertIn("i18n.install_cli(sys.argv[2])", (REPO / "install.sh").read_text())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            i18n.install_cli("codes")
        self.assertEqual(codes, out.getvalue().split())
        self.assertEqual(sorted(codes), sorted(i18n.LANGUAGES))
        self.assertIn('text = "[General]\\nlanguage=${cfg.language}\\n";', module)


if __name__ == "__main__":
    unittest.main()
