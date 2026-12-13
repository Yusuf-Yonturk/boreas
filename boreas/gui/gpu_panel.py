"""The GPU tuning and GPU status cards of the Fans and power page.

Built only when the service reports what the NVIDIA driver allows (status "gpu_tune"); until the
dGPU has been awake once, the cards stay hidden. Saved with the page's Apply button as the mode's
gpu_apply / gpu_tune. The status card asks the service every LIVE_MS while it is on screen.
"""

from __future__ import annotations

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QGridLayout, QLabel, QMessageBox, QVBoxLayout, QWidget

from .. import prefs
from ..i18n import _, tr_msg
from .common import run_async, u, uv
from .widgets import ControlRow, Switch, ValueSlider, align_sliders, card, hint, row

LIVE_MS = 2000
WARNED_KEY = "gpu_tune_warned"
# the throttle reasons the driver reports, by the word shown for them
THROTTLE = (
    ("idle", "Idle"), ("sw_power", "Power limit"), ("hw_slowdown", "Thermal slowdown"),
    ("sw_thermal", "Thermal slowdown"), ("hw_thermal", "Thermal slowdown"), ("power_brake", "Power brake"),
    ("app_clocks", "Clock setting"), ("display_clocks", "Clock setting"),
)
LIVE_ROWS = ("Core clock", "Memory clock", "Power draw", "Temperature", "Load", "Video memory",
             "Performance state", "Throttle reason", "PCIe link")


def _mhz(cur, top) -> str:
    if cur is None:
        return "-"
    return f"{cur} / {top} MHz" if top else f"{cur} MHz"


def live_values(r: dict) -> dict:
    """The status card's text for one gpu_live answer (awake)."""
    reasons = []
    for key, label in THROTTLE:
        if key in (r.get("throttle") or []) and _(label) not in reasons:
            reasons.append(_(label))
    power = r.get("power_w")
    vram = r.get("vram_used_mib"), r.get("vram_total_mib")
    return {
        "Core clock": _mhz(r.get("core_mhz"), r.get("core_max")),
        "Memory clock": _mhz(r.get("mem_mhz"), r.get("mem_max")),
        "Power draw": "-" if power is None else (
            f"{power} W" + (f" / {r['enforced_w']} W" if r.get("enforced_w") else "")),
        "Temperature": "-" if r.get("temp") is None else (
            f"{prefs.temp_number(r['temp'])} {prefs.temp_unit_symbol()}"),
        "Load": "-" if r.get("util") is None else f"{r['util']} %",
        "Video memory": "-" if None in vram else f"{vram[0]} / {vram[1]} MiB",
        "Performance state": "-" if r.get("pstate") is None else f"P{r['pstate']}",
        "Throttle reason": ", ".join(reasons) if reasons else (_("None") if r.get("throttle") is not None else "-"),
        "PCIe link": "-" if r.get("pcie_gen") is None else f"Gen {r['pcie_gen']} x{r.get('pcie_width') or '?'}",
    }


