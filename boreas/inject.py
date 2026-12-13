"""A virtual keyboard through /dev/uinput, for the on-screen keyboard.

Runs in the user's GUI process, never in the root service. The compositor applies the user's layout to the
key codes, so this works on X11 and on every Wayland desktop. Nothing typed is logged."""

from __future__ import annotations

import errno
import fcntl
import os
import struct
import time

INPUT_EVENT = struct.Struct("llHHi")  # native input_event, the same as boreas/keys.py
UINPUT_SETUP = struct.Struct("HHHH80sI")  # struct uinput_setup: input_id, name[80], ff_effects_max

EV_SYN, EV_KEY = 0x00, 0x01
SYN_REPORT = 0
BUS_VIRTUAL = 0x06
VENDOR, PRODUCT, VERSION = 0x1209, 0xB0EA, 1
NAME = b"Boreas virtual keyboard"

# linux/uinput.h ioctl numbers ('U' = 0x55)
UI_DEV_CREATE = 0x5501
UI_DEV_DESTROY = 0x5502
UI_DEV_SETUP = 0x40000000 | (UINPUT_SETUP.size << 16) | (0x55 << 8) | 3
UI_SET_EVBIT = 0x40045564
UI_SET_KEYBIT = 0x40045565

MAX_CODE = 255
SETTLE_SECONDS = 0.3  # the compositor needs a moment to pick up a new device before the first key

KEY_LEFTSHIFT, KEY_RIGHTALT = 42, 100


def path() -> str:
    return os.environ.get("BOREAS_UINPUT", "/dev/uinput")


def probe() -> str | None:
    """None when a virtual keyboard can be made, 'missing' without the uinput module, 'denied' without access."""
    p = path()
    if not os.path.exists(p):
        return "missing"
    if not os.access(p, os.W_OK):
        return "denied"
    return None


def reason_for(err: int | None) -> str:
    """The 'missing' / 'denied' word for an errno from opening the device."""
    return "missing" if err in (errno.ENOENT, errno.ENODEV, errno.ENXIO) else "denied"


# English source texts; the GUI translates them with _()
REASONS = {"missing": "The uinput module is not loaded", "denied": "No permission for /dev/uinput"}


class Uinput:
    """One virtual keyboard. tap() presses a key with modifiers and lets everything go again."""

    clock = staticmethod(time.monotonic)
    sleep = staticmethod(time.sleep)

    def __init__(self):
        self.fd = os.open(path(), os.O_WRONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            fcntl.ioctl(self.fd, UI_SET_EVBIT, EV_KEY)
            fcntl.ioctl(self.fd, UI_SET_EVBIT, EV_SYN)
            for code in range(1, MAX_CODE + 1):
                fcntl.ioctl(self.fd, UI_SET_KEYBIT, code)
            fcntl.ioctl(self.fd, UI_DEV_SETUP,
                        UINPUT_SETUP.pack(BUS_VIRTUAL, VENDOR, PRODUCT, VERSION, NAME, 0))
            fcntl.ioctl(self.fd, UI_DEV_CREATE)
        except OSError:
            os.close(self.fd)
            raise
        self.ready_at = self.clock() + SETTLE_SECONDS

    def _emit(self, events) -> None:
        os.write(self.fd, b"".join(INPUT_EVENT.pack(0, 0, t, c, v) for t, c, v in events))

    def tap(self, code: int, mods=()) -> None:
        if not (1 <= int(code) <= MAX_CODE):
            raise ValueError("key code out of range")
        mods = [m for m in dict.fromkeys(int(m) for m in mods) if 1 <= m <= MAX_CODE and m != code]
        wait = self.ready_at - self.clock()
        if wait > 0:
            self.sleep(wait)
        events = [(EV_KEY, m, 1) for m in mods]
        events += [(EV_KEY, code, 1), (EV_SYN, SYN_REPORT, 0), (EV_KEY, code, 0)]
        events += [(EV_KEY, m, 0) for m in reversed(mods)]
        events.append((EV_SYN, SYN_REPORT, 0))
        self._emit(events)

    def close(self) -> None:
        if self.fd is None:
            return
        try:
            fcntl.ioctl(self.fd, UI_DEV_DESTROY)
        except OSError:
            pass
        os.close(self.fd)
        self.fd = None
