"""A small session D-Bus client (stdlib only) for the two desktop portals dictation uses: RemoteDesktop to
type the recognised text and GlobalShortcuts for the hold-to-talk key. Runs in the user's GUI process,
never in the root service. Qt's own D-Bus binding cannot send unsigned integers from Python, which both
portals need, so the wire format is written here."""

from __future__ import annotations

import os
import secrets
import socket
import struct
import threading
import time

PORTAL = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
REQUEST = "org.freedesktop.portal.Request"
REMOTE = "org.freedesktop.portal.RemoteDesktop"
SHORTCUTS = "org.freedesktop.portal.GlobalShortcuts"
SHORTCUT_ID = "boreas-dictate"
# the XDG shortcut format: CTRL, ALT, SHIFT, NUM, LOGO and a key name
PREFERRED_TRIGGER = "LOGO+ALT+d"
KEYBOARD = 1          # RemoteDesktop device type
PERSIST_UNTIL_REVOKED = 2

METHOD_CALL, METHOD_RETURN, ERROR, SIGNAL = 1, 2, 3, 4


class DBusError(Exception):
    pass


class PortalDenied(Exception):
    """The user closed or refused the desktop's permission dialog."""


class Variant:
    """A D-Bus variant to send: its signature and value. Received variants are unwrapped to the value."""

    __slots__ = ("sig", "value")

    def __init__(self, sig: str, value):
        self.sig, self.value = sig, value

    def __repr__(self):
        return f"Variant({self.sig!r}, {self.value!r})"


# ---- wire format ----

_FIXED = {"y": ("B", 1), "b": ("I", 4), "n": ("h", 2), "q": ("H", 2), "i": ("i", 4), "u": ("I", 4),
          "x": ("q", 8), "t": ("Q", 8), "d": ("d", 8), "h": ("I", 4)}


def _align(code: str) -> int:
    if code in _FIXED:
        return _FIXED[code][1]
    return {"s": 4, "o": 4, "g": 1, "v": 1, "a": 4, "(": 8, "{": 8}[code]


def _type_end(sig: str, i: int) -> int:
    """The index after the single complete type that starts at sig[i]."""
    c = sig[i]
    if c == "a":
        return _type_end(sig, i + 1)
    if c in "({":
        close = ")" if c == "(" else "}"
        i += 1
        while sig[i] != close:
            i = _type_end(sig, i)
        return i + 1
    if c in _FIXED or c in "sogv":
        return i + 1
    raise ValueError(f"bad signature {sig!r}")


def split_types(sig: str) -> list:
    out, i = [], 0
    while i < len(sig):
        j = _type_end(sig, i)
        out.append(sig[i:j])
        i = j
    return out


def _pad(buf: bytearray, n: int) -> None:
    buf.extend(b"\0" * (-len(buf) % n))


def _put(buf: bytearray, t: str, v) -> None:
    c = t[0]
    _pad(buf, _align(c))
    if c in _FIXED:
        buf.extend(struct.pack("<" + _FIXED[c][0], int(bool(v)) if c == "b" else v))
    elif c in "so":
        raw = v.encode()
        buf.extend(struct.pack("<I", len(raw)) + raw + b"\0")
    elif c == "g":
        raw = v.encode()
        buf.extend(struct.pack("<B", len(raw)) + raw + b"\0")
    elif c == "v":
        if not isinstance(v, Variant):
            raise TypeError("a variant needs Variant(sig, value)")
        _put(buf, "g", v.sig)
        _put(buf, v.sig, v.value)
    elif c == "a":
        inner = t[1:]
        at = len(buf)
        buf.extend(b"\0\0\0\0")
        _pad(buf, _align(inner[0]))
        start = len(buf)
        if inner[0] == "{":
            k, val = split_types(inner[1:-1])
            for key, value in (v.items() if isinstance(v, dict) else v):
                _pad(buf, 8)
                _put(buf, k, key)
                _put(buf, val, value)
        else:
            for item in v:
                _put(buf, inner, item)
        buf[at:at + 4] = struct.pack("<I", len(buf) - start)
    elif c == "(":
        for field, value in zip(split_types(t[1:-1]), v):
            _put(buf, field, value)
    else:
        raise ValueError(f"cannot send type {t!r}")


