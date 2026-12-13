"""Installer staging, live cleanup, packaging and service behavior without host changes."""
import json
import glob
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from boreas import hw, ryzen

REPO = Path(__file__).resolve().parents[1]


class CardwireServiceOrderingTests(unittest.TestCase):
    def test_cardwired_is_only_a_weak_ordering_dependency(self):
        unit = (REPO / "data/boreasd.service").read_text()
        after = re.search(r"^After=(.+)$", unit, re.M).group(1).split()
        self.assertIn("cardwired.service", after)
        self.assertIn("systemd-modules-load.service", after)
        self.assertIn("nvidia-powerd.service", after)
        for dependencies in re.findall(r"^(?:Wants|Requires)=(.+)$", unit, re.M):
            self.assertNotIn("cardwired.service", dependencies.split())


class SmuInstallChoiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        root_patch = patch.object(hw, 'ROOT', str(self.root))
        root_patch.start()
        self.addCleanup(root_patch.stop)
        self.cpuinfo = self.root / 'proc/cpuinfo'
        self.cpuinfo.parent.mkdir()
        self.cpu()
        self.settings = self.root / 'etc/boreas'
        self.on = self.settings / 'smu'
        self.off = self.settings / 'smu-off'

    def cpu(self, vendor='AuthenticAMD', family=0x19, model=0x61):
        self.cpuinfo.write_text(f'vendor_id : {vendor}\ncpu family : {family}\nmodel : {model}\n')

    def saved(self, *names):
        self.settings.mkdir(parents=True, exist_ok=True)
        for path in self.settings.iterdir():
            path.unlink()
        for name in names:
            (self.settings / name).write_text(f'saved {name}\n')

    def snapshot(self):
        if not self.settings.exists():
            return None
        return {p.name: (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_ino)
                for p in self.settings.iterdir()}

    def test_known_family_defaults_on(self):
        for value in (None, ''):
            with self.subTest(env_value=value):
                self.on.unlink(missing_ok=True)
                line = ryzen.install_choice(value)
                self.assertTrue(self.on.is_file())
                self.assertFalse(self.off.exists())
                self.assertIn('on by default for Dragon Range / Raphael', line)
                self.assertEqual(self.on.read_text(), ryzen.CHOICE_DEFAULT)
                self.assertIn('BOREAS_SMU=0 switches it off', line)

    def test_saved_choices_are_untouched(self):
        for names in (('smu',), ('smu-off',), ('smu', 'smu-off')):
            for value in (None, ''):
                with self.subTest(files=names, env_value=value):
                    self.saved(*names)
                    before = self.snapshot()
                    self.assertEqual(ryzen.install_choice(value), '')
                    self.assertEqual(self.snapshot(), before)

    def test_every_known_family_defaults_on(self):
        # verified only records what was measured; the module's own table decides the default
        for (family, model), known in ryzen.FAMILIES.items():
            with self.subTest(family=hex(family), model=hex(model)):
                shutil.rmtree(self.settings, ignore_errors=True)
                self.cpu(family=family, model=model)
                line = ryzen.install_choice(None)
                self.assertTrue(self.on.is_file())
                self.assertFalse(self.off.exists())
                self.assertIn(f'on by default for {known.name}', line)

    def test_explicit_off_holds_on_an_unverified_family(self):
        self.cpu(model=0x74)  # Phoenix
        self.saved('smu-off')
        before = self.snapshot()
        self.assertEqual(ryzen.install_choice(None), '')
        self.assertEqual(self.snapshot(), before)

    def test_intel_unknown_or_missing_cpu_stays_off(self):
        for vendor, family, model in (('GenuineIntel', 6, 183),
                                      ('GenuineIntel', 0x19, 0x61),
                                      ('AuthenticAMD', 0x19, 0x21)):
            with self.subTest(vendor=vendor, family=family, model=model):
                self.cpu(vendor, family, model)
                self.assertEqual(ryzen.install_choice(None), '')
                self.assertFalse(self.settings.exists())
        self.cpuinfo.write_text('vendor_id : AuthenticAMD\ncpu family : invalid\nmodel : 97\n')
        self.assertEqual(ryzen.install_choice(None), '')
        self.assertFalse(self.settings.exists())
        self.cpuinfo.unlink()
        self.assertEqual(ryzen.install_choice(None), '')
        self.assertFalse(self.settings.exists())

    def test_explicit_off_is_persistent(self):
        self.saved('smu')
        self.assertIn('CPU temperature ceiling: off', ryzen.install_choice('0'))
        self.assertFalse(self.on.exists())
        self.assertTrue(self.off.is_file())
        before = self.snapshot()
        self.assertEqual(ryzen.install_choice(None), '')
        self.assertEqual(self.snapshot(), before)

    def test_explicit_on_replaces_off_on_unverified_family(self):
        self.cpu(model=0x74)
        self.saved('smu-off')
        self.assertIn('CPU temperature ceiling: on (requested by user)', ryzen.install_choice('1'))
        self.assertEqual(self.on.read_text(), ryzen.CHOICE_USER)
        self.assertFalse(self.off.exists())
        before = self.snapshot()
        self.assertEqual(ryzen.install_choice(None), '')
        self.assertEqual(self.snapshot(), before)

    def test_explicit_choices_create_settings_directory(self):
        for value, chosen, removed in (('0', self.off, self.on), ('1', self.on, self.off)):
            with self.subTest(env_value=value):
                shutil.rmtree(self.settings, ignore_errors=True)
                ryzen.install_choice(value)
                self.assertTrue(chosen.is_file())
                self.assertFalse(removed.exists())

    def test_invalid_value_warns_without_changing_files(self):
        for names in (None, ('smu',), ('smu-off',), ('smu', 'smu-off')):
            for value in ('yes', '2', ' 1', '0 ', ' '):
                with self.subTest(files=names, env_value=value):
                    if names is not None:
                        self.saved(*names)
                    before = self.snapshot()
                    line = ryzen.install_choice(value)
                    self.assertTrue(line.startswith('Warning:'), line)
                    self.assertIn('BOREAS_SMU', line)
                    self.assertEqual(self.snapshot(), before)

    def test_only_dragon_range_is_verified(self):
        self.assertTrue(ryzen.FAMILIES[(0x19, 0x61)].verified)
        self.assertEqual({pair for pair, family in ryzen.FAMILIES.items() if family.verified},
                         {(0x19, 0x61)})

    def test_check_script_knows_the_same_families(self):
        # tools/smu-check.sh runs without Boreas installed, so it carries its own copy of the table
        text = (REPO / 'tools/smu-check.sh').read_text()
        body = text.split("<<'EOF'\n", 1)[1].split('\ninfo = {}', 1)[0]
        ns = {}
        exec(body.replace('tables = sys.argv[1]', 'tables = "."'), ns)
        self.assertEqual({pair: entry[0] for pair, entry in ns['FAMILIES'].items()},
                         {pair: family.name for pair, family in ryzen.FAMILIES.items()})
        self.assertEqual({entry[0] for entry in ns['VERIFIED']},
                         {family.name for family in ryzen.FAMILIES.values() if family.verified})

    def test_check_script_and_module_agree_on_families_without_a_bios_lock(self):
        # without \\_SB.AM00 the module loads only where the BIOS itself takes no mailbox lock
        text = (REPO / 'tools/smu-check.sh').read_text()
        body = text.split("<<'EOF'\n", 1)[1].split('\ninfo = {}', 1)[0]
        ns = {}
        exec(body.replace('tables = sys.argv[1]', 'tables = "."'), ns)
        source = (REPO / 'smu/boreas_smu.c').read_text()
        groups = re.findall(r'\.name = "([^"]+)",(.*?)\n\t\}', source, re.S)
        lockless = {name for name, fields in groups if '.no_bios_lock = true' in fields}
        self.assertEqual(lockless, {'Renoir/Lucienne/Cezanne'})
        self.assertEqual({entry[0].replace(' ', '') for entry in ns['NO_BIOS_LOCK']}, lockless)

    def test_installer_calls_choice_before_smu_file_check(self):
        script = (REPO / 'install.sh').read_text()
        call = '(cd "$SRC" && python3 -m boreas.ryzen install-choice) ||'
        self.assertNotIn('case "${BOREAS_SMU:-}"', script)
        self.assertIn(call, script)
        self.assertLess(script.index('systemctl stop boreasd.service'), script.index(call))
        self.assertLess(script.index(call), script.index('if [ -f /etc/boreas/smu ]; then'))
        self.assertLess(script.index('[ "$1" = "--files-only" ] && exit 0'), script.index(call))

    def test_installer_keeps_going_when_the_choice_fails(self):
        # boreasd is stopped just before: under set -e a failed call would leave it stopped
        script = (REPO / 'install.sh').read_text()
        call = script.index('(cd "$SRC" && python3 -m boreas.ryzen install-choice) ||')
        self.assertIn('echo "Warning: the CPU temperature ceiling choice could not be saved',
                      script[call:script.index('if [ -f /etc/boreas/smu ]; then')])

    def test_refused_module_is_not_loaded_at_boot(self):
        script = (REPO / 'install.sh').read_text()
        refused = script[script.index('if smu_modprobe_error=$(modprobe boreas_smu 2>&1 >/dev/null); then'):
                         script.index('\nelse\n    smu_off')]
        self.assertIn('rm -f /etc/modules-load.d/boreas-smu.conf', refused)

    def test_missing_dkms_warning_explains_how_to_switch_off(self):
        script = (REPO / 'install.sh').read_text()
        warning = re.search(r'echo "Warning: the CPU temperature ceiling needs dkms.*?(?=\n    else)',
                            script, re.S)
        self.assertIsNotNone(warning)
        self.assertIn('BOREAS_SMU=0 switches it off', warning.group())

    def test_cli_reads_environment_and_preserves_choice_without_it(self):
        env = dict(os.environ, BOREAS_SYSFS_ROOT=str(self.root), PYTHONPATH=str(REPO))
        for value, chosen in (('0', self.off), (None, self.off), ('1', self.on), (None, self.on)):
            with self.subTest(env_value=value, chosen=chosen.name):
                env.pop('BOREAS_SMU', None)
                if value is not None:
                    env['BOREAS_SMU'] = value
                result = subprocess.run([sys.executable, '-m', 'boreas.ryzen', 'install-choice'],
                                        cwd=self.root, env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, '')
                self.assertTrue(chosen.is_file())
                self.assertFalse((self.on if chosen == self.off else self.off).exists())
                if value is None:
                    self.assertEqual(result.stdout, '')
                else:
                    self.assertIn('CPU temperature ceiling:', result.stdout)


class InstallTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.stage = Path(self.tmp.name) / 'stage'

    def env(self, **extra):
        env = dict(os.environ, DESTDIR=str(self.stage))
        env['BOREAS_OSTREE_MARK'] = str(Path(self.tmp.name) / 'no-ostree-mark')
        env.update(extra)
        return env

    def run_install(self, script=None, **extra):
        return subprocess.run(['sh', str(script or REPO / 'install.sh'), '--files-only'],
                              env=self.env(**extra), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def install(self, **extra):
        result = self.run_install(**extra)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result


class InstallBehaviorTests(InstallTestCase):
    def test_destdir_without_files_only_is_refused_before_writing(self):
        result = subprocess.run(['sh', str(REPO / 'install.sh')], env=self.env(),
                                capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('--files-only', result.stderr)
        self.assertFalse(self.stage.exists())

    def test_staging_does_not_adopt_or_change_services(self):
        commands = Path(self.tmp.name) / 'bin'
        commands.mkdir()
        log = commands / 'calls'
        for name in ('sh', 'systemctl'):
            command = commands / name
            command.write_text('#!/bin/sh\necho "$*" >> "$CALL_LOG"\nexit 97\n')
            command.chmod(0o755)
        result = subprocess.run(['/bin/sh', str(REPO / 'install.sh'), '--files-only'],
                                env=self.env(PATH=f"{commands}:{os.environ['PATH']}", CALL_LOG=str(log)),
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.stage / 'usr/bin/boreasd').is_file())
        self.assertFalse(log.exists(), log.read_text() if log.exists() else '')


class PrefixInstallTests(InstallTestCase):
    def run_stage(self, *args, script=None, **extra):
        return subprocess.run(['/bin/sh', str(script or REPO / 'install.sh'), '--files-only', *args],
                              env=self.env(**{'BOREAS_PACKAGED': '', **extra}),
                              capture_output=True, text=True)

    def snapshot(self, root=None):
        root = root if root is not None else self.stage
        tree = {}
        for path in root.rglob('*'):
            mode = path.lstat().st_mode
            contents = None
            if stat.S_ISREG(mode):
                contents = path.read_bytes()
            elif stat.S_ISLNK(mode):
                contents = os.readlink(path)
            tree[path.relative_to(root).as_posix()] = (mode, contents)
        return tree

    def test_default_tree_matches_the_manifest(self):
        result = self.run_stage()
        self.assertEqual(result.returncode, 0, result.stderr)
        python_paths = (
            'boreas/__init__.py', 'boreas/aura.py', 'boreas/client.py', 'boreas/config.py',
            'boreas/daemon.py', 'boreas/diagnostics.py', 'boreas/firmware.py', 'boreas/dgpu.py', 'boreas/dictation.py', 'boreas/fans.py', 'boreas/fnlock.py', 'boreas/games.py',
            'boreas/gpu.py', 'boreas/gpu_cardwire.py', 'boreas/gpu_engine.py', 'boreas/gpu_holders.py', 'boreas/gpu_tune.py', 'boreas/hw.py', 'boreas/i18n.py',
            'boreas/keyactions.py', 'boreas/keylayout.py', 'boreas/keys.py', 'boreas/micchain.py', 'boreas/monitor.py', 'boreas/nvml.py', 'boreas/portal.py', 'boreas/prefs.py', 'boreas/ryzen.py',
            'boreas/setup.py', 'boreas/sysfiles.py', 'boreas/sysinfo.py', 'boreas/syspolicy.py', 'boreas/syspower.py', 'boreas/thermal.py', 'boreas/translations.py', 'boreas/tuning.py', 'boreas/update.py',
            'boreas/gui/__init__.py', 'boreas/gui/ambient.py', 'boreas/gui/app.py', 'boreas/gui/brightness.py', 'boreas/gui/common.py',
            'boreas/gui/diagnostics.py', 'boreas/gui/dictation.py', 'boreas/gui/fans.py', 'boreas/gui/gpu_panel.py', 'boreas/gui/keys.py', 'boreas/gui/lighting.py', 'boreas/gui/mic.py',
            'boreas/gui/ontop.py', 'boreas/gui/gpu_users.py', 'boreas/gui/mode_hook.py', 'boreas/gui/monitor.py',
            'boreas/gui/profile.py', 'boreas/gui/scenes.py', 'boreas/gui/screen.py',
            'boreas/gui/sessionactions.py', 'boreas/gui/settings.py', 'boreas/gui/steam.py', 'boreas/gui/sysinfo.py', 'boreas/gui/updates.py',
            'boreas/gui/theme_picker.py', 'boreas/gui/themes.py', 'boreas/gui/tray.py', 'boreas/gui/tuning.py', 'boreas/gui/widgets.py',
            'boreas/inject.py', 'boreas/osk_layouts.py', 'boreas/gui/desktop.py', 'boreas/gui/gamepad.py',
            'boreas/gui/osk.py',
            'boreas/locales/__init__.py',
        )
        python_sources = {source.relative_to(REPO).as_posix(): source
                          for pattern in ('boreas/*.py', 'boreas/gui/*.py') for source in REPO.glob(pattern)}
        # each translated language is one file in boreas/locales/; all of them are installed
        locale_sources = {source.relative_to(REPO).as_posix(): source for source in REPO.glob('boreas/locales/*.py')}
        python_paths += tuple(sorted(set(locale_sources) - {'boreas/locales/__init__.py'}))
        python_sources.update(locale_sources)
        self.assertEqual(set(python_paths), set(python_sources))
        manifest = {
            'usr/bin/boreas': (0o755, REPO / 'data/bin/boreas'),
            'usr/bin/boreasd': (0o755, REPO / 'data/bin/boreasd'),
            'usr/bin/boreasctl': (0o755, REPO / 'data/bin/boreasctl'),
            'usr/bin/boreas-setup': (0o755, REPO / 'data/boreas-setup'),
            'usr/lib/boreas/boreas-update': (0o755, REPO / 'data/boreas-update'),
            'usr/lib/systemd/system/boreasd.service': (0o644, REPO / 'data/boreasd.service'),
            'usr/lib/systemd/system-sleep/boreas': (0o755, REPO / 'data/boreas.sleep'),
            'usr/share/applications/boreas.desktop': (0o644, REPO / 'data/boreas.desktop'),
            'usr/share/icons/hicolor/scalable/apps/boreas.svg': (0o644, REPO / 'data/boreas.svg'),
            'usr/share/icons/hicolor/16x16/apps/boreas.svg': (0o644, REPO / 'data/boreas-small.svg'),
            'usr/share/icons/hicolor/22x22/apps/boreas.svg': (0o644, REPO / 'data/boreas-small.svg'),
            'usr/share/icons/hicolor/24x24/apps/boreas.svg': (0o644, REPO / 'data/boreas-small.svg'),
            'usr/share/doc/boreas/THIRD_PARTY_NOTICES.md': (0o644, REPO / 'THIRD_PARTY_NOTICES.md'),
        }
        manifest.update({f'usr/lib/boreas/{path}': (0o644, python_sources[path]) for path in python_paths})
        actual = {path: entry for path, entry in self.snapshot().items() if not stat.S_ISDIR(entry[0])}
        expected = {path: (stat.S_IFREG | mode, source.read_bytes())
                    for path, (mode, source) in manifest.items()}
        self.assertEqual(actual, expected)
        self.assertFalse((self.stage / 'etc').exists())

    def test_default_tree_is_identical_to_the_previous_installer(self):
        baseline = 'c37578beb4f63c80e149d8dd137150344e32b4a2'
        git = shutil.which('git')
        if not git:
            self.skipTest('git is unavailable for the installer baseline comparison')
        previous = subprocess.run([git, '-C', str(REPO), 'show', f'{baseline}:install.sh'],
                                  capture_output=True)
        if previous.returncode:
            self.skipTest(f'Installer baseline {baseline} is unavailable: {previous.stderr.decode().strip()}')
        source = Path(self.tmp.name) / 'baseline-source'
        source.mkdir()
        for folder in ('boreas', 'data', 'smu'):
            shutil.copytree(REPO / folder, source / folder, ignore=shutil.ignore_patterns('__pycache__'))
        shutil.copy(REPO / 'THIRD_PARTY_NOTICES.md', source)
        script = source / 'install.sh'
        script.write_bytes(previous.stdout)
        for packaged in ('', 'aur'):
            with self.subTest(packaged=packaged):
                previous_stage = Path(self.tmp.name) / f'previous-{packaged}'
                current_stage = Path(self.tmp.name) / f'current-{packaged}'
                old = self.run_stage(script=script, DESTDIR=str(previous_stage), BOREAS_PACKAGED=packaged)
                new = self.run_stage(DESTDIR=str(current_stage), BOREAS_PACKAGED=packaged)
                self.assertEqual(old.returncode, 0, old.stderr)
                self.assertEqual(new.returncode, 0, new.stderr)
                # boreas/locales/ (more languages) came after the baseline: everything else is unchanged,
                # and the new folder holds exactly the repository's locale files
                locales = 'usr/lib/boreas/boreas/locales'
                current = self.snapshot(current_stage)
                added = {path: entry for path, entry in current.items()
                         if path == locales or path.startswith(locales + '/')}
                self.assertEqual(self.snapshot(previous_stage),
                                 {path: entry for path, entry in current.items() if path not in added})
                self.assertEqual({path for path in added if path != locales},
                                 {f'{locales}/{source.name}' for source in REPO.glob('boreas/locales/*.py')})

    def test_prefix_stage_puts_everything_under_the_prefix(self):
        result = self.run_stage('--prefix', '/usr/local')
        self.assertEqual(result.returncode, 0, result.stderr)
        units = self.stage / 'etc/systemd/system'
        prefix = self.stage / 'usr/local'
        special_files = {'etc/systemd/system/boreasd.service', 'etc/systemd/system/boreas-resume.service',
                         'etc/boreas/prefix'}
        layout = self.snapshot()
        self.assertEqual({path for path, (mode, _) in layout.items()
                          if not path.startswith('usr/local/') and not stat.S_ISDIR(mode)}, special_files)
        allowed_dirs = {parent.as_posix() for path in special_files for parent in Path(path).parents}
        allowed_paths = special_files | allowed_dirs | {'usr', 'usr/local'}
        self.assertTrue(all(path.startswith('usr/local/') or path in allowed_paths for path in layout))
        for path, (mode, contents) in layout.items():
            with self.subTest(path=path):
                if stat.S_ISREG(mode):
                    self.assertNotRegex(contents, rb'/usr/(bin|lib)/boreas')
        self.assertIn('ExecStart=/usr/local/bin/boreasd', (units / 'boreasd.service').read_text())
        self.assertIn('/usr/local/bin/boreasctl reapply', (units / 'boreas-resume.service').read_text())
        for launcher in ('boreas', 'boreasd', 'boreasctl'):
            installed = (prefix / 'bin' / launcher).read_text()
            self.assertTrue(installed.startswith('#!/usr/bin/python3\n'))
            self.assertIn('"/usr/local/lib/boreas"', installed)
        self.assertIn('/usr/local/bin/boreas-setup', (prefix / 'bin/boreas-setup').read_text())
        code = prefix / 'lib/boreas/boreas'
        self.assertIn('SETUP = "/usr/local/bin/boreas-setup"', (code / 'setup.py').read_text())
        update = (code / 'update.py').read_text()
        self.assertIn('HELPER = "/usr/local/lib/boreas/boreas-update"', update)
        self.assertIn('PYTHON = "/usr/bin/python3"', update)
        self.assertEqual((self.stage / 'etc/boreas/prefix').read_text(), '/usr/local\n')
        self.assertEqual(list(self.stage.rglob('system-sleep')), [])

        opt_stage = Path(self.tmp.name) / 'opt-stage'
        result = self.run_stage('--prefix=/opt/boreas', DESTDIR=str(opt_stage))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('ExecStart=/opt/boreas/bin/boreasd',
                      (opt_stage / 'etc/systemd/system/boreasd.service').read_text())
        self.assertIn('"/opt/boreas/lib/boreas"', (opt_stage / 'opt/boreas/bin/boreas').read_text())

    def test_prefix_with_the_default_paths_in_its_name_is_written_once(self):
        """/opt/usr/lib/boreas holds "/usr/lib/boreas": a path already rewritten must not be rewritten again."""
        for prefix in ('/opt/usr/lib/boreas', '/opt/usr/bin/boreas'):
            with self.subTest(prefix=prefix):
                stage = Path(self.tmp.name) / prefix.rsplit('/', 2)[1]
                result = self.run_stage(f'--prefix={prefix}', DESTDIR=str(stage))
                self.assertEqual(result.returncode, 0, result.stderr)
                units = stage / 'etc/systemd/system'
                root = stage / prefix[1:]
                self.assertIn(f'ExecStart={prefix}/bin/boreasd\n', (units / 'boreasd.service').read_text())
                self.assertIn(f'ExecStart=-{prefix}/bin/boreasctl reapply\n',
                              (units / 'boreas-resume.service').read_text())
                self.assertIn(f'"{prefix}/lib/boreas"', (root / 'bin/boreasd').read_text())
                self.assertIn(f':-{prefix}/bin/boreas-setup}}', (root / 'bin/boreas-setup').read_text())
                code = root / 'lib/boreas/boreas'
                self.assertIn(f'SETUP = "{prefix}/bin/boreas-setup"', (code / 'setup.py').read_text())
                self.assertIn(f'HELPER = "{prefix}/lib/boreas/boreas-update"', (code / 'update.py').read_text())

    def test_second_prefix_is_refused_with_nothing_written(self):
        commands = Path(self.tmp.name) / 'bin'
        commands.mkdir()
        log = commands / 'calls'
        for name in ('sh', 'systemctl'):
            command = commands / name
            command.write_text('#!/bin/sh\necho "$*" >> "$CALL_LOG"\nexit 97\n')
            command.chmod(0o755)
        for original, requested in (('/usr', '/usr/local'), ('/usr/local', '/usr')):
            with self.subTest(original=original):
                args = ('--prefix', original) if original != '/usr' else ()
                result = self.run_stage(*args)
                self.assertEqual(result.returncode, 0, result.stderr)
                before = self.snapshot()
                result = self.run_stage('--prefix', requested, PATH=f"{commands}:{os.environ['PATH']}",
                                        CALL_LOG=str(log))
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(f'under {original}.', result.stderr)
                self.assertIn('uninstall.sh', result.stderr)
                self.assertEqual(self.snapshot(), before)
                self.assertFalse(log.exists(), log.read_text() if log.exists() else '')
                if original == '/usr':
                    self.assertFalse((self.stage / 'usr/local').exists())
                    self.assertFalse((self.stage / 'etc').exists())
                shutil.rmtree(self.stage)

    def test_update_reuses_the_recorded_prefix(self):
        result = self.run_stage('--prefix', '/usr/local')
        self.assertEqual(result.returncode, 0, result.stderr)
        code = self.stage / 'usr/local/lib/boreas/boreas'
        stale = code / 'stale.py'
        record = self.stage / 'etc/boreas/prefix'
        for has_record in (True, False):
            with self.subTest(has_record=has_record):
                if not has_record:
                    record.unlink()
                stale.touch()
                (code / 'setup.py').write_text('old setup\n')
                result = self.run_stage()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse(stale.exists())
                self.assertIn('SETUP = "/usr/local/bin/boreas-setup"', (code / 'setup.py').read_text())
                self.assertEqual(record.read_text(), '/usr/local\n')
                self.assertFalse((self.stage / 'usr/bin').exists())
                self.assertFalse((self.stage / 'usr/lib/boreas').exists())

    def test_destdir_build_ignores_a_read_only_host(self):
        mark = Path(self.tmp.name) / 'ostree-booted'
        mark.touch()
        unmarked = self.run_stage()
        self.assertEqual(unmarked.returncode, 0, unmarked.stderr)
        marked_stage = Path(self.tmp.name) / 'marked-stage'
        marked = self.run_stage(BOREAS_OSTREE_MARK=str(mark), DESTDIR=str(marked_stage))
        self.assertEqual(marked.returncode, 0, marked.stderr)
        self.assertEqual({path.name for path in marked_stage.iterdir()}, {'usr'})
        self.assertEqual(self.snapshot(), self.snapshot(marked_stage))

    def test_bad_prefix_is_refused(self):
        for args in (('--prefix', 'relative/dir'), ('--prefix', '/'), ('--prefix', '/opt/../usr'),
                     ('--prefix', '/opt/my dir'), ('--prefix',), ('--prefix=',), ('--unknown',)):
            with self.subTest(args=args):
                result = self.run_stage(*args)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertFalse(self.stage.exists())

    def test_normalised_usr_prefix_uses_the_default_layout(self):
        result = self.run_stage('--prefix=//usr/./')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.stage / 'usr/lib/systemd/system-sleep/boreas').is_file())
        self.assertFalse((self.stage / 'etc').exists())

    def test_recorded_and_default_copies_are_refused_together(self):
        result = self.run_stage('--prefix=/opt/boreas')
        self.assertEqual(result.returncode, 0, result.stderr)
        (self.stage / 'usr/lib/boreas/boreas').mkdir(parents=True)
        before = self.snapshot()
        result = self.run_stage()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('both /usr and /opt/boreas', result.stderr)
        self.assertIn('uninstall.sh', result.stderr)
        self.assertEqual(self.snapshot(), before)

    def test_prefixed_package_mark_is_written_and_cleared_in_destdir(self):
        mark = self.stage / 'opt/boreas/lib/boreas/packaged'
        result = self.run_stage('--prefix=/opt/boreas/', BOREAS_PACKAGED='aur')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(mark.read_text(), 'aur\n')
        self.assertEqual(stat.S_IMODE(mark.stat().st_mode), 0o644)
        result = self.run_stage()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(mark.exists())


