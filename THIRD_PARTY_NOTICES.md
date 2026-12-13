# Third-party source notices

The projects below are hardware references or external services used by Boreas.
Boreas learned hardware protocol details or took hardware tables from the references
(named in each section) and checked its own against them. No source files from these
projects are included in this repository.

## Cardwire

Source: https://github.com/OpenGamingCollective/cardwire
Reference commit: 0b3f2e59174897fac7ec61ea35690725c1ec309f
Original author/maintainer: luytan and Cardwire contributors.
License: GNU General Public License, version 3 (GPL-3.0).
Full license: [upstream LICENSE](https://github.com/OpenGamingCollective/cardwire/blob/main/LICENSE).

Boreas talks to the separately installed official `cardwired` daemon over system D-Bus.
Cardwire code is no longer bundled. The built-in eBPF engine and its vendored crates
were retired in favour of the official daemon.

Radeon discovery in `boreas/gpu.py` follows two ideas from Cardwire's `cardwire-core`:
the GPU with a connected internal eDP panel is the default one, and an amdgpu device
with the `AMDGPU_IDS_FLAGS_FUSION` flag is integrated. Boreas's Python code is its own;
the ioctl numbers come from the kernel header `include/uapi/drm/amdgpu_drm.h`.

## G-Helper (CPU temperature and keyboard reference)

Source: https://github.com/seerge/g-helper
Reference commit: aa0037c5326d002ecee316873dcf17de61fac228
Original author/maintainer: Serge (seerge) and G-Helper contributors.
License: GNU General Public License, version 3 (GPL-3.0).

No C# source files from G-Helper are in this repository and no G-Helper code is
copied; Boreas's code is its own.

CPU temperature ceiling: G-Helper's `app/Pawn/RyzenSmu.cs` is one of four sources
the per-family table in `smu/boreas_smu.c` was taken from and checked against; the
others are RyzenAdj, PawnIO.Modules and ryzen_smu (below). The table holds which CPU
families have a temperature command, its number (`SetThm`) and the MP1 mailbox
addresses (`GetMp1Addrs`); the order in which `boreas_smu_xfer()` uses the mailbox,
and its 200 ms idle wait, follow `MailboxRaw`. How Boreas uses them is its own: it
goes through the kernel's locked SMN path, holds the BIOS's own lock (`\_SB.AM00`, where the BIOS
has one) for every message, re-applies the ceiling on a schedule measured on a G713PV (on
Dragon Range, Raphael and Granite Ridge / Fire Range G-Helper re-applies once, 5
seconds after it applies a mode's power limits, `app/Mode/ModeControl.cs`,
`IsReapplyRyzenRequired`), and falls back to the power limits on any fault. The
30-second re-apply on the families G-Helper marks as dropping the ceiling under
load is taken from G-Helper.

Keyboard: these hardware facts in `boreas/aura.py` are taken from G-Helper's
`app/USB/AsusHid.cs` and `app/USB/Aura.cs` (values, not code): the list of Aura
keyboard product IDs (`PIDS`), the meaning of byte 9 of the effect packet (random
color), the order of the effect menu, and the keyboard query (`probe`, `kind_of`):
the two wake-up packets, the query, and the byte of the answer that tells a
single-zone, a four-zone and a per-key keyboard apart. Boreas's Python code is its
own; the colors and thresholds of the heatmap, battery and GPU mode effects differ
from G-Helper's.

Strix 17 layout and direct-color values were read from G-Helper commit
`f4b1435fecdee4b6bf4e9c0efa1d25944a8237b6`:
`app/Peripherals/Keyboard/AuraKeyboardLayouts.cs` (`Strix17Rows`, the `Strix17`
entry in `Data`) and `app/USB/Aura.cs` (`ApplyDirect`). These are hardware values;
Boreas's editor, packet construction and transport are its own code.

The layout has 120 LED numbers in row order. Default key width and height are 1,
gap-before and top offset are 0, in key units. The first row is height 0.5;
the function and lightbar rows are height 0.5 with top offset 0.25.
In the table, ×N repeats the key N times; each repeated segment has the stated width.
LED numbers pair one-for-one with that expanded key order.

| Row | Key order (width or gap exceptions below) | LED numbers, left to right |
|---|---|---|
| Media | Vol-, Vol+, Mic, Fan, ROG | 2, 3, 4, 5, 6 |
| Function | Esc, F1, F2, F3, F4, F5, F6, F7, F8, F9, F10, F11, F12, Del, Pause, PrtSc, Home | 21, 23, 24, 25, 26, 28, 29, 30, 31, 33, 34, 35, 36, 38, 39, 40, 41 |
| Number | grave, 1, 2, 3, 4, 5, 6, 7, 8, 9, 0, -, =, Bksp ×3, Num, Num /, Num *, Num - | 42, 43, 44, 45, 46, 47, 48, 49, 50, 51, 52, 53, 54, 55, 56, 57, 59, 60, 61, 62 |
| Q | Tab, Q, W, E, R, T, Y, U, I, O, P, [, ], backslash, Num 7, Num 8, Num 9, Num + | 63, 64, 65, 66, 67, 68, 69, 70, 71, 72, 73, 74, 75, 76, 80, 81, 82, 83 |
| A | Caps, A, S, D, F, G, H, J, K, L, ;, apostrophe, Enter ×3, Num 4, Num 5, Num 6 | 84, 85, 86, 87, 88, 89, 90, 91, 92, 93, 94, 95, 97, 98, 99, 101, 102, 103 |
| Z | Shift, Z, X, C, V, B, N, M, comma, period, /, Right Shift ×4, Num 1, Num 2, Num 3, Num Enter | 105, 107, 108, 109, 110, 111, 112, 113, 114, 115, 116, 117, 118, 119, 120, 122, 123, 124, 125 |
| Bottom | Ctrl, Fn, Win, Alt, Space ×5, Right Alt, Right Ctrl, ←, ↑, ↓, →, Num 0, Num . | 126, 127, 128, 129, 130, 131, 132, 133, 134, 135, 137, 159, 139, 160, 161, 144, 145 |
| Lightbar | Lightbar ×6 | 174, 173, 172, 171, 170, 169 |

Width exceptions: Bksp 0.6111111, Tab 1.5, backslash 1.3333333, Caps 1.75,
Enter 0.6944444, Shift 2.25, Right Shift 0.6458333, Ctrl 1.3333333,
Space 1.0333333, Right Ctrl 1.1666667, Num 0 2, Lightbar 3.2083333.
Gap-before exceptions: Vol- 2; F1 1; F5, F9, Del, Num, Num 7, Num 4,
Num 1 and Num 0 0.4166667; ← 0.1666667; ↓ -1.
Num + and Num Enter have height 2. Arrows have height 0.5; ←, ↓ and → have
top offset 0.5, while ↑ has top offset 0. Boreas merges repeated labels into
104 editor keys, each driving all its listed LEDs. The supported DMI product-name
substrings are G713 and G733P; the keyboard must also report the per-key kind.

Direct-color packet values (zero-based bytes, all hex except LED indices and counts):
178 RGB slots, indices 0-177. Init is `5D BC 00`, when entering direct mode or
restoring it after boot/resume, followed by a 50 ms wait. Further color updates
in direct mode omit init and its wait. Eleven key packets cover LEDs 0-166: bytes 0-5 are
`5D BC 00 01 01 01`, byte 6 is the first LED (0, 16, …, 160), byte 7 is
the count (16, or 7 for the last key packet), byte 8 is 00, RGB triplets start
at byte 9. The final packet covers LEDs 167-177 (logo, lightbar, lid): bytes
0-8 are `5D BC 00 01 04 00 00 00 00`, followed by 11 RGB triplets (33 bytes).
Wait 1 ms between data packets. Unused slots are black. Boreas sends output
reports through hidraw, padded with zeros to 64 bytes; G-Helper uses feature
reports for the same bytes. There is no set/apply packet after direct colors.
The existing `B3`, `B5`, `B4` effect packets leave direct mode. Resume must resend
the direct colors because firmware resets Aura after sleep.

## asusctl (keyboard protocol reference)

Source: https://github.com/OpenGamingCollective/asusctl
Reference commit: 5346e184d09c5ed46e5dd16cdecedb7608393502
Original authors: Luke Jones, Denis Benato and asusctl contributors.
License: Mozilla Public License, version 2.0 (MPL-2.0).

No source files from asusctl are vendored in this repository. The effect
numbers, speed values and zone numbers in `boreas/aura.py` match asusctl's
`rog-aura/src/builtin_modes.rs`, and the set/apply packets its `rog-aura/src/usb.rs`;
the meaning of byte 9 (random color) is taken from G-Helper (above). Boreas's code
for this is its own.

The direct-color init (`5D BC 00`) and the first header bytes agree with
`rog-aura/src/keyboard/advanced.rs` at GitLab `asus-linux/asusctl` commit
`321b1114a0ac3782d67aa39201682effb749f4d9` (321b111). The last key packet's
count differs: asusctl uses 8, while Boreas uses G-Helper's 7. The final `0x04`
packet for LEDs 167-177 also comes from G-Helper. Initializing only when entering
direct mode agrees with `asusd/src/aura_laptop/mod.rs`. asusctl's own key table
is not used: Boreas's Strix 17 key order, sizes and LED indices are the G-Helper
values recorded above. The existing reference commit above covers the built-in
effect protocol; this GitLab commit is the direct-color comparison.

Which effects are offered for each kind of keyboard (`modes_for`) is what
asusctl's `rog-aura/data/aura_support.ron` lists for most models of that kind:
all twelve effects on per-key keyboards (43 of its 49 per-key entries), and
Static, Breathe, RainbowCycle, RainbowWave and Pulse on four-zone keyboards
(27 of 28). Its single-zone entries differ among themselves (34 of 70 list RainbowWave, 21
lack RainbowCycle); Boreas offers Static, Breathe, RainbowCycle and Pulse there, as
G-Helper does. G-Helper offers the same built-in effects and adds its own
direct-color modes. asusctl picks a keyboard's entry by DMI board name; Boreas asks the keyboard instead (see G-Helper
above), because one model can ship with either kind.