def marshal(sig: str, values, buf: bytearray | None = None) -> bytearray:
    buf = bytearray() if buf is None else buf
    types = split_types(sig)
    if len(types) != len(values):
        raise ValueError("signature and values do not match")
    for t, v in zip(types, values):
        _put(buf, t, v)
    return buf


def _get(data: bytes, pos: int, t: str, e: str):
    c = t[0]
    pos += -pos % _align(c)
    if c in _FIXED:
        fmt, size = _FIXED[c]
        (v,) = struct.unpack_from(e + fmt, data, pos)
        return (bool(v) if c == "b" else v), pos + size
    if c in "so":
        (n,) = struct.unpack_from(e + "I", data, pos)
        return data[pos + 4:pos + 4 + n].decode("utf-8", "replace"), pos + 5 + n
    if c == "g":
        n = data[pos]
        return data[pos + 1:pos + 1 + n].decode(), pos + 2 + n
    if c == "v":
        sig, pos = _get(data, pos, "g", e)
        return _get(data, pos, sig, e)
    if c == "a":
        (n,) = struct.unpack_from(e + "I", data, pos)
        pos += 4
        inner = t[1:]
        pos += -pos % _align(inner[0])
        end = pos + n
        if inner[0] == "{":
            k, val = split_types(inner[1:-1])
            out = {}
            while pos < end:
                pos += -pos % 8
                key, pos = _get(data, pos, k, e)
                out[key], pos = _get(data, pos, val, e)
            return out, end
        items = []
        while pos < end:
            item, pos = _get(data, pos, inner, e)
            items.append(item)
        return items, end
    if c == "(":
        fields = []
        for field in split_types(t[1:-1]):
            value, pos = _get(data, pos, field, e)
            fields.append(value)
        return tuple(fields), pos
    raise ValueError(f"cannot read type {t!r}")


def unmarshal(sig: str, data: bytes, pos: int = 0, endian: str = "<") -> list:
    out = []
    for t in split_types(sig):
        v, pos = _get(data, pos, t, endian)
        out.append(v)
    return out


def build_message(kind: int, serial: int, *, path=None, interface=None, member=None, destination=None,
                  sig: str = "", body=(), reply_serial=None) -> bytes:
    payload = marshal(sig, list(body)) if sig else bytearray()
    fields = []
    if path:
        fields.append((1, Variant("o", path)))
    if interface:
        fields.append((2, Variant("s", interface)))
    if member:
        fields.append((3, Variant("s", member)))
    if reply_serial is not None:
        fields.append((5, Variant("u", reply_serial)))
    if destination:
        fields.append((6, Variant("s", destination)))
    if sig:
        fields.append((8, Variant("g", sig)))
    head = bytearray(struct.pack("<cBBBII", b"l", kind, 0, 1, len(payload), serial))
    marshal("a(yv)", [fields], head)
    _pad(head, 8)
    return bytes(head + payload)


def parse_message(data: bytes) -> dict:
    """One complete message --> {type, serial, path, interface, member, error, reply_serial, sender, sig, body}."""
    e = "<" if data[:1] == b"l" else ">"
    kind, _flags, _ver, body_len, serial = struct.unpack_from(e + "BBBII", data, 1)
    fields = unmarshal("a(yv)", data, 12, e)[0]
    (n,) = struct.unpack_from(e + "I", data, 12)
    pos = 16 + n
    pos += -pos % 8
    names = {1: "path", 2: "interface", 3: "member", 4: "error", 5: "reply_serial", 7: "sender", 8: "sig"}
    msg = {"type": kind, "serial": serial, "sig": ""}
    for code, value in fields:
        if code in names:
            msg[names[code]] = value
    msg["body"] = unmarshal(msg["sig"], data[pos:pos + body_len], 0, e) if msg["sig"] else []
    return msg


def message_length(head: bytes) -> int:
    """The whole length of a message from its first 16 bytes."""
    e = "<" if head[:1] == b"l" else ">"
    body_len, = struct.unpack_from(e + "I", head, 4)
    fields_len, = struct.unpack_from(e + "I", head, 12)
    header = 16 + fields_len
    return header + (-header % 8) + body_len


# ---- connection ----

def session_address() -> str:
    env = os.environ.get("DBUS_SESSION_BUS_ADDRESS", "")
    for part in env.split(";"):
        kind, _sep, rest = part.partition(":")
        if kind != "unix":
            continue
        opts = dict(p.split("=", 1) for p in rest.split(",") if "=" in p)
        if "path" in opts:
            return opts["path"]
        if "abstract" in opts:
            return "\0" + opts["abstract"]
    return f"/run/user/{os.getuid()}/bus"