class LiveInstallTests(InstallTestCase):
    """Run the live branch with filesystem paths redirected and system commands stubbed."""

    def setUp(self):
        super().setUp()
        self.live = Path(self.tmp.name) / 'live'
        source = Path(self.tmp.name) / 'source'
        source.mkdir()
        for folder in ('boreas', 'data', 'smu'):
            shutil.copytree(REPO / folder, source / folder, ignore=shutil.ignore_patterns('__pycache__'))
        shutil.copy(REPO / 'THIRD_PARTY_NOTICES.md', source)
        # Both the source-side adopt and the installed enable stay inside this fixture.
        (source / 'data/boreas-setup').write_text(
            '#!/bin/sh\nprintf "setup %s\\n" "$*" >> "$CALL_LOG"\n')
        text = (REPO / 'install.sh').read_text()
        text = re.sub(r'(?<!\$D)/(usr|etc|sys)/', lambda m: str(self.live) + m.group(), text)
        text = text.replace('$D/usr/', '$TEST_ROOT/usr/')
        text = text.replace('D="${DESTDIR:-}"\n', 'D="${DESTDIR:-}"\n'
                            'TEST_ROOT="${D:-' + str(self.live) + '}"\n'
                            'case "$D" in /) TEST_ROOT=' + shlex.quote(str(self.live)) + ' ;; esac\n')
        self.script = source / 'install.sh'
        self.script.write_text(text)
        commands = Path(self.tmp.name) / 'bin'
        commands.mkdir()
        self.commands = commands
        self.log = Path(self.tmp.name) / 'calls'
        for name, body in (
                ('id', 'echo "${TEST_UID:-0}"\n'),
                # The fixture's folders belong to the test user: root's 755 unless a test says otherwise.
                ('stat', 'for last; do :; done\n'
                         'if [ "$last" = "${TEST_STAT_PATH:-}" ]; then echo "$TEST_STAT"; else echo "0 755"; fi\n'),
                ('python3', 'exit 0\n'),
                ('modprobe', 'echo "modprobe $*" >> "$CALL_LOG"\n'
                             'if [ "$1" = boreas_smu ]; then\n'
                             '    printf "%s" "${TEST_MODPROBE_STDERR:-}" >&2\n'
                             '    printf "%s" "${TEST_MODPROBE_STDOUT:-}"\n'
                             'fi\n'
                             'exit "${TEST_MODPROBE_STATUS:-0}"\n'),
                ('modinfo', 'echo "modinfo $*" >> "$CALL_LOG"\n'
                            'if [ -n "${TEST_MODULE_PATH:-}" ]; then\n'
                            '    printf "%s\\n" "$TEST_MODULE_PATH"\n'
                            'else exit 1; fi\n'),
                ('dkms', 'echo "dkms $*" >> "$CALL_LOG"\n'
                         'if [ "$1" = status ]; then printf "%s" "${TEST_DKMS_STATUS:-}"; fi\n'),
                ('mokutil', 'echo "mokutil $*" >> "$CALL_LOG"\n'
                            'printf "%s\\n" "${TEST_SB_STATE:-SecureBoot disabled}"\n'),
                ('systemctl', 'echo "systemctl $*" >> "$CALL_LOG"\n')):
            self.fake(name, body)
        self.live_env = self.env(DESTDIR='', PATH=f"{commands}:{os.environ['PATH']}",
                                 CALL_LOG=str(self.log), BOREAS_LANG='en', BOREAS_PACKAGED='')

    def seed(self, root):
        stale = [root / path for path in ('usr/lib/boreas/boreas-gpu-engine',
                                          'usr/lib/boreas/boreas-gpu-engine.sha256',
                                          'usr/share/doc/boreas/LICENSE.cardwire')]
        admin = root / 'etc/boreas/boreas-gpu-engine'
        for path in (*stale, admin):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('old file\n')
        return stale, admin

    def fake(self, name, body):
        command = self.commands / name
        command.write_text('#!/bin/sh\n' + body)
        command.chmod(0o755)

    def run_live(self, *args, script=None, stdin=None, **env):
        return subprocess.run(['/bin/sh', str(script or self.script), *args],
                              env={**self.live_env, **env}, stdin=stdin,
                              capture_output=True, text=True, timeout=30)

    def run_with_open_stdin(self, **env):
        # Keep the writer open without sending input: an inherited read would block.
        reader, writer = os.pipe()
        try:
            with os.fdopen(reader) as stdin:
                return self.run_live(stdin=stdin, **env)
        finally:
            os.close(writer)

    def enable_smu(self):
        choice = self.live / 'etc/boreas/smu'
        choice.parent.mkdir(parents=True)
        choice.touch()
        self.modules_load = self.live / 'etc/modules-load.d/boreas-smu.conf'
        self.modules_load.parent.mkdir(parents=True)
        self.kver = 'test-kernel'
        (self.live / f'usr/lib/modules/{self.kver}/build').mkdir(parents=True)
        self.fake('uname', f'echo {self.kver}\n')
        self.smu_logs = Path(self.tmp.name) / 'smu-logs'
        self.smu_logs.mkdir()
        self.live_env['TMPDIR'] = str(self.smu_logs)
        self.secure_boot_efivar = (self.live / 'sys/firmware/efi/efivars' /
                                  'SecureBoot-8be4df61-93ca-11d2-aa0d-00e098032b8c')

    def seed_foreign_smu(self, directory='extra/boreas-smu'):
        module = self.live / f'usr/lib/modules/{self.kver}/{directory}/boreas_smu.ko.xz'
        module.parent.mkdir(parents=True)
        module.write_text('package module\n')
        source = self.live / 'usr/src/boreas-smu-1/package-owned.c'
        source.parent.mkdir(parents=True)
        source.write_text('package source\n')
        self.live_env['TEST_MODULE_PATH'] = str(module)
        return module, source

    def restricted_path(self, *missing):
        # Exclude host commands as well as the fake command being removed.
        for name in ('dirname', 'tr', 'sed', 'rm', 'install', 'cat', 'chmod', 'sh',
                     'uname', 'mktemp', 'tail', 'ls', 'od', 'awk'):
            command = self.commands / name
            if not command.exists():
                command.symlink_to(shutil.which(name))
        for name in missing:
            (self.commands / name).unlink(missing_ok=True)
        return str(self.commands)

    def uninstall_script(self):
        text = (REPO / 'uninstall.sh').read_text()
        text = re.sub(r'/(usr|etc)/', lambda m: str(self.live) + m.group(), text)
        script = self.script.with_name('uninstall.sh')
        script.write_text(text)
        return script

    def test_smu_dkms_reads_eof_and_failure_shows_only_the_last_15_log_lines(self):
        self.enable_smu()
        self.live_env.update(TEST_MODULE_PATH='/lib/modules/test/boreas_smu.ko',
                             TEST_DKMS_STATUS=f'boreas-smu/1, {self.kver}, x86_64: installed\n')
        self.fake('dkms', '''echo "dkms $*" >> "$CALL_LOG"
read -r answer
case "$1" in
    status) printf '%s' "$TEST_DKMS_STATUS" ;;
    "$TEST_DKMS_FAIL")
        i=1
        while [ "$i" -le 20 ]; do
            echo "dkms failure line $i" >&2
            i=$((i + 1))
        done
        exit 1 ;;
esac
''')
        for failed in ('add', 'install'):
            with self.subTest(command=failed):
                result = self.run_with_open_stdin(TEST_DKMS_FAIL=failed)
                self.assertEqual(result.returncode, 0, result.stderr)
                warning = ('Warning: the CPU temperature ceiling module could not be built' if failed == 'add'
                           else f'Warning: the CPU temperature ceiling module did not build for kernel {self.kver}')
                self.assertIn(warning, result.stdout)
                tail = '\n'.join(f'    dkms failure line {i}' for i in range(6, 21))
                self.assertIn(tail, result.stdout)
                self.assertLess(result.stdout.index(warning), result.stdout.index(tail))
                self.assertNotIn('    dkms failure line 5\n', result.stdout)
                self.assertIn('Installed. UI:', result.stdout)
                self.assertEqual(list(self.smu_logs.iterdir()), [])

    def test_smu_foreign_module_is_used_without_unloading_or_rebuilding(self):
        self.enable_smu()
        module, source = self.seed_foreign_smu()
        self.fake('modinfo', 'echo "modinfo $*" >> "$CALL_LOG"\n'
                            'read -r answer\nprintf "%s\\n" "$TEST_MODULE_PATH"\n')
        self.fake('dkms', 'echo "dkms $*" >> "$CALL_LOG"\nread -r answer\nexit 0\n')
        result = self.run_with_open_stdin()
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.log.read_text().splitlines()
        self.assertIn('modinfo -n boreas_smu', calls)
        status = f'dkms status -m boreas-smu -v 1 -k {self.kver}'
        self.assertIn(status, calls)
        self.assertIn('modprobe boreas_smu', calls)
        self.assertNotIn('modprobe -r boreas_smu', calls)
        self.assertEqual([c for c in calls if c.startswith('dkms ')], [status])
        self.assertEqual(self.modules_load.read_text(), 'boreas_smu\n')
        self.assertIn(f'CPU temperature ceiling: using boreas_smu installed by another package ({module})',
                      result.stdout)
        self.assertEqual(module.read_text(), 'package module\n')
        self.assertEqual(source.read_text(), 'package source\n')

    def test_smu_foreign_module_is_used_when_dkms_is_missing(self):
        self.enable_smu()
        module, source = self.seed_foreign_smu()
        # Without dkms, an existing Boreas source directory would establish ownership.
        source.unlink()
        source.parent.rmdir()
        result = self.run_live(PATH=self.restricted_path('dkms'))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f'installed by another package ({module})', result.stdout)
        self.assertNotIn('needs dkms', result.stdout)
        self.assertNotIn('modprobe -r boreas_smu', self.log.read_text())
        self.assertEqual(self.modules_load.read_text(), 'boreas_smu\n')
        self.assertEqual(module.read_text(), 'package module\n')
        self.assertFalse(source.parent.exists())

    def test_missing_package_hints_follow_the_distribution(self):
        self.enable_smu()
        path = self.restricted_path('dkms')
        self.fake('python3', 'case "$*" in *PySide6*) exit 1 ;; esac\n')
        arch = self.run_live(PATH=path)
        self.assertEqual(arch.returncode, 0, arch.stderr)
        self.assertIn('sudo pacman -S pyside6)', arch.stdout)
        self.assertIn('sudo pacman -S dkms linux-headers)', arch.stdout)
        self.assertNotIn('dnf', arch.stdout)
        self.fake('dnf', 'exit 0\n')
        fedora = self.run_live(PATH=path)
        self.assertEqual(fedora.returncode, 0, fedora.stderr)
        self.assertIn('sudo dnf install python3-pyside6)', fedora.stdout)
        self.assertIn('sudo dnf install dkms kernel-devel)', fedora.stdout)
        self.assertNotIn('pacman', fedora.stdout)

    def test_smu_stale_dkms_entries_leave_foreign_module_intact(self):
        for status in ('boreas-smu/1: added\n',
                       'boreas-smu/1, test-kernel, x86_64: added\n',
                       'boreas-smu/1, other-kernel, x86_64: installed\n',
                       'boreas-smu/1, test-kernel, x86_64: added\n'
                       'boreas-smu/1, other-kernel, x86_64: installed\n'):
            with self.subTest(status=status):
                self.setUp()
                self.enable_smu()
                module, source = self.seed_foreign_smu()
                result = self.run_live(TEST_DKMS_STATUS=status)
                self.assertEqual(result.returncode, 0, result.stderr)
                calls = self.log.read_text().splitlines()
                self.assertNotIn('modprobe -r boreas_smu', calls)
                self.assertEqual([c for c in calls if c.startswith('dkms ')],
                                 [f'dkms status -m boreas-smu -v 1 -k {self.kver}'])
                self.assertIn('modprobe boreas_smu', calls)
                self.assertIn(f'installed by another package ({module})', result.stdout)
                self.assertEqual(self.modules_load.read_text(), 'boreas_smu\n')
                self.assertEqual(module.read_text(), 'package module\n')
                self.assertEqual(source.read_text(), 'package source\n')

    def test_smu_dkms_path_is_owned_even_when_dkms_is_missing(self):
        self.enable_smu()
        module, source = self.seed_foreign_smu(directory='updates/dkms')
        result = self.run_live(PATH=self.restricted_path('dkms'))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('modprobe -r boreas_smu', self.log.read_text().splitlines())
        self.assertIn('needs dkms', result.stdout)
        self.assertNotIn('installed by another package', result.stdout)
        self.assertFalse(source.exists())
        self.assertEqual(module.read_text(), 'package module\n')
        self.assertFalse(self.modules_load.exists())

    def test_smu_source_directory_establishes_ownership_without_dkms(self):
        for directory in ('extra/boreas-smu', 'updates'):
            with self.subTest(directory=directory):
                self.setUp()
                self.enable_smu()
                module, source = self.seed_foreign_smu(directory=directory)
                self.modules_load.write_text('boreas_smu\n')
                result = self.run_live(PATH=self.restricted_path('dkms'))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('modprobe -r boreas_smu', self.log.read_text().splitlines())
                self.assertNotIn('modprobe boreas_smu', self.log.read_text().splitlines())
                self.assertIn('needs dkms', result.stdout)
                self.assertNotIn('installed by another package', result.stdout)
                self.assertFalse(source.parent.exists())
                self.assertFalse(self.modules_load.exists())
                self.assertEqual(module.read_text(), 'package module\n')

    def test_smu_dkms_owned_module_is_rebuilt_without_timeout(self):
        self.enable_smu()
        _, source = self.seed_foreign_smu()
        self.fake('timeout', 'echo "timeout $*" >> "$CALL_LOG"\n'
                             'exit 97\n')
        result = self.run_live(TEST_DKMS_STATUS=f'boreas-smu/1, {self.kver}, x86_64: installed\n')
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.log.read_text().splitlines()
        rebuild = [f'dkms status -m boreas-smu -v 1 -k {self.kver}', 'modprobe -r boreas_smu',
                   'dkms remove boreas-smu/1 --all', 'dkms add boreas-smu/1',
                   f'dkms install boreas-smu/1 -k {self.kver}', 'modprobe boreas_smu']
        indices = [calls.index(c) for c in rebuild]
        self.assertEqual(indices, sorted(indices))
        self.assertFalse(any(c.startswith('timeout ') for c in calls), calls)
        self.assertFalse(source.exists())
        self.assertEqual((source.parent / 'boreas_smu.c').read_bytes(),
                         (REPO / 'smu/boreas_smu.c').read_bytes())
        self.assertEqual(self.modules_load.read_text(), 'boreas_smu\n')
        self.assertIn('CPU temperature ceiling: on (kernel module boreas_smu)', result.stdout)
        self.assertNotIn('installed by another package', result.stdout)

    def test_smu_dkms_failure_attempts_every_kernel_and_reports_log_tail(self):
        self.enable_smu()
        (self.live / 'usr/lib/modules/z-next-kernel/build').mkdir(parents=True)
        self.fake('timeout', 'echo "timeout $*" >> "$CALL_LOG"\n'
                             'exit 97\n')
        self.fake('dkms', 'echo "dkms $*" >> "$CALL_LOG"\n'
                          'if [ "$1" = install ]; then\n'
                          '    echo "build failed for $4" >&2\n'
                          '    exit "$TEST_BUILD_STATUS"\n'
                          'fi\n')
        for code in (1, 124, 137):
            with self.subTest(exit_code=code):
                self.log.unlink(missing_ok=True)
                result = self.run_live(TEST_BUILD_STATUS=str(code))
                self.assertEqual(result.returncode, 0, result.stderr)
                calls = self.log.read_text().splitlines()
                attempts = [c for c in calls if c.startswith('dkms install ')]
                self.assertEqual(attempts,
                                 [f'dkms install boreas-smu/1 -k {kv}'
                                  for kv in (self.kver, 'z-next-kernel')])
                self.assertFalse(any(c.startswith('timeout ') for c in calls), calls)
                for kv in (self.kver, 'z-next-kernel'):
                    self.assertIn(f'Building boreas_smu for kernel {kv} (this can take a few minutes)',
                                  result.stdout)
                    self.assertIn(f'module did not build for kernel {kv}', result.stdout)
                    self.assertIn(f'    build failed for {kv}\n', result.stdout)
                self.assertNotIn('did not finish in 15 minutes', result.stdout)
                self.assertNotIn('stopping builds', result.stdout)
                self.assertNotIn('modprobe boreas_smu', calls)
                self.assertFalse(self.modules_load.exists())
                self.assertEqual(list(self.smu_logs.iterdir()), [])

    def test_smu_build_announces_each_kernel_before_failure(self):
        self.enable_smu()
        (self.live / 'usr/lib/modules/z-next-kernel/build').mkdir(parents=True)
        (self.live / 'usr/lib/modules/without-headers').mkdir()
        output = Path(self.tmp.name) / 'installer-stdout'
        # dkms checks the installer's already-written output at the moment each build starts.
        self.fake('dkms', '''echo "dkms $*" >> "$CALL_LOG"
if [ "$1" = install ]; then
    case "$(cat "$TEST_INSTALL_STDOUT")" in
        *"Building boreas_smu for kernel $4 (this can take a few minutes)"*)
            echo "announcement preceded build for $4" ;;
        *) echo "announcement missing before build for $4" ;;
    esac
    echo "build failed for $4"
    exit 1
fi
''')
        with output.open('w') as stdout:
            result = subprocess.run(['/bin/sh', str(self.script)],
                                    env={**self.live_env, 'PATH': self.restricted_path('timeout'),
                                         'TEST_INSTALL_STDOUT': str(output)},
                                    stdout=stdout, stderr=subprocess.PIPE, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        text = output.read_text()
        for kv in (self.kver, 'z-next-kernel'):
            announcement = f'Building boreas_smu for kernel {kv} (this can take a few minutes)'
            self.assertEqual(text.splitlines().count(announcement), 1)
            self.assertIn(f'    announcement preceded build for {kv}\n', text)
            self.assertLess(text.index(announcement), text.index(f'    build failed for {kv}'))
            self.assertIn(f'dkms install boreas-smu/1 -k {kv}', self.log.read_text().splitlines())
        self.assertNotIn('Building boreas_smu for kernel without-headers', text)
        self.assertNotIn('stopping builds', text)

    def test_smu_build_failure_does_not_prevent_later_kernel_success(self):
        self.enable_smu()
        (self.live / 'usr/lib/modules/z-next-kernel/build').mkdir(parents=True)
        self.fake('dkms', 'echo "dkms $*" >> "$CALL_LOG"\n'
                          f'if [ "$1" = install ] && [ "$4" = {self.kver} ]; then exit 124; fi\n')
        result = self.run_live()
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.log.read_text().splitlines()
        self.assertEqual([c for c in calls if c.startswith('dkms install ')],
                         [f'dkms install boreas-smu/1 -k {kv}' for kv in (self.kver, 'z-next-kernel')])
        self.assertIn(f'module did not build for kernel {self.kver}', result.stdout)
        self.assertNotIn('module could not be built', result.stdout)
        self.assertIn('modprobe boreas_smu', calls)
        self.assertIn('CPU temperature ceiling: on (kernel module boreas_smu)', result.stdout)
        self.assertEqual(result.stderr, '')
        self.assertEqual(self.modules_load.read_text(), 'boreas_smu\n')

    def test_smu_fresh_install_works_without_timeout(self):
        self.enable_smu()
        result = self.run_live(PATH=self.restricted_path('timeout'))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f'dkms install boreas-smu/1 -k {self.kver}', self.log.read_text())
        self.assertIn('CPU temperature ceiling: on (kernel module boreas_smu)', result.stdout)
        self.assertEqual(self.modules_load.read_text(), 'boreas_smu\n')

    def test_smu_secure_boot_falls_back_to_efivar_without_mokutil(self):
        self.enable_smu()
        self.secure_boot_efivar.parent.mkdir(parents=True)
        self.fake('od', 'echo "od $*" >> "$CALL_LOG"\n'
                       f'exec {shlex.quote(shutil.which("od"))} "$@"\n')
        path = self.restricted_path('mokutil')
        for data, enabled in ((b'\x07\x00\x00\x00\x01', True),
                              (b'\x01\x00\x00\x00\x00', False),
                              (b'\x07\x00\x00\x00\x02', False),
                              (b'', False), (None, False)):
            with self.subTest(data=data):
                self.log.unlink(missing_ok=True)
                if data is None:
                    self.secure_boot_efivar.unlink()
                else:
                    self.secure_boot_efivar.write_bytes(data)
                result = self.run_live(PATH=path, TEST_MODPROBE_STATUS='1',
                                       TEST_MODPROBE_STDERR='modprobe: Key was rejected by service')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, '')
                self.assertEqual('Secure Boot is on:' in result.stdout, enabled)
                self.assertEqual('Secure Boot may be rejecting' in result.stdout, enabled)
                self.assertEqual('unsupported CPU or BIOS' in result.stdout, not enabled)
                self.assertEqual(self.modules_load.exists(), enabled)
                if enabled:
                    self.assertEqual(self.modules_load.read_text(), 'boreas_smu\n')
                    self.assertLess(result.stdout.index('Secure Boot is on:'),
                                    result.stdout.index('Building boreas_smu'))
                calls = self.log.read_text().splitlines()
                self.assertIn(f'od -An -t u1 {self.secure_boot_efivar}', calls)
                self.assertFalse(any(c.startswith('mokutil ') for c in calls), calls)

    def test_smu_secure_boot_uses_mokutil_when_available(self):
        self.enable_smu()
        self.secure_boot_efivar.parent.mkdir(parents=True)
        self.fake('od', 'echo "od $*" >> "$CALL_LOG"\nexit 97\n')
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                self.log.unlink(missing_ok=True)
                self.secure_boot_efivar.write_bytes(b'\x07\x00\x00\x00' + bytes([not enabled]))
                result = self.run_live(TEST_SB_STATE='SecureBoot enabled' if enabled else 'SecureBoot disabled')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual('Secure Boot is on:' in result.stdout, enabled)
                calls = self.log.read_text().splitlines()
                self.assertIn('mokutil --sb-state', calls)
                self.assertFalse(any(c.startswith('od ') for c in calls), calls)

    def test_smu_secure_boot_efivar_read_failure_does_not_abort(self):
        self.enable_smu()
        self.fake('od', 'echo "cannot read efivar" >&2\nexit 1\n')
        result = self.run_live(PATH=self.restricted_path('mokutil'))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, '')
        self.assertNotIn('Secure Boot is on:', result.stdout)
        self.assertIn('CPU temperature ceiling: on', result.stdout)
        self.assertIn('Installed. UI:', result.stdout)

    def test_smu_secure_boot_note_precedes_build_and_explains_load_failure(self):
        self.enable_smu()
        self.fake('mokutil', 'echo "mokutil $*" >> "$CALL_LOG"\nread -r answer\n'
                            'echo "ignored mokutil diagnostic" >&2\necho "SecureBoot enabled"\n')
        for failed_load in (False, True):
            with self.subTest(failed_load=failed_load):
                self.log.unlink(missing_ok=True)
                result = self.run_with_open_stdin(TEST_MODPROBE_STATUS='1' if failed_load else '0',
                                                  TEST_MODPROBE_STDERR='modprobe: Key was rejected by service')
                self.assertEqual(result.returncode, 0, result.stderr)
                note = ('Secure Boot is on: boreas_smu loads only if it is signed with a key enrolled in MOK. '
                        'See docs/cpu-smu.md#secure-boot.')
                self.assertIn(note, result.stdout)
                self.assertEqual(result.stderr, '')
                calls = self.log.read_text().splitlines()
                self.assertEqual([c for c in calls if c.startswith('mokutil ')], ['mokutil --sb-state'])
                self.assertLess(calls.index('mokutil --sb-state'), calls.index('dkms add boreas-smu/1'))
                if failed_load:
                    warning = next(line for line in result.stdout.splitlines()
                                   if line.startswith('Warning: boreas_smu did not load'))
                    self.assertIn('Secure Boot may be rejecting the module until its key is enrolled. '
                                  'After enrolling it (mokutil) and rebooting, it loads by itself.', warning)
                    self.assertEqual(self.modules_load.read_text(), 'boreas_smu\n')
                else:
                    self.assertIn('CPU temperature ceiling: on', result.stdout)
        # A permanent refusal with Secure Boot off still removes the boot entry.
        self.fake('mokutil', 'echo "SecureBoot disabled"\n')
        result = self.run_live(TEST_MODPROBE_STATUS='1',
                               TEST_MODPROBE_STDERR='modprobe: Required key not available')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('unsupported CPU or BIOS', result.stdout)
        self.assertNotIn('Secure Boot may be rejecting', result.stdout)
        self.assertFalse(self.modules_load.exists())

    def test_smu_foreign_load_failure_uses_the_secure_boot_warning(self):
        self.enable_smu()
        _, source = self.seed_foreign_smu()
        result = self.run_live(TEST_SB_STATE='SecureBoot enabled', TEST_MODPROBE_STATUS='1',
                               TEST_MODPROBE_STDERR='modprobe: Required key not available')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Secure Boot may be rejecting the module until its key is enrolled. '
                      'After enrolling it (mokutil) and rebooting, it loads by itself.', result.stdout)
        self.assertEqual(self.modules_load.read_text(), 'boreas_smu\n')
        self.assertNotIn('installed by another package', result.stdout)
        self.assertEqual(source.read_text(), 'package source\n')

    def test_smu_secure_boot_key_rejections_keep_boot_entry_case_insensitively(self):
        self.enable_smu()
        for error in ('Key was rejected by service', 'kEy WaS rEjEcTeD by service',
                      'Required key not available', 'REQUIRED KEY NOT AVAILABLE'):
            with self.subTest(error=error):
                result = self.run_live(TEST_SB_STATE='SecureBoot enabled', TEST_MODPROBE_STATUS='1',
                                       TEST_MODPROBE_STDERR=f'modprobe: ERROR: {error}')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, '')
                self.assertEqual(self.modules_load.read_text(), 'boreas_smu\n')
                self.assertIn('Secure Boot may be rejecting the module until its key is enrolled. '
                              'After enrolling it (mokutil) and rebooting, it loads by itself.', result.stdout)
                self.assertNotIn('unsupported CPU or BIOS', result.stdout)

    def test_smu_secure_boot_other_load_failures_remove_boot_entry(self):
        for foreign in (False, True):
            with self.subTest(foreign=foreign):
                self.setUp()
                self.enable_smu()
                if foreign:
                    module, source = self.seed_foreign_smu()
                for error in ('No such device', 'Invalid argument', 'Unknown symbol in module', ''):
                    with self.subTest(error=error):
                        result = self.run_live(TEST_SB_STATE='SecureBoot enabled', TEST_MODPROBE_STATUS='1',
                                               TEST_MODPROBE_STDERR=f'modprobe: {error}' if error else '',
                                               TEST_MODPROBE_STDOUT='Key was rejected; Required key not available')
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(result.stderr, '')
                        self.assertFalse(self.modules_load.exists())
                        self.assertIn('unsupported CPU or BIOS', result.stdout)
                        self.assertNotIn('Secure Boot may be rejecting', result.stdout)
                        if foreign:
                            self.assertEqual(module.read_text(), 'package module\n')
                            self.assertEqual(source.read_text(), 'package source\n')
                            self.assertNotIn('modprobe -r boreas_smu', self.log.read_text().splitlines())

    def test_smu_non_running_kernel_keeps_boot_entry_after_non_key_load_failure(self):
        self.enable_smu()
        (self.live / f'usr/lib/modules/{self.kver}/build').rmdir()
        (self.live / 'usr/lib/modules/z-next-kernel/build').mkdir(parents=True)
        for state in ('SecureBoot enabled', 'SecureBoot disabled'):
            with self.subTest(state=state):
                result = self.run_live(TEST_SB_STATE=state, TEST_MODPROBE_STATUS='1',
                                       TEST_MODPROBE_STDERR='modprobe: Module boreas_smu not found')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('unsupported CPU or BIOS', result.stdout)
                self.assertNotIn('Secure Boot may be rejecting', result.stdout)
                self.assertEqual(self.modules_load.read_text(), 'boreas_smu\n')

    def test_smu_foreign_load_failure_without_secure_boot_removes_boot_entry(self):
        self.enable_smu()
        module, source = self.seed_foreign_smu()
        result = self.run_live(TEST_SB_STATE='SecureBoot disabled', TEST_MODPROBE_STATUS='1')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.modules_load.exists())
        self.assertIn('unsupported CPU or BIOS', result.stdout)
        self.assertNotIn('Secure Boot may be rejecting', result.stdout)
        self.assertNotIn('modprobe -r boreas_smu', self.log.read_text().splitlines())
        self.assertEqual(module.read_text(), 'package module\n')
        self.assertEqual(source.read_text(), 'package source\n')

    def test_smu_off_unloads_but_keeps_foreign_module_and_source_files(self):
        self.enable_smu()
        module, source = self.seed_foreign_smu()
        (self.live / 'etc/boreas/smu').unlink()
        (self.live / 'etc/boreas/smu-off').touch()
        self.modules_load.write_text('boreas_smu\n')
        result = self.run_live()
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.log.read_text().splitlines()
        self.assertIn('modprobe -r boreas_smu', calls)
        self.assertIn('dkms remove boreas-smu/1 --all', calls)
        self.assertNotIn('dkms add boreas-smu/1', calls)
        self.assertFalse(self.modules_load.exists())
        self.assertEqual(module.read_text(), 'package module\n')
        self.assertEqual(source.read_text(), 'package source\n')

    def test_uninstall_keeps_foreign_module_and_sources_and_dkms_reads_eof(self):
        self.enable_smu()
        module, source = self.seed_foreign_smu()
        self.modules_load.write_text('boreas_smu\n')
        self.fake('modinfo', 'read -r answer\nprintf "%s\\n" "$TEST_MODULE_PATH"\n')
        self.fake('dkms', 'echo "dkms $*" >> "$CALL_LOG"\nread -r answer\nexit 0\n')
        result = self.run_with_open_stdin(script=self.uninstall_script())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Removed. Settings are kept', result.stdout)
        calls = self.log.read_text().splitlines()
        self.assertIn('modprobe -r boreas_smu', calls)
        self.assertIn(f'dkms status -m boreas-smu -v 1 -k {self.kver}', calls)
        self.assertIn('dkms remove boreas-smu/1 --all', calls)
        self.assertFalse(self.modules_load.exists())
        self.assertEqual(module.read_text(), 'package module\n')
        self.assertEqual(source.read_text(), 'package source\n')

    def test_uninstall_stale_dkms_entries_keep_foreign_sources(self):
        for status in ('boreas-smu/1: added\n',
                       'boreas-smu/1, test-kernel, x86_64: added\n',
                       'boreas-smu/1, other-kernel, x86_64: installed\n',
                       'boreas-smu/1, test-kernel, x86_64: added\n'
                       'boreas-smu/1, other-kernel, x86_64: installed\n'):
            with self.subTest(status=status):
                self.setUp()
                self.enable_smu()
                module, source = self.seed_foreign_smu()
                result = self.run_live(script=self.uninstall_script(), TEST_DKMS_STATUS=status)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(source.is_file())
                self.assertEqual(source.read_text(), 'package source\n')
                self.assertEqual(module.read_text(), 'package module\n')
                self.assertIn(f'dkms status -m boreas-smu -v 1 -k {self.kver}', self.log.read_text().splitlines())
                self.assertFalse(self.modules_load.exists())

    def test_uninstall_without_dkms_owns_dkms_paths_or_existing_sources(self):
        for directory in ('updates/dkms', 'extra/boreas-smu', 'updates'):
            for has_source in (False, True):
                with self.subTest(directory=directory, has_source=has_source):
                    self.setUp()
                    self.enable_smu()
                    module, source = self.seed_foreign_smu(directory=directory)
                    if not has_source:
                        source.unlink()
                        source.parent.rmdir()
                    self.fake('rm', 'echo "rm $*" >> "$CALL_LOG"\n'
                                    f'exec {shlex.quote(shutil.which("rm"))} "$@"\n')
                    self.modules_load.write_text('boreas_smu\n')
                    result = self.run_live(script=self.uninstall_script(), PATH=self.restricted_path('dkms'))
                    self.assertEqual(result.returncode, 0, result.stderr)
                    owned = directory == 'updates/dkms' or has_source
                    calls = self.log.read_text().splitlines()
                    self.assertEqual(f'rm -rf {source.parent}' in calls, owned)
                    self.assertFalse(source.parent.exists())
                    self.assertEqual(module.read_text(), 'package module\n')
                    self.assertIn('modprobe -r boreas_smu', calls)
                    self.assertFalse(self.modules_load.exists())

    def test_smu_mktemp_failure_continues_without_log_tail_or_removing_dev_null(self):
        self.enable_smu()
        self.fake('mktemp', 'echo "/unusable-log"\necho "no temporary space" >&2\nexit 1\n')
        self.fake('tail', 'echo "tail $*" >> "$CALL_LOG"\nexit 97\n')
        self.fake('rm', 'echo "rm $*" >> "$CALL_LOG"\n'
                        'for path do\n    [ "$path" != /dev/null ] || exit 97\ndone\n'
                        f'exec {shlex.quote(shutil.which("rm"))} "$@"\n')
        self.fake('dkms', 'echo "dkms $*" >> "$CALL_LOG"\nread -r answer\n'
                          'if [ "$1" = "$TEST_DKMS_FAIL" ]; then\n'
                          '    echo "dkms failure details" >&2\nexit 1\nfi\n')
        for failed in ('none', 'add', 'install'):
            with self.subTest(command=failed):
                self.log.unlink(missing_ok=True)
                result = self.run_with_open_stdin(TEST_DKMS_FAIL=failed)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, '')
                self.assertIn('Installed. UI:', result.stdout)
                self.assertNotIn('dkms failure details', result.stdout)
                self.assertEqual(self.modules_load.exists(), failed == 'none')
                if failed != 'none':
                    self.assertIn('module could not be built; using power-feedback', result.stdout)
                calls = self.log.read_text().splitlines()
                self.assertIn('dkms add boreas-smu/1', calls)
                if failed != 'add':
                    self.assertIn(f'dkms install boreas-smu/1 -k {self.kver}', calls)
                self.assertFalse(any(c.startswith('tail ') for c in calls), calls)
                self.assertFalse(any(c.startswith('rm ') and '/dev/null' in c for c in calls), calls)
                self.assertEqual(list(self.smu_logs.iterdir()), [])

    def test_real_install_removes_stale_files_and_keeps_admin_file_with_notice(self):
        stale, admin = self.seed(self.live)
        result = self.run_live()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(all(not path.exists() for path in stale))
        self.assertEqual(admin.read_text(), 'old file\n')
        notices = [line for line in result.stdout.splitlines() if 'is no longer used' in line]
        self.assertEqual(len(notices), 1)
        self.assertIn(str(admin), notices[0])
        self.assertTrue((self.live / 'usr/bin/boreasd').is_file())
        calls = self.log.read_text().splitlines()
        self.assertTrue(calls[0].startswith('setup adopt --previous='))
        self.assertLess(calls.index('systemctl is-active --quiet boreasd.service'),
                        calls.index('systemctl stop boreasd.service'))
        self.assertEqual(calls[-1], 'setup enable --keep-off --was-running')

    def test_destdir_staging_keeps_stale_and_admin_files_without_live_changes(self):
        stale, admin = self.seed(self.stage)
        live_stale, live_admin = self.seed(self.live)
        result = self.run_live('--files-only', DESTDIR=str(self.stage))
        self.assertEqual(result.returncode, 0, result.stderr)
        for path in (*stale, admin, *live_stale, live_admin):
            self.assertEqual(path.read_text(), 'old file\n')
        self.assertNotIn('is no longer used', result.stdout)
        self.assertFalse(self.log.exists())

    def test_files_only_without_destdir_is_a_live_copy_and_removes_stale_files(self):
        # tools/install-reviewed.sh installs this way: the live copy loses the retired helper too.
        stale, admin = self.seed(self.live)
        result = self.run_live('--files-only')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(all(not path.exists() for path in stale))
        self.assertEqual(admin.read_text(), 'old file\n')
        self.assertEqual(sum('is no longer used' in line for line in result.stdout.splitlines()), 1)
        self.assertEqual(self.log.read_text().splitlines(), ['setup adopt --previous='])

    def test_preserved_helper_copies_are_kept_with_a_notice(self):
        kept = self.live / 'etc/boreas/preserved-gpu-engines/abc123'
        kept.parent.mkdir(parents=True)
        kept.write_text('old helper\n')
        result = self.run_live()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(kept.read_text(), 'old helper\n')
        self.assertIn('preserved-gpu-engines is no longer used; the folder was kept.', result.stdout)
        staged = self.stage / 'etc/boreas/preserved-gpu-engines/abc123'
        staged.parent.mkdir(parents=True)
        staged.write_text('old helper\n')
        result = self.run_live('--files-only', DESTDIR=str(self.stage))
        self.assertNotIn('preserved-gpu-engines', result.stdout)

    def test_destdir_slash_is_this_machine_and_removes_stale_files(self):
        stale, admin = self.seed(self.live)
        result = self.run_live('--files-only', DESTDIR='/')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(all(not path.exists() for path in stale))
        self.assertEqual(admin.read_text(), 'old file\n')

    def test_non_root_live_install_is_refused_before_writing(self):
        result = self.run_live(TEST_UID='1000')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Run as root', result.stderr)
        self.assertFalse(self.live.exists())
        self.assertFalse(self.log.exists())

    def test_destdir_slash_cannot_replace_a_packaged_copy(self):
        mark = self.live / 'usr/lib/boreas/packaged'
        mark.parent.mkdir(parents=True)
        mark.write_text('aur\n')
        result = self.run_live('--files-only', DESTDIR='/')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('package (aur)', result.stderr)
        self.assertEqual(mark.read_text(), 'aur\n')
        self.assertFalse(self.log.exists())


