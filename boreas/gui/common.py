from __future__ import annotations

import os
import stat
import tempfile
import time

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal

from .themes import DARK, LIGHT, THEMES, palette_for

ACCENT = "#4cc2ff"  # tray / window icon
MODE_COLORS = {2: "#5aa9e6", 0: "#e8e8e8", 1: "#ff5c5c"}  # Silent / Balanced / Turbo

# Updated in place when the theme changes so custom-painted widgets can read it on every paint.
T: dict = dict(DARK)

# A visible focus ring, on while gamepad navigation runs (a mouse click would show it on every button otherwise)
FOCUS_RING = False

# Good / bad state colors (a dot, a word). The darker pair keeps 4.5:1 contrast on light cards.
STATE_COLORS = {"dark": {"good": "#3fb950", "bad": "#ff5c5c"}, "light": {"good": "#1a7f37", "bad": "#cf222e"}}


def _private(folder: str) -> bool:
    """A real folder (not a link) of this user that nobody else can write."""
    try:
        st = os.lstat(folder)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o022


def private_dir() -> str | None:
    """This user's own runtime folder for local sockets: XDG_RUNTIME_DIR, or a 0700 boreas-<uid> folder in the
    temp folder when that is missing. None when neither is safe (a name someone else took first)."""
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime and os.path.isabs(runtime) and _private(runtime):
        return runtime
    folder = os.path.join(tempfile.gettempdir(), f"boreas-{os.getuid()}")
    try:
        os.mkdir(folder, 0o700)
    except FileExistsError:
        pass
    except OSError:
        return None
    if not _private(folder):
        return None
    if stat.S_IMODE(os.lstat(folder).st_mode) & 0o077:
        try:
            os.chmod(folder, 0o700)
        except OSError:
            return None
    return folder


def private_socket(base: str) -> str:
    """Full path for a single-instance QLocalServer socket. A bare name would land in shared /tmp, where
    another local user could create it first and answer in our place."""
    folder = private_dir()
    return os.path.join(folder, base) if folder else f"{base}-{os.getuid()}"


