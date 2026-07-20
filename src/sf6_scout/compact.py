"""In-game compact mode: the tiny status bar + the game-foreground watcher.

The compact bar is all that remains of the GUI while SF6 is being played (plus the
click-through overlay card): a frameless, semi-transparent, always-on-top pill that
never activates on show. Unlike the overlay it IS clickable — it must accept the
restore click and drag-to-move. Auto-collapse fires when the game window takes
foreground (``ForegroundWatcher``); restore is manual-only — auto-restoring on focus
loss oscillates, because clicking the bar itself takes foreground from the game.
"""

from __future__ import annotations

import sys

from PySide6.QtCore import QObject, QPoint, QRect, QSettings, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QColor, QFont, QGuiApplication, QPainter, QPen
from PySide6.QtWidgets import QWidget

from .config import Settings
from .log import get_logger
from .theme import (
    GOLD,
    OVERLAY_BG_RGB,
    OVERLAY_MUTED,
    OVERLAY_TEXT,
    STATE_IDLE,
    WIN,
    heading_font,
)

log = get_logger("compact")

_QSETTINGS = ("sf6-scout", "gui")

# Controller states that mean "actively working on an opponent".
_WORKING_STATES = {"OCR", "RESOLVING", "FETCHING"}
_LIVE_STATES = {"DISPLAYING", "IN-MATCH"}


# ---------------------------------------------------------------------------- pure helpers
def title_matches(title: str | None, pattern: str | None) -> bool:
    """Case-insensitive substring match; an empty side never matches."""
    if not title or not pattern or not pattern.strip():
        return False
    return pattern.strip().casefold() in title.casefold()


def should_collapse(game_foreground: bool, scouting: bool, pinned: bool) -> bool:
    """Auto-collapse rule: the game took foreground AND we're scouting (or pinned)."""
    return game_foreground and (scouting or pinned)


def _foreground_window_title() -> str | None:
    if sys.platform != "win32":  # pragma: no cover - Windows-only app
        return None
    import ctypes

    user32 = ctypes.windll.user32
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return None
    length = user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value or None


# ---------------------------------------------------------------------------- watcher
class ForegroundWatcher(QObject):
    """Emits gameForeground(bool) on change, polling the foreground window title.

    Cost is two win32 calls per tick — nothing. The matched pattern is
    ``settings.game_window_title`` (live-reloadable; point it at any window title,
    e.g. a Notepad document, to exercise compact mode without the game)."""

    gameForeground = Signal(bool)

    def __init__(self, settings: Settings, interval_ms: int = 750, parent=None):
        super().__init__(parent)
        self.settings = settings
        self._last: bool | None = None
        self._timer = QTimer(self)
        self._timer.setInterval(interval_ms)
        self._timer.timeout.connect(self._tick)

    def start(self) -> None:
        self._timer.start()

    def stop(self) -> None:
        self._timer.stop()

    def _tick(self) -> None:
        fg = title_matches(_foreground_window_title(), self.settings.game_window_title)
        if fg != self._last:
            self._last = fg
            self.gameForeground.emit(fg)


# ---------------------------------------------------------------------------- bar
_BAR_W, _BAR_H = 260, 36
_RADIUS = 8


