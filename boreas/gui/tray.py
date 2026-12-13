"""Extra tray icons that show the CPU and GPU temperature as a number.

They use the temperatures the status already carries: nothing new is read, and a sleeping dGPU is
never asked (its icon shows "--" and the runtime state in the tooltip)."""

from __future__ import annotations

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import QMenu, QSystemTrayIcon

from .. import prefs

SIZES = (16, 20, 22, 24, 32, 48, 64, 128)  # the same sizes as the main tray icon (app.ICON_SIZES)
BACKGROUND = "#2b2b2b"
HEAT_COLORS = ("#ffffff", "#f0a030", "#ff5c5c")


def tray_available() -> bool:
    return QSystemTrayIcon.isSystemTrayAvailable()


def _font_for(text: str, size: int) -> QFont:
    font = QFont()
    font.setBold(True)
    px = max(6, round(size * (0.62 if len(text) <= 2 else 0.48)))
    font.setPixelSize(px)
    # never wider than the icon (a three-digit Fahrenheit value in 16 px)
    while px > 6 and QFontMetrics(font).horizontalAdvance(text) > size * 0.92:
        px -= 1
        font.setPixelSize(px)
    return font


def temp_pixmap(text: str, style: str, heat: int, size: int) -> QPixmap:
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    qp = QPainter(pm)
    qp.setRenderHint(QPainter.Antialiasing)
    qp.setRenderHint(QPainter.TextAntialiasing)
    mono = prefs.tray_mono(style)
    if mono is None:
        qp.setPen(Qt.NoPen)
        qp.setBrush(QColor(BACKGROUND))
        qp.drawRoundedRect(QRectF(0, 0, size, size), size * 0.2, size * 0.2)
        color = HEAT_COLORS[max(0, min(heat, 2))]
    else:
        color = mono
    qp.setPen(QColor(color))
    qp.setFont(_font_for(text, size))
    qp.drawText(QRectF(0, 0, size, size), Qt.AlignCenter, text)
    qp.end()
    return pm


def tempicon(text: str, style: str, heat: int) -> QIcon:
    """Every size drawn on its own, like the main tray icon."""
    ic = QIcon()
    for size in SIZES:
        ic.addPixmap(temp_pixmap(text, style, heat, size))
    return ic


class TempTrayIcons:
    """The CPU and GPU temperature icons, made when first switched on and hidden when switched off."""

    KINDS = ("cpu", "gpu")

    def __init__(self, main):
        self.main = main
        self.icons: dict = {}
        self.menus: dict = {}
        self._drawn: dict = {}
        self._tips: dict = {}

    def enabled(self, kind: str) -> bool:
        return prefs.get_bool(self.main.settings, f"tray_{kind}_temp", False)

    def active(self) -> bool:
        """Some temperature icon is shown (the status is then read as often as with the window open)."""
        return any(icon.isVisible() for icon in self.icons.values())

    def _icon(self, kind: str) -> QSystemTrayIcon:
        icon = self.icons.get(kind)
        if icon is None:
            icon = QSystemTrayIcon(self.main)
            icon.activated.connect(self.main._tray_click)
            # Its own menu with the same entries as the main one (filled by the main window): one QMenu
            # exported by several tray icons is not something the D-Bus tray backend promises to handle.
            menu = QMenu()
            if self.main.status:
                self.main._fill_tray_menu(menu)
            icon.setContextMenu(menu)
            self.icons[kind], self.menus[kind] = icon, menu
        return icon

    def update(self, status: dict) -> None:
        style = prefs.tray_style(self.main.settings)
        temps = status.get("temps") or {}
        gpu = status.get("gpu")
        available = tray_available()
        for kind in self.KINDS:
            wanted = available and self.enabled(kind) and (kind == "cpu" or bool(gpu))
            if not wanted:
                if kind in self.icons:
                    self.icons[kind].hide()
                continue
            icon = self._icon(kind)
            t = temps.get(kind)
            if t is None:
                text, heat = "--", 0
                state = (gpu or {}).get("dgpu_runtime") if kind == "gpu" else ""
                tip = f"Boreas {kind.upper()}" + (f" · {state}" if state else "")
            else:
                text, heat = str(prefs.temp_number(t)), prefs.heat_band(t)
                tip = f"Boreas {kind.upper()} · {prefs.fmt_temp(t)}"
            key = (text, style, heat)
            if self._drawn.get(kind) != key:  # a new icon each time would flood the tray with updates
                self._drawn[kind] = key
                icon.setIcon(tempicon(text, style, heat))
            if self._tips.get(kind) != tip:
                self._tips[kind] = tip
                icon.setToolTip(tip)
            if not icon.isVisible():
                icon.show()

    def hide(self) -> None:
        for icon in self.icons.values():
            icon.hide()
