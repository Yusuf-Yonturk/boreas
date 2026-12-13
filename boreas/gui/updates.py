"""The Updates and files window: the BIOS builds ASUS offers for this model, the Boreas update channel and
the state of the files Boreas installed.

Nothing here runs in the background on its own. The BIOS list is asked from ASUS when the window is
opened (unless a list younger than a day is kept) or refreshed; only the model code is sent. Boreas never
downloads or installs a BIOS: Download opens the link in the browser."""

from __future__ import annotations

import html
import json
import time

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QApplication, QFrame, QHBoxLayout, QLabel, QPushButton, QScrollArea, QVBoxLayout,
                               QWidget)

from .. import firmware, sysfiles, update
from ..i18n import _, tr_msg
from .common import T, run_async, u, uv
from .scenes import SceneDialog
from .settings import _card, _label
from .widgets import Switch

CACHE_KEY = "bios_cache"
CACHE_SECONDS = 24 * 3600
GREEN, RED, YELLOW = "#3ecf6e", "#ff5c5c", "#f0b429"
BIOS_STATE = {firmware.UP_TO_DATE: ("Up to date", GREEN), firmware.UPDATE: ("Update available", RED),
              firmware.OLDER: ("Older than installed", None), firmware.UNKNOWN: ("Cannot check", None)}
FILE_COLOR = {sysfiles.OK: GREEN, sysfiles.MISSING: RED, sysfiles.DIFFERS: RED, sysfiles.WARNING: YELLOW,
              sysfiles.INFO: None}


def _button(text: str, slot) -> QPushButton:
    b = QPushButton(text)
    b.setObjectName("btn")
    b.setCursor(Qt.PointingHandCursor)
    b.clicked.connect(slot)
    return b


def _dot(color: str | None, state: str) -> QLabel:
    dot = QLabel("●")
    dot.setObjectName("dot")
    dot.setProperty("state", state)
    dot.setStyleSheet(f"color:{color or T['dim']};")
    dot.setFixedWidth(u(16))
    return dot


def _plain(text: str, name: str | None = None) -> QLabel:
    label = _label(text, name)
    label.setTextFormat(Qt.PlainText)  # remote text and paths: never rich text
    label.setWordWrap(True)
    return label


def _clear(layout) -> None:
    while layout.count():
        item = layout.takeAt(0)
        if item.widget() is not None:
            item.widget().deleteLater()


