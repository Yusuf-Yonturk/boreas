"""Dictation in the GUI: records with pw-record, turns the speech into text with whisper-cli and types it
through the desktop's RemoteDesktop portal. Off until the user turns it on in Settings. Everything runs in
the user's own process; the root service is not involved. Audio and text are never logged."""

from __future__ import annotations

import os
import shutil

from PySide6.QtCore import QObject, QProcess, Qt, QTimer, Signal
from PySide6.QtWidgets import (QComboBox, QFrame, QHBoxLayout, QLabel, QProgressBar, QPushButton, QSizePolicy,
                               QVBoxLayout)

from shiboken6 import isValid

from .. import dictation as D, i18n, portal
from ..i18n import _
from .common import run_async, u, uv
from .widgets import Switch

TEST_SECONDS = 3
MIN_BYTES = int(D.RATE * 2 * 0.3)     # under 0.3 s of audio is ignored
SILENCE_BYTES = int(D.RATE * 2 * D.SILENCE_SECONDS)


def size_text(size: int) -> str:
    return f"{round(size / 1_000_000)} MB"


class DictationController(QObject):
    """One per app (the main window owns it). state: idle, listening, transcribing, typing."""

    state_changed = Signal(str)
    text_ready = Signal(str)
    error = Signal(str)
    shortcut_changed = Signal(str)
    progress = Signal(int, int)
    download_done = Signal(object)     # None when the model is in place, else the error text
    _event = Signal(str, object, object)   # from the shortcut thread: name, value, the listener it came from

    def __init__(self, settings, parent=None):
        super().__init__(parent)
        self.settings = settings
        self.state = "idle"
        self.proc: QProcess | None = None
        self.pcm = bytearray()
        self.test = False
        self.heard = False
        self.listener = None
        self.trigger = ""
        self.shortcut_error = False   # the portal refused or is missing: only the Dictate buttons remain
        self.stopping = False         # stop() asked pw-record to end; any other end is a failure
        self.downloading = False
        self.typer = portal.type_text
        self.listener_factory = portal.ShortcutListener
        self._event.connect(self._on_event, Qt.QueuedConnection)
        self._limit = QTimer(self)
        self._limit.setSingleShot(True)
        self._limit.timeout.connect(self.stop)

    # ---- settings ----

    def config(self) -> dict:
        return D.sanitize({k: self.settings.value(k) for k in D.DEFAULTS})

    def set_value(self, key: str, value) -> None:
        clean = D.sanitize(dict(self.config(), **{key: value}))
        self.settings.setValue(key, clean[key])
        self.settings.sync()
        if key in ("dictation_enabled", "dictation_mode"):
            self.apply()

    def problem(self) -> str:
        """Why dictation cannot run now (English text), or ''."""
        if not D.find_binary():
            return "whisper-cli not found: install whisper-cpp"
        if not D.installed(self.config()["dictation_model"]):
            return "Model not downloaded"
        return ""

    def apply(self) -> None:
        """Binds the shortcut while dictation is on; lets it go when off."""
        on = self.config()["dictation_enabled"]
        if not on:
            self._stop_listener()
            if self.state == "listening":
                self.stop()
            return
        if self.listener is None and not os.environ.get("BOREAS_NO_PORTAL"):
            mine = []   # each event carries its listener, so a stopped one's late events are dropped
            self.listener = self.listener_factory(
                lambda name, value: self._event.emit(name, value, mine[0] if mine else None))
            mine.append(self.listener)
            if self.shortcut_error:
                self.shortcut_error = False
                self.shortcut_changed.emit(self.trigger)
            self.listener.start()

    def _stop_listener(self) -> None:
        if self.listener is not None:
            self.listener.stop()
            self.listener = None
        if self.trigger:
            self.trigger = ""
            self.shortcut_changed.emit("")

    def _on_event(self, name, value, source=None) -> None:
        if self.listener is None or (source is not None and source is not self.listener):
            return
        mode = self.config()["dictation_mode"]
        if name == "bound":
            self.trigger = value or ""
            self.shortcut_changed.emit(self.trigger)
        elif name == "pressed":
            if mode == "hold":
                self.start()
            else:
                self.toggle()
        elif name == "released" and mode == "hold":
            self.stop()
        elif name == "error":
            self.listener = None
            self.trigger = ""
            self.shortcut_error = True
            self.shortcut_changed.emit("")

    def shutdown(self) -> None:
        self._stop_listener()
        if self.proc is not None:
            self.stopping = True
            self.proc.kill()

    # ---- recording ----

    def _set_state(self, state: str) -> None:
        self.state = state
        self.state_changed.emit(state)

    def toggle(self) -> None:
        if self.state == "listening":
            self.stop()
        elif self.state == "idle":
            self.start()

    def start(self, test: bool = False) -> bool:
        if self.state != "idle":
            return False
        problem = self.problem()
        if problem:
            self.error.emit(_(problem))
            return False
        program = os.environ.get("BOREAS_PWRECORD") or shutil.which("pw-record")
        if not program:
            self.error.emit(_("pw-record not found: install pipewire"))
            return False
        cfg = self.config()
        argv = D.record_command(cfg["dictation_source"], program)
        self.pcm = bytearray()
        self.test = test
        self.heard = False
        self.stopping = False
        proc = QProcess(self)
        proc.setProgram(argv[0])
        proc.setArguments(argv[1:])
        proc.setProcessChannelMode(QProcess.SeparateChannels)
        proc.readyReadStandardOutput.connect(self._read)
        proc.finished.connect(self._finished)
        proc.errorOccurred.connect(self._failed)
        self.proc = proc
        self._set_state("listening")
        proc.start()
        self._limit.start(1000 * (TEST_SECONDS if test else cfg["dictation_max_seconds"]))
        return True

    def _read(self) -> None:
        if self.proc is None:
            return
        data = bytes(self.proc.readAllStandardOutput())
        self.pcm += data
        if self.test or self.config()["dictation_mode"] != "toggle" or not data:
            return
        # pressed to start: stops by itself after a pause in the speech
        if D.rms_dbfs(data) > D.SILENCE_DBFS:
            self.heard = True
        elif self.heard and len(self.pcm) >= SILENCE_BYTES \
                and D.rms_dbfs(bytes(self.pcm[-SILENCE_BYTES:])) < D.SILENCE_DBFS:
            self.stop()

    def stop(self) -> None:
        if self.state != "listening" or self.proc is None:
            return
        self._limit.stop()
        self.stopping = True
        self.proc.terminate()

    def _failed(self, err) -> None:
        if err == QProcess.FailedToStart and self.proc is not None:
            self._limit.stop()
            self.proc.deleteLater()
            self.proc = None
            self.pcm = bytearray()
            self._set_state("idle")
            self.error.emit(_("Dictation failed: {error}").format(error="pw-record"))

    def _finished(self, *_args) -> None:
        if self.proc is None:
            return
        self._limit.stop()
        self.pcm += bytes(self.proc.readAllStandardOutput())
        failed = not self.stopping and len(self.pcm) < MIN_BYTES   # pw-record ended by itself with no audio
        if failed:
            lines = bytes(self.proc.readAllStandardError()).decode("utf-8", "replace").strip().splitlines()
            detail = lines[-1].strip()[:200] if lines else f"pw-record exit {self.proc.exitCode()}"
        self.proc.deleteLater()
        self.proc = None
        pcm, self.pcm = bytes(self.pcm), bytearray()
        if len(pcm) < MIN_BYTES:
            self._set_state("idle")
            if failed:
                self.error.emit(_("Dictation failed: {error}").format(error=detail))
            return
        cfg = self.config()
        binary = D.find_binary()
        model = D.model_path(cfg["dictation_model"])
        lang = D.language(cfg["dictation_language"], i18n.current)
        threads = cfg["dictation_threads"]
        self._set_state("transcribing")
        run_async(lambda: D.transcribe(pcm, binary, model, lang, threads), self._transcribed)

    def _transcribed(self, res) -> None:
        if isinstance(res, Exception):
            self._set_state("idle")
            self.error.emit(_("Dictation failed: {error}").format(error=str(res)))
            return
        self.text_ready.emit(res)
        if self.test or not res:
            self._set_state("idle")
            return
        self._set_state("typing")
        token = str(self.settings.value("dictation_portal_token", "") or "")
        run_async(lambda: self.typer(res + " ", token), self._typed)

    def _typed(self, res) -> None:
        self._set_state("idle")
        if isinstance(res, portal.PortalDenied):
            self.error.emit(_("Typing needs permission from the desktop"))
        elif isinstance(res, Exception):
            self.error.emit(_("Dictation failed: {error}").format(error=str(res)))
        elif isinstance(res, str):
            self.settings.setValue("dictation_portal_token", res)
            self.settings.sync()

    # ---- model ----

    def download(self) -> None:
        if self.downloading:
            return
        self.downloading = True
        name = self.config()["dictation_model"]
        run_async(lambda: D.download_model(name, progress=lambda done, total: self.progress.emit(done, total)),
                  self._downloaded)

    def _downloaded(self, res) -> None:
        self.downloading = False
        if isinstance(res, D.ChecksumError):
            self.download_done.emit(_("Download failed: the file did not match its checksum"))
        elif isinstance(res, Exception):
            self.download_done.emit(_("Download failed: {error}").format(error=str(res)))
        else:
            self.download_done.emit(None)


