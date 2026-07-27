"""Buckler's Boot Camp visual theme — tokens, app-wide QSS, and painted widgets.

Every color is verified against the live site (2026-07-18): pulled from Buckler's own
CSS bundle (``_next/static/css/0b6910f7f73a7c66.css``) or pixel-sampled from the page
— ``GOLD`` #dfbc23 is the site's exact logo/nav gold, the banner gradient
#af9a3e→#d9b722 is sampled from its active tabs. Headings use the site's Oswald with
Bahnschrift SemiCondensed (ships with Windows 11) as the offline stand-in.

``apply_theme`` MUST set the Fusion style before installing the stylesheet: the
native windowsvista style ignores several QSS states on Windows 11 (tab bars, check
indicators).
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QLinearGradient, QPainter, QPolygonF
from PySide6.QtWidgets import QApplication, QWidget

# ---------------------------------------------------------------------------- tokens
GOLD = "#dfbc23"          # signature accent (site logo/nav gold)
GOLD_DEEP = "#d5a613"     # gradients, pressed states
GOLD_LIGHT = "#ffdf7b"    # hover text, value highlights
GOLD_HILITE = "#ffec56"   # inactive-tab text on dark
GOLD_DIM = "#6b5911"      # borders, separators
TAB_GRAD_L = "#af9a3e"    # banner/active-tab gradient (sampled)
TAB_GRAD_R = "#d9b722"
BG_BASE = "#0b111b"       # window background
BG_PANEL = "#191919"      # panels / tab pane
BG_ELEV = "#1f1917"       # elevated cards, buttons
BG_INPUT = "#14161c"      # inputs, lists
BORDER_DARK = "#2a2a1e"   # low-contrast separators
TEXT = "#fffae5"          # primary text (site cream)
MUTED = "#a7a7a7"         # secondary text
DANGER = "#b12138"        # errors / warnings

HEADING_FAMILIES = ["Oswald", "Bahnschrift SemiCondensed", "Segoe UI"]
BODY_FAMILIES = ["Noto Sans", "Segoe UI"]
_HEADING_QSS = '"Oswald", "Bahnschrift SemiCondensed", "Segoe UI"'
_BODY_QSS = '"Noto Sans", "Segoe UI"'

# ---- painted-surface colors (overlay card + compact bar share these) -------
OVERLAY_BG_RGB = (16, 18, 24)                 # alpha applied per overlay opacity
OVERLAY_BORDER = QColor(213, 166, 19, 170)    # GOLD_DEEP, translucent
OVERLAY_TEXT = QColor(255, 250, 229)          # TEXT
OVERLAY_MUTED = QColor(167, 167, 167)         # MUTED
OVERLAY_ACCENT = QColor(255, 223, 123)        # GOLD_LIGHT — identity line
OVERLAY_HILITE = QColor(223, 188, 35)         # GOLD — group headers
WIN = QColor(120, 220, 140)
LOSS = QColor(235, 120, 120)
STATE_IDLE = QColor(150, 158, 170)


def heading_font(point_size: int, *, bold: bool = True) -> QFont:
    f = QFont()
    f.setFamilies(HEADING_FAMILIES)
    f.setPointSize(point_size)
    f.setBold(bold)
    return f


# Spin-box stepper arrows as gold PNG glyphs. CSS border-triangles render as a filled
# block under Fusion, and Qt's QSS ``url()`` does not accept ``data:`` URIs — so the
# arrows are real PNGs shipped in ``presets/`` (painted 2x for HiDPI) referenced by
# file path (forward slashes, which Qt's stylesheet resolver requires).
_PRESETS = Path(__file__).resolve().parent / "presets"
_SPIN_UP = (_PRESETS / "spin_up.png").as_posix()
_SPIN_DOWN = (_PRESETS / "spin_down.png").as_posix()
_SPIN_UP_DIS = (_PRESETS / "spin_up_disabled.png").as_posix()
_SPIN_DOWN_DIS = (_PRESETS / "spin_down_disabled.png").as_posix()


# ---------------------------------------------------------------------------- QSS
def build_qss() -> str:
    return f"""
