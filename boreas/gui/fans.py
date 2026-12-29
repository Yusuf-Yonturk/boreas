"""The Fans and power page. Opens as a page inside the main window."""

from __future__ import annotations

import copy

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (QComboBox, QFrame, QHBoxLayout, QInputDialog, QLabel, QLineEdit, QPushButton,
                               QSizePolicy, QStackedWidget, QVBoxLayout, QWidget)

from .. import hw, prefs
from ..fans import POINTS, fix_curve, point_floor
from ..i18n import _, mode_name, tr_msg
from . import mode_hook
from .common import Hold, T, fs, run_async, u, uv
from .tuning import TuningCard
from .gpu_panel import GpuPanel
from .widgets import (CheckDot, ControlRow, Segmented, Switch, ValueSlider, card, footer_bar, hline, row,  # noqa: F401
                      align_sliders, keep_right_edge, refit_text_widths, scroll_page, set_info)

FLOOR_SLACK_W = 2  # the controller's recovery step (thermal.RECOVER_STEP_W): how far above the floor "(floor)" is held

T_MIN, T_MAX = 20, 110

PPT_LABELS = {
    "ppt_pl1_spl": "CPU sustained (SPL)",
    "ppt_pl2_sppt": "CPU short boost (SPPT)",
    "ppt_pl3_fppt": "CPU fast boost (FPPT)",
    "ppt_apu_sppt": "APU SPPT",
    "ppt_platform_sppt": "Platform SPPT",
}
NV_LABELS = {"nv_dynamic_boost": "GPU Dynamic Boost", "nv_temp_target": "GPU temperature target",
             "nv_tgp": "GPU TGP limit"}
NV_UNITS = {"nv_dynamic_boost": "W", "nv_temp_target": "°C", "nv_tgp": "W"}
TITLES = {"cpu": "CPU fan", "gpu": "GPU fan", "mid": "Mid fan"}
FW_PROFILE_LABELS = (("quiet", "Silent"), ("balanced", "Balanced"), ("performance", "Performance"))
# The tabs under the mode, in order: (key, label)
TABS = (("fans", "Fans"), ("power", "Power"), ("processor", "Processor"), ("gpu", "Graphics card"))
EPP_LABELS = (("default", "Default"), ("performance", "Fastest"), ("balance_performance", "Leaning to speed"),
              ("balance_power", "Leaning to battery"), ("power", "Least battery"))


class CurveEditor(QWidget):
    """8-point fan curve; the points can be dragged, temperature and speed stay monotonic.
    role: 'cpu' | 'gpu' | 'mid'; the line color comes from the theme."""

    changed = Signal()

    def __init__(self, title: str, role: str, parent=None):
        super().__init__(parent)
        self._fresh_drag = False
        self._base = None    # the curve when the group drag started (Shift): every point moves from here
        self._press = None   # where that group drag started
        self._shift = False  # Shift was held at the last move: a change rebases the group drag
        self.title = title
        self.role = role
        self.curve = [30, 40, 50, 60, 70, 80, 90, 100, 0, 10, 20, 30, 40, 50, 60, 70]
        self.drag = -1
        self.setMinimumHeight(uv(210))
        self.setMouseTracking(True)

    @property
    def color(self) -> QColor:
        return QColor(T.get(self.role, T["cpu"]))

    def set_curve(self, curve):
        self.curve = list(curve)
        self.update()

    def _area(self) -> QRectF:
        return QRectF(u(44), uv(34), self.width() - u(44) - u(22), self.height() - uv(34) - uv(30))

    def _pt(self, i: int) -> QPointF:
        a = self._area()
        t, s = self.curve[i], self.curve[POINTS + i]
        return QPointF(a.left() + (t - T_MIN) / (T_MAX - T_MIN) * a.width(),
                       a.bottom() - s / 100 * a.height())

    def paintEvent(self, _):
        qp = QPainter(self)
        qp.setRenderHint(QPainter.Antialiasing)
        a = self._area()
        col = self.color
        # title: colored dot + name
        qp.setPen(Qt.NoPen)
        qp.setBrush(col)
        qp.drawEllipse(QPointF(u(6), u(12)), u(5.5), u(5.5))
        qp.setPen(QColor(T["text"]))
        f = QFont(self.font())
        f.setPixelSize(fs(15))
        f.setBold(True)
        qp.setFont(f)
        qp.drawText(QRectF(u(20), 0, self.width() - u(20), u(24)), Qt.AlignLeft | Qt.AlignVCenter, self.title)
        small = QFont(self.font())
        small.setPixelSize(fs(12, 11))
        qp.setFont(small)
        grid = QPen(QColor(T["grid"]))
        for pct in range(0, 101, 20):
            y = a.bottom() - pct / 100 * a.height()
            qp.setPen(grid)
            qp.drawLine(QPointF(a.left(), y), QPointF(a.right(), y))
            qp.setPen(QColor(T["dim"]))
            qp.drawText(QRectF(0, y - 8, u(40), 16), Qt.AlignRight | Qt.AlignVCenter, f"{pct}%")
        for t in range(T_MIN, T_MAX + 1, 10):
            x = a.left() + (t - T_MIN) / (T_MAX - T_MIN) * a.width()
            qp.setPen(grid)
            qp.drawLine(QPointF(x, a.top()), QPointF(x, a.bottom()))
            qp.setPen(QColor(T["dim"]))
            qp.drawText(QRectF(x - 20, a.bottom() + 5, 40, 16), Qt.AlignCenter, f"{prefs.temp_number(t)}°")

        path = QPainterPath(self._pt(0))
        for i in range(1, POINTS):
            path.lineTo(self._pt(i))
        pen = QPen(col, 2.4)
        pen.setJoinStyle(Qt.RoundJoin)
        qp.setPen(pen)
        qp.setBrush(Qt.NoBrush)
        qp.drawPath(path)
        for i in range(POINTS):
            pt = self._pt(i)
            qp.setBrush(QColor(T["handle"]) if i == self.drag else col)
            qp.setPen(QPen(col, 2) if i == self.drag else Qt.NoPen)
            qp.drawEllipse(pt, 6, 6)
            if i == self.drag:
                qp.setPen(QColor(T["text"]))
                # the curve stays in Celsius; only the caption follows the shown unit
                unit = "F" if prefs.TEMP_UNIT == "f" else ""
                qp.drawText(QRectF(pt.x() - 55, pt.y() - 28, 110, 16), Qt.AlignCenter,
                            f"{prefs.temp_number(self.curve[i])}°{unit} · {self.curve[POINTS + i]}%")

    def _nearest(self, pos) -> int:
        best, dist = -1, 14.0
        for i in range(POINTS):
            d = (self._pt(i) - pos).manhattanLength()
            if d < dist:
                best, dist = i, d
        return best

    def mousePressEvent(self, e):
        self.drag = self._nearest(e.position())
        self._fresh_drag = True
        self._press = e.position()
        self._base = list(self.curve)
        self._shift = self._shift_held(e)
        self.update()

    @staticmethod
    def _shift_held(e) -> bool:
        mods = e.modifiers() if hasattr(e, "modifiers") else Qt.NoModifier
        return bool(mods & Qt.ShiftModifier)

    def _move_all(self, pos) -> None:
        """Shift held: every point moves by the pointer's offset since the group drag started. The
        spacing is kept; the group stops at the chart's edges instead of being squashed."""
        a = self._area()
        base, press = self._base, self._press
        dt = round((pos.x() - press.x()) / a.width() * (T_MAX - T_MIN))
        ds = round((press.y() - pos.y()) / a.height() * 100)
        temps = base[:POINTS]
        # a stored curve may already lie outside 20..110: it never jumps, it only cannot move further out
        dt_lo = min(0, T_MIN - min(temps))
        dt_hi = max(0, T_MAX - max(temps))
        dt = max(dt_lo, min(dt_hi, dt))
        new_t = [t + dt for t in temps]
        new_s = [max(point_floor(j, new_t[j]), min(100, base[POINTS + j] + ds)) for j in range(POINTS)]
        self.curve = new_t + new_s
        self.update()

    def mouseMoveEvent(self, e):
        if self.drag < 0:
            return
        a = self._area()
        pos = e.position()
        shift = self._shift_held(e)
        if shift != self._shift or self._base is None or self._press is None:
            # Shift pressed or released mid-drag: start from the curve as it is now, so nothing jumps
            self._shift = shift
            self._base = list(self.curve)
            self._press = pos
        if shift:
            self._fresh_drag = False  # a pile moves as a whole here
            self._move_all(pos)
            return
        t = round(T_MIN + (pos.x() - a.left()) / a.width() * (T_MAX - T_MIN))
        s = round((a.bottom() - pos.y()) / a.height() * 100)
        i = self.drag
        if self._fresh_drag:
            # points lying on top of each other: the press cannot tell them apart, the direction
            # can. The rightmost one moves right and the leftmost one moves left; any other
            # choice is pinned by its neighbours and the pile could never be pulled apart.
            self._fresh_drag = False
            pile = [j for j in range(POINTS)
                    if (self.curve[j], self.curve[POINTS + j]) == (self.curve[i], self.curve[POINTS + i])]
            if len(pile) > 1 and t != self.curve[i]:
                i = self.drag = pile[-1] if t > self.curve[i] else pile[0]
        lo_t = self.curve[i - 1] if i > 0 else T_MIN
        hi_t = self.curve[i + 1] if i < POINTS - 1 else T_MAX
        self.curve[i] = max(lo_t, min(hi_t, t))
        self.curve[POINTS + i] = max(point_floor(i, self.curve[i]), min(100, s))
        # keep speeds monotonic: push the points on the right up and the ones on the left down
        for j in range(i + 1, POINTS):
            self.curve[POINTS + j] = max(self.curve[POINTS + j], self.curve[POINTS + i])
        for j in range(i - 1, -1, -1):
            self.curve[POINTS + j] = min(self.curve[POINTS + j], self.curve[POINTS + i])
        self.update()

    def mouseReleaseEvent(self, _):
        self._base = self._press = None
        self._shift = False
        if self.drag >= 0:
            self.drag = -1
            self.curve = fix_curve(self.curve)
            self.update()
            self.changed.emit()