class LivePrefixInstallTests(LiveInstallTests):
    def mark_read_only(self):
        text = self.script.read_text()
        prefix = shlex.quote(str(self.live / 'usr/local'))
        text, count = re.subn(r'^PREFIX=.*/usr/local$', f'PREFIX={prefix}', text, flags=re.M)
        self.assertEqual(count, 1)
        self.script.write_text(text)
        mark = Path(self.tmp.name) / 'ostree-booted'
        mark.touch()
        self.live_env['BOREAS_OSTREE_MARK'] = str(mark)
        self.fake('python3', 'printf "python3 %s\\n" "$*" >> "$CALL_LOG"\n'
                             'case "$*" in *PySide6*) exit 1 ;; esac\n')

    def test_read_only_host_installs_under_usr_local_and_skips_dkms(self):
        self.mark_read_only()
        self.fake('rpm-ostree', 'exit 0\n')
        setup = self.script.parent / 'data/boreas-setup'
        with setup.open('a') as source:
            source.write('printf "setup path %s\\n" "$0" >> "$CALL_LOG"\n')
        result = self.run_live(BOREAS_PACKAGED='aur')
        self.assertEqual(result.returncode, 0, result.stderr)
        prefix = self.live / 'usr/local'
        units = self.live / 'etc/systemd/system'
        self.assertTrue((prefix / 'bin/boreasd').is_file())
        self.assertFalse((prefix / 'lib/boreas/packaged').exists())
        self.assertIn(f'ExecStart={prefix}/bin/boreasd', (units / 'boreasd.service').read_text())
        self.assertIn(f'{prefix}/bin/boreasctl reapply', (units / 'boreas-resume.service').read_text())
        self.assertEqual((self.live / 'etc/boreas/prefix').read_text(), f'{prefix}\n')
        self.assertIn(f'Installing Boreas under {prefix} (the system is read-only).', result.stdout)
        self.assertIn('not built on a read-only system', result.stdout)
        self.assertIn('Fedora Atomic: rpm-ostree install python3-pyside6, then reboot', result.stdout)
        calls = self.log.read_text().splitlines()
        self.assertFalse(any(call.startswith('dkms ') for call in calls), calls)
        self.assertNotIn('python3 -m boreas.ryzen install-choice', calls)
        self.assertIn('systemctl enable boreas-resume.service', calls)
        self.assertIn('setup enable --keep-off --was-running', calls)
        self.assertEqual(calls[-1], f'setup path {prefix}/bin/boreas-setup')
        self.assertFalse((self.live / 'usr/bin').exists())

    def test_read_only_host_uses_a_foreign_smu_module(self):
        self.mark_read_only()
        self.enable_smu()
        module, _ = self.seed_foreign_smu()
        result = self.run_live()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f'installed by another package ({module})', result.stdout)
        self.assertIn('python3 -m boreas.ryzen install-choice', self.log.read_text().splitlines())

    def test_read_only_host_rejects_usr_before_service_changes(self):
        self.mark_read_only()
        result = self.run_live('--prefix', '/usr')
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('/usr is read-only on this system', result.stderr)
        self.assertFalse(self.live.exists())
        self.assertFalse(self.log.exists())

    def test_prefix_another_user_can_change_is_refused_with_nothing_written(self):
        self.mark_read_only()
        prefix = self.live / 'usr/local'
        prefix.mkdir(parents=True)
        for path, owner_mode in ((prefix, '1000 755'), (prefix, '0 775'), (prefix, '0 757'),
                                 (prefix, '0 1777'), (self.live / 'usr', '1000 700'),
                                 (Path(self.tmp.name), '0 2775')):
            with self.subTest(path=path, owner_mode=owner_mode):
                result = self.run_live(TEST_STAT_PATH=str(path), TEST_STAT=owner_mode)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn(f'{path} can be changed by a user other than root', result.stderr)
                self.assertEqual(list(prefix.iterdir()), [])
                self.assertFalse((self.live / 'etc').exists())
                self.assertFalse(self.log.exists())
        for owner_mode in ('0 755', '0 700', '0 1755'):
            with self.subTest(owner_mode=owner_mode):
                result = self.run_live(TEST_STAT_PATH=str(prefix), TEST_STAT=owner_mode)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_package_build_does_not_check_the_build_folder(self):
        result = self.run_live('--files-only', '--prefix=/opt/boreas', DESTDIR=str(self.stage),
                               TEST_STAT_PATH=str(self.stage / 'opt/boreas'), TEST_STAT='1000 777')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.stage / 'opt/boreas/bin/boreasd').is_file())

    def test_live_install_stages_in_tmp_whatever_tmpdir_says(self):
        self.mark_read_only()
        result = self.run_live(TMPDIR=str(Path(self.tmp.name) / 'not-there'))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.live / 'usr/local/bin/boreasd').is_file())
        self.assertEqual(glob.glob('/tmp/boreas-install.*'), [])

    def test_resume_unit_is_confined_like_the_daemon(self):
        resume = (REPO / 'data/boreas-resume.service').read_text()
        daemon = (REPO / 'data/boreasd.service').read_text()
        for line in ('NoNewPrivileges=yes', 'ProtectHome=yes', 'PrivateTmp=yes'):
            with self.subTest(line=line):
                self.assertIn(line + '\n', daemon)
                self.assertIn(line + '\n', resume)

    def test_uninstall_removes_the_recorded_prefix_and_keeps_settings(self):
        prefix = self.live / 'usr/local'
        result = self.run_live('--prefix', str(prefix), '--files-only')
        self.assertEqual(result.returncode, 0, result.stderr)
        settings = self.live / 'etc/boreas'
        record = settings / 'prefix'
        self.assertEqual(record.read_text(), f'{prefix}\n')
        config = settings / 'settings.conf'
        config.write_text('saved settings\n')
        units = self.live / 'etc/systemd/system'
        installed = [path for path in prefix.rglob('*') if path.is_file()]
        self.assertIn(prefix / 'bin/boreas', installed)
        self.assertIn(prefix / 'share/applications/boreas.desktop', installed)
        installed += [units / 'boreasd.service', units / 'boreas-resume.service', record,
                      prefix / 'lib/boreas', prefix / 'share/doc/boreas']
        self.assertTrue(all(path.exists() for path in installed))
        self.log.unlink()
        result = self.run_live(script=self.uninstall_script())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([path for path in installed if path.exists()], [])
        self.assertEqual(config.read_text(), 'saved settings\n')
        calls = self.log.read_text().splitlines()
        self.assertLess(calls.index('setup disable --legacy'),
                        calls.index('systemctl disable boreas-resume.service'))

    def test_uninstall_without_a_prefix_record_keeps_the_daemon_override(self):
        override = self.live / 'etc/systemd/system/boreasd.service'
        override.parent.mkdir(parents=True)
        override.write_text('admin override\n')
        result = self.run_live(script=self.uninstall_script())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(override.read_text(), 'admin override\n')
        self.assertNotIn('systemctl disable boreas-resume.service', self.log.read_text().splitlines())

    def test_live_install_and_uninstall_refuse_a_packaged_prefix(self):
        prefix = self.live / 'usr/local'
        result = self.run_live('--prefix', str(prefix), '--files-only', BOREAS_PACKAGED='aur')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.log.unlink()
        for script in (self.script, self.uninstall_script()):
            with self.subTest(script=script.name):
                result = self.run_live(script=script)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn('package manager', result.stderr)
                self.assertEqual((prefix / 'lib/boreas/packaged').read_text(), 'aur\n')
                self.assertFalse(self.log.exists())


