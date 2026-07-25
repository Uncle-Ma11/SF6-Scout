"""The in-game overlay card (PySide6).

The card body is the opponent's **behavioural battle stats** (per-match averages over
their last 100 games: throws/escapes, parries, Drive Impacts, corner time, …) —
whichever of them the player ticked in the control window's "Overlay stats" panel
(``set_stat_selection``). A one-line identity header (name, MR, main) sits on top.

Frameless, translucent, always-on-top, and click-through so it never steals input
from the game. Click-through uses ``WA_TransparentForMouseEvents`` plus the Windows
``WS_EX_TRANSPARENT|WS_EX_LAYERED`` extended style (set via ctypes) for reliability
over a borderless-windowed game.

All slots here must be invoked on the Qt main thread (worker threads push updates via
queued signals — see ``app.py``).
"""

from __future__ import annotations

import sys

from PySide6.QtCore import QRect, Qt, QTimer, Slot
from PySide6.QtGui import QColor, QFont, QGuiApplication, QPainter, QPen
from PySide6.QtWidgets import QWidget

from .fetcher import selected_stat_rows
from .theme import (
    LOSS as _LOSS,
)
from .theme import (
    OVERLAY_ACCENT as _ACCENT,
)
from .theme import (
    OVERLAY_BG_RGB as _BG_RGB,
)
from .theme import (
    OVERLAY_BORDER as _BORDER,
)
from .theme import (
    OVERLAY_HILITE as _HILITE,
)
from .theme import (
    OVERLAY_MUTED as _MUTED,
)
from .theme import (
    OVERLAY_TEXT as _TEXT,
)
from .theme import (
    WIN as _WIN,
)

_WIDTH = 340
_PAD = 14
_MARGIN = 40  # distance from the chosen screen corner


def _fmt_val(v: float) -> str:
    return f"{v:g}"


# Per-line-kind pixel heights for layout (see _lines / _relayout / paintEvent).
_LINE_H = {"title": 32, "sub": 22, "group": 20, "row": 20, "note": 16, "warn": 20}


