"""Game-foreground watching for auto-hide-to-tray.

While SF6 holds the foreground and a scout session is running, the control window
hides itself to the system tray (see tray.py) — only the click-through overlay card
stays on screen. Restore is manual-only (tray icon click): auto-restoring on focus
loss would flash the window over the game between rounds.

The old floating "compact bar" that used to live here was retired in favour of the
tray (2026-07-24) — a mini-bar over the game was one more thing to look at, which is
exactly what an in-match tool must not be.
"""

from __future__ import annotations

import sys

from PySide6.QtCore import QObject, QTimer, Signal

from .config import Settings
from .log import get_logger

log = get_logger("compact")


# ---------------------------------------------------------------------------- pure helpers
def title_matches(title: str | None, pattern: str | None) -> bool:
    """Case-insensitive substring match; an empty side never matches."""
    if not title or not pattern or not pattern.strip():
        return False
    return pattern.strip().casefold() in title.casefold()


def should_autohide(game_foreground: bool, scouting: bool) -> bool:
    """Auto-hide rule: the game took foreground AND a scout session is running."""
    return game_foreground and scouting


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
    e.g. a Notepad document, to exercise auto-hide without the game)."""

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