class PackagingTests(InstallTestCase):
    """What a distribution package asks of install.sh: no download, a mark that it owns the copy."""

    def test_arch_packages_require_qt6_svg(self):
        for package in ('boreas', 'boreas-git'):
            with self.subTest(package=package):
                text = (REPO / f'packaging/aur/{package}/PKGBUILD').read_text()
                depends = re.search(r'^depends=\((.*?)\)', text, re.M | re.S)
                self.assertIsNotNone(depends)
                self.assertIn('qt6-svg', shlex.split(depends.group(1)))

    def test_arch_font_optdepends_name_every_script_install_sh_warns_about(self):
        # install.sh warns about these fonts; a pacman install never runs it, so the hint lives here.
        for package in ('boreas', 'boreas-git'):
            with self.subTest(package=package):
                text = (REPO / f'packaging/aur/{package}/PKGBUILD').read_text()
                cjk = re.search(r"'noto-fonts-cjk: ([^']*)'", text).group(1)
                noto = re.search(r"'noto-fonts: ([^']*)'", text).group(1)
                for word in ('Chinese', 'Traditional', 'Japanese', 'Korean'):
                    self.assertIn(word, cjk)
                for word in ('Hindi', 'Nepali', 'Arabic', 'Thai', 'Bengali'):
                    self.assertIn(word, noto)

    def test_fedora_akmod_release_is_newer_than_the_module_without_cpu_tuning_ops(self):
        # Release 1 shipped a module without GET_CAPS; the same NEVR would make dnf keep it.
        spec = (REPO / 'packaging/fedora/boreas-smu-kmod.spec').read_text()
        self.assertIn('BOREAS_SMU_GET_CAPS', (REPO / 'smu/boreas_smu.c').read_text())
        version = re.search(r'^Version:\s*(\S+)$', spec, re.M).group(1)
        release = re.search(r'^Release:\s*(\d+)%\{\?dist\}$', spec, re.M).group(1)
        self.assertEqual(version, '1')  # matches PACKAGE_VERSION, SMU_VER and the README tarball
        self.assertGreaterEqual(int(release), 2)
        newest = spec[spec.index('%changelog'):].split('\n')[1]
        self.assertTrue(newest.endswith(f' - {version}-{release}'), newest)

    def test_ui_dependency_warnings_distinguish_pyside6_and_qtsvg(self):
        text = (REPO / 'install.sh').read_text()
        warnings = re.search(
            r'if ! python3 -I -c "import PySide6" 2>/dev/null; then\n(?P<pyside6>.*?)'
            r'elif ! python3 -I -c "import PySide6\.QtSvg" 2>/dev/null; then\n(?P<qtsvg>.*?)fi\n',
            text, re.S)
        self.assertIsNotNone(warnings, 'PySide6 and QtSvg need separate dependency checks')
        self.assertIn('Warning: the UI needs PySide6', warnings.group('pyside6'))
        self.assertIn('pkg_hint pyside6 python3-pyside6', warnings.group('pyside6'))
        self.assertIn('Warning: the UI needs QtSvg', warnings.group('qtsvg'))
        self.assertIn('pkg_hint qt6-svg qt6-qtsvg', warnings.group('qtsvg'))

    def test_legacy_packager_environment_is_ignored(self):
        result = self.run_install(BOREAS_GPU_ENGINE='none', BOREAS_GPU_ENGINE_URL='https://invalid.invalid/x')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('Downloading', result.stdout)
        self.assertFalse((self.stage / 'usr/lib/boreas/boreas-gpu-engine').exists())
        self.assertTrue((self.stage / 'usr/bin/boreasd').exists())

    def test_setup_command_is_installed(self):
        self.install()
        setup = self.stage / 'usr/bin/boreas-setup'
        self.assertTrue(os.access(setup, os.X_OK))
        self.assertEqual(setup.read_bytes(), (REPO / 'data/boreas-setup').read_bytes())

    def test_update_helper_is_installed_next_to_the_code(self):
        # update.HELPER is where pkexec starts it; it imports the code from the folder it sits in
        self.install()
        helper = self.stage / 'usr/lib/boreas/boreas-update'
        self.assertEqual(helper.read_bytes(), (REPO / 'data/boreas-update').read_bytes())
        self.assertEqual(oct(helper.stat().st_mode & 0o777), oct(0o755))
        self.assertTrue((helper.parent / 'boreas/update.py').exists())

    def test_packaged_mark_only_when_asked(self):
        mark = self.stage / 'usr/lib/boreas/packaged'
        self.install()
        self.assertFalse(mark.exists())
        self.install(BOREAS_PACKAGED='aur')
        self.assertEqual(mark.read_text(), 'aur\n')
        self.install()                      # a later package build without the mark takes it off
        self.assertFalse(mark.exists())

    def test_plain_install_refuses_a_packaged_copy(self):
        # sudo ./install.sh over an AUR install would take files pacman owns and clear the mark,
        # after which the in-app update writes over the package too
        self.install(BOREAS_PACKAGED='aur')
        mark = self.stage / 'usr/lib/boreas/packaged'
        before = {p: p.stat().st_mtime_ns for p in self.stage.rglob('*')}
        result = subprocess.run(['sh', str(REPO / 'install.sh')], env=self.env(),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('package (aur)', result.stderr)
        self.assertEqual(mark.read_text(), 'aur\n')
        self.assertEqual({p: p.stat().st_mtime_ns for p in self.stage.rglob('*')}, before)


class PackageSmuChoiceTests(unittest.TestCase):
    """One `pacman -S boreas` brings the module; the package switches it on where install.sh would."""

    PACKAGES = ('boreas', 'boreas-git')

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / 'proc').mkdir()
        self.settings = self.root / 'etc/boreas'
        self.on = self.settings / 'smu'
        self.off = self.settings / 'smu-off'
        self.modules_load = self.root / 'etc/modules-load.d/boreas-smu.conf'

    def cpu(self, vendor='AuthenticAMD', family=0x19, model=0x61):
        (self.root / 'proc/cpuinfo').write_text(
            f'vendor_id : {vendor}\ncpu family : {family}\nmodel : {model}\n')

    def depends(self, package):
        text = (REPO / f'packaging/aur/{package}/PKGBUILD').read_text()
        return shlex.split(re.search(r'^depends=\((.*?)\)', text, re.M | re.S).group(1))

    def run_choice(self, package, hook='post_install', **extra):
        """The package's own hook, with its absolute paths moved under the fake root."""
        script = (REPO / f'packaging/aur/{package}/boreas.install').read_text()
        # post_remove deletes /usr/lib/boreas/boreas: the hooks get a link to the sources under
        # the fake root, never the repository itself
        lib = self.root / 'usr/lib/boreas'
        lib.mkdir(parents=True, exist_ok=True)
        if not (lib / 'boreas').is_symlink():
            (lib / 'boreas').symlink_to(REPO / 'boreas')
        # systemctl and boreas-setup must not reach the host from the hooks
        stub = self.root / 'bin'
        stub.mkdir(exist_ok=True)
        self.setup_log = self.root / 'setup.log'
        (stub / 'systemctl').write_text('#!/bin/sh\nexit 0\n')
        (stub / 'boreas-setup').write_text(
            f'#!/bin/sh\necho "$*" >> {shlex.quote(str(self.setup_log))}\nexit ${{SETUP_EXIT:-0}}\n')
        for name in ('systemctl', 'boreas-setup'):
            (stub / name).chmod(0o755)
        for real, fake in (('/usr/lib/boreas', str(lib)), ('/usr/bin/python3', sys.executable),
                           ('/usr/bin/boreas-setup', str(stub / 'boreas-setup')),
                           ('/etc/', f'{self.root}/etc/')):
            self.assertIn(real, script)
            script = script.replace(real, fake)
        env = {'PATH': f"{stub}:{os.environ['PATH']}", 'BOREAS_SYSFS_ROOT': str(self.root), **extra}
        return subprocess.run(['sh', '-c', f'{script}\n{hook}'], env=env, capture_output=True, text=True)

    def test_packages_depend_on_the_module_without_a_cycle(self):
        for package in self.PACKAGES:
            with self.subTest(package=package):
                # a versioned dependency: pacman updates the module together with a Boreas that needs it
                self.assertIn('boreas-smu-dkms>=0.1.18', self.depends(package))
        self.assertEqual(self.depends('boreas-smu-dkms'), ['dkms'])

    def test_module_package_ships_no_choice_of_its_own(self):
        text = (REPO / 'packaging/aur/boreas-smu-dkms/PKGBUILD').read_text()
        package = text.split('package() {', 1)[1]
        self.assertNotIn('"$pkgdir/usr/lib/modules-load.d', package)
        self.assertNotIn('"$pkgdir/etc/boreas', package)

    def test_known_ryzen_family_loads_the_module_at_boot(self):
        for package in self.PACKAGES:
            for hook in ('post_install', 'post_upgrade'):
                with self.subTest(package=package, hook=hook):
                    shutil.rmtree(self.root / 'etc', ignore_errors=True)
                    self.cpu()
                    result = self.run_choice(package, hook)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(self.on.read_text(), ryzen.CHOICE_DEFAULT)
                    self.assertEqual(self.modules_load.read_text(), 'boreas_smu\n')

    def test_other_cpus_never_ask_for_the_module(self):
        for vendor, family, model in (('GenuineIntel', 6, 183), ('AuthenticAMD', 0x19, 0x21)):
            with self.subTest(vendor=vendor, model=model):
                shutil.rmtree(self.root / 'etc', ignore_errors=True)
                self.cpu(vendor, family, model)
                result = self.run_choice('boreas')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse(self.on.exists())
                self.assertFalse(self.modules_load.exists())

    def test_saved_choice_wins_over_the_default(self):
        self.cpu()
        self.settings.mkdir(parents=True)
        self.off.write_text(ryzen.CHOICE_USER)
        self.modules_load.parent.mkdir(parents=True)
        self.modules_load.write_text('boreas_smu\n')  # left by an earlier install
        result = self.run_choice('boreas', 'post_upgrade')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.on.exists())
        self.assertFalse(self.modules_load.exists())

        self.off.unlink()
        self.on.write_text(ryzen.CHOICE_USER)
        self.cpu('GenuineIntel', 6, 183)  # an explicit "on" is kept, as install.sh keeps it
        self.run_choice('boreas', 'post_upgrade')
        self.assertEqual(self.on.read_text(), ryzen.CHOICE_USER)
        self.assertEqual(self.modules_load.read_text(), 'boreas_smu\n')

    def test_install_and_upgrade_leave_the_hand_over_to_the_user(self):
        for package in self.PACKAGES:
            for hook in ('post_install', 'post_upgrade'):
                with self.subTest(package=package, hook=hook):
                    self.cpu()
                    result = self.run_choice(package, hook)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    # no service is masked or started by the package: the window's Enable
                    # button or `boreas-setup enable` does that, when the user asks
                    self.assertFalse(self.setup_log.exists())
        self.assertIn('sudo boreas-setup enable', self.run_choice('boreas').stdout)

    def test_module_is_loaded_after_dkms_built_it_only_where_switched_on(self):
        text = (REPO / 'packaging/aur/boreas-smu-dkms/PKGBUILD').read_text()
        hook = re.search(r'/usr/share/libalpm/hooks/(\d+)-boreas-smu\.hook" <<\'HOOK\'\n(.*?)\nHOOK\n',
                         text, re.S)
        self.assertIsNotNone(hook)
        self.assertGreater(int(hook.group(1)), 70)  # 70-dkms-install.hook builds the module
        body = hook.group(2)
        self.assertIn('When = PostTransaction', body)
        self.assertIn('Target = usr/src/boreas-smu-*/dkms.conf', body)
        command = re.search(r"^Exec = /bin/sh -c '(.*)'$", body, re.M).group(1)
        calls = self.root / 'calls.log'
        stub = self.root / 'bin'
        stub.mkdir()
        for name in ('modprobe', 'systemctl'):
            (stub / name).write_text(f'#!/bin/sh\necho "{name} $*" >> {shlex.quote(str(calls))}\n')
            (stub / name).chmod(0o755)
        command = command.replace('/etc/', f'{self.root}/etc/').replace('/dev/', f'{self.root}/dev/')
        env = {'PATH': f"{stub}:{os.environ['PATH']}"}

        def run():
            calls.unlink(missing_ok=True)
            result = subprocess.run(['sh', '-c', command], env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            return calls.read_text() if calls.exists() else ''

        self.assertEqual(run(), '')  # another CPU: boreas wrote no boot entry
        self.modules_load.parent.mkdir(parents=True)
        self.modules_load.write_text('boreas_smu\n')
        self.assertEqual(run(), 'modprobe -q boreas_smu\nsystemctl try-restart boreasd.service\n')
        (self.root / 'dev').mkdir()
        (self.root / 'dev/boreas-smu').touch()  # already loaded: boreasd is left running
        self.assertEqual(run(), '')

    def test_module_package_unloads_a_module_whose_file_is_already_gone(self):
        script = (REPO / 'packaging/aur/boreas-smu-dkms/boreas-smu-dkms.install').read_text()
        post_remove = script.split('post_remove() {', 1)[1].split('\n}', 1)[0]
        commands = [line.strip() for line in post_remove.splitlines() if not line.strip().startswith('#')]
        self.assertIn('rmmod boreas_smu 2>/dev/null || true', commands)
        self.assertFalse([c for c in commands if c.startswith('modprobe -r')])

    def test_removal_takes_the_boot_entry_and_keeps_the_choice(self):
        self.cpu()
        self.run_choice('boreas')
        result = self.run_choice('boreas', 'post_remove')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.modules_load.exists())
        self.assertTrue(self.on.is_file())
        self.assertFalse((self.root / 'usr/lib/boreas').exists())
        self.assertTrue((REPO / 'boreas/ryzen.py').is_file())