* {{ font-family: {_BODY_QSS}; font-size: 12px; color: {TEXT}; }}
QMainWindow, QDialog {{ background: {BG_BASE}; }}
QTabWidget::pane {{ border: 1px solid {BORDER_DARK}; background: {BG_PANEL}; top: -1px; }}
QTabBar::tab {{
    background: #212009; color: {GOLD_HILITE};
    font-family: {_HEADING_QSS}; font-size: 13px; font-weight: 600;
    padding: 6px 22px; margin-right: 2px;
    border: 1px solid #3a3520; border-bottom: none;
}}
QTabBar::tab:selected {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                                stop:0 {TAB_GRAD_R}, stop:1 {TAB_GRAD_L});
    color: #141414;
}}
QTabBar::tab:hover:!selected {{ color: {GOLD_LIGHT}; }}
QPushButton {{
    background: {BG_ELEV}; color: {TEXT};
    font-family: {_HEADING_QSS}; font-weight: 600;
    border: 1px solid {GOLD_DIM}; padding: 5px 16px;
}}
QPushButton:hover {{ border-color: {GOLD}; color: {GOLD_LIGHT}; }}
QPushButton:pressed {{ background: #14120c; }}
QPushButton:disabled {{ color: #666666; border-color: #333333; }}
QPushButton:checked {{ background: #33300f; border-color: {GOLD}; color: {GOLD_LIGHT}; }}
QPushButton[primary="true"] {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                                stop:0 {TAB_GRAD_R}, stop:1 {TAB_GRAD_L});
    color: #141414; border: 1px solid {GOLD_DEEP}; font-weight: 700;
}}
QPushButton[primary="true"]:hover {{ background: {GOLD_LIGHT}; }}
QPushButton[primary="true"]:disabled {{ background: #4a431c; color: #2a2a2a; }}
QCheckBox {{ spacing: 7px; }}
QCheckBox::indicator {{
    width: 14px; height: 14px;
    border: 1px solid {GOLD_DIM}; background: {BG_INPUT};
}}
QCheckBox::indicator:hover {{ border-color: {GOLD}; }}
QCheckBox::indicator:checked {{ background: {GOLD}; border-color: {GOLD_DEEP}; }}
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox {{
    background: {BG_INPUT}; border: 1px solid #3a3520; padding: 4px 6px;
    selection-background-color: {GOLD_DIM}; min-height: 22px;
}}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus {{
    border-color: {GOLD};
}}
QComboBox QAbstractItemView {{
    background: {BG_ELEV}; border: 1px solid {GOLD_DIM};
    selection-background-color: {GOLD_DIM};
}}
/* Spin box steppers: large, gold, obviously clickable up/down arrows. */
QSpinBox, QDoubleSpinBox {{ padding-right: 22px; }}
QSpinBox::up-button, QDoubleSpinBox::up-button,
QSpinBox::down-button, QDoubleSpinBox::down-button {{
    subcontrol-origin: border; width: 20px;
    background: {BG_ELEV}; border-left: 1px solid {GOLD_DIM};
}}
QSpinBox::up-button, QDoubleSpinBox::up-button {{
    subcontrol-position: top right; border-bottom: 1px solid {BORDER_DARK};
}}
QSpinBox::down-button, QDoubleSpinBox::down-button {{ subcontrol-position: bottom right; }}
QSpinBox::up-button:hover, QDoubleSpinBox::up-button:hover,
QSpinBox::down-button:hover, QDoubleSpinBox::down-button:hover {{ background: #33300f; }}
QSpinBox::up-button:pressed, QDoubleSpinBox::up-button:pressed,
QSpinBox::down-button:pressed, QDoubleSpinBox::down-button:pressed {{ background: {GOLD_DIM}; }}
QSpinBox::up-arrow, QDoubleSpinBox::up-arrow {{
    image: url("{_SPIN_UP}"); width: 14px; height: 9px;
}}
QSpinBox::down-arrow, QDoubleSpinBox::down-arrow {{
    image: url("{_SPIN_DOWN}"); width: 14px; height: 9px;
}}
QSpinBox::up-arrow:disabled, QDoubleSpinBox::up-arrow:disabled {{
    image: url("{_SPIN_UP_DIS}"); width: 14px; height: 9px;
}}
QSpinBox::down-arrow:disabled, QDoubleSpinBox::down-arrow:disabled {{
    image: url("{_SPIN_DOWN_DIS}"); width: 14px; height: 9px;
}}
QListWidget, QPlainTextEdit {{ background: #101216; border: 1px solid {BORDER_DARK}; }}
QListWidget::item {{ padding: 3px 6px; }}
QListWidget::item:selected {{ background: {GOLD_DIM}; color: {TEXT}; }}
QListWidget::item:hover:!selected {{ background: #1c1e26; }}
QScrollArea {{ border: none; }}
QScrollBar:vertical {{ background: #101216; width: 10px; margin: 0; }}
QScrollBar::handle:vertical {{ background: #3a3520; border-radius: 4px; min-height: 24px; }}
QScrollBar::handle:vertical:hover {{ background: {GOLD_DIM}; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
QScrollBar:horizontal {{ background: #101216; height: 10px; margin: 0; }}
QScrollBar::handle:horizontal {{ background: #3a3520; border-radius: 4px; min-width: 24px; }}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{ width: 0; }}
QGroupBox {{
    border: 1px solid {BORDER_DARK}; margin-top: 12px; padding-top: 6px;
    font-family: {_HEADING_QSS}; font-weight: 600;
}}
QGroupBox::title {{
    subcontrol-origin: margin; left: 8px; padding: 0 4px; color: {GOLD_LIGHT};
}}
QGroupBox::indicator {{
    width: 12px; height: 12px;
    border: 1px solid {GOLD_DIM}; background: {BG_INPUT};
}}
QGroupBox::indicator:checked {{ background: {GOLD}; border-color: {GOLD_DEEP}; }}
QSplitter::handle {{ background: {BORDER_DARK}; }}
QSplitter::handle:vertical {{ height: 3px; }}
QToolTip {{ background: {BG_ELEV}; color: {TEXT}; border: 1px solid {GOLD_DIM}; }}
QMenu {{ background: {BG_PANEL}; color: {TEXT}; border: 1px solid {GOLD_DIM}; padding: 4px 0; }}
QMenu::item {{ padding: 5px 26px 5px 14px; background: transparent; }}
QMenu::item:selected {{ background: #212009; color: {GOLD_LIGHT}; }}
QMenu::item:disabled {{ color: {MUTED}; }}
QMenu::separator {{ height: 1px; background: {BORDER_DARK}; margin: 4px 8px; }}
QSlider::groove:horizontal {{ height: 4px; background: #3a3520; border-radius: 2px; }}
QSlider::handle:horizontal {{
    width: 12px; margin: -5px 0; border-radius: 6px;
    background: {GOLD}; border: 1px solid {GOLD_DEEP};
}}
/* Indeterminate activity bar (the login gate's "working…"): a thin gold sweep. */
QProgressBar {{
    background: {BG_INPUT}; border: 1px solid {BORDER_DARK};
    min-height: 4px; max-height: 4px;
}}
QProgressBar::chunk {{ background: {GOLD}; width: 18px; margin: 0 1px; }}
QLabel[muted="true"] {{ color: {MUTED}; }}
QLabel[goldhead="true"] {{
    color: {GOLD_LIGHT}; font-family: {_HEADING_QSS}; font-weight: 600;
    margin-top: 6px;
}}
QLabel[badge="live"] {{ color: #78dc8c; font-size: 10px; }}
QLabel[badge="restart"] {{ color: {GOLD_LIGHT}; font-size: 10px; }}
QLabel[danger="true"] {{ color: #eb7878; }}
"""


def apply_theme(app: QApplication) -> None:
    """Fusion first (load-bearing on Win 11 — see module docstring), then a dark
    palette (so anything the QSS doesn't reach still defaults dark), then the QSS."""
    from PySide6.QtGui import QPalette

    app.setStyle("Fusion")
    pal = app.palette()
    pal.setColor(QPalette.Window, QColor(BG_BASE))
    pal.setColor(QPalette.Base, QColor(BG_INPUT))
    pal.setColor(QPalette.AlternateBase, QColor(BG_PANEL))
    pal.setColor(QPalette.Button, QColor(BG_ELEV))
    for role in (QPalette.WindowText, QPalette.Text, QPalette.ButtonText):
        pal.setColor(role, QColor(TEXT))
    pal.setColor(QPalette.Highlight, QColor(GOLD_DIM))
    pal.setColor(QPalette.HighlightedText, QColor(TEXT))
    pal.setColor(QPalette.PlaceholderText, QColor(MUTED))
    app.setPalette(pal)
    app.setStyleSheet(build_qss())


# ---------------------------------------------------------------------------- widgets
class AngledHeader(QWidget):
    """Buckler-style angled gold section banner (QSS can't skew, so custom paint):
    a skewed gold-gradient parallelogram carrying uppercase condensed black text,
    then a thin gold rule across the remaining width."""

    _SKEW = 12
    _PAD_X = 12

    def __init__(self, text: str, parent: QWidget | None = None):
        super().__init__(parent)
        self._text = text.upper()
        self.setFixedHeight(26)
        self.setMinimumWidth(120)

    def paintEvent(self, _event) -> None:  # noqa: N802 - Qt override
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        h = self.height()
        font = heading_font(10)
        p.setFont(font)
        text_w = p.fontMetrics().horizontalAdvance(self._text)
        bw = min(text_w + self._PAD_X * 2 + self._SKEW, self.width())

        grad = QLinearGradient(0, 0, bw, 0)
        grad.setColorAt(0.0, QColor(TAB_GRAD_L))
        grad.setColorAt(1.0, QColor(TAB_GRAD_R))
        p.setPen(Qt.NoPen)
        p.setBrush(grad)
        p.drawPolygon(QPolygonF([QPointF(0, 0), QPointF(bw, 0),
                                 QPointF(bw - self._SKEW, h), QPointF(0, h)]))

        p.setPen(QColor("#141414"))
        p.drawText(QRectF(self._PAD_X, 0, bw - self._PAD_X * 2, h),
                   Qt.AlignVCenter | Qt.AlignLeft, self._text)

        if bw + 8 < self.width():
            p.setPen(QColor(GOLD_DIM))
            p.drawLine(bw + 6, h - 2, self.width(), h - 2)
        p.end()