class UpdatesWindow(SceneDialog):
    def __init__(self, main):
        super().__init__(None, Qt.Window)
        self.main = main
        self.settings = main.settings
        self.model, self.build = firmware.identity()
        self.rog = firmware.is_rog()
        self.entries: list = []
        self.file_rows: list = []
        self._bios_token = self._files_token = None
        self.setObjectName("root")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setWindowIcon(main.windowIcon())
        self.setWindowTitle(_("Updates and files"))
        self.setModal(False)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(u(20), uv(18), u(20), uv(20))
        outer.setSpacing(uv(12))
        outer.addWidget(_label(_("Updates and files"), "title"))
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        body = QWidget()
        self.root_layout = QVBoxLayout(body)
        self.root_layout.setContentsMargins(0, 0, u(6), 0)
        self.root_layout.setSpacing(uv(12))
        scroll.setWidget(body)
        outer.addWidget(scroll, 1)
        self._build_bios()
        self._build_channel()
        self._build_files()
        self.root_layout.addStretch(1)
        self.setFixedWidth(u(620))
        self.resize(u(620), uv(760))

    # ---- BIOS ----

    def _build_bios(self):
        card, lay, self.bios_checked = _card(_("BIOS updates"), info=True)
        installed = (_("Installed build {build}").format(build=self.build) if self.build is not None
                     else _("Cannot check"))
        self.bios_identity = _plain(" · ".join(x for x in (self.model or "", installed) if x), "dim")
        lay.addWidget(self.bios_identity)
        lay.addWidget(_plain(_("Only the model code is sent to rog.asus.com, when you open or refresh this list."),
                             "dim"))
        self.bios_legend = self._legend()
        lay.addWidget(self.bios_legend)
        self.bios_state = _plain("", "dim")
        self.bios_state.hide()
        lay.addWidget(self.bios_state)
        self.bios_list = QVBoxLayout()
        self.bios_list.setSpacing(uv(6))
        lay.addLayout(self.bios_list)
        lay.addWidget(_plain(_("Boreas never installs a BIOS. Use AC power, do not interrupt the update, "
                               "and follow ASUS's EZ Flash steps."), "dim"))
        foot = QHBoxLayout()
        self.bios_refresh = _button(_("Refresh"), lambda: self.fetch_bios())
        self.bios_refresh.setEnabled(self.model is not None)
        foot.addWidget(self.bios_refresh)
        foot.addStretch(1)
        foot.addWidget(_button(_("All downloads on the ASUS support page"),
                               lambda: QDesktopServices.openUrl(QUrl(firmware.support_page(self.rog)))))
        lay.addLayout(foot)
        self.root_layout.addWidget(card)

    def _legend(self) -> QWidget:
        """What the dot colors mean (the rows also say it in words)."""
        legend = QWidget()
        h = QHBoxLayout(legend)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(u(6))
        for state in (firmware.UP_TO_DATE, firmware.UPDATE, firmware.UNKNOWN):
            text, color = BIOS_STATE[state]
            h.addWidget(_dot(color, state))
            h.addWidget(_plain(_(text), "dim"))
            h.addSpacing(u(8))
        h.addStretch(1)
        return legend

    def _cache(self) -> dict | None:
        try:
            data = json.loads(str(self.settings.value(CACHE_KEY, "") or ""))
        except ValueError:
            return None
        if not isinstance(data, dict) or data.get("model") != self.model or not isinstance(data.get("entries"), list):
            return None
        return data

    def open_bios(self):
        """On open: a list younger than a day is shown as it is, else ASUS is asked."""
        cached = self._cache()
        if cached and 0 <= time.time() - float(cached.get("fetched_at", 0)) < CACHE_SECONDS:
            self.show_bios(cached["entries"], cached["fetched_at"])
        elif self.model is not None:
            self.fetch_bios()
        else:
            self._bios_message(_("No BIOS list was found for this model."))

    def fetch_bios(self):
        if self.model is None:
            return
        token = self._bios_token = object()
        model, rog = self.model, self.rog
        self._bios_message(_("Checking ASUS…"))
        self.bios_refresh.setEnabled(False)

        def done(result):
            if self._bios_token is not token:
                return
            self.bios_refresh.setEnabled(True)
            if isinstance(result, Exception):
                cached = self._cache()
                if cached:  # the last answer stays on screen
                    self.show_bios(cached["entries"], cached["fetched_at"])
                self._bios_message(_("Could not reach ASUS: {error}").format(error=tr_msg(str(result))))
                return
            now = time.time()
            self.settings.setValue(CACHE_KEY, json.dumps({"model": model, "fetched_at": now, "entries": result}))
            self.show_bios(result, now)
        run_async(lambda: firmware.fetch_bios(model, rog), done)

    def _bios_message(self, text: str):
        self.bios_state.setText(text)
        self.bios_state.setVisible(bool(text))

    def show_bios(self, entries: list, fetched_at=None):
        self.entries = [e for e in entries if isinstance(e, dict) and not e.get("windows")]
        _clear(self.bios_list)
        if fetched_at:
            self.bios_checked.setText(_("Checked {time}").format(
                time=time.strftime("%Y-%m-%d %H:%M", time.localtime(float(fetched_at)))))
        self._bios_message("" if self.entries else _("No BIOS list was found for this model."))
        heading_done = False
        for e in self.entries:
            if e.get("firmware") and not heading_done:
                self.bios_list.addWidget(_plain(_("Keyboard firmware"), "h2"))
                heading_done = True
            self.bios_list.addWidget(self._bios_row(e))

    def _bios_row(self, e: dict) -> QFrame:
        state = firmware.state(e, self.build)
        text, color = BIOS_STATE[state]
        row = QFrame()
        row.setObjectName("biosrow")
        row.setProperty("state", state)
        row.setProperty("latest", bool(e.get("latest")))
        h = QHBoxLayout(row)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(u(8))
        h.addWidget(_dot(color, state), 0, Qt.AlignTop)
        info = QVBoxLayout()
        info.setSpacing(0)
        title = _plain(f"{e.get('title', '')} {e.get('version', '')}".strip())
        if e.get("latest"):  # the newest build of its group
            title.setStyleSheet("font-weight:600;")
        info.addWidget(title)
        newest = _("Newest") if e.get("latest") else ""
        info.addWidget(_plain(" · ".join(x for x in (newest, e.get("date"), e.get("size"), _(text)) if x), "dim"))
        h.addLayout(info, 1)
        if e.get("notes"):
            # remote text: escaped, so leftover markup shows as text and is never rendered
            row.setToolTip("<p>" + html.escape(str(e["notes"])).replace("\n", "<br>") + "</p>")
            row.setToolTipDuration(-1)
        url = firmware.safe_url(e.get("url"))
        if url:
            h.addWidget(_button(_("Download"), lambda _c=False, url=url: QDesktopServices.openUrl(QUrl(url))))
        if e.get("sha256"):
            b = _button(_("Copy checksum"), lambda _c=False, s=e["sha256"]: QApplication.clipboard().setText(s))
            b.setToolTip(e["sha256"])
            h.addWidget(b)
        return row

    # ---- Boreas updates ----

    def _build_channel(self):
        card, lay, _info = _card(_("Boreas updates"))
        line = QHBoxLayout()
        line.addWidget(_label(_("Receive beta versions")))
        line.addStretch(1)
        self.beta = Switch(44, 24)
        self.beta.clicked.connect(self.set_beta)
        line.addWidget(self.beta)
        self.beta_line = QWidget()
        self.beta_line.setLayout(line)
        line.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.beta_line)
        self.beta_text = _plain(_("Betas are test builds and can have bugs. They install like normal updates."), "dim")
        lay.addWidget(self.beta_text)
        self.packaged_text = _plain("", "dim")
        lay.addWidget(self.packaged_text)
        self.root_layout.addWidget(card)
        self.render_channel()

    def render_channel(self):
        owner = update.packaged()
        self.beta_line.setVisible(not owner)
        self.beta_line.setEnabled(not owner)
        self.beta_text.setVisible(not owner)
        self.packaged_text.setText(_("Updated by your package manager ({owner}).").format(owner=owner) if owner else "")
        self.packaged_text.setVisible(bool(owner))
        self.beta.setChecked(self.main._update_channel() == "beta")

    def set_beta(self):
        self.main.set_update_channel("beta" if self.beta.isChecked() else "stable")
        self.render_channel()

    # ---- system files ----

    def _build_files(self):
        card = QFrame()
        card.setObjectName("card")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(u(20), uv(14), u(20), uv(14))
        lay.setSpacing(uv(8))
        head = QHBoxLayout()
        self.files_toggle = QPushButton(_("System files"))
        self.files_toggle.setObjectName("fanbtn")
        self.files_toggle.setCheckable(True)
        self.files_toggle.setCursor(Qt.PointingHandCursor)
        self.files_toggle.toggled.connect(lambda on: self.files_body.setVisible(on))
        head.addWidget(self.files_toggle)
        self.files_summary = _plain("", "dim")
        head.addWidget(self.files_summary, 1)
        self.recheck = _button(_("Recheck"), self.check_files)
        head.addWidget(self.recheck)
        lay.addLayout(head)
        self.files_body = QWidget()
        self.files_list = QVBoxLayout(self.files_body)
        self.files_list.setContentsMargins(0, 0, 0, 0)
        self.files_list.setSpacing(uv(6))
        self.files_body.hide()
        lay.addWidget(self.files_body)
        hint = _plain(_("To repair, run sudo ./install.sh in the Boreas folder. Package installs: reinstall the "
                        "package."), "dim")
        hint.setTextInteractionFlags(Qt.TextSelectableByMouse)
        lay.addWidget(hint)
        self.files_card = card
        self.root_layout.addWidget(card)

    def check_files(self):
        token = self._files_token = object()
        status = dict(self.main.status) if self.main.status and not self.main.status_error else None
        self.recheck.setEnabled(False)

        def done(result):
            if self._files_token is not token:
                return
            self.recheck.setEnabled(True)
            if isinstance(result, Exception):
                self.files_summary.setText(str(result))
                return
            self.show_files(result)
        run_async(lambda: sysfiles.check(status), done)

    def show_files(self, rows: list):
        self.file_rows = rows
        _clear(self.files_list)
        for r in rows:
            self.files_list.addWidget(self._file_row(r))
        bad = sysfiles.problems(rows)
        worst = RED if any(r["state"] in (sysfiles.MISSING, sysfiles.DIFFERS) for r in bad) else YELLOW
        self.files_toggle.setStyleSheet(f"color:{worst}; font-weight:600;" if bad else "")
        self.files_toggle.setProperty("problem", bool(bad))
        self.files_summary.setText("" if bad else _("All files are in place."))
        self.files_toggle.setChecked(bool(bad))
        self.files_body.setVisible(bool(bad))

    def _file_row(self, r: dict) -> QWidget:
        row = QWidget()
        row.setProperty("state", r["state"])
        h = QHBoxLayout(row)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(u(8))
        h.addWidget(_dot(FILE_COLOR.get(r["state"]), r["state"]), 0, Qt.AlignTop)
        col = QVBoxLayout()
        col.setSpacing(0)
        label = r["label"]
        col.addWidget(_plain(_(label).format(owner=r["path"]) if "{owner}" in label else _(label)))
        detail = " · ".join(x for x in (r["path"] if "{owner}" not in label else "",
                                         _(r["detail"]) if r["detail"] else "") if x)
        if detail:
            d = _plain(detail, "dim")
            d.setTextInteractionFlags(Qt.TextSelectableByMouse)
            col.addWidget(d)
        h.addLayout(col, 1)
        if r["id"] == "handover" and r["detail"] == "Enable Boreas":
            # the main window asks first and says what is masked and how to undo it
            h.addWidget(_button(_("Enable Boreas"), self.main.offer_setup))
        return row

    # ---- showing ----

    def reveal(self):
        self.render_channel()
        self.open_bios()
        self.check_files()
        if self.isMinimized():
            self.showNormal()
        else:
            self.show()
        self.raise_()
        self.activateWindow()