## RyzenAdj (CPU temperature command reference)

Source: https://github.com/FlyGoat/RyzenAdj
Reference commit: 44438e1ba2bd5882b7ce68b6d2cfae9599fcf2b8
Original author/maintainer: Jiaxun Yang (FlyGoat) and RyzenAdj contributors.
License: GNU Lesser General Public License, version 3 (LGPL-3.0).

No source files from RyzenAdj are vendored in this repository. The CPU
temperature commands and MP1 mailbox addresses in `smu/boreas_smu.c` were
checked against RyzenAdj's `set_tctl_temp` (`lib/api.c`), `lib/nb_smu_ops.c` and
the CPU family detection in `lib/cpuid.c`.

The CPU tuning command ids in `smu/boreas_smu.c` (Dragon Range: STAPM `0x4f`,
fast PPT `0x3e`, slow PPT `0x5f`, STAPM time `0x4e`, slow PPT time `0x60`, TDC
`0x3c` from `set_stapm_limit`, `set_fast_limit`, `set_slow_limit`,
`set_stapm_time`, `set_slow_time`, `set_vrm_current`; Curve Optimizer all-core
`0x07` from `set_coall`) and the PSMU mailbox addresses (`PSMU_C2PMSG_*_2` in
`lib/nb_smu_ops.c`) are facts taken from RyzenAdj (commit of 2026-11-17). The
Curve Optimizer read command (`0xD5`, GetDldoPsmMargin) and the 16-bit margin
encoding come from ZenStates-Core, as cited in `src/Platform/Linux/RyzenSmu.cs` of
g-helper-linux (utajum/g-helper-linux). No code
is copied.