def _combo() -> QComboBox:
    combo = QComboBox()
    combo.setCursor(Qt.PointingHandCursor)
    combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
    combo.setMinimumContentsLength(6)
    combo.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
    return combo


def _dim(text: str = "") -> QLabel:
    label = QLabel(text)
    label.setObjectName("dim")
    label.setTextFormat(Qt.PlainText)
    label.setWordWrap(True)
    return label


class DictationCard(QFrame):
    """The Dictation card in Settings. Reads and writes its own settings; never sends a service command."""

    def __init__(self, controller: DictationController):
        super().__init__()
        self.c = controller
        self.message = ""   # the last test result or error, kept until something else happens
        self.setObjectName("card")
        cfg = controller.config()
        lay = QVBoxLayout(self)
        lay.setContentsMargins(u(20), uv(14), u(20), uv(14))
        lay.setSpacing(uv(8))

        head = QHBoxLayout()
        head.setSpacing(u(8))
        title = QLabel(_("Dictation"))
        title.setObjectName("h2")
        head.addWidget(title)
        head.addStretch(1)
        head.addWidget(_dim(_("Audio stays on this computer")))
        self.enabled = Switch(44, 24)
        self.enabled.setChecked(cfg["dictation_enabled"])
        self.enabled.clicked.connect(lambda: self._set("dictation_enabled", self.enabled.isChecked()))
        head.addWidget(self.enabled)
        lay.addLayout(head)

        self.row_labels: list[QLabel] = []  # one label column: the drop-downs start at the same edge
        self.body = QFrame()
        body = QVBoxLayout(self.body)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(uv(8))

        line = QHBoxLayout()
        line.setSpacing(u(12))
        line.addWidget(self._row_label(_("Model")))
        self.model = _combo()
        for name, (_file, _sha, size) in D.MODELS.items():
            self.model.addItem(f"{name.capitalize()} · {size_text(size)}", name)
        self.model.setCurrentIndex(self.model.findData(cfg["dictation_model"]))
        self.model.activated.connect(lambda i: self._set("dictation_model", self.model.itemData(i)))
        line.addWidget(self.model)
        self.download_button = QPushButton(_("Download"))
        self.download_button.setObjectName("btn")
        self.download_button.setCursor(Qt.PointingHandCursor)
        self.download_button.clicked.connect(self._download)
        line.addWidget(self.download_button)
        self.test_button = QPushButton(_("Test"))
        self.test_button.setObjectName("btn")
        self.test_button.setCursor(Qt.PointingHandCursor)
        self.test_button.clicked.connect(lambda: self.c.start(test=True))
        line.addWidget(self.test_button)
        self.dictate_button = QPushButton(_("Dictate"))
        self.dictate_button.setObjectName("btn")
        self.dictate_button.setCursor(Qt.PointingHandCursor)
        self.dictate_button.clicked.connect(self.c.toggle)
        line.addWidget(self.dictate_button)
        body.addLayout(line)
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(uv(6))
        self.bar.hide()
        body.addWidget(self.bar)

        line = QHBoxLayout()
        line.setSpacing(u(12))
        line.addWidget(self._row_label(_("Recognition language")))
        self.language = _combo()
        self.language.addItem(_("Same as Boreas"), "ui")
        self.language.addItem(_("Auto"), "auto")
        for code, native in i18n.LANGUAGES.items():
            whisper = D.WHISPER_CODES.get(code, code)
            if self.language.findData(whisper) < 0:  # zh_TW is whisper's zh, already listed
                self.language.addItem(native, whisper)
        self.language.setCurrentIndex(max(0, self.language.findData(cfg["dictation_language"])))
        self.language.activated.connect(lambda i: self._set("dictation_language", self.language.itemData(i)))
        line.addWidget(self.language)
        self.mode = _combo()
        self.mode.addItem(_("Hold to talk"), "hold")
        self.mode.addItem(_("Press to start and stop"), "toggle")
        self.mode.setCurrentIndex(self.mode.findData(cfg["dictation_mode"]))
        self.mode.activated.connect(lambda i: self._set("dictation_mode", self.mode.itemData(i)))
        line.addWidget(self.mode)
        body.addLayout(line)

        line = QHBoxLayout()
        line.setSpacing(u(12))
        line.addWidget(self._row_label(_("Microphone")))
        self.source = _combo()
        self._fill_sources([])
        self.source.activated.connect(lambda i: self._set("dictation_source", self.source.itemData(i)))
        line.addWidget(self.source)
        body.addLayout(line)

        self.state_label = _dim()
        body.addWidget(self.state_label)
        self.shortcut_label = _dim()
        body.addWidget(self.shortcut_label)
        self.permission_hint = _dim(_("Typing needs permission from the desktop"))
        body.addWidget(self.permission_hint)
        lay.addWidget(self.body)

        controller.state_changed.connect(self._state)
        controller.text_ready.connect(self._text)
        controller.error.connect(self._error)
        controller.shortcut_changed.connect(self._shortcut)
        controller.progress.connect(self._progress)
        controller.download_done.connect(self._download_done)
        self._sources_asked = False
        self._shortcut(controller.trigger)
        self.refresh()


    def _row_label(self, text: str) -> QLabel:
        label = QLabel(text)
        self.row_labels.append(label)
        return label

    def showEvent(self, event):
        # measured when shown: the window's style sheet sets the font the labels are drawn in
        for label in self.row_labels:
            label.setMinimumWidth(0)
        width = max(label.sizeHint().width() for label in self.row_labels)
        for label in self.row_labels:
            label.setMinimumWidth(width)
        super().showEvent(event)
    def _fill_sources(self, sources: list) -> None:
        current = self.c.config()["dictation_source"]
        self.source.clear()
        self.source.addItem(_("Default"), "default")
        for name, description in sources:
            self.source.addItem(description, name)
        if self.source.findData(current) < 0:
            self.source.addItem(current, current)
        self.source.setCurrentIndex(self.source.findData(current))

    def _sources_read(self, res) -> None:
        if isinstance(res, list) and isValid(self):
            self._fill_sources(res)

    def _set(self, key, value) -> None:
        self.message = ""
        self.c.set_value(key, value)
        self.refresh()

    def refresh(self) -> None:
        """Draws the state of the switch, the model and whisper-cli."""
        on = self.c.config()["dictation_enabled"]
        self.body.setEnabled(on)
        if on and not self._sources_asked:  # pw-dump only once dictation is on
            self._sources_asked = True
            run_async(D.list_sources, self._sources_read)
        problem = self.c.problem()
        # the model can be fetched before whisper-cpp is installed
        missing_model = not D.installed(self.c.config()["dictation_model"])
        self.download_button.setVisible(missing_model or self.c.downloading)
        self.download_button.setEnabled(not self.c.downloading)
        self.test_button.setEnabled(not problem and self.c.state == "idle")
        self.dictate_button.setEnabled(not problem and self.c.state in ("idle", "listening"))
        if self.c.state == "idle":
            self.state_label.setText(self.message or (_(problem) if problem else _("Ready")))

    def _download(self) -> None:
        self.bar.setRange(0, 0)
        self.bar.show()
        self.c.download()
        self.refresh()

    def _progress(self, done: int, total: int) -> None:
        if total > 0:
            self.bar.setRange(0, 1000)
            self.bar.setValue(int(1000 * done / total))

    def _download_done(self, error) -> None:
        self.bar.hide()
        self.message = error or ""
        self.refresh()

    def _state(self, state: str) -> None:
        texts = {"listening": _("Listening..."), "transcribing": _("Transcribing...")}
        if state in texts:
            self.message = ""
            self.state_label.setText(texts[state])
        self.refresh()

    def _text(self, text: str) -> None:
        if self.c.test:  # the test result stays on the card; it is typed nowhere
            self.message = text or "-"
            self.state_label.setText(self.message)

    def _error(self, text: str) -> None:
        self.message = text
        self.state_label.setText(text)

    def _shortcut(self, trigger: str) -> None:
        if trigger:
            text = _("Shortcut: {key}").format(key=trigger)
        elif self.c.shortcut_error:
            text = _("Shortcut not available: use the Dictate button")
        else:
            text = ""
        self.shortcut_label.setText(text)
        self.shortcut_label.setVisible(bool(text))