class LevelSlider(ValueSlider):
    """A 1..5 fan response slider that shows the level's name instead of the number."""

    LEVELS = ("Very low", "Low", "Medium", "High", "Very high")

    def __init__(self, label: str, info: str = ""):
        super().__init__(label, 1, len(self.LEVELS), 3, "", info=info)

    def value_width(self) -> int:
        self.value.ensurePolished()
        fm = self.value.fontMetrics()
        return max(u(60), max(fm.horizontalAdvance(_(t)) for t in self.LEVELS) + 2)

    def words(self) -> list[tuple[int, str]]:
        return [(i, _(t)) for i, t in enumerate(self.LEVELS, 1)]

    def _show(self, v):
        self.value.setText(_(self.LEVELS[max(1, min(len(self.LEVELS), v)) - 1]))


class FansWindow(QWidget):
    """Mode choice, fan curves, power limits and the battery card; Saved / Apply at the bottom."""

    def __init__(self, main, parent=None):
        super().__init__(parent)
        self.main = main
        self.mode_id = None
        self.mode_names: dict = {}
        self.entry = None
        self._loading = False
        self._power_source_ac = main.status.get("ac", True)
        self._power_ac = {"ppt": {}, "nv": {}}
        self._power_battery = None
        self._floor_hold = Hold()  # keeps "(floor)" on the Power card's status line from blinking
        self._floor_key = None     # the mode, target and floor the hold belongs to

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        # The mode and its own command stay on top; the tabs below hold what the mode sets, one Apply for all
        top = QWidget()
        root = QVBoxLayout(top)
        root.setContentsMargins(u(24), uv(18), u(24), uv(4))
        root.setSpacing(uv(12))

        # Mode
        mc = QFrame()
        mc.setObjectName("card")
        ml = QVBoxLayout(mc)
        ml.setContentsMargins(u(20), uv(14), u(20), uv(14))
        ml.setSpacing(uv(10))
        top_row = QHBoxLayout()
        top_row.setSpacing(u(12))
        mod_lb = QLabel(_("Mode"))
        mod_lb.setContentsMargins(0, 6, 0, 0)
        top_row.addWidget(mod_lb, 0, Qt.AlignTop)
        self.mode_seg = Segmented(lambda m: self._select_mode(m, activate=True), width=0, flow=True)
        top_row.addWidget(self.mode_seg, 1, Qt.AlignTop)
        ml.addLayout(top_row)
        # The user's own command for the mode: kept in this user's settings, run by this program. It belongs to
        # the whole mode, so it sits right under the mode choice rather than on one of the tabs.
        self.mode_command = QLineEdit()
        self.mode_command.setMaxLength(mode_hook.MAX_LENGTH)
        self.mode_command.setPlaceholderText(_("Shell command, optional"))
        self.mode_command.textChanged.connect(self._dirty)
        ml.addWidget(ControlRow(_("Run when this mode starts"), self.mode_command, height=48, info=_("Runs as your user with /bin/sh -c each time Boreas switches to this mode, including a switch by the charger, a key or a game. It needs the Boreas window or tray icon to be running. BOREAS_MODE holds the mode number.")))
        btns = QHBoxLayout()
        btns.setSpacing(u(8))
        btns.addStretch(1)
        self.add_btn = QPushButton(_("Add mode"))
        self.rename = QPushButton(_("Rename"))
        self.remove = QPushButton(_("Delete"))
        for b, fn in ((self.add_btn, self._add_mode), (self.rename, self._rename_mode), (self.remove, self._remove_mode)):
            b.setObjectName("btn")
            b.setCursor(Qt.PointingHandCursor)
            b.clicked.connect(fn)
            btns.addWidget(b)
        ml.addLayout(btns)
        root.addWidget(mc)
        self.top_area = top

        # Tabs: each page scrolls on its own; a tab with nothing on this hardware is hidden (_sync_tabs)
        self.tab_seg = Segmented(self._select_tab, width=0)
        self.tab_seg.setProperty("nav", True)  # marked like the other page choices (Settings tabs, header button)
        self.tab_stack = QStackedWidget()
        self.tab_pages: dict[str, QWidget] = {}
        self.tab_buttons: dict[str, QPushButton] = {}
        page_layouts = {}
        for key, label in TABS:
            self.tab_buttons[key] = self.tab_seg.add(key, _(label), stretch=0)
            content = QWidget()
            lay = QVBoxLayout(content)
            lay.setContentsMargins(u(24), uv(12), u(24), uv(16))
            lay.setSpacing(uv(16))
            page = scroll_page(content)
            page.setObjectName(f"tab_{key}")
            keep_right_edge(page, lay, u(24))
            self.tab_pages[key] = page
            self.tab_stack.addWidget(page)
            page_layouts[key] = lay
        root.addWidget(self.tab_seg)
        self.tab = TABS[0][0]
        outer.addWidget(top)
        outer.addWidget(self.tab_stack, 1)
        root = page_layouts["fans"]

        # Fan curves
        fc, fl, _info = card(_("Fan curves"))
        self.edits = 0        # counts changes, so a reply can tell whether it is still current
        self.unsaved = False
        self.editors: dict[str, CurveEditor] = {}
        self.curve_missed: set[str] = set()  # fans saved without a curve because it had not arrived yet
        self.curve_ready: set[str] = set()  # fans whose editor shows a curve of the mode on screen
        self.curve_kept: set[str] = set()  # fans that had one when a factory curve was asked for
        self.curve_request: dict[str, int] = {}  # the last request per fan: an older reply is ignored
        fl.addSpacing(uv(10))
        for fan in main.status.get("fan_curves", []):
            ed = CurveEditor(_(TITLES[fan]), fan)
            ed.changed.connect(self._dirty)
            ed.changed.connect(lambda fan=fan: self.curve_ready.add(fan))  # dragged: the user's own curve
            self.editors[fan] = ed
            fl.addWidget(ed)
        if self.editors:
            drag_hint = QLabel(_("Hold Shift to drag all points together"))
            drag_hint.setObjectName("hint")
            drag_hint.setWordWrap(True)
            fl.addWidget(drag_hint)
        if not self.editors:
            lb = QLabel(_("This device doesn't support custom fan curves."))
            lb.setObjectName("hint")
            fl.addWidget(lb)
        fl.addWidget(hline())
        self.fans_apply = Switch(48, 28)
        self.fans_apply.toggled.connect(self._dirty)
        reset = QPushButton(_("Factory curve"))
        reset.setObjectName("btn")
        reset.setCursor(Qt.PointingHandCursor)
        reset.clicked.connect(self._factory)
        rw = QWidget()
        rw.setFixedHeight(uv(64))
        rh = QHBoxLayout(rw)
        rh.setContentsMargins(0, 0, 0, 0)
        rh.setSpacing(u(16))
        rh.addWidget(self.fans_apply)
        rh.addWidget(QLabel(_("Apply custom fan curve")))
        rh.addStretch(1)
        rh.addWidget(reset)
        fl.addWidget(rw)
        self._build_fan_response(fl)
        root.addWidget(fc)

        # Processor tab: what the mode asks of the CPU itself; titled like the Power tab's card
        self.cpu_card, cl, _info = card(_("Processor"))
        cpu_head = cl.count()  # the card's head and its line
        pl = cl
        # Firmware profile the mode writes, above everything it decides
        self.fw_profile_cb: QComboBox | None = None
        profiles = main.status.get("profile_choices") or []
        if len(profiles) > 1:
            cb = QComboBox()
            cb.setCursor(Qt.PointingHandCursor)
            cb.addItem(_("Auto"), None)  # named after the mode's own profile in _show_cpu_fields
            for key, label in FW_PROFILE_LABELS:
                if key in profiles:
                    cb.addItem(_(label), key)
            cb.currentIndexChanged.connect(self._dirty)
            self.fw_profile_cb = cb
            pl.addWidget(ControlRow(_("ASUS profile"), cb, info=_("Which ASUS preset (Silent, Balanced, Performance) this mode starts from. The starting fan and power settings come from it, and your settings are written on top. Usually leave it on Automatic.")))
        # CPU Boost (boost + EPP selector) under the firmware profile
        self.cpu_boost_cb: QComboBox | None = None
        if main.status.get("cpu_boost_supported", True):
            cb = QComboBox()
            cb.setCursor(Qt.PointingHandCursor)
            self.cpu_boost_cb = cb
            self._fill_boost_items(performance=False)
            cb.currentIndexChanged.connect(self._dirty)
            pl.addWidget(ControlRow(_("CPU Boost"), cb))
        # Energy preference (EPP) of the mode, under CPU Boost; Follows CPU Boost keeps the old pairing
        self.cpu_epp_cb: QComboBox | None = None
        epps = main.status.get("cpu_epp_choices") or []
        if epps:
            cb = QComboBox()
            cb.setCursor(Qt.PointingHandCursor)
            cb.addItem(_("Follow CPU Boost"), "auto")
            for key, label in EPP_LABELS:
                if key in epps:
                    cb.addItem(_(label), key)
            cb.currentIndexChanged.connect(self._dirty)
            self.cpu_epp_cb = cb
            pl.addWidget(ControlRow(_("Energy preference"), cb, info=_("How quickly the processor speeds up under load. The speed options feel snappier but run hotter; the battery options run cooler and last longer. Follow CPU Boost: follows the CPU Boost choice; Max is the fastest, Efficient and Disabled use the least battery.")))
        # Power profile (cpufreq governor) under CPU Boost: what the desktop's power menu set
        self.cpu_governor_cb: QComboBox | None = None
        governors = main.status.get("cpu_governors") or []
        if len(governors) > 1:
            cb = QComboBox()
            cb.setCursor(Qt.PointingHandCursor)
            for g_key, g_label in (
                ("default", _("Default")),
                ("powersave", _("Power saver")),
                ("performance", _("Performance")),
            ):
                if g_key in governors:
                    cb.addItem(g_label, g_key)
            cb.currentIndexChanged.connect(self._dirty)
            cb.currentIndexChanged.connect(self._sync_boost_items)
            self.cpu_governor_cb = cb
            r = ControlRow(_("Power profile"), cb, info=_("Default leaves the governor to the driver. Power saver lets the clock drop when it can and keeps the CPU Boost preference in effect. Performance holds every core at its highest clock; CPU Boost is then only on or off."))
            self.cpu_governor_info = r.info
            pl.addWidget(r)
            cb.currentIndexChanged.connect(self._sync_epp_enabled)
        # Logical CPUs kept online while the mode runs; the top value means all of them
        self.cpu_cores: ValueSlider | None = None
        threads = main.status.get("cpu_threads")
        if threads and threads.get("total") and threads.get("min") is not None and threads["min"] < threads["total"]:
            self.cpu_cores = ValueSlider(_("Active CPU threads"), threads["min"], threads["total"], threads["total"], "",
                                         max_text=_("All"), info=_("Turns off the highest-numbered threads while this mode runs, which also removes the SMT threads first. A mode without a limit turns all of them back on. cpu0 always stays on."))
            self.cpu_cores.slider.valueChanged.connect(self._dirty)
            pl.addWidget(self.cpu_cores)
        cl.addSpacing(uv(4))
        self.cpu_card.setVisible(cl.count() > cpu_head + 1)

        # Power tab
        pc, pl, self.power_info = card(_("Power"))  # the live state of the CPU temperature target
        self.power_card = pc
        # Two groups with a line between them: the temperature targets, then the switch with the power
        # limits it applies under it (greyed out while it is off).
        self.power_apply = Switch()
        self.power_apply.toggled.connect(self._dirty)
        self.power_apply.toggled.connect(self._sync_power_rows)
        power = [row(_("Apply power limits"), self.power_apply, height=56, info=_(
            "On: the limits below are used in this mode. Off: the laptop's own limits are used. The GPU "
            "temperature target is used either way."))]
        self.sliders: dict[str, ValueSlider] = {}
        attrs = main.status.get("attrs", {})
        for name, label in {**PPT_LABELS, **NV_LABELS}.items():
            a = attrs.get(name)
            if not a or a.get("min") is None or a.get("max") is None:
                continue
            s = ValueSlider(_(label), a["min"], a["max"], a["current"] or a["min"], NV_UNITS.get(name, "W"),
                            temperature=name == "nv_temp_target")
            s.slider.valueChanged.connect(lambda value, name=name: self._power_value_changed(name, value))
            self.sliders[name] = s
            if name in PPT_LABELS:
                power.append(s)
        ct = main.status.get("cpu_temp")
        # Sustained power floor: the target never requests SPL below it, the ladder takes over there
        self.cpu_floor = None
        spl = attrs.get("ppt_pl1_spl") or {}
        if ct and spl.get("min") is not None and spl.get("max") is not None:
            self.cpu_floor = ValueSlider(_("Sustained power floor"), spl["min"], spl["max"], spl["min"], "W",
                                         min_text=_("Off"), info=_("The controller never lowers the sustained limit (SPL) below this value. Once it is reached, the controller lowers the EPP, then switches boost off, then the power profile, and restores them in reverse order when the CPU cools. At the lowest position no floor is set and the firmware's own minimum applies."))
            self.cpu_floor.slider.valueChanged.connect(self._dirty)
        power += [s for n, s in self.sliders.items() if n in NV_LABELS]
        base_tgp = (attrs.get("nv_base_tgp") or {}).get("current")
        if base_tgp is not None:  # read only: the dGPU's base TGP on models that report it
            tgp = QLabel(_("Base TGP: {w} W").format(w=base_tgp))
            tgp.setObjectName("hint")
            tgp.setWordWrap(True)
            power.append(tgp)
        # Shared CPU target and floor; the target's top value disables feedback.
        temps = []
        self.cpu_temp = None
        if ct:
            self.cpu_temp_info = _("Lowers the CPU power limits toward the target; short bursts can still overshoot by a few degrees, since the firmware sets a floor on the limits.")
            self.cpu_conflict = _("With the Performance power profile the EPP cannot be lowered: when the target is exceeded the controller switches boost off and falls back to the default power profile until the CPU cools.")
            self.cpu_temp = ValueSlider(_("CPU temperature target"), ct["min"], ct["max"], ct["max"], "°C",
                                        max_text=_("Default"), info=self.cpu_temp_info, temperature=True)
            self.cpu_temp.slider.valueChanged.connect(self._dirty)
            temps.append(self.cpu_temp)
            if self.cpu_floor is not None:
                temps.append(self.cpu_floor)  # right under the target it belongs to
            self.cpu_temp.slider.valueChanged.connect(self._sync_conflict_hint)
            self.cpu_temp.slider.valueChanged.connect(self._sync_power_rows)
            if self.cpu_governor_cb is not None:
                self.cpu_governor_cb.currentIndexChanged.connect(self._sync_conflict_hint)
        # All source-specific sliders, including the GPU target, follow this selector.
        # The CPU policy, target and floor above stay shared.
        self.power_source_controls = QWidget()
        source_layout = QVBoxLayout(self.power_source_controls)
        source_layout.setContentsMargins(0, 0, 0, 0)
        self.power_source_seg = Segmented(self._select_power_source, width=0)
        self.power_source_seg.add(True, _("On AC"))
        self.power_source_seg.add(False, _("On battery"))
        self.power_source_seg.set_checked(self._power_source_ac)
        source_layout.addWidget(self.power_source_seg)
        hint = QLabel(_("The battery limits are used when the charger is unplugged."))
        hint.setObjectName("hint")
        hint.setWordWrap(True)
        source_layout.addWidget(hint)
        self.same_as_ac = Switch()
        self.same_as_ac.setChecked(True)
        self.same_as_ac.toggled.connect(self._same_as_ac_changed)
        self.same_as_ac_row = row(_("Same as on AC"), self.same_as_ac, height=56)
        source_layout.addWidget(self.same_as_ac_row)
        self.same_as_ac_row.setVisible(not self._power_source_ac)
        self._sync_power_source_controls()
        power.insert(0, self.power_source_controls)
        if temps:  # room between the line above and the selector's own frame
            source_layout.setContentsMargins(0, uv(12), 0, 0)
        for group in (temps, power):
            if group and pl.count() > 2:  # the card's head and its line come first
                pl.addWidget(hline())
            for w in group:
                pl.addWidget(w)
        self._sync_power_rows()
        self._sync_epp_enabled()
        pl.addSpacing(uv(4))
        # without a limit or a temperature target the card would hold only a switch that applies nothing
        pc.setVisible(bool(self.sliders) or self.cpu_temp is not None)
        power_page = page_layouts["power"]
        power_page.addWidget(pc)
        # The battery card is built in the main window; the design shows it on the Power tab
        self.pil_card = getattr(main, "pil_card", None)
        if self.pil_card is not None:
            power_page.addWidget(self.pil_card)
            # its label widths were measured in the main window's font: measure them again here
            refit_text_widths(self.pil_card.findChildren(QWidget))

        cpu_page = page_layouts["processor"]
        cpu_page.addWidget(self.cpu_card)
        # CPU tuning (SMU limits, Curve Optimizer): hidden where the service does not offer it
        self.tuning_card = TuningCard(main, self._dirty, lambda: self.mode_id)
        cpu_page.addWidget(self.tuning_card)

        # GPU tuning and GPU status (hidden until the service knows what the NVIDIA driver allows)
        self.gpu_panel = GpuPanel(self)
        page_layouts["gpu"].addWidget(self.gpu_panel)

        for lay in page_layouts.values():
            lay.addStretch(1)
        # one label column for the whole window, every tab and the mode's command row
        align_sliders(self.findChildren(ValueSlider) + self.findChildren(ControlRow))
        self._sync_tabs()

        # Bottom bar: status + Apply
        bottom = QHBoxLayout()
        bottom.setSpacing(u(10))
        self.result_icon = CheckDot()
        self.result_icon.hide()
        self.result = QLabel()
        self.result.setObjectName("dim")
        self.result.setWordWrap(True)  # do not cut off a long error message
        self.result.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        apply = QPushButton(_("Apply"))
        apply.setObjectName("primary")
        apply.setCursor(Qt.PointingHandCursor)
        apply.setFixedSize(u(130), uv(44))
        apply.setDefault(True)
        apply.clicked.connect(self._apply)
        bottom.addWidget(self.result_icon)
        bottom.addWidget(self.result, 1)
        bottom.addWidget(apply)
        self.footer = footer_bar(bottom)
        outer.addWidget(self.footer)

        self.reload_modes(main.status["mode"])

    # ---- tabs ----

    def _tab_cards(self, key: str) -> list:
        """What a tab shows; the tab is hidden when every one of these is hidden on this hardware."""
        if key == "fans":
            return []          # always shown
        if key == "power":
            return [self.power_card, self.pil_card]
        if key == "processor":
            return [self.cpu_card, self.tuning_card]
        return [self.gpu_panel]

    def tab_shown(self, key: str) -> bool:
        cards = self._tab_cards(key)
        return not cards or any(c is not None and not c.isHidden() for c in cards)

    def _sync_tabs(self) -> None:
        """Show the tabs that have something on this hardware; leave a tab that has just emptied."""
        shown = [key for key, _label in TABS if self.tab_shown(key)]
        for key, button in self.tab_buttons.items():
            button.setVisible(key in shown)
        # a single tab needs no tab bar
        self.tab_seg.setVisible(len(shown) > 1)
        self._select_tab(self.tab if self.tab in shown else shown[0])

    def _select_tab(self, key: str) -> None:
        self.tab = key
        self.tab_seg.set_checked(key)
        self.tab_stack.setCurrentWidget(self.tab_pages[key])

    def visible_tabs(self) -> list:
        return [key for key, _label in TABS if not self.tab_buttons[key].isHidden()]

    # ---- fan response (opt-in, raw firmware path) ----

    def _build_fan_response(self, fl) -> None:
        """Ramp up / ramp down under the curves. The switch turns the service's access on or off at once
        (it is global); the two levels belong to the mode and are saved with Apply."""
        self.fan_resp_switch: Switch | None = None
        self.hyst_up: LevelSlider | None = None
        self.hyst_down: LevelSlider | None = None
        if not self.editors or "fan_response" not in self.main.status:
            return
        fl.addWidget(hline())
        self.fan_resp_switch = Switch(48, 28)
        self.fan_resp_switch.toggled.connect(self._fan_response_toggled)
        fl.addWidget(row(_("Fan response"), self.fan_resp_switch, height=56, info=_(
            "On: you set how fast the fans speed up and slow down with the sliders below. Off: the laptop's own "
            "setting is used. Takes effect at once, in every mode.")))
        info = _("How fast the fan speeds up or slows down when the temperature changes. Applies to the whole mode.")
        self.hyst_up = LevelSlider(_("Ramp up"), info)
        self.hyst_down = LevelSlider(_("Ramp down"), info)
        for s in (self.hyst_up, self.hyst_down):
            s.slider.valueChanged.connect(self._dirty)
            fl.addWidget(s)
        self._sync_fan_response()

    def _fan_response(self) -> dict:
        return self.main.status.get("fan_response") or {}

    def _sync_fan_response(self) -> None:
        if self.fan_resp_switch is None:
            return
        fr = self._fan_response()
        self.fan_resp_switch.blockSignals(True)
        self.fan_resp_switch.setChecked(bool(fr.get("enabled")))
        self.fan_resp_switch.blockSignals(False)
        supported = bool(fr.get("supported"))
        for s in (self.hyst_up, self.hyst_down):
            s.setVisible(supported)

    def _show_hyst(self) -> None:
        if self.hyst_up is None:
            return
        fr, entry = self._fan_response(), self.entry or {}
        loading = self._loading
        self._loading = True
        try:
            for s, key in ((self.hyst_up, "up"), (self.hyst_down, "down")):
                v = entry.get(f"hyst_{key}") or fr.get(f"default_{key}") or 3
                s.slider.setValue(v)
        finally:
            self._loading = loading

    def _fan_response_toggled(self, on: bool) -> None:
        sw = self.fan_resp_switch

        def done(r):
            if isinstance(r, Exception):
                sw.blockSignals(True)
                sw.setChecked(not on)
                sw.blockSignals(False)
                self.result_icon.hide()
                self.result.setText(tr_msg(str(r)))
                return
            self.main.status["fan_response"] = r.get("fan_response") or {}
            self._sync_fan_response()
            self._show_hyst()
        run_async(lambda: self.main.call("set_fan_response", on=on), done)

    # ---- status row ----

    def _fill_boost_items(self, performance: bool, keep: str | None = None):
        """The CPU Boost choices. Under the performance governor the kernel fixes the EPP, so only
        boost on/off is left: the list shrinks to Performance / Disabled."""
        cb = self.cpu_boost_cb
        if cb is None:
            return
        if performance:
            items = (("max", _("Performance")), ("disabled", _("Disabled")))
        else:
            items = (("default", _("Default")), ("disabled", _("Disabled")), ("efficient", _("Efficient")),
                     ("balanced", _("Balanced")), ("aggressive", _("Aggressive")), ("max", _("Max")))
        keys = [k for k, _l in items]
        if keep is not None and keep not in keys:
            keep = "disabled" if keep == "disabled" else keys[0]
        cb.blockSignals(True)
        cb.clear()
        for key, label in items:
            cb.addItem(label, key)
        idx = cb.findData(keep) if keep is not None else -1
        cb.setCurrentIndex(idx if idx >= 0 else 0)
        cb.blockSignals(False)

    def _sync_epp_enabled(self, *_args):
        """Under the performance governor the kernel fixes the EPP: the choice is idle then."""
        if self.cpu_epp_cb is None:
            return
        fixed = self.cpu_governor_cb is not None and self.cpu_governor_cb.currentData() == "performance"
        self.cpu_epp_cb.setEnabled(not fixed)

    def _sync_power_rows(self, *_args):
        """A slider that is not in effect is greyed out: the limits with the switch off, the floor without a target."""
        inherited = not self._power_source_ac and self._power_battery is None
        for name, s in self.sliders.items():
            s.setEnabled(not inherited and (self.power_apply.isChecked() or NV_UNITS.get(name) == "°C"))
        if self.cpu_floor is not None:  # the floor belongs to the temperature target: idle without one
            t = self.cpu_temp.slider
            self.cpu_floor.setEnabled(t.value() < t.maximum())

    def _sync_power_source_controls(self):
        battery = self.main.status.get("battery") or {}
        has_battery = battery.get("limit") is not None or battery.get("capacity") is not None
        visible = has_battery and bool(self.sliders)
        self.power_source_controls.setVisible(visible)
        if not visible and not self._power_source_ac:
            self._select_power_source(True)

    def _power_value_changed(self, name, value):
        if self._loading:
            return
        values = self._power_ac if self._power_source_ac else self._power_battery
        if values is not None:
            key = "ppt" if name in PPT_LABELS else "nv"
            values.setdefault(key, {})[name] = value
            self._dirty()

    def _show_power_values(self):
        loading = self._loading
        self._loading = True
        try:
            self.same_as_ac.setChecked(self._power_battery is None)
            self.same_as_ac_row.setVisible(not self._power_source_ac)
            for name, s in self.sliders.items():
                key = "ppt" if name in PPT_LABELS else "nv"
                value = None
                if not self._power_source_ac and self._power_battery is not None:
                    value = self._power_battery.get(key, {}).get(name)
                if value is None:
                    value = self._power_ac[key].get(name)
                s.slider.setValue(value if value is not None else self._fallback(name))
            self._sync_power_rows()
        finally:
            self._loading = loading

    def _select_power_source(self, ac):
        self._power_source_ac = ac
        self.power_source_seg.set_checked(ac)
        self._show_power_values()

    def _same_as_ac_changed(self, same):
        if self._loading:
            return
        self._power_battery = None if same else copy.deepcopy(self._power_ac)
        self._show_power_values()
        self._dirty()

    def _sync_conflict_hint(self, *_args):
        """The target's info icon also explains the Performance power profile's effect while both are selected."""
        if self.cpu_temp is None or self.cpu_governor_cb is None:
            return
        on = self.cpu_temp.slider.value() < self.cpu_temp.slider.maximum()
        conflict = on and self.cpu_governor_cb.currentData() == "performance"
        set_info(self.cpu_temp.info, self.cpu_temp_info + ("\n\n" + self.cpu_conflict if conflict else ""))

    def refresh_units(self) -> None:
        """The temperature unit changed: draw the curves and temperature captions again (values stay in Celsius)."""
        for ed in self.editors.values():
            ed.update()
        for s in [*self.sliders.values(), self.cpu_temp]:
            if s is not None and s.temperature:
                s.refresh()

    def render_gpu_tune(self, gt) -> None:
        self.gpu_panel.render(gt)
        self._sync_tabs()

    def render_cpu_temp(self, ct: dict | None, active_mode) -> None:
        """The Power card's info line: what the target is doing right now in the active mode."""
        self.tuning_card.render(self.main.status.get("tuning"))
        self._sync_power_source_controls()
        self._sync_fan_response()
        self._sync_tabs()
        if not ct or ct.get("target") is None or self.mode_id != active_mode:
            self._floor_hold.clear()
            self.power_info.setText("")
            return
        if ct.get("state") == "error" and ct.get("error"):
            self._floor_hold.clear()
            self.power_info.setText(tr_msg(ct["error"]))
            return
        floor = ct.get("floor_w")
        key = (active_mode, ct["target"], floor)
        if key != self._floor_key:  # another mode, target or floor: nothing seen before applies to it
            self._floor_key = key
            self._floor_hold.clear()
        parts = [prefs.localize_text(_("Target {temp} °C").format(temp=ct["target"]))]
        pl1 = (ct.get("requested_w") or {}).get("ppt_pl1_spl")
        if pl1 is None:
            pl1 = (ct.get("ceilings_w") or {}).get("ppt_pl1_spl")
        if pl1 is not None:
            # At the floor is a fact about the limit, whatever the temperature is this second. Around the
            # target the controller also takes one recovery step and cuts it back at once; only that step
            # is bridged, by showing the floor a little longer. Any other value is shown as it is.
            if floor is not None and pl1 <= floor:
                self._floor_hold(True)
                text = _("PL1 {watts} W").format(watts=pl1) + f" ({_('floor')})"
            elif floor is not None and pl1 <= floor + FLOOR_SLACK_W and self._floor_hold(False):
                text = _("PL1 {watts} W").format(watts=floor) + f" ({_('floor')})"
            else:
                self._floor_hold.clear()
                text = _("PL1 {watts} W").format(watts=pl1)
            parts.append(text)
        engaged = (ct.get("ladder") or [])[:ct.get("stage") or 0]
        kinds = [r.split(":")[0] for r in engaged]
        if "epp" in kinds:
            parts.append(_("EPP lowered"))
        if "boost" in kinds:
            parts.append(_("boost off"))
        if "governor" in kinds:
            parts.append(_("power profile lowered"))
        self.power_info.setText(" · ".join(parts))

    def _sync_boost_items(self, *_args):
        if self.cpu_governor_cb is None or self.cpu_boost_cb is None:
            return
        performance = self.cpu_governor_cb.currentData() == "performance"
        current = self.cpu_boost_cb.currentData()
        if performance != (self.cpu_boost_cb.count() == 2):
            self._fill_boost_items(performance, keep=current)
            self._dirty()

    def _set_status(self, text: str):
        self.result.setText(tr_msg(text))
        self.result_icon.setVisible(text == "Saved")

    def _dirty(self, *_args):
        if not self._loading:
            self.edits += 1
            self.unsaved = True
            self._set_status("Not saved")

    def follow_mode(self, mode_id) -> None:
        """The active mode changed somewhere else (tray, main page, Fn key): show that mode, so
        Apply does not quietly switch back. A page with unsaved edits is left alone."""
        if mode_id != self.mode_id and mode_id in self.mode_names and not self.unsaved:
            self._select_mode(mode_id)

    # ---- modes ----

    def reload_modes(self, select: int):
        modes = self.main.status["modes"]
        self.mode_names = {m["id"]: mode_name(m) for m in modes}
        self.mode_seg.clear()
        for m in modes:
            self.mode_seg.add(m["id"], mode_name(m))
        self._select_mode(select if select in self.mode_names else next(iter(self.mode_names), None))

    def _select_mode(self, mode_id, activate: bool = False):
        if mode_id is None:
            return
        self.mode_id = mode_id
        self.loaded_mode = None  # Apply waits until this mode's own values are on screen
        self.mode_seg.set_checked(mode_id)
        builtin = mode_id in (0, 1, 2)
        self.rename.setEnabled(not builtin)
        self.remove.setEnabled(not builtin)
        switch = activate and self.main.status.get("mode") != mode_id
        token = self.main.hold_mode(mode_id) if switch else None  # a click here is not a change "elsewhere"
        def fetch():
            if switch:
                self.main.call("set_mode", mode=mode_id)
            return self.main.call("get_mode", mode=mode_id)
        def after(r):
            if token is not None:
                self.main.release_mode(token)
            if mode_id != self.mode_id:
                return  # the reply of a mode the user has already left
            self._show_entry(r)
            if activate and token is None:
                self.main.refresh()
        run_async(fetch, after)

    def _show_entry(self, r):
        if isinstance(r, Exception):
            self.result_icon.hide()
            self.result.setText(tr_msg(str(r)))
            return
        self.loaded_mode = self.mode_id
        for s in self.findChildren(ValueSlider):
            s.value.cancel()  # a number typed for the mode before
        self._loading = True
        try:
            self.entry = r["mode"]
            self.fans_apply.setChecked(self.entry["fans_apply"])
            self.power_apply.setChecked(self.entry["power_apply"])
            self._power_ac = {key: dict(self.entry.get(key) or {}) for key in ("ppt", "nv")}
            self._power_battery = copy.deepcopy(self.entry.get("battery"))
            for name in self.sliders:
                key = "ppt" if name in PPT_LABELS else "nv"
                v = self._power_ac[key].get(name)
                # without a saved value, do not keep the previous mode's value (back to the default)
                self._power_ac[key][name] = int(v if v is not None else self._fallback(name))
            self._show_power_values()
            if self.cpu_governor_cb is not None:
                idx = self.cpu_governor_cb.findData(self.entry.get("cpu_governor") or "default")
                self.cpu_governor_cb.setCurrentIndex(idx if idx >= 0 else 0)
            if self.cpu_boost_cb is not None:
                performance = self.cpu_governor_cb is not None and self.cpu_governor_cb.currentData() == "performance"
                self._fill_boost_items(performance, keep=self.entry.get("cpu_boost") or "default")
            self._show_cpu_fields(self.entry)
            if self.cpu_temp:
                self.cpu_temp.slider.setValue(self.entry.get("cpu_temp") or self.cpu_temp.slider.maximum())
                self._sync_conflict_hint()
            if self.cpu_floor:
                self.cpu_floor.slider.setValue(self.entry.get("cpu_temp_floor_w") or self.cpu_floor.slider.minimum())
            self.tuning_card.load(self.entry)
            self.gpu_panel.load(self.entry)
            self.curve_ready = set()
            self.curve_missed = set()
            self.curve_kept = set()
            for fan, ed in self.editors.items():
                curve = self.entry.get(f"fan_{fan}")
                if curve:
                    ed.set_curve(curve)
                    self.curve_ready.add(fan)
                else:
                    self._load_default(fan)
            self._show_hyst()
        finally:
            self._loading = False
        self.unsaved = False
        self._set_status("Saved")

    def _auto_profile_text(self) -> str:
        """"Automatic (Performance)": the ASUS profile the mode's base gives when none is chosen."""
        mode = next((m for m in self.main.status.get("modes", []) if m.get("id") == self.mode_id), None)
        name = dict(FW_PROFILE_LABELS).get(hw.PROFILE_BY_BASE.get(mode.get("base"))) if mode else None
        return _("Automatic ({profile})").format(profile=_(name)) if name else _("Auto")

    def _show_cpu_fields(self, entry: dict) -> None:
        """Firmware profile, energy preference, CPU threads and the mode's own command."""
        if self.fw_profile_cb is not None:
            self.fw_profile_cb.setItemText(0, self._auto_profile_text())
            idx = self.fw_profile_cb.findData(entry.get("fw_profile"))
            self.fw_profile_cb.setCurrentIndex(idx if idx >= 0 else 0)
        if self.cpu_epp_cb is not None:
            idx = self.cpu_epp_cb.findData(entry.get("cpu_epp") or "auto")
            self.cpu_epp_cb.setCurrentIndex(idx if idx >= 0 else 0)
        self._sync_epp_enabled()
        if self.cpu_cores is not None:
            n = entry.get("cpu_cores")
            self.cpu_cores.slider.setValue(n if type(n) is int else self.cpu_cores.slider.maximum())
        self.mode_command.setText(mode_hook.command_for(self.main.settings, self.mode_id))

    def _fallback(self, name: str) -> int:
        a = self.main.status.get("attrs", {}).get(name) or {}
        # Missing AC values must not capture a currently applied battery limit.
        if not self.main.status.get("ac", True):
            for k in ("default", "min"):
                if a.get(k) is not None:
                    return a[k]
            return 0
        if self.mode_id == self.main.status.get("mode") and a.get("current") is not None:
            return a["current"]
        for k in ("default", "current", "min"):
            if a.get(k) is not None:
                return a[k]
        return 0

    def _load_default(self, fan):
        # Until the reply arrives the editor still draws the previous curve (another mode's,
        # or the one being reset): Apply must not save that as this mode's curve.
        mode = self.mode_id
        request = self.curve_request[fan] = self.curve_request.get(fan, 0) + 1
        if fan in self.curve_ready:
            self.curve_kept.add(fan)
            self.curve_ready.discard(fan)

        def done(r):
            if mode != self.mode_id or request != self.curve_request[fan]:
                return
            kept = fan in self.curve_kept
            self.curve_kept.discard(fan)
            if isinstance(r, Exception):
                if kept:
                    self.curve_ready.add(fan)  # still the mode's own curve on the screen
                    if fan in self.curve_missed:
                        # Apply went out in between and saved the mode without it
                        self.curve_missed.discard(fan)
                        self._dirty()
                self.result_icon.hide()
                self.result.setText(tr_msg(str(r)))
                return
            if fan in self.curve_ready:
                return  # dragged while the request was on its way: the user's own curve stays
            self.editors[fan].set_curve(r["curve"])
            self.curve_ready.add(fan)
            if fan in self.curve_missed:
                # Apply went out before this curve was here, so the mode was saved without it
                self.curve_missed.discard(fan)
                self._dirty()
        run_async(lambda: self.main.call("default_curve", fan=fan, mode=mode), done)

    def _factory(self):
        # only what the fan card shows: the temperature target, the power limits and the rest of the mode stay
        for fan in self.editors:
            self._load_default(fan)
        self.fans_apply.setChecked(False)
        if self.hyst_up is not None:
            fr = self._fan_response()
            for sl, key in ((self.hyst_up, "up"), (self.hyst_down, "down")):
                sl.slider.setValue(fr.get(f"default_{key}") or 3)
        self._dirty()

    def _add_mode(self):
        def done(r):
            if isinstance(r, Exception):
                self._set_status(str(r))
                return
            self.main.refresh(lambda: self.reload_modes(r["mode"]))
        run_async(lambda: self.main.call("add_mode", source=self.mode_id), done)

    def _rename_mode(self):
        name, ok = QInputDialog.getText(self, _("Mode name"), _("New name:"), text=self.mode_names.get(self.mode_id, ""))
        if ok and name.strip():
            mode = self.mode_id
            run_async(lambda: self.main.call("update_mode", mode=mode, data={"name": name.strip()}),
                      lambda r: self._after_mode_change(r, lambda: mode))

    def _remove_mode(self):
        mode = self.mode_id

        def done(r):
            if not isinstance(r, Exception):
                mode_hook.forget(self.main.settings, mode)  # a new mode may get this id later
            self._after_mode_change(r, lambda: self.main.status["mode"])
        run_async(lambda: self.main.call("remove_mode", mode=mode), done)

    def _after_mode_change(self, r, select):
        if isinstance(r, Exception):
            self._set_status(str(r))
            return
        self.main.refresh(lambda: self.reload_modes(select()))

    def _apply(self):
        if getattr(self, "loaded_mode", self.mode_id) != self.mode_id:
            # The sliders still show another mode: saving now would copy it over this one. Ask for
            # this mode's values again; the reply fills the page or shows why it cannot.
            self._select_mode(self.mode_id)
            return
        tuning_card = getattr(self, "tuning_card", None)
        if (tuning_card is not None and tuning_card.co_unasked and tuning_card.data().get("co_all") is not None
                and not tuning_card.confirm_offset()):
            return
        power = getattr(self, "_power_ac", None)
        if power is None:
            power = {key: {n: s.slider.value() for n, s in self.sliders.items() if n in labels}
                     for key, labels in (("ppt", PPT_LABELS), ("nv", NV_LABELS))}
        data = {
            "fans_apply": self.fans_apply.isChecked(),
            "power_apply": self.power_apply.isChecked(),
            "ppt": dict(power["ppt"]),
            "nv": dict(power["nv"]),
            "battery": copy.deepcopy(getattr(self, "_power_battery", None)),
        }
        if self.cpu_boost_cb is not None:
            data["cpu_boost"] = self.cpu_boost_cb.currentData() or "default"
        if self.cpu_governor_cb is not None:
            data["cpu_governor"] = self.cpu_governor_cb.currentData() or "default"
        if self.cpu_temp:
            v = self.cpu_temp.slider.value()
            data["cpu_temp"] = v if v < self.cpu_temp.slider.maximum() else None
        if self.cpu_floor:
            v = self.cpu_floor.slider.value()
            data["cpu_temp_floor_w"] = v if v > self.cpu_floor.slider.minimum() else None
        fr = self.main.status.get("fan_response") or {}
        if getattr(self, "hyst_up", None) is not None and fr.get("supported"):
            for s, key in ((self.hyst_up, "up"), (self.hyst_down, "down")):
                v = s.slider.value()
                # the firmware's own value is stored as "none", so the mode keeps following it
                data[f"hyst_{key}"] = None if v == fr.get(f"default_{key}") else v
        if self.fw_profile_cb is not None:
            data["fw_profile"] = self.fw_profile_cb.currentData()
        if self.cpu_epp_cb is not None:
            data["cpu_epp"] = self.cpu_epp_cb.currentData() or "auto"
        if self.cpu_cores is not None:
            v = self.cpu_cores.slider.value()
            data["cpu_cores"] = v if v < self.cpu_cores.slider.maximum() else None
        if tuning_card is not None:
            data.update(tuning_card.data())
        gpu_panel = getattr(self, "gpu_panel", None)
        if gpu_panel is not None:
            data.update(gpu_panel.data())
        command = self.mode_command.text()
        known = list(self.mode_names)
        for fan, ed in self.editors.items():
            # a curve that is not this mode's yet is saved as "none": the firmware curve
            data[f"fan_{fan}"] = list(ed.curve) if fan in self.curve_ready else None
        self.curve_missed = set(self.editors) - self.curve_ready if data["fans_apply"] else set()
        mode = self.mode_id
        sent = self.edits
        self._set_status("Applying…")

        switch = self.main.status.get("mode") != mode
        token = self.main.hold_mode(mode) if switch else None

        def apply_and_activate():
            if switch:
                self.main.call("set_mode", mode=mode)
            return self.main.call("update_mode", mode=mode, data=data)

        def done(r):
            if not isinstance(r, Exception):
                # saved only with the mode: a refused update leaves the old command in place too
                mode_hook.store(self.main.settings, mode, command, known)
            if isinstance(r, Exception):
                self._set_status(str(r))
            elif mode == self.mode_id:
                # something changed while the request was on its way: that part is not saved
                self.unsaved = self.edits != sent
                error = r.get("error")  # stored, but the hardware refused a part of it
                self._set_status("Not saved" if self.unsaved else error or "Saved")
            if token is not None:
                self.main.release_mode(token)
            else:
                self.main.refresh()
        run_async(apply_and_activate, done)