## PawnIO.Modules (CPU family detection reference)

Source: https://github.com/namazso/PawnIO.Modules
Reference commit: 40a95f0c812b09f78e05b2d5aa4614cbcef67b0a
Original author/maintainer: namazso and contributors.
License: GNU Lesser General Public License, version 2.1 or later (LGPL-2.1-or-later).

No source files are vendored. The CPU family and model numbers per code name in
`smu/boreas_smu.c` and `boreas/ryzen.py` were checked against `RyzenSMU.p`
(`get_code_name`), the module G-Helper uses for SMU access.

## ryzen_smu (cross-check)

Source: https://github.com/amkillam/ryzen_smu
Reference commit: d2983668300dd2a598e5a7dc40e71ce0678cc270
Original author/maintainer: leogx9r (original driver), amkillam (this fork) and contributors.
License: GNU General Public License, version 2 (GPL-2.0).

No source files are vendored. Its CPU detection (`smu.c`) and MP1 mailbox
addresses were used as an independent check of the table in `smu/boreas_smu.c`.

## linuxhw/ACPI (BIOS table survey)

Source: https://github.com/linuxhw/ACPI
Reference commit: d6d30c6ef6f45506567f25a302c64f009d8f5f4e
Original author/maintainer: Linux Hardware Project and the people who sent hardware probes.
License: Creative Commons Attribution 4.0 (CC-BY-4.0).

No tables or other files are included in this repository. Its decoded ACPI tables of
ASUS laptops were searched for the `\_SB.AM00` mutex and the MP1 mailbox addresses on
2026-11-22; the findings are summarised in `docs/cpu-smu.md` ("Which ASUS BIOSes carry
the lock").

## Colour palettes

- [Nord](https://github.com/nordtheme/nord), [MIT](https://github.com/nordtheme/nord/blob/develop/license).
- [Catppuccin](https://github.com/catppuccin/palette), [MIT](https://github.com/catppuccin/palette/blob/main/LICENSE).
- [Gruvbox](https://github.com/morhetz/gruvbox), [MIT/X11](https://github.com/morhetz/gruvbox#license).
- [Tokyo Night](https://github.com/tokyo-night/tokyo-night-vscode-theme), [MIT](https://github.com/tokyo-night/tokyo-night-vscode-theme/blob/master/LICENSE.txt).