class Connection:
    def __init__(self, address: str | None = None, timeout: float = 10.0):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(timeout)
        self.sock.connect(address or session_address())
        self._buf = b""
        self._serial = 0
        self.pending: list = []   # signals that came while waiting for a reply
        self._auth()
        self.unique = self.call("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
                                "Hello")[0]

    def _line(self) -> bytes:
        while b"\r\n" not in self._buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise DBusError("the bus closed the connection")
            self._buf += chunk
        line, self._buf = self._buf.split(b"\r\n", 1)
        return line

    def _auth(self):
        uid = str(os.getuid()).encode().hex()
        self.sock.sendall(b"\0AUTH EXTERNAL " + uid.encode() + b"\r\n")
        if not self._line().startswith(b"OK "):
            raise DBusError("the session bus refused the login")
        self.sock.sendall(b"BEGIN\r\n")

    def _read(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise DBusError("the bus closed the connection")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def receive(self) -> dict:
        head = self._read(16)
        return parse_message(head + self._read(message_length(head) - 16))

    def send(self, **kw) -> int:
        self._serial += 1
        self.sock.sendall(build_message(METHOD_CALL, self._serial, **kw))
        return self._serial

    def call(self, destination, path, interface, member, sig: str = "", *args, timeout: float = 10.0) -> list:
        serial = self.send(path=path, interface=interface, member=member, destination=destination,
                           sig=sig, body=args)
        end = time.monotonic() + timeout
        while True:
            self.sock.settimeout(max(0.1, end - time.monotonic()))
            msg = self.receive()
            if msg["type"] in (METHOD_RETURN, ERROR) and msg.get("reply_serial") == serial:
                if msg["type"] == ERROR:
                    raise DBusError(f"{msg.get('error')}: {msg['body'][0] if msg['body'] else ''}")
                return msg["body"]
            if msg["type"] == SIGNAL:
                self.pending.append(msg)
            if time.monotonic() > end:
                raise DBusError(f"no answer to {member}")

    def add_match(self, rule: str) -> None:
        self.call("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "AddMatch", "s",
                  rule)

    def wait_signal(self, test, timeout: float | None) -> dict:
        for i, msg in enumerate(self.pending):
            if test(msg):
                return self.pending.pop(i)
        end = None if timeout is None else time.monotonic() + timeout
        while True:
            self.sock.settimeout(None if end is None else max(0.1, end - time.monotonic()))
            msg = self.receive()
            if msg["type"] == SIGNAL and test(msg):
                return msg
            if end is not None and time.monotonic() > end:
                raise DBusError("the desktop did not answer")

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


# ---- portals ----

def keysyms(text: str) -> list:
    """The X keysym of each character: Latin-1 characters are their own keysym, others 0x01000000 + code
    point; new line and tab are Return and Tab. Other control characters are dropped."""
    out = []
    for ch in text:
        cp = ord(ch)
        if ch == "\n":
            out.append(0xFF0D)
        elif ch == "\t":
            out.append(0xFF09)
        elif cp < 0x20 or 0x7F <= cp < 0xA0:
            continue
        elif cp < 0x100:
            out.append(cp)
        else:
            out.append(0x01000000 | cp)
    return out


def request_path(unique: str, token: str) -> str:
    return f"/org/freedesktop/portal/desktop/request/{unique.lstrip(':').replace('.', '_')}/{token}"


def _token() -> str:
    return "boreas" + secrets.token_hex(6)


def portal_request(conn: Connection, interface: str, method: str, sig: str, args: list,
                   options: dict, timeout: float = 120.0) -> dict:
    """Calls a portal method that answers through a Request object; returns its results or raises."""
    token = _token()
    path = request_path(conn.unique, token)
    conn.add_match(f"type='signal',interface='{REQUEST}',member='Response',path='{path}'")
    options = dict(options, handle_token=Variant("s", token))
    (handle,) = conn.call(PORTAL, PORTAL_PATH, interface, method, sig + "a{sv}", *args, options)
    paths = {path, handle}
    msg = conn.wait_signal(lambda m: m.get("member") == "Response" and m.get("path") in paths, timeout)
    code, results = msg["body"]
    if code != 0:
        raise PortalDenied(method)
    return results


def register_app(conn: Connection) -> None:
    """Names Boreas to the portal (needed for shortcuts on newer portals); older portals lack it."""
    try:
        conn.call(PORTAL, PORTAL_PATH, "org.freedesktop.host.portal.Registry", "Register", "sa{sv}",
                  "boreas", {})
    except DBusError:
        pass


def type_text(text: str, restore_token: str = "", connect=Connection, pause: float = 0.004) -> str:
    """Types text into the focused window through the RemoteDesktop portal; returns the new restore token
    so the desktop does not ask again next time."""
    codes = keysyms(text)
    conn = connect()
    session = None
    try:
        register_app(conn)
        results = portal_request(conn, REMOTE, "CreateSession", "", [],
                                 {"session_handle_token": Variant("s", _token())})
        session = results["session_handle"]
        select = {"types": Variant("u", KEYBOARD), "persist_mode": Variant("u", PERSIST_UNTIL_REVOKED)}
        if restore_token:
            select["restore_token"] = Variant("s", restore_token)
        portal_request(conn, REMOTE, "SelectDevices", "o", [session], select)
        started = portal_request(conn, REMOTE, "Start", "os", [session, ""], {}, timeout=300.0)
        if not int(started.get("devices", 0)) & KEYBOARD:
            raise PortalDenied("keyboard")
        for keysym in codes:
            for state in (1, 0):
                conn.call(PORTAL, PORTAL_PATH, REMOTE, "NotifyKeyboardKeysym", "oa{sv}iu", session, {},
                          keysym, state)
            if pause:
                time.sleep(pause)
        return str(started.get("restore_token") or "")
    finally:
        if session:
            try:
                conn.call(PORTAL, session, "org.freedesktop.portal.Session", "Close")
            except (DBusError, OSError):
                pass
        conn.close()


class ShortcutListener(threading.Thread):
    """Binds the dictation shortcut through the GlobalShortcuts portal and reports presses and releases.
    on_event(name, value): ("bound", trigger text), ("pressed", None), ("released", None), ("error", text)."""

    def __init__(self, on_event, connect=Connection):
        super().__init__(daemon=True, name="boreas-shortcut")
        self.on_event = on_event
        self.connect_fn = connect
        self.conn = None
        self._halt = threading.Event()

    def run(self):
        try:
            self.conn = self.connect_fn()
            conn = self.conn
            if self._halt.is_set():   # stopped while connecting: no session, no bind dialog
                return
            register_app(conn)
            if self._halt.is_set():
                return
            results = portal_request(conn, SHORTCUTS, "CreateSession", "", [],
                                     {"session_handle_token": Variant("s", _token())})
            session = results["session_handle"]
            if self._halt.is_set():
                return
            shortcut = (SHORTCUT_ID, {"description": Variant("s", "Boreas dictation"),
                                      "preferred_trigger": Variant("s", PREFERRED_TRIGGER)})
            conn.add_match(f"type='signal',interface='{SHORTCUTS}'")
            bound = portal_request(conn, SHORTCUTS, "BindShortcuts", "oa(sa{sv})s", [session, [shortcut], ""],
                                   {}, timeout=300.0)
            trigger = ""
            for sid, props in bound.get("shortcuts", []):
                if sid == SHORTCUT_ID:
                    trigger = str(props.get("trigger_description", ""))
            if self._halt.is_set():
                return
            self.on_event("bound", trigger)
            while not self._halt.is_set():
                msg = conn.wait_signal(lambda m: m.get("interface") == SHORTCUTS, None)
                body = msg.get("body") or []
                if self._halt.is_set():
                    return
                if len(body) < 2 or body[0] != session or body[1] != SHORTCUT_ID:
                    continue
                if msg.get("member") == "Activated":
                    self.on_event("pressed", None)
                elif msg.get("member") == "Deactivated":
                    self.on_event("released", None)
        except PortalDenied:
            if not self._halt.is_set():
                self.on_event("error", "denied")
        except (DBusError, OSError, KeyError, ValueError) as e:
            if not self._halt.is_set():
                self.on_event("error", str(e))
        finally:
            if self.conn:
                self.conn.close()

    def stop(self):
        self._halt.set()
        if self.conn:
            try:
                self.conn.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self.conn.close()
