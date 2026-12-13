"""The keyboard's own Fn lock, set with the HID feature report the in-tree hid-asus driver sends.

Report 0x5A {0x5A, 0xD0, 0x4E, on} on the N-KEY hidraw node (drivers/hid/hid-asus.c, asus_kbd_set_fn_lock).
The kernel enables this only for the keyboards in its QUIRK_HID_FN_LOCK list, so Boreas does the same:
an ASUS interface whose PID is in PIDS and whose report descriptor declares feature report 0x5A.
Nothing is sent to anything that is not a character device."""

from __future__ import annotations

import fcntl
import glob
import os
import stat

from . import hw

VENDOR = 0x0B05
PIDS = {0x19B6}  # N-KEY keyboard 2, the one hid-asus sets QUIRK_HID_FN_LOCK for
REPORT_ID = 0x5A
REPORT_LEN = 64
HIDIOCSFEATURE_64 = 0xC0404806  # _IOC(_IOC_READ | _IOC_WRITE, 'H', 0x06, 64)
# Assumption until a supervised test on the hardware: value 1 = media/hotkey functions without Fn
FN_LOCK_VALUE_MEANS_HOTKEYS = True


def feature_reports(descriptor: bytes) -> set[int]:
    """The report ids that have a Feature main item. A truncated descriptor gives what was read so far."""
    found: set[int] = set()
    report_id = 0
    i, n = 0, len(descriptor)
    while i < n:
        b = descriptor[i]
        if b == 0xFE:  # long item: size byte, tag byte, data
            if i + 1 >= n:
                break
            i += 3 + descriptor[i + 1]
            continue
        size = (0, 1, 2, 4)[b & 3]
        if i + 1 + size > n:
            break
        data = int.from_bytes(descriptor[i + 1:i + 1 + size], "little")
        tag = b & 0xFC
        if tag == 0x84:
            report_id = data
        elif tag == 0xB0:
            found.add(report_id)
        i += 1 + size
    return found


def _ids(uevent: str) -> tuple[int, int] | None:
    for line in uevent.splitlines():
        if line.startswith("HID_ID="):
            try:
                _, vid, pid = line[7:].split(":")
                return int(vid, 16), int(pid, 16)
            except ValueError:
                return None
    return None


def find_device() -> str | None:
    for d in sorted(glob.glob(hw.p("/sys/class/hidraw/hidraw*"))):
        ids = _ids(hw.read(d[len(hw.ROOT):] + "/device/uevent") or "")
        if ids is None or ids[0] != VENDOR or ids[1] not in PIDS:
            continue
        try:
            with open(d + "/device/report_descriptor", "rb") as f:
                descriptor = f.read()
        except OSError:
            continue
        if REPORT_ID in feature_reports(descriptor):
            return "/dev/" + os.path.basename(d)
    return None


def report(on: bool) -> bytes:
    return bytes([REPORT_ID, 0xD0, 0x4E, 1 if on else 0]) + bytes(REPORT_LEN - 4)


def write(on: bool) -> None:
    if type(on) is not bool:
        raise ValueError("Invalid Fn lock value")
    dev = find_device()
    if dev is None:
        raise ValueError("Fn lock is not supported on this keyboard")
    fd = os.open(hw.p(dev), os.O_RDWR)
    try:
        if not stat.S_ISCHR(os.fstat(fd).st_mode):
            raise ValueError("Fn lock is not supported on this keyboard")
        fcntl.ioctl(fd, HIDIOCSFEATURE_64, report(on))
    finally:
        os.close(fd)