class GpuPanel(QWidget):
    def __init__(self, page):
        super().__init__(page)  # with a parent: showing it never makes it a window of its own
        self.page = page
        self.main = page.main
        self.gt: dict | None = None
        self.entry: dict = {}
        self.loading = False
        self.touched = False  # the user changed something on the tuning card since the mode was shown
        self.resets: int | None = None  # the service's driver reset count last seen
        self.tune_card = None
        self.live_card = None
        self.sliders: dict[str, ValueSlider] = {}
        self.switch: Switch | None = None
        self.firmware_hint: QLabel | None = None
        self.polling = False
        self.timer = QTimer(self)
        self.timer.setInterval(LIVE_MS)
        self.timer.timeout.connect(self.poll)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(uv(16))
        self.render(self.main.status.get("gpu_tune"))

    # ---- building ----

    def render(self, gt) -> None:
        """A new status: the cards appear once the service knows what the driver allows."""
        self.gt = gt if isinstance(gt, dict) and gt.get("supported") else None
        if self.gt is not None and self.tune_card is None:
            self._build(self.gt)
            self.load(self.entry)
        self._follow_resets(gt)
        self.setVisible(self.gt is not None and self.tune_card is not None)
        self._sync_timer()

    def _build(self, gt: dict) -> None:
        lay = self.layout()
        tc, tl, _info = card(_("GPU tuning"))
        tl.addWidget(hint(_("Offsets and limits are written to the NVIDIA driver while the dGPU is awake and "
                            "again whenever it wakes up.")))
        self.switch = Switch()
        self.switch.toggled.connect(self._switch_toggled)
        tl.addWidget(row(_("Apply GPU tuning"), self.switch, height=56))
        for key, label in (("core_offset", "Core clock offset"), ("mem_offset", "Memory clock offset")):
            r = gt.get(key)
            if r:
                self.sliders[key] = ValueSlider(_(label), r["min"], r["max"], 0, " MHz")
        for key, label in (("core_lock", "Core clock limit"), ("mem_lock", "Memory clock limit")):
            r = gt.get(key)
            if r:
                self.sliders[key] = ValueSlider(_(label), r["min"], r["max"], r["min"], " MHz", min_text=_("Off"))
        power = gt.get("power_limit") or {}
        if power.get("supported"):
            self.sliders["power_limit_w"] = ValueSlider(_("GPU power limit"), power["min"], power["max"],
                                                        self._power_default(), " W")
        elif power.get("enforced"):
            # nvidia-powerd and the firmware set the ceiling here; the driver does not take a user limit
            self.firmware_hint = hint(_("Limit set by the firmware: {w} W").format(w=power["enforced"]))
        for s in self.sliders.values():
            s.slider.valueChanged.connect(self._changed)
            tl.addWidget(s)
        if self.firmware_hint is not None:
            tl.addWidget(self.firmware_hint)
        tl.addSpacing(uv(4))
        lay.addWidget(tc)
        self.tune_card = tc

        lc, ll, self.live_info = card(_("GPU status"))
        self.live_hint = hint(_("The dGPU is asleep. Status appears when it wakes up."))
        ll.addWidget(self.live_hint)
        grid_box = QWidget()
        grid = QGridLayout(grid_box)
        grid.setContentsMargins(0, uv(8), 0, uv(10))
        grid.setHorizontalSpacing(u(20))
        grid.setVerticalSpacing(uv(6))
        self.live_labels: dict[str, QLabel] = {}
        for i, name in enumerate(LIVE_ROWS):
            grid.addWidget(QLabel(_(name)), i, 0)
            value = QLabel("-")
            value.setObjectName("dim")
            grid.addWidget(value, i, 1)
            self.live_labels[name] = value
        grid.setColumnStretch(1, 1)
        self.live_grid = grid_box
        grid_box.hide()
        ll.addWidget(grid_box)
        lay.addWidget(lc)
        self.live_card = lc
        align_sliders(self.page.findChildren(ValueSlider) + self.page.findChildren(ControlRow))
        self._sync_rows()

    def _follow_resets(self, gt) -> None:
        """The service turned the tuning off after a driver reset request: show the stored state
        again, so the next Apply does not send the old switch position back."""
        resets = gt.get("resets") if isinstance(gt, dict) else None
        if type(resets) is not int:
            return
        seen, self.resets = self.resets, resets
        if seen is None or resets == seen or self.tune_card is None:
            return
        if not getattr(self.page, "unsaved", False) and getattr(self.page, "mode_id", None) is not None:
            self.page._select_mode(self.page.mode_id)  # fetches the mode again; load() follows
            return
        # unsaved edits stay; only the switch goes off (the safe side) and nothing is sent for it yet
        self.entry["gpu_apply"] = False
        self.loading = True
        try:
            self.switch.setChecked(False)
        finally:
            self.loading = False
        self._sync_rows()

    def _power_default(self) -> int:
        p = (self.gt or {}).get("power_limit") or {}
        for k in ("default", "current", "max"):
            if p.get(k) is not None and p["min"] <= p[k] <= p["max"]:
                return p[k]
        return p["max"]

    # ---- values ----

    def load(self, entry: dict | None) -> None:
        """Show a mode's saved tuning."""
        self.entry = dict(entry or {})
        self.touched = False
        if self.tune_card is None:
            return
        tune = self.entry.get("gpu_tune") or {}
        self.loading = True
        try:
            self.switch.setChecked(self.entry.get("gpu_apply") is True)
            for key, s in self.sliders.items():
                v = tune.get(key)
                if v is None:
                    v = self._power_default() if key == "power_limit_w" else (
                        s.slider.minimum() if key.endswith("_lock") else 0)
                s.slider.setValue(v)
        finally:
            self.loading = False
        self._sync_rows()

    def data(self) -> dict:
        """What Apply saves: nothing while the card is not shown or the user did not touch it (the
        stored values stay). An Apply for the fans or the power limits alone is not a GPU apply:
        after a crash it must not write the offsets again."""
        if self.tune_card is None or not self.touched:
            return {}
        tune = dict(self.entry.get("gpu_tune") or {})
        for key, s in self.sliders.items():
            v = s.slider.value()
            if key.endswith("_offset"):
                tune[key] = v or None
            elif key.endswith("_lock"):
                tune[key] = None if v <= s.slider.minimum() else v
            else:
                tune[key] = None if v == self._power_default() else v
        if "power_limit_w" not in self.sliders and tune.get("power_limit_w") is not None:
            tune["power_limit_w"] = None  # the driver does not take one here: a saved value is dropped
        return {"gpu_apply": self.switch.isChecked(), "gpu_tune": tune}

    def _changed(self, *_args) -> None:
        if not self.loading:
            self.touched = True
            self.page._dirty()

    def _sync_rows(self) -> None:
        on = self.switch is not None and self.switch.isChecked()
        for s in self.sliders.values():
            s.setEnabled(on)

    def _settings(self):
        return getattr(self.main, "settings", None)

    def _switch_toggled(self, on: bool) -> None:
        if on and not self.loading:
            settings = self._settings()
            warned = settings is not None and str(settings.value(WARNED_KEY, "")).lower() in ("true", "1")
            if not warned:
                caps = (self.gt or {}).get("caps") or {}
                r = QMessageBox.question(self, _("GPU tuning"), _(
                    "Clock offsets can make the GPU unstable or crash the display. They are limited to {core} MHz "
                    "for the core and {mem} MHz for the memory. Continue?").format(
                        core=caps.get("core", "?"), mem=caps.get("mem", "?")))
                if r != QMessageBox.Yes:
                    self.loading = True
                    try:
                        self.switch.setChecked(False)
                    finally:
                        self.loading = False
                    self._sync_rows()
                    return
                if settings is not None:
                    settings.setValue(WARNED_KEY, True)
        self._sync_rows()
        self._changed()

    # ---- live status ----

    def showEvent(self, e):
        super().showEvent(e)
        self._sync_timer()

    def hideEvent(self, e):
        super().hideEvent(e)
        self._sync_timer()

    def _sync_timer(self) -> None:
        run = self.live_card is not None and self.gt is not None and self.isVisible()
        if run and not self.timer.isActive():
            self.timer.start()
            self.poll()
        elif not run and self.timer.isActive():
            self.timer.stop()

    def poll(self) -> None:
        if self.polling:
            return  # the last answer is still on its way
        self.polling = True
        run_async(lambda: self.main.call("gpu_live"), self.show_live)

    def show_live(self, r) -> None:
        self.polling = False
        if self.live_card is None:
            return
        if isinstance(r, Exception) or not isinstance(r, dict):
            self.live_hint.setText(tr_msg(str(r)))
            self.live_hint.show()
            self.live_grid.hide()
            return
        if not r.get("awake"):
            self.live_hint.setText(_("Live status is paused on battery so the dGPU can sleep.") if r.get("battery")
                                   else _("The dGPU is asleep. Status appears when it wakes up."))
            self.live_hint.show()
            self.live_grid.hide()
            return
        if r.get("error"):
            self.live_hint.setText(tr_msg(str(r["error"])))
            self.live_hint.show()
        else:
            self.live_hint.hide()
        for name, text in live_values(r).items():
            self.live_labels[name].setText(text)
        self.live_grid.show()
