"""Boot Camp window (PySide6) — everything that isn't the in-game glance.

Buckler-styled tabbed main window:
  SCOUT    — Auth / Calibrate / Start / Stop, live status, session history
             (the close button offers hide-to-tray vs quit when a tray exists)
             (double-click to re-show a card), log view.
  OVERLAY  — which behavioural battle stats the overlay card shows (persisted to
             ``data/overlay_stats.json``; changes re-render the live card instantly),
             plus overlay appearance: opacity, screen corner, preview.
  SETTINGS — the GUI-exposed behavior settings (see ``settings_page`` /
             ``settings_store``; persisted to ``.env``).

Runs on the Qt main thread; it only *emits* user-intent signals and *receives* queued
updates from the worker threads — it never does blocking work itself. Cosmetics
(geometry, last tab) persist via QSettings.
"""

from __future__ import annotations

import logging

from PySide6.QtCore import QByteArray, QObject, QSettings, Qt, Signal, Slot
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSlider,
    QSpinBox,
    QSplitter,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .config import Settings
from .db import CONFIRMED, Database
from .fetcher import BATTLE_STAT_GROUPS, load_stat_selection, save_stat_selection
from .settings_page import SettingsPage
from .theme import AngledHeader

_QSETTINGS = ("sf6-scout", "gui")

_CORNERS = [("Top left", "TL"), ("Top right", "TR"),
            ("Bottom left", "BL"), ("Bottom right", "BR")]

# QSettings key: False once the user ticks "Don't ask again" on the close prompt, after
# which the X does the plain Windows thing (minimize to tray) with no dialog.
_ASK_ON_CLOSE = "main/ask_on_close"


def close_prompt_text(scouting: bool) -> str:
    """Informative line for the close prompt — what actually happens, per current state.

    Pure so it can be asserted directly (same reason as ``tray.tooltip_text``). It has to
    branch: promising "scouting continues" when nothing has been started is simply false.
    """
    if scouting:
        return ("Scouting continues and the in-game overlay stays; the tray icon brings "
                "this window back.")
    return ("The scout stays ready in the tray — its icon brings this window back, and "
            "its menu can start scouting.")


class QtLogBridge(QObject):
    """Bridges stdlib logging records onto the Qt main thread for the log view."""

    message = Signal(str)


class _QtLogHandler(logging.Handler):
    def __init__(self, bridge: QtLogBridge):
        super().__init__()
        self._bridge = bridge
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s",
                                             datefmt="%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._bridge.message.emit(self.format(record))
        except Exception:  # noqa: BLE001 - logging must never raise
            pass


