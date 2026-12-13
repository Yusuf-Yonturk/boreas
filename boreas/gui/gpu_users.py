"""The "Processes using the dGPU" window: who holds the dGPU, closing them one by one and, when Eco
was postponed because of them, closing them all and switching at once ("Switch now").

The window only asks boreasd: the service checks every pid, its start time, its owner and the
protected list again before it sends a signal."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QMessageBox, QPushButton, QVBoxLayout, QWidget
from shiboken6 import isValid

from ..client import call
from ..i18n import _, tr_msg
from .common import run_async, u, uv
from .scenes import SceneDialog

REASONS = {
    "session": "Needed by the desktop session",
    "service": "System service",
    "self": "This process cannot be closed from here",
}


def _label(text: str, name: str | None = None) -> QLabel:
    label = QLabel(text)
    label.setTextFormat(Qt.PlainText)  # process names come from other users' programs: never markup
    if name:
        label.setObjectName(name)
    return label


def _button(text: str, name: str = "btn") -> QPushButton:
    b = QPushButton(text)
    b.setObjectName(name)
    b.setCursor(Qt.PointingHandCursor)
    return b


class GpuUsersDialog(SceneDialog):
    """switch_now: opened from a postponed Eco; offers "Switch now" to target when the service allows it."""

    def __init__(self, main=None, switch_now: bool = False, target: str = "eco", hint_text: str = ""):
        super().__init__(None, Qt.Window)
        self.main = main
        self.switch_now_wanted = switch_now
        self.target = target
        self.reply: dict | None = None
        self.rows: list[dict] = []
        self.setObjectName("root")
        self.setAttribute(Qt.WA_StyledBackground, True)
        if main is not None:
            self.setWindowIcon(main.windowIcon())
        self.setWindowTitle(_("Processes using the dGPU"))
        self.setModal(False)

        root = QVBoxLayout(self)
        root.setContentsMargins(u(20), uv(18), u(20), uv(20))
        root.setSpacing(uv(12))
        head = QHBoxLayout()
        head.addWidget(_label(_("Processes using the dGPU"), "title"))
        head.addStretch(1)
        self.refresh_button = _button(_("Refresh"))
        self.refresh_button.clicked.connect(self.refresh)
        head.addWidget(self.refresh_button)
        root.addLayout(head)

        self.hint = _label(hint_text, "dim")
        self.hint.setWordWrap(True)
        self.hint.setVisible(bool(hint_text))
        root.addWidget(self.hint)

        self.card = QFrame()
        self.card.setObjectName("card")
        self.list_layout = QVBoxLayout(self.card)
        self.list_layout.setContentsMargins(u(20), uv(14), u(20), uv(14))
        self.list_layout.setSpacing(uv(10))
        self.empty = _label(_("No process is using the dGPU."), "dim")
        self.list_layout.addWidget(self.empty)
        root.addWidget(self.card)

        self.error = _label("", "dim")
        self.error.setWordWrap(True)
        self.error.hide()
        root.addWidget(self.error)

        self.switch_text = _label(_("Switch now closes every process below that can be closed and turns the dGPU off. "
                                    "Unsaved work in them is lost."), "dim")
        self.switch_text.setWordWrap(True)
        self.switch_text.hide()
        root.addWidget(self.switch_text)
        foot = QHBoxLayout()
        foot.addStretch(1)
        self.switch_button = _button(_("Switch now"), "primary")
        self.switch_button.clicked.connect(self.switch_now)
        self.switch_button.hide()
        foot.addWidget(self.switch_button)
        close = _button(_("Close"))
        close.clicked.connect(self.close)
        foot.addWidget(close)
        root.addLayout(foot)
        root.addStretch(1)
        self.resize(u(520), uv(360))

    # ---- service ----

    def call(self, cmd, **kw):
        return call(cmd, **kw)

    def refresh(self):
        self.refresh_button.setEnabled(False)
        run_async(lambda: self.call("gpu_holders", timeout=30), self.show_reply)

    def show_reply(self, reply):
        if not isValid(self):  # the window was closed and deleted while the scan ran
            return
        self.refresh_button.setEnabled(True)
        if isinstance(reply, Exception):
            self.show_error(reply)
            return
        self.error.hide()
        self.reply = reply
        self._build_rows(reply.get("holders") or [])
        can = bool(self.switch_now_wanted and reply.get("can_switch_now") and reply.get("holders"))
        self.switch_button.setVisible(can)
        self.switch_text.setVisible(can)

    def show_error(self, exc):
        self.error.setText(tr_msg(str(exc)))
        self.error.show()

    # ---- rows ----

    def _build_rows(self, holders: list[dict]):
        while self.list_layout.count() > 1:
            item = self.list_layout.takeAt(1)
            if item.widget() is not None:
                item.widget().deleteLater()
        self.rows = []
        self.empty.setVisible(not holders)
        for h in holders:
            self.list_layout.addWidget(self._row(h))

    def _row(self, h: dict) -> QWidget:
        w = QWidget()
        lay = QHBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(u(8))
        text = QVBoxLayout()
        text.setSpacing(0)
        name = _label(str(h.get("comm", "?")))
        font = name.font()
        font.setBold(True)
        name.setFont(font)
        text.addWidget(name)
        detail = ", ".join(x for x in (f"PID {h.get('pid')}", str(h.get("user") or ""), str(h.get("unit") or "")) if x)
        text.addWidget(_label(detail, "dim"))
        lay.addLayout(text, 1)
        row = {"holder": h, "widget": w, "buttons": [], "reason": None}
        reason = REASONS.get(h.get("protected")) or ("Owned by another user" if h.get("foreign") else None)
        if reason or not h.get("closable", True):
            label = _label(_(reason or "This process cannot be closed from here"), "dim")
            lay.addWidget(label)
            row["reason"] = label
        else:
            term = _button(_("Close app"))
            term.clicked.connect(lambda _c=False, h=h: self.close_app(h, force=False))
            force = _button(_("Force close"))
            force.clicked.connect(lambda _c=False, h=h: self.close_app(h, force=True))
            lay.addWidget(term)
            lay.addWidget(force)
            row["buttons"] = [term, force]
        self.rows.append(row)
        return w

    # ---- actions ----

    def _confirm(self, text: str) -> bool:
        return QMessageBox.question(self, _("Processes using the dGPU"), text) == QMessageBox.Yes

    def close_app(self, h: dict, force: bool):
        fmt = (_("Force {name} (PID {pid}) to close? Unsaved work is lost.") if force
               else _("Ask {name} (PID {pid}) to close?"))
        if not self._confirm(fmt.format(name=h.get("comm", "?"), pid=h.get("pid"))):
            return
        pid, start = h.get("pid"), h.get("start")

        def done(r):
            if not isValid(self):
                return
            if isinstance(r, Exception):
                self.show_error(r)
            self.refresh()
        run_async(lambda: self.call("gpu_kill", pid=pid, start=start, force=force, timeout=30), done)

    def switch_now(self):
        if not self._confirm(_("Switch now closes every process below that can be closed and turns the dGPU off. "
                               "Unsaved work in them is lost.")):
            return
        self.switch_button.setEnabled(False)
        target = self.target

        def done(r):
            if not isValid(self):
                return
            self.switch_button.setEnabled(True)
            if self.main is not None:
                self.main.refresh()
            if isinstance(r, Exception):
                self.show_error(r)
                self.refresh()
            elif r.get("deferred"):
                self.refresh()
            else:
                self.close()
        run_async(lambda: self.call("gpu_switch_now", target=target, timeout=90), done)