def light_card(palette: dict | None = None) -> bool:
    """The palette's cards are light (judged by the card color, so every named theme works)."""
    c = str((palette or T).get("card", "")).lstrip("#")
    if len(c) != 6:
        return False
    try:
        r, g, b = (int(c[i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        return False
    return 0.299 * r + 0.587 * g + 0.114 * b > 140


def state_color(kind: str, palette: dict | None = None) -> str:
    """kind: 'good' | 'bad'; the shade follows the theme's card color."""
    return STATE_COLORS["light" if light_card(palette) else "dark"][kind]

# Design sizes follow the 592 px wide mockup; a single factor scales them down on a real screen.
# BOREAS_SCALE=1 gives the mockup's exact size, 0.8 a smaller one.
try:
    SCALE = min(1.6, max(0.5, float(os.environ.get("BOREAS_SCALE", "0.78"))))
except ValueError:
    SCALE = 0.78


class Hold:
    """True for a while after its condition was last seen.

    The temperature controller judges its state every second, so around the target a status word would
    appear and vanish with every refresh. A word shown through a Hold stays until the condition has been
    away for `seconds`."""
    clock = staticmethod(time.monotonic)

    def __init__(self, seconds: float = 10.0):
        self.seconds, self.until = seconds, 0.0

    def __call__(self, on: bool) -> bool:
        now = self.clock()
        if on:
            self.until = now + self.seconds
        return now < self.until

    def clear(self) -> None:
        self.until = 0.0


def u(n: float) -> int:
    """Scale a design pixel."""
    return max(1, round(n * SCALE))


_VCOMP = 0.86  # vertical sizes are a bit tighter than horizontal ones, to keep the window short


def uv(n: float) -> int:
    """Vertical sizes (row height, spacing)."""
    return max(1, round(n * SCALE * _VCOMP))


def fs(n: float, floor: int = 12) -> int:
    """Font size: scaled, with a lower bound so it stays readable."""
    return max(floor, round(n * SCALE))


class _ThemeBus(QObject):
    changed = Signal()


bus = _ThemeBus()


_asset_cache = os.path.join(os.path.expanduser("~/.cache"), "boreas")
_fallback_assets: str | None = None


def _assets(p: dict) -> tuple[str, str]:
    """Small SVGs used by the QSS through url() (combo box arrow, check mark)."""
    d = _asset_cache
    theme = p["name"]
    chevron_file = f"chevron-{theme}.svg"
    check_file = "check.svg" if theme in ("light", "dark") else f"check-{theme}.svg"
    try:
        os.makedirs(d, exist_ok=True)
        for name in (chevron_file, check_file):
            with open(os.path.join(d, name), "a"):
                pass
    except OSError:
        # ~/.cache is read-only or the files belong to root (a run with sudo): the app still starts
        global _fallback_assets
        if _fallback_assets is None:
            _fallback_assets = tempfile.mkdtemp(prefix="boreas-assets-")
        d = _fallback_assets
    chev = os.path.join(d, chevron_file)
    check = os.path.join(d, check_file)
    with open(chev, "w") as f:
        f.write("<svg xmlns='http://www.w3.org/2000/svg' width='14' height='14' viewBox='0 0 14 14' fill='none' "
                f"stroke='{p['text']}' stroke-width='1.6' stroke-linecap='round' stroke-linejoin='round'>"
                "<path d='M3 5l4 4 4-4'/></svg>")
    with open(check, "w") as f:
        f.write("<svg xmlns='http://www.w3.org/2000/svg' width='14' height='14' viewBox='0 0 14 14' fill='none' "
                f"stroke='{p.get('onAccent', DARK['onAccent'])}' "
                "stroke-width='2' stroke-linecap='round' stroke-linejoin='round'>"
                "<path d='M3 7.4l2.8 2.8L11 4.4'/></svg>")
    return chev, check


def build_style(p: dict) -> str:
    chev, check = _assets(p)
    both = lambda sel: f"{sel}, QFrame#card {sel}"  # noqa: E731  (same specificity inside cards)
    shape = p.get("_shape", {})
    radius_scale = shape.get("radius", 1.0)
    border = shape.get("border", 1)

    def radius(px):
        return round(px * radius_scale)

    def border_override(option):
        if spec := shape.get(option):
            side, width, color = spec
            edge = f"-{side}" if side else ""
            return f" border{edge}:{width}px solid {color};"
        return ""

    font = ""
    if families := shape.get("font"):
        family_list = ", ".join(f'"{family}"' if " " in family else family for family in families)
        font = f" font-family:{family_list};"
    caps = shape.get("caps", False)
    heading_weight = 800 if caps else 700
    heading_spacing = " letter-spacing:1px;" if caps else ""
    bg = p.get("_bg", p["win"])
    card_bg = p["card"]
    if (alpha := shape.get("card_alpha")) is not None and card_bg.startswith("#") and len(card_bg) == 7:
        r, g, b = (int(card_bg[i:i + 2], 16) for i in (1, 3, 5))
        card_bg = f"rgba({r},{g},{b},{alpha})"  # scenic themes: the painted background shows through a little
    bar_bg = p["win"] if bg == p["win"] and shape.get("card_alpha") is None else "transparent"
    root_bg = f"QWidget#root {{ background:{bg}; }}\n" if bg != p["win"] else ""
    hw = u(19)                     # slider handle (without the border)
    ht = hw + 2
    groove = u(5)
    hm = -((ht - groove) // 2)
    hr = ht // 2 - 1               # Qt draws a square if the radius exceeds half the height
    return f"""
QWidget {{ background:transparent; color:{p['text']}; font-size:{fs(15)}px;{font} }}
QWidget#root, QDialog, QMessageBox {{ background:{p['win']}; }}
{root_bg}QToolTip {{ background:{p['card']}; color:{p['text']}; border:1px solid {p['border']}; padding:4px; }}
QMenu {{ background:{p['card']}; color:{p['text']}; border:1px solid {p['border']}; padding:4px; }}
QMenu::item {{ padding:6px 18px; border-radius:{radius(4)}px; }}
QMenu::item:selected {{ background:{p['fill']}; color:{p['onAccent']}; }}
QMenu::separator {{ height:1px; background:{p['border']}; margin:4px 8px; }}

QLabel#title {{ font-size:{fs(30, 22)}px; font-weight:700; }}
QLabel#subtitle {{ font-size:{fs(15)}px; color:{p['dim']}; }}
QLabel#h2 {{ font-size:{fs(17, 13)}px; font-weight:{heading_weight};{heading_spacing} }}
QLabel#dim {{ font-size:{fs(15)}px; color:{p['dim']}; }}
QLabel#hint {{ font-size:{fs(15)}px; color:{p['dim']}; }}
QLabel#info {{ font-size:{fs(11, 9)}px; font-weight:700; color:{p['dim']}; border:1px solid {p['dim']}; border-radius:{min(radius(u(16) // 2), u(16) // 2)}px; }}

QFrame#card {{ background:{card_bg}; border:{border}px solid {p['border']}; border-radius:{radius(u(12))}px;{border_override('card_edge')} }}
{both('QFrame#hline')} {{ background:{p['border']}; border:none; }}

{both('QFrame#seg')} {{ background:{p['seg']}; border:{border}px solid {p['segBorder']}; border-radius:{radius(u(9))}px; }}
{both('QFrame#seg QPushButton')} {{ background:transparent; border:none; border-radius:{radius(u(7))}px; padding:0 {u(6)}px; color:{p['segText']}; font-size:{fs(15)}px; }}
{both('QFrame#seg QPushButton:hover')} {{ background:{p['hover']}; }}
{both('QFrame#seg QPushButton:checked')} {{ background:{p['segOn']}; color:{p['segOnText']}; font-weight:500;{border_override('segment_edge')} }}
{both('QFrame#seg QPushButton:disabled')} {{ color:{p['dim']}; }}
{both('QFrame#seg[nav="true"] QPushButton:checked')} {{ background:{p['navOn']}; color:{p['navOnText']}; }}

QPushButton {{ background:{p['input']}; border:{border}px solid {p['inputBorder']}; border-radius:{radius(u(8))}px; padding:6px 16px; }}
{both('QPushButton#btn')} {{ background:{p['input']}; border:{border}px solid {p['inputBorder']}; border-radius:{radius(u(8))}px; padding:0 {u(14)}px; font-size:{fs(15)}px; min-height:{uv(36)}px; }}
{both('QPushButton#btn:hover')} {{ background:{p['hover']}; }}
{both('QPushButton#btn:disabled')} {{ color:{p['dim']}; background:transparent; }}
QPushButton#primary {{ background:{p.get('primary', p['blue'])}; border:none; color:{p['onPrimary']}; font-size:{fs(16, 13)}px; font-weight:500; border-radius:{radius(u(8))}px; }}
QPushButton#primary:hover {{ background:{p['primaryHover']}; }}
QPushButton#primary:disabled {{ background:{p['swOff']}; }}
QPushButton#exit {{ background:{p['input']}; border:{border}px solid {p['inputBorder']}; border-radius:{radius(u(8))}px; padding:0 {u(20)}px; font-size:{fs(15)}px; }}
QPushButton#exit:hover {{ background:{p['hover']}; }}
QPushButton#iconbtn {{ background:transparent; border:none; border-radius:{radius(u(8))}px; padding:0; }}
QPushButton#iconbtn:hover {{ background:{p['hover']}; }}
QPushButton#fanbtn {{ background:transparent; border:none; border-radius:{radius(u(8))}px; padding:0 {u(12)}px; font-size:{fs(15)}px; color:{p['dim']}; }}
QPushButton#fanbtn:hover {{ background:{p['hover']}; }}
QPushButton#fanbtn:checked {{ background:{p['navOn']}; color:{p['navOnText']}; }}

{both('QComboBox')} {{ background:{p['input']}; border:{border}px solid {p['inputBorder']}; border-radius:{radius(u(8))}px; padding:0 {u(14)}px; min-height:{uv(38)}px; color:{p['text']}; }}
{both('QComboBox:disabled')} {{ color:{p['dim']}; background:transparent; }}
QComboBox::drop-down {{ border:none; width:{u(34)}px; }}
QComboBox::down-arrow {{ image:url({chev}); width:{u(14)}px; height:{u(14)}px; }}
QComboBox QAbstractItemView, QComboBoxPrivateContainer {{ background:{p['card']}; color:{p['text']}; border:{border}px solid {p['border']}; selection-background-color:{p['fill']}; selection-color:{p['onAccent']}; outline:none; }}
QLineEdit {{ background:{p['input']}; border:{border}px solid {p['inputBorder']}; border-radius:{radius(6)}px; padding:4px 8px; }}
QSpinBox {{ background:{p['input']}; border:{border}px solid {p['inputBorder']}; border-radius:{radius(6)}px; padding:4px 8px; }}

QSlider::groove:horizontal {{ height:{groove}px; background:{p['track']}; border-radius:{radius(groove // 2 + 1)}px; }}
QSlider::sub-page:horizontal {{ background:{p['fill']}; border-radius:{radius(groove // 2 + 1)}px; }}
QSlider::handle:horizontal {{ background:{p['handle']}; width:{hw}px; height:{hw}px; margin:{hm}px 0; border-radius:{min(radius(hr), hr)}px; border:1px solid {p['handleBorder']}; }}
QSlider::handle:horizontal:disabled {{ background:{p['swOff']}; }}
QSlider::sub-page:horizontal:disabled {{ background:{p['swOff']}; }}
QLabel:disabled {{ color:{p['dim']}; }}

QCheckBox {{ spacing:{u(12)}px; }}
QCheckBox::indicator {{ width:{u(18)}px; height:{u(18)}px; border:{border}px solid {p['inputBorder']}; border-radius:{radius(u(5))}px; background:{p['input']}; }}
QCheckBox::indicator:checked {{ background:{p['fill']}; border-color:{p['fill']}; image:url({check}); }}

{both('QFrame#seg[nav="true"] QPushButton[keyboard="true"]')} {{ border:2px solid {p['fill']}; }}

QScrollArea {{ border:none; background:transparent; }}
QScrollBar:vertical {{ width:{u(10)}px; background:{bar_bg}; margin:0; }}
QScrollBar::handle:vertical {{ background:{p['track']}; border-radius:{radius(u(4))}px; min-height:30px; margin:2px; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height:0; }}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background:{bar_bg}; }}
""" + (focus_ring_style(p) if FOCUS_RING else "")


def focus_ring_style(p: dict) -> str:
    """Marks the widget that has the focus, for moving through the window with a gamepad."""
    ring = f"border:2px solid {p['fill']};"
    return (f"QPushButton:focus, QFrame#card QPushButton:focus, QFrame#seg QPushButton:focus, "
            f"QFrame#card QFrame#seg QPushButton:focus, QComboBox:focus, QFrame#card QComboBox:focus {{ {ring} }}\n"
            f"QSlider:focus {{ {ring} border-radius:4px; }}\n")


def scheme_pref() -> str:
    """Read the theme choice, falling back to BOREAS_THEME and then Auto."""
    try:
        from PySide6.QtCore import QSettings
        v = str(QSettings("boreas", "boreas").value("theme", "auto")).lower()
    except Exception:
        v = "auto"
    if v in ("light", "dark") or v in THEMES:  # chosen with the button in the header
        return v
    env = os.environ.get("BOREAS_THEME", "").lower()
    return env if env in ("light", "dark") or env in THEMES else "auto"


def resolve_theme(app, pref: str = "auto") -> dict:
    if pref == "light":
        return LIGHT
    if pref == "dark":
        return DARK
    if pref in THEMES:
        return palette_for(pref)
    try:
        from PySide6.QtCore import Qt
        scheme = app.styleHints().colorScheme()
        if scheme == Qt.ColorScheme.Light:
            return LIGHT
    except Exception:  # old Qt: assume dark
        pass
    return DARK


def apply_theme(app, pref: str | None = None) -> None:
    pref = pref or scheme_pref()
    p = resolve_theme(app, pref)
    T.clear()
    T.update(p)
    app.setStyleSheet(build_style(p))
    for w in app.allWidgets():
        w.update()
    bus.changed.emit()


def watch_system_theme(app) -> None:
    """Apply again when the system switches between light and dark (in auto)."""
    try:
        app.styleHints().colorSchemeChanged.connect(lambda *_: apply_theme(app) if scheme_pref() == "auto" else None)
    except Exception:
        pass


class _Signals(QObject):
    done = Signal(object)


class _Job(QRunnable):
    def __init__(self, fn, signals):
        super().__init__()
        self.fn, self.signals = fn, signals

    def run(self):
        try:
            res = self.fn()
        except Exception as e:  # pass it to the main thread as an error result
            res = e
        self.signals.done.emit(res)


_alive: set = set()


def run_async(fn, callback=None) -> None:
    """Runs fn in a thread and hands the result (or the exception) to callback on the main thread."""
    sig = _Signals()
    _alive.add(sig)

    def finish(res):
        _alive.discard(sig)
        if callback:
            callback(res)
    sig.done.connect(finish)
    QThreadPool.globalInstance().start(_Job(fn, sig))
