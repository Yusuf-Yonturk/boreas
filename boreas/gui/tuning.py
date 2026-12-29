"""The CPU tuning card of the Fans and power page: SMU power limits and the Curve Optimizer offset.

Shown only where the service reports status["tuning"]["supported"] (or, with only a line saying
so, where the loaded module is too old for it: "module_old"). Until the user switches CPU
tuning on (with a warning) the card holds only that button. The values belong to the mode on the
page and are sent with the page's Apply; switching on and off goes to the service at once.
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHBoxLayout, QLabel, QMessageBox, QPushButton, QVBoxLayout, QWidget

from ..i18n import _, tr_msg
from ..ryzen import CO_MAX, CO_MIN, LIMIT_KINDS, LIMIT_LABELS
from .common import run_async, uv
from .widgets import ValueSlider, card, hline

WARNING = ("These values are written to the processor itself and are lost at restart. "
           "Wrong values can freeze or restart the system. Continue?")
LOG_UNREADABLE = "The kernel log cannot be read, so processor errors are not checked."
MODULE_OLD = "The running boreas_smu module is older than this Boreas. Restart the computer; if this stays, update boreas-smu-dkms or run install.sh again"
CO_WARNING = ("Lowering the voltage too far makes the system freeze. "
              "If that happens, Boreas pauses CPU tuning at the next start.")


def _hint(text: str = "") -> QLabel:
    lb = QLabel(text)
    lb.setObjectName("hint")
    lb.setWordWrap(True)
    return lb


def _button(text: str, fn) -> QPushButton:
    b = QPushButton(text)
    b.setObjectName("btn")
    b.setCursor(Qt.PointingHandCursor)
    b.clicked.connect(fn)
    return b


class TuningCard(QWidget):
    """dirty: the page's _dirty; mode: returns the mode on the page."""

    def __init__(self, main, dirty, mode):
        super().__init__()
        self.main = main
        self._page_dirty = dirty
        self._mode = mode
        self._loading = False
        self.co_unasked = False  # an offset waits for the question until Apply
        self.co_confirmed = False  # asked once per session before the first offset below 0
        self.state: dict = {}
        self.call_error = ""       # the last refused request, shown until the next one goes through
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.frame, cl, self.info = card(_("CPU tuning"))
        lay.addWidget(self.frame)

        # off: the hint and the button only
        self.off_box = QWidget()
        ol = QHBoxLayout(self.off_box)
        ol.setContentsMargins(0, uv(8), 0, uv(8))
        ol.addWidget(_hint(_("CPU tuning is off")), 1)
        self.enable_btn = _button(_("Enable CPU tuning"), self._enable)
        ol.addWidget(self.enable_btn)
        cl.addWidget(self.off_box)

        # paused by the boot guard
        self.paused_box = QWidget()
        pl = QHBoxLayout(self.paused_box)
        pl.setContentsMargins(0, uv(8), 0, uv(8))
        self.paused_text = _hint()
        pl.addWidget(self.paused_text, 1)
        self.resume_btn = _button(_("Turn on again"), self._resume)
        pl.addWidget(self.resume_btn)
        cl.addWidget(self.paused_box)

        # on: one slider per limit, the lowest position is Default (nothing written)
        self.on_box = QWidget()
        vl = QVBoxLayout(self.on_box)
        vl.setContentsMargins(0, uv(6), 0, uv(6))
        vl.setSpacing(0)
        vl.addWidget(_hint(_("Values left on Default stay as the firmware sets them.")))
        self.sliders: dict[str, ValueSlider] = {}
        for kind in LIMIT_LABELS:  # power limits first, as on the Power card
            _code, _mult, lo, hi, unit = LIMIT_KINDS[kind]
            s = ValueSlider(_(LIMIT_LABELS[kind]), lo - 1, hi, lo - 1, unit, min_text=_("Default"))
            s.slider.valueChanged.connect(self._dirty)
            self.sliders[kind] = s
            vl.addWidget(s)
        vl.addWidget(_hint(_("Removing a limit goes back to the firmware value when the mode is applied again.")))
        self.applied_text = _hint()
        vl.addWidget(self.applied_text)
        self.unrestored_text = _hint()
        vl.addWidget(self.unrestored_text)

        # Curve Optimizer, only where the CPU answered the module's read-only query
        self.co_box = QWidget()
        col = QVBoxLayout(self.co_box)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(0)
        col.addWidget(hline())
        head = QLabel(_("Undervolt (Curve Optimizer)"))
        head.setContentsMargins(0, uv(10), 0, uv(4))
        col.addWidget(head)
        self.co = ValueSlider(_("All cores"), CO_MIN, CO_MAX, CO_MAX, " " + _("steps"), max_text=_("Default"))
        self.co.slider.valueChanged.connect(self._co_changed)
        col.addWidget(self.co)
        col.addWidget(_hint(_("Each step lowers the voltage by a few millivolts. Too low a value crashes the CPU "
                              "under load. Lower it a little at a time and test with a heavy load.")))
        self.readback_text = _hint()
        col.addWidget(self.readback_text)
        self.log_text = _hint(_(LOG_UNREADABLE))
        col.addWidget(self.log_text)
        vl.addWidget(self.co_box)

        buttons = QHBoxLayout()
        buttons.setContentsMargins(0, uv(8), 0, uv(4))
        buttons.addStretch(1)
        self.reset_btn = _button(_("Reset CPU tuning"), self._reset)
        self.off_btn = _button(_("Turn off CPU tuning"), self._disable)
        buttons.addWidget(self.reset_btn)
        buttons.addWidget(self.off_btn)
        vl.addLayout(buttons)
        cl.addWidget(self.on_box)

        # outside the boxes: a refused "Enable" must be seen while the card is off
        self.old_text = _hint(_(MODULE_OLD))
        cl.addWidget(self.old_text)
        self.error_text = _hint()
        cl.addWidget(self.error_text)
        self.render(main.status.get("tuning"))

    # ---- state from the service ----

    @property
    def editable(self) -> bool:
        """The sliders are in force: the page's Apply sends them."""
        t = self.state
        return bool(t.get("supported") and t.get("enabled"))

    def render(self, tuning: dict | None) -> None:
        t = tuning or {}
        self.state = t
        supported = bool(t.get("supported"))
        old = not supported and bool(t.get("module_old"))
        self.setVisible(supported or old)
        self.old_text.setVisible(old)
        enabled = supported and bool(t.get("enabled"))
        paused = enabled and bool(t.get("suspended"))
        self.off_box.setVisible(supported and not enabled)
        self.paused_box.setVisible(paused)
        self.paused_text.setText(tr_msg(t.get("suspended") or ""))
        self.on_box.setVisible(enabled)
        limits = t.get("limits") or {}
        for kind, s in self.sliders.items():
            s.setVisible(kind in limits)
        co = t.get("co") or {}
        self.co_box.setVisible(bool(co.get("supported")))
        applied = t.get("applied") or {}
        self.applied_text.setText(_("Applied: {values}").format(values=self._values(applied)) if applied else "")
        self.applied_text.setVisible(bool(applied))
        gone = t.get("unrestored") or {}
        self.unrestored_text.setText(
            _("Removed values may stay until restart: {values}").format(values=self._values(gone)) if gone else "")
        self.unrestored_text.setVisible(bool(gone))
        rb = co.get("readback")
        self.readback_text.setText(
            _("Read back from the CPU: {values}").format(values=" / ".join(str(v) for v in rb.values())) if rb else "")
        self.readback_text.setVisible(bool(rb))
        self.log_text.setVisible(bool(co.get("log_unreadable")))
        error = tr_msg(t.get("error") or t.get("warning") or "") or self.call_error
        self.error_text.setText(error)
        self.error_text.setVisible(bool(error) and not old)

    @staticmethod
    def _values(values: dict) -> str:
        return ", ".join(f"{_(LIMIT_LABELS[k])} {values[k]} {LIMIT_KINDS[k][4]}"
                         for k in LIMIT_LABELS if k in values)

    # ---- the mode on the page ----

    def load(self, entry: dict) -> None:
        self._loading = True
        try:
            limits = entry.get("smu_limits") or {}
            for kind, s in self.sliders.items():
                v = limits.get(kind)
                s.slider.setValue(v if isinstance(v, int) else s.slider.minimum())
            co = entry.get("co_all")
            self.co.slider.setValue(co if isinstance(co, int) else CO_MAX)
            self.co_unasked = False
        finally:
            self._loading = False

    def data(self) -> dict:
        """What the page's Apply sends; nothing while tuning is off (the stored values stay)."""
        if not self.editable:
            return {}
        # Hidden (tuning paused, or the CPU not asked yet) is not the user setting it back to the default:
        # a hidden limit still holds its stored value, a hidden offset is left out and stays as it is.
        limits = {k: s.slider.value() for k, s in self.sliders.items() if s.slider.value() > s.slider.minimum()}
        data = {"smu_limits": limits}
        if self.co_box.isVisibleTo(self):
            co = self.co.slider.value()
            data["co_all"] = co if co < CO_MAX else None
        return data

    def _dirty(self, *_args):
        if not self._loading:
            self._page_dirty()

    def _co_changed(self, value):
        if self._loading:
            return
        if self.co.value.leaving:
            # typed, then a click somewhere else: a question in the middle of that click would swallow it
            self.co_unasked = True
        elif not self.confirm_offset():
            return
        self._page_dirty()

    def confirm_offset(self) -> bool:
        """The warning before the first offset; "No" puts the default back."""
        self.co_unasked = False
        if self.co.slider.value() < CO_MAX and not self.co_confirmed:
            r = QMessageBox.question(self, _("Undervolt (Curve Optimizer)"), _(CO_WARNING),
                                     QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if r != QMessageBox.Yes:
                self._loading = True
                try:
                    self.co.slider.setValue(CO_MAX)
                finally:
                    self._loading = False
                return False
            self.co_confirmed = True
        return True

    # ---- requests ----

    def _call(self, cmd: str, **kw) -> None:
        def done(r):
            self.call_error = tr_msg(str(r)) if isinstance(r, Exception) else ""
            if self.call_error:
                self.error_text.setText(self.call_error)
                self.error_text.setVisible(True)
            self.main.refresh()
        run_async(lambda: self.main.call(cmd, **kw), done)

    def _enable(self):
        r = QMessageBox.question(self, _("CPU tuning"), _(WARNING),
                                 QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if r == QMessageBox.Yes:
            self._call("tuning_enable", enabled=True)

    def _disable(self):
        self._call("tuning_enable", enabled=False)

    def _resume(self):
        self._call("tuning_resume")

    def _reset(self):
        self._loading = True
        try:
            for s in self.sliders.values():
                s.slider.setValue(s.slider.minimum())
            self.co.slider.setValue(CO_MAX)
        finally:
            self._loading = False
        mode = self._mode()
        if mode is not None:
            self._call("update_mode", mode=mode, data={"smu_limits": {}, "co_all": None})
