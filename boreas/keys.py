"""Read ASUS special keys through evdev, without grabbing them from the desktop."""

from __future__ import annotations

import errno
import glob
import os
import select
import struct
import threading
import time

from . import hw

INPUT_EVENT = struct.Struct("llHHi")  # native input_event: 24 bytes on 64-bit Linux
RESCAN_SECONDS = 10.0
RETRY_SECONDS = 3.0
MAX_WAIT_SECONDS = 1.0
DEBOUNCE_SECONDS = 0.5
FAN_WAIT_SECONDS = 1.0
KEY_FN_ESC = 465  # Fn+Esc on the N-KEY keyboard: the Fn lock key
# Key codes per device: the N-KEY HID device and asus-nb-wmi report the same keys with swapped numbers
# (hid-asus: ROG KEY_PROG1, Fn+F5 KEY_PROG4, Fn+F4 KEY_PROG3; asus-nb-wmi: ROG KEY_PROG3, Fn+F5 KEY_FN_F5,
# Fn+F4 KEY_PROG4).
CODES = {"nkey": {148: "rog", 203: "fan", 202: "aura"}, "wmi": {202: "rog", 470: "fan", 203: "aura"}}


def device_kind(name: str) -> str | None:
    name = name.strip().casefold()
    if name == "asus keyboard" or name.startswith("asustek computer inc. n-key device"):
        return "nkey"
    if name == "asus wmi hotkeys":
        return "wmi"
    return None


def open_device(path: str) -> int:
    return os.open(hw.p(path), os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)


class Listener:
    def __init__(self, on_key, on_poll, log, next_deadline, on_device=None):
        self.on_key, self.on_poll, self.log = on_key, on_poll, log
        self.on_device = on_device  # called with the kind when a device is (re)opened
        self.next_deadline = next_deadline
        self.stopped = threading.Event()
        self.wake_lock = threading.Lock()
        self.wake_read = self.wake_write = None
        self.devices: dict[str, tuple[int, str, tuple]] = {}
        self.buffers: dict[int, bytes] = {}
        self.next_scan = 0.0
        self.warned = set()

    @property
    def listening(self) -> bool:
        return bool(self.devices)

    def warn(self, kind: str, error: Exception) -> None:
        signature = (kind, type(error), getattr(error, "errno", None))
        if signature not in self.warned:
            self.warned.add(signature)
            self.log(f"keys: {kind}: {error}")

    def close_device(self, path: str) -> None:
        fd, _, _ = self.devices.pop(path)
        self.buffers.pop(fd, None)
        try:
            os.close(fd)
        except OSError as e:
            self.warn("close", e)

    def rescan(self) -> None:
        found = {}
        failed = False
        for name_path in glob.glob(hw.p("/sys/class/input/event*/device/name")):
            try:
                with open(name_path) as f:
                    kind = device_kind(f.read())
                if kind:
                    event_dir = os.path.dirname(os.path.dirname(name_path))
                    st = os.stat(event_dir)
                    found["/dev/input/" + os.path.basename(event_dir)] = (kind, (st.st_dev, st.st_ino))
            except OSError as e:
                failed = True
                self.warn("discover", e)
        for path, (_, kind, identity) in list(self.devices.items()):
            if found.get(path) != (kind, identity):
                self.close_device(path)
        for path, (kind, identity) in found.items():
            if path not in self.devices:
                try:
                    fd = open_device(path)
                    self.devices[path] = (fd, kind, identity)
                    self.buffers[fd] = b""
                except OSError as e:
                    failed = True
                    self.warn("open", e)
                    continue
                if self.on_device is not None:
                    try:
                        self.on_device(kind)
                    except Exception as e:
                        self.warn("device", e)
        self.next_scan = time.monotonic() + (RESCAN_SECONDS if self.devices and not failed else RETRY_SECONDS)

    def dispatch(self, kind: str, data: bytes) -> None:
        for _, _, event_type, code, value in INPUT_EVENT.iter_unpack(data):
            if event_type != 1 or value != 1:  # releases and autorepeat do not trigger actions
                continue
            if kind == "nkey" and code == KEY_FN_ESC:
                try:
                    self.on_key("fnesc")
                except Exception as e:
                    self.warn("action", e)
                continue
            key = CODES.get(kind, {}).get(code)
            if key is not None:
                try:
                    self.on_key(key)
                except Exception as e:
                    self.warn("action", e)

    def step(self) -> None:
        if time.monotonic() >= self.next_scan:
            self.rescan()
        deadline = self.next_deadline()
        now = time.monotonic()
        timeout = max(0.0, min(MAX_WAIT_SECONDS, self.next_scan - now,
                               deadline - now if deadline is not None else MAX_WAIT_SECONDS))
        if self.devices:
            try:
                descriptors = [d[0] for d in self.devices.values()]
                if self.wake_read is not None:
                    descriptors.append(self.wake_read)
                ready, _, _ = select.select(descriptors, [], [], timeout)
            except (OSError, ValueError) as e:
                self.warn("select", e)
                for path in list(self.devices):
                    self.close_device(path)
                self.next_scan = time.monotonic() + RETRY_SECONDS
                ready = []
            if self.stopped.is_set():
                return
            for path, (fd, kind, _) in list(self.devices.items()):
                if fd not in ready:
                    continue
                try:
                    data = os.read(fd, INPUT_EVENT.size * 64)
                    if not data:
                        raise OSError(errno.ENODEV, "input device disconnected")
                except BlockingIOError:
                    continue
                except OSError as e:
                    self.warn("read", e)
                    self.close_device(path)
                    self.next_scan = min(self.next_scan, time.monotonic() + RETRY_SECONDS)
                    continue
                data = self.buffers[fd] + data
                end = len(data) - len(data) % INPUT_EVENT.size
                self.buffers[fd] = data[end:]
                self.dispatch(kind, data[:end])
        else:
            self.stopped.wait(timeout)
        self.on_poll()

    def run(self) -> None:
        try:
            with self.wake_lock:
                self.wake_read, self.wake_write = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
            while not self.stopped.is_set():
                try:
                    self.step()
                except Exception as e:
                    self.warn("listen", e)
                    self.stopped.wait(RETRY_SECONDS)
        finally:
            for path in list(self.devices):
                self.close_device(path)
            with self.wake_lock:
                for fd in (self.wake_read, self.wake_write):
                    if fd is not None:
                        os.close(fd)
                self.wake_read = self.wake_write = None

    def stop(self) -> None:
        self.stopped.set()
        with self.wake_lock:
            if self.wake_write is not None:
                try:
                    os.write(self.wake_write, b"\0")
                except BlockingIOError:  # a wake is already queued
                    pass
