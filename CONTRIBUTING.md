# Contributing to Boreas

**English** · [Türkçe](CONTRIBUTING.tr.md)

Thanks for helping! Bug reports, support for new laptop models, translations and code are all welcome.

## Reporting a bug or a new model

Open an [issue](../../issues/new/choose) and include:

- laptop model (e.g. `ROG Strix G713PV`), distribution and kernel version (`uname -r`)
- the diagnostics text: Settings --> Appearance --> System information --> Diagnostics, or `boreasctl diagnostics` (read it before you post it)
- the output of `boreasctl status`
- service logs: `journalctl -u boreasd -b --no-pager | tail -n 100`
- for cardwire issues, its version and logs: `journalctl -u cardwired -b --no-pager | tail -n 100`

Boreas writes fan curves, CPU and GPU power limits, the CPU temperature limit and the GPU mode straight to the hardware.
If your model is not tested yet, say so in the issue before you change anything risky.

## Workflow

1. Fork the repository and clone your fork.
2. Create a branch from `main`: `feature/short-name`, `fix/short-name` or `i18n/language-code`.
3. Make your change and run the tests (below).
4. Open a pull request against `main`. Keep it to one topic.
   Say how you tested it: which laptop and which distribution.
   [Opening a pull request](#opening-a-pull-request) shows each step.

`main` is protected. Changes land through pull requests after the tests pass.

## Running from source

Boreas has two parts. The **window** (`boreas/gui/`) runs as your user. The **service** (`boreas/daemon.py`) runs as root
and is the only part that writes to the hardware. How you try a change depends on which part you changed.

You need Python 3.11 or newer and PySide6.

### 1. Get the code

```bash
git clone https://github.com/YOUR-NAME/boreas.git   # your fork
cd boreas
```

Run every command below in this folder.

### 2. Run the tests

```bash
python3 -m unittest discover -s tests
```

The tests use a folder with fake hardware files, so they never touch your laptop. They need no root and no ASUS laptop.
Without a display, for example over SSH, put `QT_QPA_PLATFORM=offscreen` in front of the command.

### 3. Try a change in the window

1. Install Boreas and turn it on, if you have not yet. The window needs the running service.
2. Press **Quit** in the open Boreas window. Closing it with X only hides it to the tray, and a second start would show
   that old window again.
3. Start the window from your folder:

   ```bash
   python3 -m boreas.gui.app
   ```

There is no live reload. After each change, press Quit and run the command again. The buttons and sliders are real: they
go to the installed service and change your laptop's settings.

### 4. Try a change in the service

Do this only after the tests pass, because the service writes to your hardware.

```bash
sudo ./install.sh                       # installs your folder in place of the installed copy
journalctl -u boreasd -b --no-pager | tail -n 100   # what the service logged
```

If you installed Boreas as a package, remove the package first (`sudo pacman -R boreas` on Arch and CachyOS).
`install.sh` stops with a message while the package is there. To go back, run `sudo ./uninstall.sh` and install the
package again.

The service uses only the standard library. Please keep it that way.

### GPU backends

The GPU backends are firmware, the default, cardwire, and the opt-in PCI backend for laptops without `dgpu_disable`.
eBPF GPU switching uses the official `cardwired` daemon over system D-Bus. Install cardwire separately.
Setup and hardware test limits are in [GPU backends](docs/gpu-engine.md).

## Opening a pull request

One pull request is one topic. If you have two ideas, open two branches and two pull requests.

Start from the current `main`, not from an old copy of your fork. You do not need to delete your fork:

```bash
git remote add upstream https://github.com/Yusuf-Yonturk/boreas.git   # only once
git fetch upstream
git switch -c feature/short-name --no-track upstream/main
```

Make your change, commit it, and look at what you are about to send:

```bash
git diff --stat upstream/main...HEAD
```

Only files that belong to your change should be in the list. Leave out editor and tool folders, notes about your fork
in the README, and changes you made only for your own setup. Then push the branch:

```bash
git push -u origin feature/short-name
```

GitHub now offers to open the pull request, and its text box already holds a short template. Fill it in like this:

- **Title:** the part you changed, then what it does. Example: `camera: add a test button next to the camera switch`
- **What does this change?** What the user sees now, and where it is in the window. Add a screenshot if it is visible.
- **How was it tested?** The test command, your laptop model, distribution and kernel (`uname -r`), and what you tried by
  hand. If you could not test something, say so.

It does not have to be perfect. Open it, and we can fix the rest in the review.

## Code guidelines

- Hardware access goes through `boreas/hw.py` and the other backend modules, never from the UI.
- Add a test for new behaviour. Tests use a fake sysfs tree (`BOREAS_SYSFS_ROOT`), so they run anywhere.
- Write user-visible text in English. In the UI, wrap it with `_()`.
  Service errors stay plain English messages. See Translations below.
- Write code comments and docstrings in English.
- Don't add new runtime dependencies without discussing it in an issue first.

## Translations

The core languages (`ORDER`) live in [`boreas/translations.py`](boreas/translations.py).
Each English source text maps to a tuple of translations in the order of `ORDER`.
Every other language is one file, `boreas/locales/<code>.py`, holding `T = {English source: translation}`.
The codes in `EXTRA` in `translations.py` are the ones merged in.

- **Fix a translation:** edit the text in the tuple, or in the language's file in `boreas/locales/`.
  Files there start with "Machine-translated draft": a correction from a native speaker is very welcome.
- **Add a language** (example: Italian, `it`):
  1. `python3 tools/i18n.py export it it.json` writes every source text with an empty value, a short
     context per text (`_context`: placeholders and the files that show it) and a glossary (`_glossary`)
     of the names and terms to keep.
  2. Fill in the values. Leave `_context` and `_glossary` as they are.
  3. `python3 tools/i18n.py import it it.json` writes `boreas/locales/it.py` and checks it.
  4. `python3 tools/i18n.py check it` until it reports 0 errors. It checks the full key set, the placeholders,
     empty values, leading and trailing spaces, words that mix alphabets (a Cyrillic letter in a Latin word),
     long dashes and Unicode arrows. A translation over 2.5 times the source length is only a warning.
  5. Add the code to `EXTRA` in `boreas/translations.py`. If the code is new, add its native name to `NAMES`
     in [`boreas/i18n.py`](boreas/i18n.py); a locale name that means it under another code goes in `ALIASES`.
     The window menus, Settings and the `install.sh` menu pick it up from there.
  6. If the language needs a font package, add a font hint to `case "$lang"` in `install.sh` and a row to the
     font table in [docs/install.md](docs/install.md#language-and-fonts). If Qt's own catalog has another
     name, add it to `QT_CATALOGS` in `boreas/gui/app.py`.
- Keep placeholders such as `{name}` exactly as they are.

`tests/test_i18n.py` fails if a text is missing in any language, a placeholder is broken, or a file listed in
`EXTRA` fails the checks above.

## Publishing a release

1. Raise `__version__` in `boreas/__init__.py`.
2. Add a section for it to [CHANGELOG.md](CHANGELOG.md) and merge to `main`.
3. Push the tag `v<version>`.
4. Right away, create the release as a draft under your account:
   `gh release create v<version> --verify-tag --draft --title "Boreas <version>"`.
5. Set `pkgver` and the tarball's `sha256sums` in `packaging/aur/boreas/PKGBUILD` and
   `packaging/aur/boreas-smu-dkms/PKGBUILD` (and the `boreas-smu-dkms>=` dependency when the module
   changed) and merge to `main`. Then run `packaging/repo/publish.sh --repo-dir <boreas-repo> --key <key>`
   and commit and push the pacman repository; the script itself pushes nothing.

If no release exists when the release job runs, CI creates the draft itself.
CI fills in the notes from CHANGELOG.md and publishes the release.
It keeps compatibility attachments for older updaters.
The job fails if the tag does not match `__version__`, or if CHANGELOG.md has no section for it.
Releases are immutable once published. Installed copies show the update note within a day.

## License

By contributing, you agree that your contribution is licensed under the [GPL-3.0](LICENSE), like the
rest of the project.
