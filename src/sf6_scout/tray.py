"""System-tray presence — the app's home while the game is played.

The control window minimizes to the notification area like any background utility
(WireGuard-style): closing or hiding it leaves only the tray icon and the in-game
overlay card. The tray menu carries the whole session lifecycle (show / start / stop /
overlay toggle / quit), so the GUI never has to reappear mid-set. This replaces the
old floating "compact bar".
"""

from __future__ import annotations

from PySide6.QtCore import QObject, QPointF, Qt, Signal, Slot
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap, QPolygonF
from PySide6.QtWidgets import QMenu, QSystemTrayIcon

from .log import get_logger
from .theme import BG_BASE, GOLD, heading_font

log = get_logger("tray")


# ---------------------------------------------------------------------------- pure helpers
def tooltip_text(state: str, opponent: str | None) -> str:
    """What the tray tooltip should say for a controller state + current opponent."""
    base = "SF6 Live Scout"
    if opponent:
        return f"{base} — vs {opponent} ({state})"
    if state and state != "IDLE":
        return f"{base} — {state}"
    return f"{base} — idle"


def make_app_icon(size: int = 32) -> QIcon:
    """The Buckler identity mark as an icon: gold angled banner with a dark '6'."""
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    skew = size * 0.22
    p.setPen(Qt.NoPen)
    p.setBrush(QColor(GOLD))
    p.drawPolygon(QPolygonF([
        QPointF(skew, size * 0.08),
        QPointF(size, size * 0.08),
        QPointF(size - skew, size * 0.92),
        QPointF(0, size * 0.92),
    ]))
    f = heading_font(10)
    f.setPixelSize(round(size * 0.68))
    p.setFont(f)
    p.setPen(QColor(BG_BASE))
    p.drawText(pm.rect().adjusted(0, 0, 0, -round(size * 0.04)), Qt.AlignCenter, "6")
    p.end()
    return QIcon(pm)


# ---------------------------------------------------------------------------- tray
class ScoutTray(QObject):
    """QSystemTrayIcon wrapper: icon, menu, tooltip mirror, one-time hide balloon."""

    showRequested = Signal()
    startRequested = Signal()
    stopRequested = Signal()
    toggleOverlayRequested = Signal()
    quitRequested = Signal()

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self.available = QSystemTrayIcon.isSystemTrayAvailable()
        self._state = "IDLE"
        self._opponent: str | None = None
        self._hide_notified = False

        self._icon = QSystemTrayIcon(make_app_icon(), self)
        self._menu = QMenu()
        self._act_show = self._menu.addAction("Show control window")
        bold = self._act_show.font()
        bold.setBold(True)
        self._act_show.setFont(bold)  # the double-click default, by convention
        self._act_show.triggered.connect(self.showRequested)
        self._menu.addSeparator()
        self._act_start = self._menu.addAction("▶ Start scouting")
        self._act_start.triggered.connect(self.startRequested)
        self._act_stop = self._menu.addAction("Stop scouting")
        self._act_stop.setEnabled(False)
        self._act_stop.triggered.connect(self.stopRequested)
        self._act_overlay = self._menu.addAction("Show/hide overlay card\tCtrl+Alt+O")
        self._act_overlay.triggered.connect(self.toggleOverlayRequested)
        self._menu.addSeparator()
        # "Exit" not "Quit": the Windows tray convention (µTorrent, qBittorrent, Steam,
        # Discord all use Exit; Quit is the macOS idiom).
        self._menu.addAction("Exit").triggered.connect(self.quitRequested)
        self._icon.setContextMenu(self._menu)
        self._icon.activated.connect(self._on_activated)
        self._icon.setToolTip(tooltip_text(self._state, None))

    # ---- lifecycle ---------------------------------------------------------
    def show(self) -> None:
        if self.available:
            self._icon.show()

    def hide(self) -> None:
        self._icon.hide()

    def _on_activated(self, reason) -> None:
        # Left click or double click restores; right click is the context menu.
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self.showRequested.emit()

    # ---- state mirror (queued from the controller) -------------------------
    @Slot(bool)
    def set_scouting(self, scouting: bool) -> None:
        self._act_start.setEnabled(not scouting)
        self._act_stop.setEnabled(scouting)

    @Slot(str)
    def set_state(self, state: str) -> None:
        self._state = state
        self._icon.setToolTip(tooltip_text(self._state, self._opponent))

    @Slot(dict)
    def set_opponent(self, card: dict) -> None:
        self._opponent = card.get("name") or None
        self._icon.setToolTip(tooltip_text(self._state, self._opponent))

    # ---- one-time "we're still here" balloon -------------------------------
    def notify_hidden(self) -> None:
        if self._hide_notified or not self.available:
            return
        self._hide_notified = True
        self._icon.showMessage(
            "SF6 Live Scout is still running",
            "The scout keeps working from the tray; the in-game overlay stays. "
            "Right-click the icon for controls.",
            QSystemTrayIcon.Information,
            4000,
        )