class CompactBar(QWidget):
    """The in-game GUI: ● state · opponent ✓ · restore · pin  (≈260×36, translucent)."""

    restoreRequested = Signal()
    pinToggled = Signal(bool)

    def __init__(self) -> None:
        super().__init__()
        self._state = "IDLE"
        self._opponent: str | None = None
        self._confirmed = False
        self._pinned = False
        self._drag_offset: QPoint | None = None
        self._dragged = False
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setFixedSize(_BAR_W, _BAR_H)
        self._restore_settings()

    # ---- persisted position / pin ----------------------------------------
    def _restore_settings(self) -> None:
        qs = QSettings(*_QSETTINGS)
        pos = qs.value("compact/pos")
        self._pinned = qs.value("compact/pinned", False, type=bool)
        if isinstance(pos, QPoint):
            self.move(pos)
        else:  # default: top-right of the primary screen, clear of the overlay's TL
            screen = QGuiApplication.primaryScreen()
            if screen:
                geo = screen.availableGeometry()
                self.move(geo.right() - _BAR_W - 20, geo.top() + 14)

    def _save_settings(self) -> None:
        qs = QSettings(*_QSETTINGS)
        qs.setValue("compact/pos", self.pos())
        qs.setValue("compact/pinned", self._pinned)

    @property
    def pinned(self) -> bool:
        return self._pinned

    # ---- slots (queued from the controller) --------------------------------
    @Slot(str)
    def set_state(self, state: str) -> None:
        self._state = state
        self.update()

    @Slot(dict)
    def set_opponent(self, card: dict) -> None:
        self._opponent = card.get("name") or None
        self._confirmed = bool(card.get("_confirmed"))
        self.update()

    @Slot(bool)
    def set_confirmed(self, confirmed: bool) -> None:
        self._confirmed = confirmed
        self.update()

    # ---- geometry of the two click targets ---------------------------------
    def _restore_rect(self) -> QRect:
        return QRect(self.width() - 26, 0, 26, self.height())

    def _pin_rect(self) -> QRect:
        return QRect(self.width() - 48, 0, 22, self.height())

    # ---- painting ----------------------------------------------------------
    def _dot_color(self) -> QColor:
        if self._state in _WORKING_STATES:
            return QColor(GOLD)
        if self._state in _LIVE_STATES:
            return WIN
        return STATE_IDLE

    def paintEvent(self, _event) -> None:  # noqa: N802 - Qt override
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        rect = self.rect().adjusted(1, 1, -1, -1)
        p.setBrush(QColor(*OVERLAY_BG_RGB, 225))
        border = self._dot_color() if self._state != "IDLE" else QColor(80, 90, 110, 200)
        p.setPen(QPen(border, 1.2))
        p.drawRoundedRect(rect, _RADIUS, _RADIUS)

        # state dot
        p.setPen(Qt.NoPen)
        p.setBrush(self._dot_color())
        p.drawEllipse(QPoint(16, self.height() // 2), 5, 5)

        # state text + opponent name
        p.setPen(OVERLAY_MUTED)
        p.setFont(heading_font(7))
        p.drawText(QRect(28, 4, 70, self.height() - 8), Qt.AlignVCenter, self._state)
        name = self._opponent or ""
        if name:
            if self._confirmed:
                name += " ✓"
            p.setPen(OVERLAY_TEXT)
            f = QFont()
            f.setPointSize(9)
            f.setBold(True)
            p.setFont(f)
            avail = self._pin_rect().left() - 96 - 4
            elided = p.fontMetrics().elidedText(name, Qt.ElideRight, avail)
            p.drawText(QRect(96, 4, avail, self.height() - 8), Qt.AlignVCenter, elided)

        # pin + restore glyphs
        p.setFont(QFont("Segoe UI Symbol", 10))
        p.setPen(QColor(GOLD) if self._pinned else OVERLAY_MUTED)
        p.drawText(self._pin_rect(), Qt.AlignCenter, "⚲")
        p.setPen(OVERLAY_MUTED)
        p.drawText(self._restore_rect(), Qt.AlignCenter, "⤢")
        p.end()

    # ---- mouse: click targets + drag-to-move -------------------------------
    def mousePressEvent(self, e) -> None:  # noqa: N802
        if e.button() == Qt.LeftButton:
            self._drag_offset = e.globalPosition().toPoint() - self.frameGeometry().topLeft()
            self._dragged = False

    def mouseMoveEvent(self, e) -> None:  # noqa: N802
        if self._drag_offset is not None:
            new = e.globalPosition().toPoint() - self._drag_offset
            if self._dragged or (new - self.pos()).manhattanLength() > 4:
                self._dragged = True
                self.move(new)

    def mouseReleaseEvent(self, e) -> None:  # noqa: N802
        if self._drag_offset is None:
            return
        self._drag_offset = None
        if self._dragged:
            self._save_settings()
            return
        pos = e.position().toPoint()
        if self._restore_rect().contains(pos):
            self.restoreRequested.emit()
        elif self._pin_rect().contains(pos):
            self._pinned = not self._pinned
            self._save_settings()
            self.pinToggled.emit(self._pinned)
            self.update()

    def mouseDoubleClickEvent(self, e) -> None:  # noqa: N802
        if e.button() == Qt.LeftButton:
            self.restoreRequested.emit()
