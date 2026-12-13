"""The virtual microphone window: the chain's choices, kept in the user's QSettings ("mic_chain").

The chain runs in the user's session (boreas/micchain.py); this window never asks the Boreas service for
anything. A change of a value goes to the running chain live; adding or removing a part restarts it."""

from __future__ import annotations

import json
import subprocess

from PySide6.QtCore import QCoreApplication, QObject, QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtWidgets import (QComboBox, QFrame, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QVBoxLayout,
                               QWidget)

from .. import micchain
from ..i18n import _
from .common import run_async, u, uv
from .scenes import SceneDialog
from .widgets import Switch, ValueSlider, hint, info_icon, scroll_page

DEBOUNCE_MS = 300
EQ_LABELS = ("100 Hz", "400 Hz", "1 kHz", "3 kHz", "8 kHz")


def preset_names() -> list:
    return [("flat", _("Flat")), ("voice", _("Voice")), ("bright", _("Bright")), ("warm", _("Warm")),
            ("bass_cut", _("Bass cut")), ("custom", _("Custom"))]


class MicController(QObject):
    """The stored choices and the running chain. One per main window, shared by Settings and the window."""

    changed = Signal()

    def __init__(self, settings, service=None, plugins=None):
        super().__init__()
        self.settings = settings
        self.service = service or micchain.MicService()
        # plugins given here (tests) stay as given; otherwise the folders are looked at again on reveal
        self._scan = micchain.plugins_available if plugins is None else (lambda: dict(plugins))
        self.plugins = self._scan()
        self.cfg = micchain.sanitize(settings.value("mic_chain", ""))
        self.state = "stopped"       # stopped, live, restarted, failed, down (stopped from outside)
        self._busy = False
        self.testing = False
        self._again = False
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(DEBOUNCE_MS)
        self._timer.timeout.connect(self.apply_now)
        self.listener: subprocess.Popen | None = None
        app = QCoreApplication.instance()
        if app is not None:
            # the loopback plays into the speakers: it never outlives the app
            app.aboutToQuit.connect(self.stop_listening)

    def stop_listening(self):
        if self.listener is not None:
            self.listen(False)

    def save(self):
        self.settings.setValue("mic_chain", json.dumps(self.cfg, sort_keys=True))
        self.settings.sync()

    def update(self, **changes):
        """Store the change at once; the chain follows a moment later (a dragged slider sends many)."""
        before = self.cfg["enabled"]
        self.cfg = micchain.sanitize({**self.cfg, **changes})
        self.save()
        if self.cfg["enabled"] or before:
            self._timer.start()
        self.changed.emit()

    def reset(self):
        keep = {key: self.cfg[key] for key in ("enabled", "autostart", "source")}
        self.cfg = micchain.sanitize({**micchain.DEFAULTS, **keep})
        self.save()
        if self.cfg["enabled"]:
            self._timer.start()
        self.changed.emit()

    def apply_now(self):
        self._timer.stop()
        if self._busy:
            self._again = True
            return
        self._busy = True
        cfg, plugins, service = dict(self.cfg), dict(self.plugins), self.service
        run_async(lambda: service.apply(cfg, plugins), self._applied)

    def _applied(self, result):
        self._busy = False
        self.state = result if isinstance(result, str) else "failed"
        if self._again:
            self._again = False
            self.apply_now()
        self.changed.emit()

    def resume(self):
        """At the start of the app: a chain left on is started again (a stopped one stays stopped)."""
        if self.cfg["enabled"]:
            self.apply_now()

    def set_autostart(self, on: bool):
        """Goes through apply, one at a time with the other changes: enabling and disabling the unit can
        never cross. While the microphone is off only the choice is kept (and the unit stays disabled)."""
        self.update(autostart=bool(on))

    def refresh(self):
        """On opening the window: look for newly installed plugins, and start again a chain that was
        stopped from outside (PipeWire restarted, for example)."""
        scan, service, enabled = self._scan, self.service, self.cfg["enabled"]

        def check():
            return scan(), (service.is_active() if enabled else None)

        def done(result):
            if not isinstance(result, tuple):
                return
            plugins, active = result
            if isinstance(plugins, dict):
                self.plugins = plugins
            if (active is False and self.cfg["enabled"] and not self._busy
                    and self.state in ("live", "restarted")):
                self.state = "down"
                self.apply_now()
            self.changed.emit()
        run_async(check, done)

    def status_text(self) -> str:
        if self.cfg["enabled"] and self.state == "failed":
            return _("Could not start the audio chain")
        if self.cfg["enabled"] and self.state in ("live", "restarted"):
            return _("Running as Boreas Microphone")
        return _("Stopped")

    def test(self):
        """Records three seconds of the virtual microphone and plays them back."""
        if self.testing or not self.cfg["enabled"]:
            return
        self.testing = True
        self.changed.emit()

        def done(_result):
            self.testing = False
            self.changed.emit()
        run_async(micchain.test_recording, done)

    # ---- listening ----

    def listening(self) -> bool:
        return self.listener is not None and self.listener.poll() is None

    def listen(self, on: bool):
        if on and not self.listening():
            try:
                self.listener = subprocess.Popen(micchain.listen_argv(), stdin=subprocess.DEVNULL,
                                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except OSError:
                self.listener = None
        elif not on and self.listener is not None:
            self.listener.terminate()
            try:
                self.listener.wait(2)
            except subprocess.TimeoutExpired:
                self.listener.kill()
            self.listener = None
        self.changed.emit()


def controller(main) -> MicController:
    """The main window's controller, made on first use."""
    mic = getattr(main, "mic", None)
    if mic is None:
        mic = main.mic = MicController(main.settings)
    return mic


def resume_at_start(main) -> None:
    controller(main).resume()


def _combo() -> QComboBox:
    combo = QComboBox()
    combo.setCursor(Qt.PointingHandCursor)
    combo.setSizeAdjustPolicy(QComboBox.AdjustToContents)
    return combo


def _section(title: str):
    frame = QFrame()
    frame.setObjectName("card")
    lay = QVBoxLayout(frame)
    lay.setContentsMargins(u(20), uv(12), u(20), uv(12))
    lay.setSpacing(uv(4))
    head = QHBoxLayout()
    head.setSpacing(u(10))
    label = QLabel(title)
    label.setObjectName("h2")
    head.addWidget(label)
    head.addStretch(1)
    lay.addLayout(head)
    return frame, lay, head


class MicWindow(SceneDialog):
    """Non-modal, built once. Draws from the controller; every control writes through it."""

    def __init__(self, main, mic: MicController | None = None):
        super().__init__(None, Qt.Window)
        self.main = main
        self.mic = mic or controller(main)
        self.setObjectName("root")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setWindowIcon(main.windowIcon())
        self.setWindowTitle(_("Virtual microphone"))
        self.setModal(False)
        self._sources: list = []

        content = QWidget()
        body = QVBoxLayout(content)
        body.setContentsMargins(u(20), uv(16), u(20), uv(20))
        body.setSpacing(uv(10))

        head = QHBoxLayout()
        title = QLabel(_("Virtual microphone"))
        title.setObjectName("title")
        head.addWidget(title)
        head.addStretch(1)
        self.enabled = Switch(44, 24)
        self.enabled.clicked.connect(lambda: self.mic.update(enabled=self.enabled.isChecked()))
        head.addWidget(self.enabled)
        body.addLayout(head)
        self.status_label = QLabel()
        self.status_label.setObjectName("dim")
        self.status_label.setTextFormat(Qt.PlainText)
        body.addWidget(self.status_label)

        # input and start at login
        frame, lay, line = _section(_("Input"))
        self.source = _combo()
        self.source.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.source.activated.connect(lambda i: self.mic.update(source=self.source.itemData(i)))
        line.addWidget(self.source, 1)
        auto = QHBoxLayout()
        auto.addWidget(QLabel(_("Start the microphone at login")))
        auto.addWidget(info_icon(_("On: the virtual microphone starts when you log in, even if Boreas is not open. "
                                   "Works only while the switch at the top is on.")))
        auto.addStretch(1)
        self.autostart = Switch(44, 24)
        self.autostart.clicked.connect(lambda: self.mic.set_autostart(self.autostart.isChecked()))
        auto.addWidget(self.autostart)
        lay.addLayout(auto)
        body.addWidget(frame)

        # noise suppression
        frame, lay, line = _section(_("Noise suppression"))
        self.noise = _combo()
        for key, name in (("off", _("Off")), ("rnnoise", "RNNoise"), ("deepfilter", "DeepFilterNet")):
            self.noise.addItem(name, key)
        self.noise.activated.connect(lambda i: self.mic.update(noise=self.noise.itemData(i)))
        line.addWidget(self.noise)
        self.noise_strength = ValueSlider(_("Strength"), 0, 100, 50, "%")
        self.noise_strength.slider.valueChanged.connect(lambda v: self.mic.update(noise_strength=v))
        lay.addWidget(self.noise_strength)
        self.noise_hint = hint("")
        lay.addWidget(self.noise_hint)
        body.addWidget(frame)

        # equalizer
        frame, lay, line = _section(_("Equalizer"))
        self.eq_preset = _combo()
        self.eq_preset.setToolTip(_("Preset"))
        for key, name in preset_names():
            self.eq_preset.addItem(name, key)
        self.eq_preset.activated.connect(lambda i: self._preset(self.eq_preset.itemData(i)))
        line.addWidget(self.eq_preset)
        self.eq_on = Switch(44, 24)
        self.eq_on.clicked.connect(lambda: self.mic.update(eq_on=self.eq_on.isChecked()))
        line.addWidget(self.eq_on)
        self.eq_bands = []
        for i, label in enumerate(EQ_LABELS):
            band = ValueSlider(label, -12, 12, 0, " dB")
            band.slider.valueChanged.connect(lambda _v, i=i: self._band(i))
            lay.addWidget(band)
            self.eq_bands.append(band)
        body.addWidget(frame)

        # echo
        frame, lay, line = _section(_("Echo"))
        self.echo_on = Switch(44, 24)
        self.echo_on.clicked.connect(lambda: self.mic.update(echo_on=self.echo_on.isChecked()))
        line.addWidget(self.echo_on)
        self.echo_ms = ValueSlider(_("Delay"), 50, 1000, 250, " ms")
        self.echo_ms.slider.setSingleStep(10)
        self.echo_ms.slider.valueChanged.connect(lambda v: self.mic.update(echo_ms=v))
        self.echo_mix = ValueSlider(_("Mix"), 0, 100, 30, "%")
        self.echo_mix.slider.valueChanged.connect(lambda v: self.mic.update(echo_mix=v))
        lay.addWidget(self.echo_ms)
        lay.addWidget(self.echo_mix)
        body.addWidget(frame)

        # reverb
        frame, lay, line = _section(_("Reverb"))
        self.reverb_on = Switch(44, 24)
        self.reverb_on.clicked.connect(lambda: self.mic.update(reverb_on=self.reverb_on.isChecked()))
        line.addWidget(self.reverb_on)
        self.reverb_mix = ValueSlider(_("Mix"), 0, 100, 25, "%")
        self.reverb_mix.slider.valueChanged.connect(lambda v: self.mic.update(reverb_mix=v))
        lay.addWidget(self.reverb_mix)
        body.addWidget(frame)

        # voice pitch
        frame, lay, line = _section(_("Voice pitch"))
        self.pitch_on = Switch(44, 24)
        self.pitch_on.clicked.connect(lambda: self.mic.update(pitch_on=self.pitch_on.isChecked()))
        line.addWidget(self.pitch_on)
        self.pitch = ValueSlider(_("Voice pitch"), -12, 12, 0, "")
        self.pitch.slider.valueChanged.connect(lambda v: self.mic.update(pitch_semitones=v))
        lay.addWidget(self.pitch)
        self.pitch_hint = hint(_("Plugin not installed: {name}").format(name=micchain.PLUGINS["pitch"][4]))
        lay.addWidget(self.pitch_hint)
        body.addWidget(frame)

        # output gain
        frame, lay, _line = _section(_("Output gain"))
        self.gain = ValueSlider(_("Output gain"), -20, 12, 0, " dB")
        self.gain.slider.valueChanged.connect(lambda v: self.mic.update(gain_db=v))
        lay.addWidget(self.gain)
        body.addWidget(frame)

        # listen and reset
        bottom = QHBoxLayout()
        self.listen_button = QPushButton(_("Listen"))
        self.listen_button.setObjectName("btn")
        self.listen_button.setCheckable(True)
        self.listen_button.setCursor(Qt.PointingHandCursor)
        self.listen_button.clicked.connect(lambda: self.mic.listen(self.listen_button.isChecked()))
        bottom.addWidget(self.listen_button)
        self.test_button = QPushButton(_("Test"))
        self.test_button.setObjectName("btn")
        self.test_button.setCursor(Qt.PointingHandCursor)
        self.test_button.clicked.connect(self.mic.test)
        bottom.addWidget(self.test_button)
        self.reset_button = QPushButton(_("Reset"))
        self.reset_button.setObjectName("btn")
        self.reset_button.setCursor(Qt.PointingHandCursor)
        self.reset_button.clicked.connect(self.mic.reset)
        bottom.addWidget(self.reset_button)
        bottom.addStretch(1)
        body.addLayout(bottom)
        self.listen_hint = hint(_("Wear headphones to avoid feedback"))
        body.addWidget(self.listen_hint)
        body.addWidget(hint(_("The microphone restarts when the chain changes")))
        body.addStretch(1)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(scroll_page(content))
        self.resize(u(560), uv(720))
        self.mic.changed.connect(self.render)
        self.render()

    # ---- drawing ----

    def render(self):
        cfg, plugins = self.mic.cfg, self.mic.plugins
        for switch, key in ((self.enabled, "enabled"), (self.autostart, "autostart"), (self.eq_on, "eq_on"),
                            (self.echo_on, "echo_on"), (self.reverb_on, "reverb_on"), (self.pitch_on, "pitch_on")):
            switch.setChecked(cfg[key])
        self.status_label.setText(self.mic.status_text())
        self._fill_sources()
        with QSignalBlocker(self.noise):
            self.noise.setCurrentIndex(self.noise.findData(cfg["noise"]))
        model = self.noise.model()
        for key in ("rnnoise", "deepfilter"):
            model.item(self.noise.findData(key)).setEnabled(bool(plugins.get(key)))
        has_noise = bool(plugins.get("rnnoise") or plugins.get("deepfilter"))
        self.noise.setEnabled(has_noise)
        # the hint names the package of the chosen model, or RNNoise's when none is installed
        missing = cfg["noise"] if cfg["noise"] != "off" and not plugins.get(cfg["noise"]) else None
        if missing is None and not has_noise:
            missing = "rnnoise"
        if missing:
            self.noise_hint.setText(_("Plugin not installed: {name}").format(name=micchain.PLUGINS[missing][4]))
        self.noise_hint.setVisible(missing is not None)
        noise_live = cfg["noise"] != "off" and bool(plugins.get(cfg["noise"]))
        self.noise_strength.setEnabled(noise_live)
        # DeepFilterNet's control is an attenuation limit in dB, RNNoise's a voice threshold in percent
        self.noise_strength.unit = " dB" if cfg["noise"] == "deepfilter" else "%"
        with QSignalBlocker(self.eq_preset):
            self.eq_preset.setCurrentIndex(self.eq_preset.findData(cfg["eq_preset"]))
        for band, gain in zip(self.eq_bands, micchain.eq_gains(cfg)):
            with QSignalBlocker(band.slider):
                band.slider.setValue(int(round(gain)))
            band._show(band.slider.value())
            band.setEnabled(cfg["eq_on"])
        self.eq_preset.setEnabled(cfg["eq_on"])
        for slider, key in ((self.noise_strength, "noise_strength"), (self.echo_ms, "echo_ms"),
                            (self.echo_mix, "echo_mix"), (self.reverb_mix, "reverb_mix"),
                            (self.pitch, "pitch_semitones"), (self.gain, "gain_db")):
            with QSignalBlocker(slider.slider):
                slider.slider.setValue(cfg[key])
            slider._show(slider.slider.value())
        self.echo_ms.setEnabled(cfg["echo_on"])
        self.echo_mix.setEnabled(cfg["echo_on"])
        self.reverb_mix.setEnabled(cfg["reverb_on"])
        has_pitch = bool(plugins.get("pitch"))
        self.pitch_on.setEnabled(has_pitch)
        self.pitch.setEnabled(has_pitch and cfg["pitch_on"])
        self.pitch_hint.setVisible(not has_pitch)
        with QSignalBlocker(self.listen_button):
            self.listen_button.setChecked(self.mic.listening())
        self.listen_button.setEnabled(cfg["enabled"])
        self.test_button.setEnabled(cfg["enabled"] and not self.mic.testing)

    def _fill_sources(self):
        items = [(_("Default"), "default")] + [(desc, name) for name, desc in self._sources]
        current = self.mic.cfg["source"]
        if current not in [data for _text, data in items]:
            items.append((current, current))   # a microphone unplugged now stays chosen
        if self.source.view().isVisible():
            return
        with QSignalBlocker(self.source):
            have = [(self.source.itemText(i), self.source.itemData(i)) for i in range(self.source.count())]
            if have != items:
                self.source.clear()
                for text, data in items:
                    self.source.addItem(text, data)
            self.source.setCurrentIndex(self.source.findData(current))

    def refresh_sources(self):
        service = self.mic.service

        def done(result):
            self._sources = result if isinstance(result, list) else []
            self.render()
        run_async(service.sources, done)

    # ---- changes ----

    def _preset(self, preset):
        if preset == "custom":
            self.mic.update(eq_preset="custom", eq_gains=micchain.eq_gains(self.mic.cfg))
        else:
            self.mic.update(eq_preset=preset)

    def _band(self, _index):
        gains = [float(band.slider.value()) for band in self.eq_bands]
        self.mic.update(eq_preset="custom", eq_gains=gains)

    def reveal(self):
        self.refresh_sources()
        self.mic.refresh()
        self.render()
        if self.isMinimized():
            self.showNormal()
        else:
            self.show()
        self.raise_()
        self.activateWindow()

    def done(self, result):
        # the loopback plays into the speakers: it never outlives the window
        if self.mic.listening():
            self.mic.listen(False)
        super().done(result)

    def closeEvent(self, event):
        if self.mic.listening():
            self.mic.listen(False)
        super().closeEvent(event)


def open_window(main) -> MicWindow:
    window = getattr(main, "mic_window", None)
    if window is None:
        window = main.mic_window = MicWindow(main)
    window.reveal()
    return window