class OverlayWindow(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self._card: dict | None = None
        self._stage = "fetched"  # 'detected' (identity only, fetch running) | 'fetched'
        self._selected: list[str] | None = None  # stat keys to show; None -> all
        self._alpha = 225                        # background alpha (set_opacity)
        self._corner = "TL"                      # TL | TR | BL | BR (set_corner)
        self._scale = 1.0                        # size multiplier (set_scale)
        self._auto_hide_ms = 0                   # 0 = keep up (set_auto_hide_s)
        self._manual = False                     # summoned by hotkey -> no auto-hide
        self.setWindowFlags(
            Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.Tool
            | Qt.WindowTransparentForInput
        )
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        # Single-shot timer that takes the card off the screen once the player has had
        # time to read it (the compact bar stays; the hotkey recalls the card).
        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self._auto_hide)
        self.resize(_WIDTH, 220)
        self.move(_MARGIN, _MARGIN)

    # ---- public slots (main thread) --------------------------------------
    @Slot(dict)
    def show_card(self, card: dict) -> None:
        """Show/refresh the card. ``card['_stage']`` drives the top-right pipeline
        badge: 'detected' (identity from OCR, stats still fetching) or 'fetched'."""
        self._card = card
        self._stage = card.get("_stage") or "fetched"
        self._manual = False  # a fresh detection re-shows and re-arms auto-hide
        self._relayout()
        self.show()
        self._apply_click_through()
        self.update()
        self._arm_auto_hide()

    @Slot()
    def hide_card(self) -> None:
        self._hide_timer.stop()
        self._card = None
        self._manual = False
        self.hide()

    @Slot(float)
    def set_scale(self, scale: float) -> None:
        """Size multiplier for the whole card (0.5–1.3)."""
        self._scale = max(0.5, min(1.3, float(scale)))
        if self._card is not None:
            self._relayout()
            self.update()

    @Slot(int)
    def set_auto_hide_s(self, seconds: int) -> None:
        """Hide the card this many seconds after it appears (0 = keep it up)."""
        self._auto_hide_ms = max(0, int(seconds)) * 1000
        if self.isVisible():
            self._arm_auto_hide()  # apply the new duration to the visible card

    @Slot()
    def toggle_visible(self) -> None:
        """Manual show/hide (global hotkey). A hand-summoned card is sticky — it
        stays until toggled off, ignoring auto-hide."""
        if self.isVisible():
            self._hide_timer.stop()
            self.hide()
        elif self._card is not None:
            self._manual = True
            self._hide_timer.stop()
            self.show()
            self._apply_click_through()
            self.update()

    def _arm_auto_hide(self) -> None:
        self._hide_timer.stop()
        if self._auto_hide_ms > 0 and not self._manual:
            self._hide_timer.start(self._auto_hide_ms)

    @Slot()
    def _auto_hide(self) -> None:
        # Take the card off the screen but KEEP _card so the hotkey can recall it.
        self.hide()

    @Slot(list)
    def set_stat_selection(self, keys: list) -> None:
        """Which behavioural stats to show (from the control window's panel)."""
        self._selected = list(keys)
        if self._card is not None:
            self._relayout()
            self.update()

    @Slot(float)
    def set_opacity(self, opacity: float) -> None:
        """Background opacity 0.5–1.0 (text stays fully opaque for readability)."""
        self._alpha = max(0, min(255, round(opacity * 255)))
        self.update()

    @Slot(str)
    def set_corner(self, corner: str) -> None:
        """Dock the card to a screen corner: TL | TR | BL | BR."""
        if corner in ("TL", "TR", "BL", "BR"):
            self._corner = corner
            self._reposition()

    def _reposition(self) -> None:
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            return
        geo = screen.availableGeometry()
        x = geo.left() + _MARGIN if self._corner in ("TL", "BL") else geo.right() - self.width() - _MARGIN
        y = geo.top() + _MARGIN if self._corner in ("TL", "TR") else geo.bottom() - self.height() - _MARGIN
        self.move(x, y)

    # ---- platform click-through ------------------------------------------
    def _apply_click_through(self) -> None:
        if sys.platform != "win32":
            return
        try:
            import ctypes

            GWL_EXSTYLE, WS_EX_LAYERED, WS_EX_TRANSPARENT = -20, 0x80000, 0x20
            hwnd = int(self.winId())
            user32 = ctypes.windll.user32
            style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style | WS_EX_LAYERED | WS_EX_TRANSPARENT)
        except Exception:  # noqa: BLE001 - WA_TransparentForMouseEvents still applies
            pass

    # ---- layout / paint ---------------------------------------------------
    def _sc(self, px: float) -> int:
        """Scale a base pixel measurement by the current size multiplier."""
        return max(1, round(px * self._scale))

    def _card_width(self) -> int:
        return max(150, round(_WIDTH * self._scale))

    def _font(self, point: int, *, bold: bool = False, italic: bool = False) -> QFont:
        f = QFont("Segoe UI", max(6, round(point * self._scale)))
        f.setBold(bold)
        f.setItalic(italic)
        return f

    def _lines(self) -> list[tuple]:
        """Build (kind, text[, value]) tuples; kind drives styling in paintEvent.

        Identity header (title + sub), then the selected behavioural stat rows
        grouped under muted group headers — the payload of this overlay."""
        c = self._card or {}
        lines: list[tuple] = []
        name = c.get("name") or "Unknown opponent"
        lines.append(("title", name))

        rating = c.get("rating")
        kind = c.get("rating_kind") or ""
        main = c.get("main_character") or "—"
        rating_str = f"{kind} {rating}" if rating is not None else "—"
        lines.append(("sub", f"{rating_str}   ·   {main}"))

        rows = selected_stat_rows(c.get("battle_stats"), self._selected)
        if rows:
            last_group = None
            for group, label, value in rows:
                if group != last_group:
                    lines.append(("group", group))
                    last_group = group
                lines.append(("row", label, _fmt_val(value)))
            lines.append(("note", "avg per match · last 100 games"))
        elif not c.get("battle_stats"):
            if self._stage == "detected":
                lines.append(("note", "fetching data…"))
            else:
                lines.append(("warn", "no battle stats fetched"))
        else:
            lines.append(("note", "no stats selected — tick some in the control window"))

        if c.get("partial"):
            lines.append(("warn", "partial data — schema may have drifted"))
        return lines

    def _relayout(self) -> None:
        pad = self._sc(_PAD)
        height = pad * 2 + sum(self._sc(_LINE_H[line[0]]) for line in self._lines())
        self.resize(self._card_width(), max(self._sc(110), height))
        self._reposition()  # bottom-docked corners depend on the card height

    def paintEvent(self, _event) -> None:  # noqa: N802 - Qt override
        if not self._card:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        rect = self.rect().adjusted(1, 1, -1, -1)
        p.setBrush(QColor(*_BG_RGB, self._alpha))
        border = _WIN if self._stage == "fetched" else _BORDER
        p.setPen(QPen(border, 1.5))
        radius = self._sc(12)
        p.drawRoundedRect(rect, radius, radius)

        width = self._card_width()
        pad = self._sc(_PAD)
        x = pad
        y = pad
        for line in self._lines():
            kind = line[0]
            if kind == "title":
                p.setFont(self._font(15, bold=True))
                p.setPen(_TEXT)
                p.drawText(x, y + self._sc(22), line[1])
                # Pipeline badge, top-right: where this card is in its lifecycle.
                fetched = self._stage == "fetched"
                p.setFont(self._font(8))
                p.setPen(_WIN if fetched else _HILITE)
                p.drawText(QRect(x, y, width - pad - x, self._sc(22)),
                           Qt.AlignRight | Qt.AlignVCenter,
                           "data fetched" if fetched else "opponent detected")
            elif kind == "sub":
                p.setFont(self._font(10))
                p.setPen(_ACCENT)
                p.drawText(x, y + self._sc(15), line[1])
            elif kind == "group":
                p.setFont(self._font(8, bold=True))
                p.setPen(_HILITE)
                p.drawText(x, y + self._sc(15), line[1].upper())
            elif kind == "row":
                label, val = line[1], line[2]
                p.setFont(self._font(9))
                p.setPen(_MUTED)
                p.drawText(x + self._sc(8), y + self._sc(14), label)
                p.setFont(self._font(9, bold=True))
                p.setPen(_TEXT)
                p.drawText(QRect(x, y, width - pad * 2, self._sc(_LINE_H["row"])),
                           Qt.AlignRight | Qt.AlignVCenter, val)
            elif kind == "note":
                p.setFont(self._font(7, italic=True))
                p.setPen(_MUTED)
                p.drawText(x, y + self._sc(12), line[1])
            elif kind == "warn":
                p.setFont(self._font(8, italic=True))
                p.setPen(_LOSS)
                p.drawText(x, y + self._sc(13), line[1])
            y += self._sc(_LINE_H[kind])
        p.end()
