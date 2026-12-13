"""The Diagnostics window: the text a bug report needs, shown before anything leaves this computer.

The service builds it (root reads the whole journal and the kernel log) and scrubs the machine's ids;
this window scrubs it again with the user's own names, and only that text reaches the clipboard, a file
or the browser. Boreas sends nothing: Report a bug copies the text and opens GitHub's issue form with
three short fields (model, system, version) in the address."""

from __future__ import annotations

import os
import urllib.parse

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices, QFontDatabase
from PySide6.QtWidgets import (QApplication, QFileDialog, QHBoxLayout, QPlainTextEdit, QPushButton, QVBoxLayout)

from .. import __version__, diagnostics, hw, sysinfo, update
from ..client import DaemonError
from ..i18n import _
from .common import run_async, u, uv
from .scenes import SceneDialog
from .settings import _label

MAX_URL = 2000


def issue_url() -> str:
    """The prefilled bug form: only short fields, the dump itself is far too big for an address."""
    def field(text, limit=60):
        return urllib.parse.quote(" ".join(str(text or "").split())[:limit], safe="")
    system = ", ".join(x for x in (sysinfo._os_release(), hw.read("/proc/sys/kernel/osrelease")) if x)
    url = (f"https://github.com/{update.REPO}/issues/new?template=bug_report.yml"
           f"&model={field(hw.model())}&system={field(system)}&version={field(__version__, 40)}")
    return url if len(url) <= MAX_URL else url[:url.index("&model=")]


def _button(text: str, slot) -> QPushButton:
    b = QPushButton(text)
    b.setObjectName("btn")
    b.setCursor(Qt.PointingHandCursor)
    b.clicked.connect(slot)
    return b


class DiagnosticsDialog(SceneDialog):
    def __init__(self, main):
        super().__init__(None, Qt.Window)
        self.main = main
        self.text = ""
        self._token = None
        self.setObjectName("root")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setWindowIcon(main.windowIcon())
        self.setWindowTitle(_("Diagnostics"))
        self.setModal(False)

        root = QVBoxLayout(self)
        root.setContentsMargins(u(20), uv(18), u(20), uv(20))
        root.setSpacing(uv(10))
        root.addWidget(_label(_("Diagnostics"), "title"))
        hint = _label(_("Nothing is sent by Boreas. Check the text before you share it."), "dim")
        hint.setWordWrap(True)
        root.addWidget(hint)
        self.view = QPlainTextEdit()
        self.view.setReadOnly(True)
        self.view.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.view.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        root.addWidget(self.view, 1)
        self.message = _label("", "dim")
        self.message.setTextFormat(Qt.PlainText)
        self.message.setWordWrap(True)
        self.message.hide()
        root.addWidget(self.message)

        foot = QHBoxLayout()
        foot.setSpacing(u(10))
        self.copy_button = _button(_("Copy"), self.copy)
        self.save_button = _button(_("Save…"), self.save)
        self.report_button = _button(_("Report a bug"), self.report)
        self.close_button = _button(_("Close"), self.close)
        for b in (self.copy_button, self.save_button, self.report_button):
            foot.addWidget(b)
        foot.addStretch(1)
        foot.addWidget(self.close_button)
        root.addLayout(foot)
        self.resize(u(760), uv(640))

    def _say(self, text: str):
        self.message.setText(text)
        self.message.setVisible(bool(text))

    def _ready(self, on: bool):
        for b in (self.copy_button, self.save_button, self.report_button):
            b.setEnabled(on)

    def load(self):
        token = self._token = object()
        self.view.setPlainText(_("Collecting…"))
        self._say("")
        self._ready(False)
        status = dict(self.main.status) if self.main.status and not self.main.status_error else None

        def fetch():
            try:
                return sysinfo.scrub(self.main.call("diagnostics", timeout=40)["text"]), ""
            except DaemonError as e:
                if diagnostics.service_too_old(e):  # running, but started before an update
                    return (sysinfo.scrub(diagnostics.build_local(status, diagnostics.SERVICE_OLD)),
                            _("Restart the service to use the new version"))
                return (sysinfo.scrub(diagnostics.build_local(status)),
                        _("The service is not running: only the system part is shown."))

        def done(result):
            if self._token is not token:
                return
            if isinstance(result, Exception):
                self.view.setPlainText("")
                self._say(str(result))
                return
            self.text, note = result
            self.view.setPlainText(self.text)
            self._say(note)
            self._ready(True)
        run_async(fetch, done)

    def copy(self):
        QApplication.clipboard().setText(self.text)

    def save(self):
        path, _filter = QFileDialog.getSaveFileName(self, _("Save…"),
                                                    os.path.expanduser("~/boreas-diagnostics.txt"))
        if not path:
            return
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.fchmod(fd, 0o600)  # a file that was there before keeps no wider mode
                data = self.text.encode("utf-8")
                while data:
                    data = data[os.write(fd, data):]
            finally:
                os.close(fd)
        except OSError as e:
            self._say(_("Could not save the file: {error}").format(error=e.strerror or e))
            return
        self._say(_("Saved to {path}").format(path=path))

    def report(self):
        QApplication.clipboard().setText(diagnostics.for_issue(self.text))
        QDesktopServices.openUrl(QUrl(issue_url()))
        self._say(_("The diagnostics are copied. Paste them into the Diagnostics box of the new issue."))

    def reveal(self):
        self.load()
        if self.isMinimized():
            self.showNormal()
        else:
            self.show()
        self.raise_()
        self.activateWindow()