class ControlWindow(QMainWindow):
    startRequested = Signal()
    stopRequested = Signal()
    authRequested = Signal()
    calibrateRequested = Signal()
    reshowRequested = Signal(int)          # opponent row id
    statSelectionChanged = Signal(list)    # selected behavioural-stat keys
    hideRequested = Signal()               # hide the window to the system tray
    quitRequested = Signal()               # quit chosen from the close dialog
    overlayOpacityChanged = Signal(float)  # 0.5–1.0 (live while dragging)
    overlayCornerChanged = Signal(str)     # TL | TR | BL | BR
    overlayPreviewToggled = Signal(bool)
    overlayScaleChanged = Signal(float)    # 0.5–1.3 size multiplier (live)
    overlayAutoHideChanged = Signal(int)   # seconds before the card hides (0 = keep)

    def __init__(self, db: Database, settings: Settings | None = None):
        super().__init__()
        self._db = db
        self._settings = settings
        self._stat_boxes: list[QCheckBox] = []
        self._scouting = False  # mirrors the worker state, for the close prompt's wording
        self.settings_page: SettingsPage | None = None
        # Set by the app when a system tray is available: the close button then hides
        # to the tray instead of quitting (quit lives in the tray menu).
        self.hide_to_tray_on_close = False
        self.setWindowTitle("SF6 Live Scout — Boot Camp")

        self._tabs = QTabWidget()
        self._tabs.addTab(self._build_scout_tab(), "SCOUT")
        self._tabs.addTab(self._build_overlay_tab(), "OVERLAY")
        if settings is not None:
            self.settings_page = SettingsPage(settings)
            self.settings_page.calibrateRequested.connect(self.calibrateRequested)
            self._tabs.addTab(self.settings_page, "SETTINGS")
        self.setCentralWidget(self._tabs)

        self.resize(640, 560)
        self._restore_ui_state()

    # ------------------------------------------------------------- SCOUT tab
    def _build_scout_tab(self) -> QWidget:
        self._btn_auth = QPushButton("Log in")
        self._btn_auth.setToolTip(
            "Sign in to Buckler's — uses your saved Capcom ID (SETTINGS tab) if set, "
            "otherwise opens a browser window to sign in manually.")
        # Calibrate deliberately does NOT live here — it is on SETTINGS, beside the status
        # line that says whether you need it. It is a once-ever action for non-16:9 screens,
        # and finishing it writes a per-resolution profile that OUTRANKS the packaged
        # reference (see capture.resolve_regions), so an unexplained button next to START
        # was an invitation to silently replace a working trigger with a hand-cut one.
        self._btn_start = QPushButton("▶ START")
        self._btn_start.setProperty("primary", True)
        self._btn_stop = QPushButton("Stop")
        self._btn_stop.setEnabled(False)
        self._btn_auth.clicked.connect(self.authRequested)
        self._btn_start.clicked.connect(self._on_start_clicked)
        self._btn_stop.clicked.connect(self._on_stop_clicked)

        self._status = QLabel("idle")
        self._status.setProperty("muted", True)
        self._status.setWordWrap(True)

        self._history = QListWidget()
        self._history.itemDoubleClicked.connect(self._on_history_dblclick)

        self._log = QPlainTextEdit()
        self._log.setReadOnly(True)
        self._log.setMaximumBlockCount(2000)
        self._log.setStyleSheet("font-family:Consolas,monospace; font-size:11px;")

        top = QHBoxLayout()
        for b in (self._btn_auth, self._btn_start, self._btn_stop):
            top.addWidget(b)
        top.addStretch(1)

        split = QSplitter(Qt.Vertical)
        hist_box = QWidget()
        hl = QVBoxLayout(hist_box)
        hl.setContentsMargins(0, 0, 0, 0)
        hl.setSpacing(4)
        hl.addWidget(AngledHeader("Session history"))
        hint = QLabel("double-click an opponent to re-show their card")
        hint.setProperty("muted", True)
        hl.addWidget(hint)
        hl.addWidget(self._history)
        log_box = QWidget()
        ll = QVBoxLayout(log_box)
        ll.setContentsMargins(0, 0, 0, 0)
        ll.setSpacing(4)
        ll.addWidget(AngledHeader("Log"))
        ll.addWidget(self._log)
        split.addWidget(hist_box)
        split.addWidget(log_box)
        split.setSizes([240, 200])

        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(6)
        lay.addWidget(AngledHeader("Session"))
        lay.addLayout(top)
        lay.addWidget(self._status)
        lay.addWidget(split, 1)
        return tab

    # ----------------------------------------------------------- OVERLAY tab
    def _build_overlay_tab(self) -> QWidget:
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(6)

        lay.addWidget(AngledHeader("Overlay stats"))
        hint = QLabel("shown on the in-game card · avg per match, last 100 games")
        hint.setProperty("muted", True)
        lay.addWidget(hint)
        lay.addWidget(self._build_stats_panel(), 1)

        lay.addWidget(AngledHeader("Appearance"))
        opacity = self._settings.overlay_opacity if self._settings else 0.88
        corner = self._settings.overlay_corner if self._settings else "TL"

        self._opacity_slider = QSlider(Qt.Horizontal)
        self._opacity_slider.setRange(50, 100)
        self._opacity_slider.setValue(round(opacity * 100))
        self._opacity_label = QLabel(f"{round(opacity * 100)}%")
        self._opacity_slider.valueChanged.connect(self._on_opacity_moved)

        self._corner_combo = QComboBox()
        for label, code in _CORNERS:
            self._corner_combo.addItem(label, code)
        self._corner_combo.setCurrentIndex(
            next((i for i, (_l, c) in enumerate(_CORNERS) if c == corner), 0))
        self._corner_combo.currentIndexChanged.connect(
            lambda i: self.overlayCornerChanged.emit(self._corner_combo.itemData(i)))

        self._btn_preview = QPushButton("Preview")
        self._btn_preview.setCheckable(True)
        self._btn_preview.setToolTip("Show the overlay with a sample card")
        self._btn_preview.toggled.connect(self.overlayPreviewToggled)

        row = QHBoxLayout()
        row.addWidget(QLabel("Opacity"))
        row.addWidget(self._opacity_slider, 1)
        row.addWidget(self._opacity_label)
        row.addSpacing(12)
        row.addWidget(QLabel("Corner"))
        row.addWidget(self._corner_combo)
        row.addSpacing(12)
        row.addWidget(self._btn_preview)
        lay.addLayout(row)

        # Size + auto-hide: shrink the card and let it leave the screen once read.
        scale = self._settings.overlay_scale if self._settings else 1.0
        auto_hide = self._settings.overlay_auto_hide_s if self._settings else 0

        self._scale_slider = QSlider(Qt.Horizontal)
        self._scale_slider.setRange(50, 130)
        self._scale_slider.setValue(round(scale * 100))
        self._scale_label = QLabel(f"{round(scale * 100)}%")
        self._scale_slider.valueChanged.connect(self._on_scale_moved)

        self._autohide_spin = QSpinBox()
        self._autohide_spin.setRange(0, 120)
        self._autohide_spin.setValue(int(auto_hide))
        self._autohide_spin.setSuffix(" s")
        self._autohide_spin.setSpecialValueText("keep")  # shown when value == 0
        self._autohide_spin.setMinimumWidth(92)
        self._autohide_spin.setToolTip(
            "Seconds before the card hides itself after it appears — use the ▲ ▼ arrows. "
            "Ctrl+Alt+O recalls it any time; 'keep' leaves it up until the next opponent.")
        self._autohide_spin.valueChanged.connect(self.overlayAutoHideChanged)

        row2 = QHBoxLayout()
        row2.addWidget(QLabel("Size"))
        row2.addWidget(self._scale_slider, 1)
        row2.addWidget(self._scale_label)
        row2.addSpacing(12)
        row2.addWidget(QLabel("Auto-hide"))
        row2.addWidget(self._autohide_spin)
        lay.addLayout(row2)

        hotkey_hint = QLabel(
            '<b style="color:#ffec56;">Ctrl + Alt + O</b>'
            '<span style="color:#a7a7a7;">&nbsp;&nbsp;—&nbsp; press anytime in-game to '
            'hide or bring back the overlay card (works while SF6 has focus)</span>')
        hotkey_hint.setTextFormat(Qt.RichText)
        hotkey_hint.setWordWrap(True)
        lay.addWidget(hotkey_hint)
        return tab

    def _on_opacity_moved(self, value: int) -> None:
        self._opacity_label.setText(f"{value}%")
        self.overlayOpacityChanged.emit(value / 100.0)

    def _on_scale_moved(self, value: int) -> None:
        self._scale_label.setText(f"{value}%")
        self.overlayScaleChanged.emit(value / 100.0)

    # ---- overlay-stats selection panel ------------------------------------
    @property
    def _stats_path(self):
        return self._settings.data_dir / "overlay_stats.json"

    def _build_stats_panel(self) -> QWidget:
        selected = set(load_stat_selection(self._stats_path)) if self._settings else set()
        inner = QWidget()
        lay = QVBoxLayout(inner)
        lay.setContentsMargins(6, 2, 6, 6)
        lay.setSpacing(2)
        for group, fields in BATTLE_STAT_GROUPS:
            head = QLabel(group)
            head.setProperty("goldhead", True)
            lay.addWidget(head)
            for key, label in fields:
                box = QCheckBox(label)
                box.setProperty("stat_key", key)
                box.setChecked(key in selected)
                box.toggled.connect(self._on_stat_toggled)
                self._stat_boxes.append(box)
                lay.addWidget(box)
        lay.addStretch(1)

        scroll = QScrollArea()
        scroll.setWidget(inner)
        scroll.setWidgetResizable(True)
        return scroll

    def current_stat_selection(self) -> list[str]:
        return [b.property("stat_key") for b in self._stat_boxes if b.isChecked()]

    def _on_stat_toggled(self, _checked: bool) -> None:
        keys = self.current_stat_selection()
        if self._settings is not None:
            try:
                save_stat_selection(self._stats_path, keys)
            except OSError:
                pass  # selection still applies for this run
        self.statSelectionChanged.emit(keys)

    # ---- cosmetics persistence --------------------------------------------
    def _restore_ui_state(self) -> None:
        qs = QSettings(*_QSETTINGS)
        geo = qs.value("main/geometry")
        if isinstance(geo, QByteArray):
            self.restoreGeometry(geo)
        tab = qs.value("main/tab", 0, type=int)
        if 0 <= tab < self._tabs.count():
            self._tabs.setCurrentIndex(tab)

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt override
        qs = QSettings(*_QSETTINGS)
        qs.setValue("main/geometry", self.saveGeometry())
        qs.setValue("main/tab", self._tabs.currentIndex())
        if not self.hide_to_tray_on_close:
            super().closeEvent(event)
            return
        event.ignore()
        if not qs.value(_ASK_ON_CLOSE, True, type=bool):
            self._go_to_tray()
            return
        choice = self._ask_hide_or_quit()
        if choice == "hide":
            self._go_to_tray()
        elif choice == "quit":
            self.quitRequested.emit()
        # Esc / dialog closed: stay open

    def _go_to_tray(self) -> None:
        self.hide()
        self.hideRequested.emit()  # lets the app show the one-time tray balloon

    def confirm_switch_account(self) -> bool:
        """Signing out stops scouting and can't be undone without the new password."""
        box = QMessageBox(self)
        box.setWindowTitle("Switch Capcom ID")
        box.setIcon(QMessageBox.Question)
        box.setText("Sign out of the current Capcom ID?")
        box.setInformativeText(
            "Scouting stops and the saved session is cleared, so you'll need the other "
            "account's email and password to continue. Your calibration and stat "
            "selection are untouched.")
        out = box.addButton("Sign out and switch", QMessageBox.AcceptRole)
        box.addButton(QMessageBox.Cancel)
        box.setDefaultButton(out)
        box.exec()
        return box.clickedButton() is out

    def _ask_hide_or_quit(self) -> str:
        """Close-button dialog: keep running from the tray, or exit? -> 'hide'|'quit'|''.

        Labels name the *outcome* ("Keep running") rather than the window mechanics — what
        the user is deciding is whether the scout keeps working. "Exit" over "Quit" is the
        Windows tray convention.
        """
        box = QMessageBox(self)
        box.setWindowTitle("SF6 Live Scout")
        box.setIcon(QMessageBox.Question)
        box.setText("Keep the scout running in the system tray, or exit?")
        box.setInformativeText(close_prompt_text(self._scouting))
        keep_btn = box.addButton("Keep running", QMessageBox.AcceptRole)
        exit_btn = box.addButton("Exit", QMessageBox.DestructiveRole)
        box.addButton(QMessageBox.Cancel)
        box.setDefaultButton(keep_btn)
        # The local is LOAD-BEARING: PySide6 does not keep the checkbox alive across
        # setCheckBox(), so `box.setCheckBox(QCheckBox(...))` with no Python reference
        # gets garbage-collected and exec() dies with an access violation (verified
        # 2026-07-26: 0xC0000005, reference held = fine). Never inline this.
        remember = QCheckBox("Don't ask again")
        remember.setToolTip("The close button will always keep the scout running in the "
                            "tray. Exit stays on the tray icon's menu.")
        box.setCheckBox(remember)
        box.exec()
        clicked = box.clickedButton()
        choice = "hide" if clicked is keep_btn else "quit" if clicked is exit_btn else ""
        # Only remembered for the non-destructive answer: a silent-exit X would kill a live
        # session on a stray click, and "don't ask" conventionally means "just do the safe
        # thing" — which the checkbox's tooltip states outright.
        if remember.isChecked() and choice == "hide":
            QSettings(*_QSETTINGS).setValue(_ASK_ON_CLOSE, False)
        return choice

    # ---- logging bridge ---------------------------------------------------
    def attach_log_bridge(self, bridge: QtLogBridge) -> None:
        bridge.message.connect(self._log.appendPlainText)

    # ---- button intents ---------------------------------------------------
    def set_scouting(self, scouting: bool) -> None:
        """Sync START/Stop enablement — scouting can also start/stop from the tray."""
        self._scouting = scouting
        self._btn_start.setEnabled(not scouting)
        self._btn_stop.setEnabled(scouting)

    def _on_start_clicked(self) -> None:
        self.set_scouting(True)
        self.startRequested.emit()

    def _on_stop_clicked(self) -> None:
        self.set_scouting(False)
        self.stopRequested.emit()

    def _on_history_dblclick(self, item: QListWidgetItem) -> None:
        row_id = item.data(Qt.UserRole)
        if row_id is not None:
            self.reshowRequested.emit(int(row_id))

    # ---- queued updates (main thread) -------------------------------------
    @Slot(str)
    def set_status(self, text: str) -> None:
        self._status.setText(text)

    @Slot()
    def refresh_history(self) -> None:
        self._history.clear()
        for row in self._db.list_opponents():
            name = row.get("name") or (row.get("short_id") or "?")
            kind = row.get("rating_kind") or ""
            rating = row.get("rating")
            stats = row.get("stats") or {}
            wr = stats.get("overall_win_rate")
            wr_str = f"{wr:.0f}%" if isinstance(wr, (int, float)) else "—"
            mark = " ✓" if (row.get("resolution") or 0) >= CONFIRMED else ""
            rating_str = f"{kind}{rating}" if rating is not None else ""
            item = QListWidgetItem(f"{name}  {rating_str}  ·  WR {wr_str}{mark}")
            item.setData(Qt.UserRole, row.get("id"))
            self._history.addItem(item)