class InstallConfigTests(unittest.TestCase):
    def test_language_config_is_readable_under_restrictive_umask(self):
        text = (REPO / 'install.sh').read_text()
        language = text.split('CONF=/etc/xdg/boreas/boreas.conf\n', 1)[1].split('# UI dependencies', 1)[0]
        # Run only the language section, with both system paths redirected into a temporary root.
        language = 'CONF="$TEST_CONF"\n' + language.replace(
            'install -d /etc/xdg/boreas', 'install -d "$(dirname "$CONF")"')
        for existing in (False, True):
            with self.subTest(existing=existing), tempfile.TemporaryDirectory() as d:
                conf = Path(d) / 'xdg/boreas/boreas.conf'
                if existing:
                    conf.parent.mkdir(parents=True)
                    conf.write_text('[General]\nlanguage=en\n')
                    conf.chmod(0o600)
                env = dict(os.environ, TEST_CONF=str(conf), BOREAS_LANG='tr', SRC=str(REPO))
                result = subprocess.run(['sh', '-c', 'set -e\numask 077\n' + language], env=env,
                                        input='', capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(conf.read_text(), '[General]\nlanguage=tr\n')
                self.assertEqual(oct(conf.stat().st_mode & 0o777), '0o644')


class UninstallTests(unittest.TestCase):
    def test_packaged_copy_is_refused_before_services_or_files_change(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            commands = root / 'bin'
            commands.mkdir()
            log = root / 'calls'
            for name, body in (
                    ('id', 'echo 0\n'),
                    ('systemctl', 'echo "systemctl $*" >> "$CALL_LOG"\n'),
                    ('rm', 'echo "rm $*" >> "$CALL_LOG"\n')):
                command = commands / name
                command.write_text('#!/bin/sh\n' + body)
                command.chmod(0o755)
            mark = root / 'packaged'
            mark.write_text('aur\n')
            env = dict(os.environ, PATH=f"{commands}:{os.environ['PATH']}",
                       CALL_LOG=str(log), BOREAS_PACKAGED_MARK=str(mark),
                       BOREAS_MASKED_UNITS=str(root / 'masked-units'))
            result = subprocess.run(['sh', str(REPO / 'uninstall.sh')], env=env,
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn('package manager', result.stderr)
            self.assertIn('pacman -R', result.stderr)
            self.assertFalse(log.exists(), log.read_text() if log.exists() else '')
            self.assertEqual(mark.read_text(), 'aur\n')


UPDATE_FROM_OLD = 'update'   # a step: install.sh over a 0.1.6 copy (adopt, then enable --keep-off)


class SetupTests(unittest.TestCase):
    """boreas-setup against a fake systemctl: what is masked is recorded and only that comes back."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.bin = root / 'bin'
        self.bin.mkdir()
        self.state = root / 'state'         # one file per unit: its is-enabled answer
        self.state.mkdir()
        self.log = root / 'calls'
        self.installed = root / 'usr/bin/boreas-setup'   # the copy already installed, if any
        self.masked = root / 'etc/masked-units'
        self.off = self.masked.parent / 'switched-off'
        self.fake('systemctl', f'''#!/bin/sh
echo "$*" >> "{self.log}"
case "$1" in
    is-enabled) [ -f "{self.state}/$2" ] || exit 1
                cat "{self.state}/$2"
                case "$(cat "{self.state}/$2")" in enabled|static) exit 0 ;; *) exit 1 ;; esac ;;
    list-unit-files) [ -f "{self.state}/$3" ] && echo "$3 x" ;;
    mask) [ ! -f "{self.state}/fail-mask-$3" ] || exit 1
          echo masked > "{self.state}/$3"
          [ ! -f "{self.state}/fail-stop-$3" ] || exit 1 ;;
    unmask) echo static > "{self.state}/$2" ;;
    enable) shift; for unit do echo enabled > "{self.state}/$unit"; done ;;
    disable) echo disabled > "{self.state}/$3" ;;
esac
exit 0
''')
        self.fake('id', '#!/bin/sh\n[ "$1" = -u ] && echo 0 || echo "wheel users"\n')
        self.fake('getent', '#!/bin/sh\necho wheel:x:998:\n')

    def fake(self, name, text):
        path = self.bin / name
        path.write_text(text)
        path.chmod(0o755)

    def unit(self, name, state):
        (self.state / name).write_text(state + '\n')

    def run_setup(self, *args, path=None):
        env = dict(os.environ, PATH=path or f"{self.bin}:{os.environ['PATH']}",
                   BOREAS_MASKED_UNITS=str(self.masked), BOREAS_INSTALLED_SETUP=str(self.installed))
        env.pop('SUDO_USER', None)
        return subprocess.run(['sh', str(REPO / 'data/boreas-setup'), *args], env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def update(self, previous='0.1.6'):
        """What install.sh runs over an installed copy: adopt before its files are replaced,
        enable --keep-off at the end."""
        r = self.run_setup('adopt', f'--previous={previous}')
        self.assertEqual(r.returncode, 0, r.stderr)
        return self.run_setup('enable', '--keep-off')

    def step(self, args):
        return self.update() if args == UPDATE_FROM_OLD else self.run_setup(*args)

    def test_enable_masks_what_is_there_and_records_how_it_was(self):
        self.unit('asusd.service', 'static')
        self.unit('supergfxd.service', 'enabled')
        self.unit('power-profiles-daemon.service', 'masked')      # the user's own mask
        r = self.run_setup('enable')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.masked.read_text().splitlines(),
                         ['asusd.service static', 'supergfxd.service enabled'])
        calls = self.calls()
        self.assertIn('mask --now asusd.service', calls)
        self.assertNotIn('mask --now power-profiles-daemon.service', calls)
        self.assertNotIn('mask --now asus-shutdown.service', calls)   # not installed here
        self.assertEqual(calls[-2:], ['enable boreasd.service', 'restart boreasd.service'])
        self.run_setup('enable')                                   # again: nothing is recorded twice
        self.assertEqual(len(self.masked.read_text().splitlines()), 2)

    def test_keep_off_leaves_a_switched_off_boreas_off(self):
        self.unit('asusd.service', 'static')
        self.unit('supergfxd.service', 'enabled')
        r = self.run_setup('enable')
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_setup('disable')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.log.unlink()
        r = self.run_setup('enable', '--keep-off')
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.calls()
        self.assertEqual([call for call in calls if call.startswith('mask ')], [])
        self.assertNotIn('enable boreasd.service', calls)
        self.assertNotIn('restart boreasd.service', calls)
        self.assertEqual(calls, ['daemon-reload', 'try-restart boreasd.service'])  # a no-op for a stopped unit
        self.assertEqual(r.stdout, 'Boreas is switched off (boreas-setup disable): files updated, '
                                  'services left as they are. Turn it on with: sudo boreas-setup enable\n')
        self.assertEqual(self.masked.read_text(), '')  # emptied: this install keeps a record
        self.assertTrue(self.off.exists())
        self.log.unlink()
        r = self.run_setup('enable')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('mask --now asusd.service', self.calls())
        self.assertIn('mask --now supergfxd.service', self.calls())
        self.assertIn('enable boreasd.service', self.calls())
        self.assertIn('restart boreasd.service', self.calls())
        self.assertFalse(self.off.exists())

    def test_keep_off_enables_a_fresh_install(self):
        self.assertFalse(self.masked.exists())
        self.unit('boreasd.service', 'disabled')
        r = self.run_setup('enable', '--keep-off')
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.calls()
        self.assertIn('enable boreasd.service', calls)
        self.assertIn('restart boreasd.service', calls)

    def test_keep_off_starts_again_what_install_stopped(self):
        # disable, then systemctl enable --now by hand: install.sh stops boreasd before it swaps
        # the SMU module, and try-restart would leave it stopped
        self.unit('asusd.service', 'static')
        self.assertEqual(self.run_setup('enable').returncode, 0)
        self.assertEqual(self.run_setup('disable').returncode, 0)
        self.log.unlink()
        r = self.run_setup('enable', '--keep-off', '--was-running')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.calls(), ['daemon-reload', 'restart boreasd.service'])
        self.assertTrue(self.off.exists())          # still switched off: nothing masked or enabled

    def test_install_keeps_a_switched_off_boreas_off(self):
        lines = (REPO / 'install.sh').read_text().splitlines()
        self.assertIn('/usr/bin/boreas-setup enable --keep-off $was_running', lines)
        # the running state is read before the early stop, and only that stop exists
        check = lines.index('if systemctl is-active --quiet boreasd.service 2>/dev/null; then')
        stops = [i for i, line in enumerate(lines) if 'systemctl stop boreasd' in line]
        self.assertEqual(len(stops), 1)
        self.assertLess(check, stops[0])

    def old_install(self, boreasd='enabled', masked=('asusd.service', 'supergfxd.service',
                                                     'power-profiles-daemon.service')):
        """An install that masked without leaving a record: 0.1.6 or older, or 0.1.6 updated to
        0.1.7 (0.1.7 records only what it masks itself). install.sh hands boreas-setup the
        version it replaces (self.update())."""
        self.unit('boreasd.service', boreasd)
        for unit in masked:
            self.unit(unit, 'masked')
        return masked

    def test_old_install_update_preserves_legacy_unmasking(self):
        units = self.old_install()
        self.assertFalse(self.masked.exists())
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stderr)
        # the masks of the old install are taken over into the record, as the legacy rule had it
        self.assertEqual(self.masked.read_text().splitlines(),
                         ['asusd.service static', 'supergfxd.service enabled',
                          'power-profiles-daemon.service static'])
        self.log.unlink()
        r = self.run_setup('disable', '--legacy')
        self.assertEqual(r.returncode, 0, r.stderr)
        for unit in units:
            self.assertIn(f'unmask {unit}', self.calls())
            self.assertNotEqual((self.state / unit).read_text().strip(), 'masked')
        self.assertIn('enable supergfxd.service', self.calls())
        self.assertEqual((self.state / 'supergfxd.service').read_text().strip(), 'enabled')
        self.assertFalse(self.off.exists())

    def test_plain_disable_on_an_old_install_gives_its_masks_back(self):
        # an install made by 0.1.6 or older kept no record; disable must not leave the masks
        # behind a switched-off mark that also stops uninstall.sh from undoing them
        units = self.old_install()
        self.assertEqual(self.update().returncode, 0)
        self.log.unlink()
        r = self.run_setup('disable')
        self.assertEqual(r.returncode, 0, r.stderr)
        for unit in units:
            self.assertIn(f'unmask {unit}', self.calls())
        self.assertIn('enable supergfxd.service', self.calls())
        self.assertTrue(self.off.exists())
        self.log.unlink()
        self.assertEqual(self.run_setup('disable', '--legacy').returncode, 0)
        self.assertFalse([c for c in self.calls() if c.startswith('unmask')])   # nothing masked is left

    def test_old_install_with_boreasd_disabled_by_hand_is_undone(self):
        # 0.1.6, then `systemctl disable --now boreasd`: an update, a disable or uninstall.sh
        # must still give the old masks back
        for steps in ((UPDATE_FROM_OLD, ('disable', '--legacy')),
                      (UPDATE_FROM_OLD, ('disable',), ('disable', '--legacy'))):
            with self.subTest(steps=steps):
                self.setUp()
                units = self.old_install(boreasd='disabled')
                for args in steps:
                    r = self.step(args)
                    self.assertEqual(r.returncode, 0, r.stderr)
                for unit in units:
                    self.assertNotEqual((self.state / unit).read_text().strip(), 'masked', unit)
                self.assertEqual((self.state / 'supergfxd.service').read_text().strip(), 'enabled')

    def test_old_install_with_one_unit_given_back_for_a_while_is_undone(self):
        # docs/install.md: unmask power-profiles-daemon to use it for a while; then an update
        units = self.old_install(masked=('asusd.service', 'supergfxd.service'))
        self.unit('power-profiles-daemon.service', 'static')
        for args in (UPDATE_FROM_OLD, ('disable', '--legacy')):
            r = self.step(args)
            self.assertEqual(r.returncode, 0, r.stderr)
        for unit in units + ('power-profiles-daemon.service',):
            self.assertNotEqual((self.state / unit).read_text().strip(), 'masked', unit)

    def test_package_disable_leaves_the_users_own_units(self):
        # a package install switched on by hand (systemctl enable --now boreasd), never through
        # boreas-setup: nothing is Boreas's to give back
        self.unit('boreasd.service', 'enabled')
        self.unit('power-profiles-daemon.service', 'masked')
        self.unit('supergfxd.service', 'disabled')
        r = self.run_setup('disable')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn('unmask power-profiles-daemon.service', self.calls())
        self.assertNotIn('enable supergfxd.service', self.calls())
        self.log.unlink()
        r = self.run_setup('enable')        # the window's Enable button later
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn('power-profiles-daemon.service masked', self.masked.read_text())
        self.assertNotIn('power-profiles-daemon', self.masked.read_text())

    def test_a_mask_that_fails_to_stop_the_unit_is_still_recorded(self):
        self.unit('asusd.service', 'static')
        self.unit('supergfxd.service', 'enabled')
        (self.state / 'fail-stop-supergfxd.service').touch()   # masked, but stopping it failed
        r = self.run_setup('enable')
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('supergfxd.service enabled', self.masked.read_text().splitlines())
        self.assertEqual(self.run_setup('disable', '--legacy').returncode, 0)
        self.assertEqual((self.state / 'supergfxd.service').read_text().strip(), 'enabled')

    def test_only_a_released_version_is_taken_to_have_masked_without_a_record(self):
        # 0.1.7 too: a copy updated from 0.1.6 to 0.1.7 still has no record of 0.1.6's masks
        for previous, adopted in (('0.1.7', True), ('0.1.6', True), ('0.1.3', True),
                                  ('0.1.8', False), ('0.2.0', False), ('', False)):
            with self.subTest(previous=previous):
                self.setUp()
                self.unit('asusd.service', 'masked')
                r = self.run_setup('adopt', f'--previous={previous}')
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(self.masked.exists(), adopted)
                if adopted:
                    self.assertEqual(self.masked.read_text(), 'asusd.service static\n')

    def test_an_update_from_0_1_6_through_0_1_7_is_undone(self):
        units = self.old_install()
        self.assertEqual(self.update('0.1.7').returncode, 0)
        self.assertEqual(self.run_setup('disable', '--legacy').returncode, 0)
        for unit in units:
            self.assertNotEqual((self.state / unit).read_text().strip(), 'masked', unit)

    def test_adopt_keeps_a_record_that_is_there(self):
        # an install that was stopped after adopt (Ctrl-C at the language question) is run
        # again: it now reads its own version, and the record from the first run stays
        units = self.old_install()
        self.run_setup('adopt', '--previous=0.1.6')
        r = self.run_setup('adopt', '--previous=0.1.8')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.masked.read_text().splitlines()), len(units))
        self.assertEqual(self.run_setup('enable', '--keep-off').returncode, 0)
        self.assertEqual(self.run_setup('disable', '--legacy').returncode, 0)
        for unit in units:
            self.assertNotEqual((self.state / unit).read_text().strip(), 'masked', unit)

    def test_adopt_completes_a_partial_record_left_by_0_1_7(self):
        # 0.1.7 recorded only what it masked itself: a copy updated 0.1.6 --> 0.1.7 lists
        # power-profiles-daemon while 0.1.6's asusd and supergfxd masks are in no record
        units = self.old_install()
        self.masked.parent.mkdir(parents=True)
        self.masked.write_text('power-profiles-daemon.service static\n')
        r = self.run_setup('adopt', '--previous=0.1.7')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sorted(self.masked.read_text().splitlines()),
                         ['asusd.service static', 'power-profiles-daemon.service static',
                          'supergfxd.service enabled'])
        self.assertEqual(self.run_setup('disable', '--legacy').returncode, 0)
        for unit in units:
            self.assertNotEqual((self.state / unit).read_text().strip(), 'masked', unit)
        self.assertEqual((self.state / 'supergfxd.service').read_text().strip(), 'enabled')

    def test_adopt_leaves_a_record_kept_by_an_installed_boreas_setup(self):
        # a copy with boreas-setup keeps a full record of its own: masks it does not list are the user's
        self.old_install()
        self.masked.parent.mkdir(parents=True)
        self.masked.write_text('power-profiles-daemon.service static\n')
        self.installed.parent.mkdir(parents=True)
        self.installed.write_text('#!/bin/sh\n')
        r = self.run_setup('adopt', '--previous=0.1.7')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.masked.read_text(), 'power-profiles-daemon.service static\n')

    def test_adopt_without_masks_found_leaves_no_record(self):
        # systemctl answering nothing for a moment must not leave an empty record behind that
        # stops the next run from taking the old masks over
        self.assertEqual(self.run_setup('adopt', '--previous=0.1.6').returncode, 0)
        self.assertFalse(self.masked.exists())
        units = self.old_install()
        self.assertEqual(self.run_setup('adopt', '--previous=0.1.6').returncode, 0)
        self.assertEqual(len(self.masked.read_text().splitlines()), len(units))

    def test_removal_leaves_no_record_behind(self):
        # uninstall.sh / pacman -R: a later install of an old version, updated again, starts
        # from no record, so its masks are taken over as on any old copy
        self.unit('asusd.service', 'static')
        for removal in ('--legacy', '--removing'):
            with self.subTest(removal=removal):
                self.assertEqual(self.run_setup('enable').returncode, 0)
                self.assertEqual(self.run_setup('disable', removal).returncode, 0)
                self.assertFalse(self.masked.exists())
                self.assertFalse(self.off.exists())

    def test_uninstall_without_a_record_ignores_a_stray_marker(self):
        # disable, then an uninstall.sh that knows no marker removed the record, then 0.1.6
        # masked again: the legacy rule still applies at uninstall
        units = self.old_install()
        self.off.parent.mkdir(parents=True, exist_ok=True)
        self.off.touch()
        self.assertEqual(self.run_setup('disable', '--legacy').returncode, 0)
        for unit in units:
            self.assertNotEqual((self.state / unit).read_text().strip(), 'masked', unit)

    def test_a_copy_that_already_has_boreas_setup_is_not_adopted(self):
        # 0.1.6 and 0.1.7 shipped no boreas-setup. A copy that has it kept its own record (a
        # source copy of main still says 0.1.7, and a run stopped at the language question has
        # already put the new one in place): its missing record means nothing was Boreas's
        self.unit('power-profiles-daemon.service', 'masked')
        self.installed.parent.mkdir(parents=True)
        self.installed.write_text('#!/bin/sh\n')
        self.assertEqual(self.run_setup('adopt', '--previous=0.1.7').returncode, 0)
        self.assertFalse(self.masked.exists())

    def test_adopt_stops_the_install_when_systemctl_does_not_answer(self):
        # an empty answer would leave the old masks unrecorded while install.sh replaces the
        # version that tells they are Boreas's
        self.old_install()
        broken = Path(self.tmp.name) / 'broken'
        broken.mkdir()
        (broken / 'systemctl').write_text('#!/bin/sh\nexit 1\n')
        (broken / 'systemctl').chmod(0o755)
        r = self.run_setup('adopt', '--previous=0.1.6', path=f"{broken}:{self.bin}:{os.environ['PATH']}")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('systemctl', r.stderr)
        self.assertFalse(self.masked.exists())

    def test_plain_disable_without_a_record_keeps_boreas_off(self):
        # a package switched on by hand, or never enabled: disable on purpose, so the window
        # stops offering it and an update keeps it off
        self.unit('boreasd.service', 'enabled')
        self.assertEqual(self.run_setup('disable').returncode, 0)
        self.assertEqual(self.masked.read_text(), '')
        self.assertTrue(self.off.exists())
        self.log.unlink()
        self.assertEqual(self.run_setup('enable', '--keep-off').returncode, 0)
        self.assertNotIn('enable boreasd.service', self.calls())

    def test_a_mask_that_fails_is_not_recorded(self):
        self.unit('asusd.service', 'static')
        self.unit('supergfxd.service', 'enabled')
        (self.state / 'fail-mask-supergfxd.service').touch()   # mask refused, nothing changed
        self.assertNotEqual(self.run_setup('enable').returncode, 0)
        self.assertEqual(self.masked.read_text().splitlines(), ['asusd.service static'])

    def test_a_fresh_install_keeps_the_users_masks(self):
        self.unit('asusd.service', 'static')
        self.unit('power-profiles-daemon.service', 'masked')
        self.assertEqual(self.run_setup('adopt', '--previous=').returncode, 0)
        self.assertEqual(self.run_setup('enable', '--keep-off').returncode, 0)
        self.assertNotIn('power-profiles-daemon', self.masked.read_text())
        self.assertEqual(self.run_setup('disable', '--legacy').returncode, 0)
        self.assertNotIn('unmask power-profiles-daemon.service', self.calls())

    def test_a_marker_left_without_a_record_does_not_keep_a_fresh_install_off(self):
        # disable, then an uninstall.sh of 0.1.7 (which knows no marker) removed the record
        self.unit('asusd.service', 'static')
        self.off.parent.mkdir(parents=True)
        self.off.touch()
        r = self.run_setup('enable', '--keep-off')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('enable boreasd.service', self.calls())
        self.assertFalse(self.off.exists())

    def test_unknown_options_are_refused(self):
        for args in (('enable', '--bogus'), ('disable', '--bogus'), ('enable', '--previous=0.1.6'),
                     ('adopt',), ('adopt', '--bogus')):
            with self.subTest(args=args):
                r = self.run_setup(*args)
                self.assertEqual(r.returncode, 2)
                self.assertEqual(self.calls(), [])

    def test_adopt_is_skipped_only_for_a_staged_destdir(self):
        # --files-only without DESTDIR (tools/install-reviewed.sh) replaces the live copy too,
        # so the old version's masks must still be taken over before its files go
        text = (REPO / 'install.sh').read_text()
        self.assertIn('D="${DESTDIR:-}"\n', text)
        before = text[:text.index('    sh "$SRC/data/boreas-setup" adopt --previous="$previous"\n')]
        guard, comment = before.splitlines()[-1], before.splitlines()[-2]
        self.assertEqual(guard, 'if [ -z "$D" ]; then')   # DESTDIR only, not --files-only
        self.assertTrue(comment.startswith('#') and '--files-only' in comment, comment)

    def test_install_hands_over_the_version_it_replaces(self):
        text = (REPO / 'install.sh').read_text()
        adopt = text.index('sh "$SRC/data/boreas-setup" adopt --previous="$previous"')
        self.assertLess(text.index('/usr/lib/boreas/boreas/__init__.py'), adopt)
        self.assertLess(adopt, text.index('rm -rf "$D/usr/lib/boreas/boreas"'))   # before it is replaced
        self.assertIn('/usr/bin/boreas-setup enable --keep-off $was_running\n', text)

    def test_keep_off_restarts_a_boreasd_the_user_turned_back_on(self):
        # switched off with boreas-setup disable, then `systemctl enable --now boreasd` by hand:
        # an update must not leave the old daemon running next to the new files
        self.unit('asusd.service', 'static')
        for args in (('enable',), ('disable',)):
            self.assertEqual(self.run_setup(*args).returncode, 0)
        self.unit('boreasd.service', 'enabled')
        self.log.unlink()
        r = self.run_setup('enable', '--keep-off')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('try-restart boreasd.service', self.calls())
        self.assertNotIn('mask --now asusd.service', self.calls())

    def test_reinstall_after_legacy_removal_enables_boreas(self):
        self.unit('asusd.service', 'static')
        self.unit('supergfxd.service', 'enabled')
        for args in (('enable',), ('disable', '--legacy')):
            r = self.run_setup(*args)
            self.assertEqual(r.returncode, 0, r.stderr)
        self.log.unlink()
        r = self.run_setup('enable', '--keep-off')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('enable boreasd.service', self.calls())
        self.assertIn('restart boreasd.service', self.calls())
        self.assertIn('mask --now asusd.service', self.calls())
        self.assertIn('mask --now supergfxd.service', self.calls())
        self.assertEqual((self.state / 'boreasd.service').read_text().strip(), 'enabled')
        self.assertFalse(self.off.exists())

    def test_keep_off_retries_a_failed_first_enable(self):
        self.unit('boreasd.service', 'disabled')
        self.unit('asusd.service', 'static')
        self.unit('supergfxd.service', 'enabled')
        failure = self.state / 'fail-mask-supergfxd.service'
        failure.touch()
        r = self.run_setup('enable')
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertEqual((self.state / 'boreasd.service').read_text().strip(), 'disabled')
        self.assertIn('asusd.service static', self.masked.read_text().splitlines())
        self.assertFalse(self.off.exists())
        failure.unlink()
        self.log.unlink()
        r = self.run_setup('enable', '--keep-off')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('mask --now supergfxd.service', self.calls())
        self.assertIn('enable boreasd.service', self.calls())
        self.assertEqual((self.state / 'boreasd.service').read_text().strip(), 'enabled')

    def test_package_removal_clears_switched_off_marker(self):
        self.unit('asusd.service', 'static')
        self.unit('supergfxd.service', 'enabled')
        self.unit('power-profiles-daemon.service', 'masked')
        for args in (('enable',), ('disable',), ('disable', '--removing')):
            r = self.run_setup(*args)
            self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(self.off.exists())
        self.assertFalse(self.masked.exists())            # removed together with the package
        self.assertNotIn('unmask power-profiles-daemon.service', self.calls())
        self.log.unlink()
        r = self.run_setup('enable', '--keep-off')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('enable boreasd.service', self.calls())
        self.assertIn('restart boreasd.service', self.calls())
        self.assertIn('mask --now supergfxd.service', self.calls())
        self.assertFalse(self.off.exists())

    def test_package_hooks_reload_before_restart_and_remove_without_marking_off(self):
        for package in ('boreas', 'boreas-git'):
            with self.subTest(package=package):
                script = (REPO / f'packaging/aur/{package}/boreas.install').read_text()
                pre_remove = script.split('pre_remove() {', 1)[1].split('}', 1)[0]
                self.assertIn('/usr/bin/boreas-setup disable --removing || true', pre_remove)
                post_upgrade = script.split('post_upgrade() {', 1)[1].split('}', 1)[0]
                self.assertLess(post_upgrade.index('systemctl daemon-reload 2>/dev/null || true'),
                                post_upgrade.index('systemctl try-restart boreasd.service'))

    def test_disable_brings_back_only_what_enable_masked(self):
        self.unit('asusd.service', 'static')
        self.unit('supergfxd.service', 'enabled')
        self.unit('power-profiles-daemon.service', 'masked')
        self.run_setup('enable')
        self.log.unlink()
        r = self.run_setup('disable')
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.calls()
        self.assertEqual(calls[0], 'disable --now boreasd.service')
        self.assertIn('unmask asusd.service', calls)
        self.assertIn('unmask supergfxd.service', calls)
        self.assertNotIn('unmask power-profiles-daemon.service', calls)
        self.assertIn('enable supergfxd.service', calls)
        self.assertIn('start asusd.service supergfxd.service', calls)
        self.assertEqual(self.masked.read_text(), '')  # emptied: this install keeps a record

    def test_disable_without_a_record_touches_nothing_else(self):
        self.unit('asusd.service', 'masked')                       # masked by the user, Boreas never enabled
        r = self.run_setup('disable')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.calls(), ['disable --now boreasd.service', 'daemon-reload'])

    def test_legacy_disable_after_disable_leaves_the_users_masks(self):
        self.unit('power-profiles-daemon.service', 'masked')
        self.unit('asusd.service', 'static')
        self.unit('supergfxd.service', 'enabled')
        r = self.run_setup('enable')
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_setup('disable')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.log.unlink()
        r = self.run_setup('disable', '--legacy')
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.calls()
        self.assertNotIn('unmask power-profiles-daemon.service', calls)
        self.assertNotIn('enable supergfxd.service', calls)
        self.assertFalse(any(call.startswith('start ') and 'power-profiles-daemon.service' in call.split()
                             for call in calls))
        self.assertFalse(self.off.exists())

    def test_legacy_disable_keeps_units_the_user_masked_before_install(self):
        for unit in ('asusd.service', 'asus-shutdown.service', 'supergfxd.service',
                     'power-profiles-daemon.service'):
            self.unit(unit, 'masked')
        r = self.run_setup('enable')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.log.unlink()
        r = self.run_setup('disable', '--legacy')
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.calls()
        self.assertEqual([call for call in calls if call.startswith('unmask ')], [])
        self.assertNotIn('enable supergfxd.service', calls)

    def test_legacy_disable_takes_every_mask_as_ours(self):
        self.unit('asusd.service', 'masked')
        self.unit('supergfxd.service', 'masked')
        self.run_setup('disable', '--legacy')
        calls = self.calls()
        self.assertIn('unmask asusd.service', calls)
        self.assertIn('enable supergfxd.service', calls)

    def test_a_service_that_does_not_start_is_said_and_how_to_go_back(self):
        self.unit('asusd.service', 'static')
        text = (self.bin / 'systemctl').read_text().replace('exit 0', '[ "$1" = restart ] && exit 1\nexit 0')
        self.fake('systemctl', text)
        r = self.run_setup('enable')
        self.assertEqual(r.returncode, 1)
        self.assertIn('boreasd did not start', r.stderr)
        self.assertIn('boreas-setup disable', r.stderr)
        self.assertEqual(self.masked.read_text().splitlines(), ['asusd.service static'])   # disable can undo it
        self.fake('systemctl', text.replace('[ "$1" = restart ] && exit 1\n', ''))
        self.assertEqual(self.run_setup('disable').returncode, 0)
        self.assertIn('unmask asusd.service', self.calls())

    def test_needs_root_and_a_known_action(self):
        self.fake('id', '#!/bin/sh\necho 1000\n')
        r = self.run_setup('enable')
        self.assertEqual(r.returncode, 1)
        self.assertIn('sudo boreas-setup enable', r.stderr)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.run_setup().returncode, 2)
        self.assertEqual(self.run_setup('remove').returncode, 2)


class PackagedUpdateTests(unittest.TestCase):
    """A copy a package owns does not update itself."""

    def test_mark_switches_the_in_app_update_off(self):
        import sys
        sys.path.insert(0, str(REPO))
        from unittest.mock import patch
        from boreas import update
        with tempfile.TemporaryDirectory() as d:
            mark = Path(d) / 'packaged'
            with patch.object(update, 'PACKAGED_MARK', str(mark)):
                self.assertIsNone(update.packaged())
                mark.write_text('aur\n')
                self.assertEqual(update.packaged(), 'aur')
                with patch.object(update, 'download_source') as download:
                    with self.assertRaises(RuntimeError) as e:
                        update.run_update('9.9.9')
                    download.assert_not_called()
                self.assertIn('package manager', str(e.exception))
        self.assertEqual(Path(update.PACKAGED_MARK), REPO / 'packaged')   # next to the code, not in it


class ReleaseUpdateTests(unittest.TestCase):
    def test_published_release_is_accepted_without_helper_assets(self):
        from boreas import update
        release = {'tag_name': 'v9.0.0', 'draft': False, 'prerelease': False}
        for assets in ({}, {'assets': []}, {'assets': None},
                       {'assets': [{'name': 'unrelated-file'}]}):
            with self.subTest(assets=assets):
                self.assertEqual(update.parse_release(json.dumps({**release, **assets})), '9.0.0')

    def test_non_release_responses_are_rejected(self):
        from boreas import update
        for release in ({'tag_name': 'v9.0.0', 'draft': True},
                        {'tag_name': 'v9.0.0', 'prerelease': True},
                        {'tag_name': 'nightly'}, {'tag_name': 'v9/../x'},
                        {'tag_name': None}, {'message': 'API rate limit exceeded'}, [], '<html>'):
            with self.subTest(release=release):
                text = release if isinstance(release, str) else json.dumps(release)
                self.assertIsNone(update.parse_release(text))


class WindowSetupTests(unittest.TestCase):
    """boreas.setup: when the window offers to enable Boreas, and what pkexec's answer means."""

    def setUp(self):
        import sys
        sys.path.insert(0, str(REPO))
        from boreas import setup
        self.setup = setup
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.script = Path(self.tmp.name) / 'boreas-setup'
        self.script.write_text('#!/bin/sh\n')

    def run_result(self, code=0, out='', err=''):
        return subprocess.CompletedProcess([], code, out, err)

    def needed(self, state, script=True):
        from unittest.mock import patch
        path = str(self.script) if script else str(self.script) + '.missing'
        with patch.object(self.setup, 'SETUP', path), \
                patch.object(self.setup.subprocess, 'run', return_value=self.run_result(1, state + '\n')):
            return self.setup.needed()

    def test_not_offered_after_the_user_switched_boreas_off(self):
        from unittest.mock import patch
        off = Path(self.tmp.name) / 'switched-off'
        record = Path(self.tmp.name) / 'masked-units'
        with patch.object(self.setup, 'SWITCHED_OFF', str(off)), \
                patch.object(self.setup, 'MASKED', str(record)):
            self.assertTrue(self.needed('disabled'))
            off.touch()               # a mark alone (disable on a copy never enabled) counts for nothing
            self.assertTrue(self.needed('disabled'))
            record.touch()                                # sudo boreas-setup disable after an enable
            self.assertFalse(self.needed('disabled'))

    def test_offered_only_for_an_installed_service_that_was_never_switched_on(self):
        self.assertTrue(self.needed('disabled'))
        self.assertFalse(self.needed('enabled'))
        self.assertFalse(self.needed('masked'))          # switched off on purpose
        self.assertFalse(self.needed('not-found'))
        self.assertFalse(self.needed(''))
        self.assertFalse(self.needed('disabled', script=False))   # installed without boreas-setup

    def enable(self, **kw):
        from unittest.mock import patch
        with patch.object(self.setup.shutil, 'which', return_value='/usr/bin/pkexec'), \
                patch.object(self.setup.subprocess, 'run', return_value=self.run_result(**kw)) as run:
            try:
                return self.setup.enable(), run
            except Exception as e:  # noqa: BLE001 (the test looks at which one)
                return e, run

    def test_enable_runs_the_setup_command_through_pkexec(self):
        result, run = self.enable(out='masking: asusd.service\n')
        self.assertEqual(result, '')
        self.assertEqual(run.call_args.args[0], ['/usr/bin/pkexec', '/usr/bin/boreas-setup', 'enable'])

    def test_pkexec_answers(self):
        self.assertIsInstance(self.enable(code=126)[0], self.setup.SetupCancelled)
        self.assertIsInstance(self.enable(code=127)[0], self.setup.NoAuthorization)
        failed = self.enable(code=1, err='Failed to enable unit: boreasd.service not found\n')[0]
        self.assertIn('boreasd.service not found', str(failed))
        warned = self.enable(out="masking: asusd.service\nWarning: ali is not in the 'wheel' group.\n"
                                 "         sudo usermod -aG wheel ali, then log in again.\n")[0]
        self.assertTrue(warned.startswith('Warning: ali'))
        self.assertIn('usermod', warned)

    def test_no_pkexec_names_the_terminal_command(self):
        from unittest.mock import patch
        with patch.object(self.setup.shutil, 'which', return_value=None):
            with self.assertRaises(RuntimeError) as e:
                self.setup.enable()
        self.assertIn('sudo boreas-setup enable', str(e.exception))

