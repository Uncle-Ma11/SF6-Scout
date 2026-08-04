"""SETTINGS tab of the Boot Camp window (PySide6).

Edits the GUI-exposed behavior settings. This page only *collects* changed values and
emits ``settingsApplied`` — persistence (.env write-back), validation, and live-apply
happen in ``ScoutApp`` via :mod:`settings_store`, so the page stays dumb. Each field
carries a badge: green **live** applies immediately, gold **next start** is read once
when the capture loop starts.
"""

from __future__ import annotations

import json

from PySide6.QtCore import Qt, Signal, Slot
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QComboBox,
    QDoubleSpinBox,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from .config import Settings
from .settings_store import APPLY_LIVE, FIELDS
from .theme import AngledHeader


def _badge(field_name: str) -> QLabel:
    live = FIELDS[field_name].apply == APPLY_LIVE
    b = QLabel("live" if live else "next start")
    b.setProperty("badge", "live" if live else "restart")
    return b


def physical_screen_size() -> tuple[int, int]:
    """The primary screen's PHYSICAL resolution (Qt reports logical at >100% DPI)."""
    screen = QGuiApplication.primaryScreen()
    if screen is None:
        return 0, 0
    geo, ratio = screen.geometry(), screen.devicePixelRatio()
    return round(geo.width() * ratio), round(geo.height() * ratio)


class SettingsPage(QWidget):
    settingsApplied = Signal(dict)   # {field_name: new_value}, changed fields only
    calibrateRequested = Signal()
    refreshNameRequested = Signal()
    switchAccountRequested = Signal()

    def __init__(self, settings: Settings, parent=None):
        super().__init__(parent)
        self.settings = settings
        self._baseline: dict = {}

        # -- account (Capcom ID login) --------------------------------------
        self._email = QLineEdit()
        self._email.setPlaceholderText("Capcom ID email")
        self._pwd = QLineEdit()
        self._pwd.setPlaceholderText("Capcom ID password")
        self._pwd.setEchoMode(QLineEdit.Password)
        self._pwd_show = QPushButton("Show")
        self._pwd_show.setCheckable(True)
        self._pwd_show.setToolTip("Show/hide the password")
        self._pwd_show.toggled.connect(
            lambda on: self._pwd.setEchoMode(QLineEdit.Normal if on else QLineEdit.Password))
        # Editing the fields above cannot switch accounts on its own: the signed-in
        # session lives in a cookie, and nothing here clears it. This does.
        self._btn_switch = QPushButton("Switch account…")
        self._btn_switch.setToolTip(
            "Sign out of the current Capcom ID and sign in as another one. Your CFN id "
            "and Fighter name are re-read from the new account (they belong to it, not "
            "to this app).")
        self._btn_switch.clicked.connect(self.switchAccountRequested)

        # -- player ----------------------------------------------------------
        # The refresh button belongs to the Fighter NAME, not the CFN id: the id is a
        # fixed property of the account (read once, never changes), while the name is a
        # copy of something the player can change in-game at any time.
        self._fighter = QLineEdit()
        self._fighter.setPlaceholderText("your in-game Fighter ID (tells sides apart)")
        self._btn_refresh = QPushButton("Refresh")
        self._btn_refresh.setToolTip(
            "Re-read your Fighter name from the signed-in account and save it. Use this "
            "after renaming yourself in-game: the scout tells the two VS-screen sides "
            "apart by this name, so a stale one makes it scout the wrong player. It is "
            "also re-read on its own at launch and when you switch accounts.")
        self._btn_refresh.clicked.connect(self.refreshNameRequested)
        self._cfn = QLineEdit()
        self._cfn.setPlaceholderText("your profile short id (for the poller)")
        self._cfn.setToolTip(
            "The number in your Buckler's profile URL. It belongs to the account and "
            "never changes, so it is read once at sign-in and then left alone — there is "
            "nothing here to keep up to date.")
        self._mode = QComboBox()
        self._mode.addItems(["rank", "casual", "hub"])
        self._side = QComboBox()
        self._side.addItems(["auto", "left", "right"])

        # -- capture ---------------------------------------------------------
        self._backend = QComboBox()
        self._backend.addItems(["dxcam", "mss"])
        self._fps = QSpinBox()
        self._fps.setRange(1, 60)
        self._cal_status = QLabel()
        self._cal_status.setProperty("muted", True)
        self._cal_status.setWordWrap(True)
        # "Recalibrate" while it was also on the SCOUT tab; now that this is the only one,
        # that name implied a first step the user had missed.
        self._btn_cal = QPushButton("Calibrate reading areas…")
        self._btn_cal.setToolTip(
            "Only needed if the line above says otherwise — ultrawide or 16:10 screens, "
            "a game UI language that isn't packaged, or a window that isn't maximised.\n\n"
            "Do it on a live VS screen. What you save REPLACES the built-in reading areas "
            "and trigger for this resolution.")
        self._btn_cal.clicked.connect(self.calibrateRequested)

        # -- advanced --------------------------------------------------------
        self._engine = QComboBox()
        self._engine.addItems(["paddle", "easyocr", "tesseract"])
        self._lang = QLineEdit()
        self._min_conf = QDoubleSpinBox()
        self._min_conf.setRange(0.0, 1.0)
        self._min_conf.setSingleStep(0.05)
        self._upscale = QDoubleSpinBox()
        self._upscale.setRange(1.0, 5.0)
        self._upscale.setSingleStep(0.5)
        self._anchor_thr = QDoubleSpinBox()
        self._anchor_thr.setRange(0.0, 1.0)
        self._anchor_thr.setSingleStep(0.01)
        self._frames = QSpinBox()
        self._frames.setRange(1, 30)
        self._poll_s = QDoubleSpinBox()
        self._poll_s.setRange(2.0, 120.0)
        self._poll_s.setSingleStep(1.0)
        self._game_title = QLineEdit()
        self._game_title.setToolTip(
            "Foreground window title substring that auto-compacts the GUI. "
            "Point it at any window (e.g. a Notepad title) to test without the game."
        )

        # -- apply row -------------------------------------------------------
        self._btn_apply = QPushButton("APPLY")
        self._btn_apply.setProperty("primary", True)
        self._btn_apply.clicked.connect(self._on_apply)
        self._result = QLabel()
        self._result.setProperty("muted", True)
        self._result.setWordWrap(True)

        self._build_layout()
        self.refresh_from_settings()

    # ------------------------------------------------------------------ layout
    def _grid(self, rows: list[tuple[str, QWidget, str]]) -> QGridLayout:
        g = QGridLayout()
        g.setColumnStretch(1, 1)
        for r, (label, widget, field) in enumerate(rows):
            g.addWidget(QLabel(label), r, 0)
            g.addWidget(widget, r, 1)
            g.addWidget(_badge(field), r, 2)
        return g

    def _build_layout(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(10, 8, 10, 8)
        root.setSpacing(6)

        root.addWidget(AngledHeader("Account — Capcom ID"))
        pwd_row = QHBoxLayout()
        pwd_row.addWidget(self._pwd, 1)
        pwd_row.addWidget(self._pwd_show)
        pwd_wrap = QWidget()
        pwd_wrap.setLayout(pwd_row)
        root.addLayout(self._grid([
            ("Email", self._email, "capcom_email"),
            ("Password", pwd_wrap, "capcom_password"),
        ]))
        acct_note = QLabel(
            "The account the scout reads Buckler's through — <b>required to launch</b>, "
            "and asked for at startup. Saving it here means the sign-in gate goes "
            "through by itself next launch. Stored locally in your .env file (plain "
            "text) — never sent anywhere but Capcom. <b>Log in</b> on the SCOUT tab "
            "re-signs in with what's here if the session ever expires mid-run.")
        acct_note.setProperty("muted", True)
        acct_note.setWordWrap(True)
        acct_row = QHBoxLayout()
        acct_row.addWidget(acct_note, 1)
        acct_row.addWidget(self._btn_switch, 0, Qt.AlignTop)
        root.addLayout(acct_row)

        root.addWidget(AngledHeader("Player"))
        name_row = QHBoxLayout()
        name_row.setContentsMargins(0, 0, 0, 0)  # keep the field flush with the rows below
        name_row.addWidget(self._fighter, 1)
        name_row.addWidget(self._btn_refresh)
        name_wrap = QWidget()
        name_wrap.setLayout(name_row)
        root.addLayout(self._grid([
            ("Fighter name", name_wrap, "your_fighter_name"),
            ("CFN id", self._cfn, "your_cfn_id"),
            ("Play mode", self._mode, "play_mode"),
            ("Your side (fallback)", self._side, "your_side"),
        ]))

        root.addWidget(AngledHeader("Capture"))
        root.addLayout(self._grid([
            ("Backend", self._backend, "capture_backend"),
            ("Capture FPS", self._fps, "capture_fps"),
        ]))
        cal_row = QHBoxLayout()
        cal_row.addWidget(self._cal_status, 1)
        cal_row.addWidget(self._btn_cal, 0, Qt.AlignTop)
        root.addLayout(cal_row)

        adv = QGroupBox("Advanced")
        adv.setCheckable(True)
        adv.setChecked(False)
        adv_inner = QWidget()
        adv_inner.setLayout(self._grid([
            ("OCR engine", self._engine, "ocr_engine"),
            ("OCR language", self._lang, "ocr_lang"),
            ("Min OCR confidence", self._min_conf, "ocr_min_confidence"),
            ("OCR upscale", self._upscale, "ocr_upscale"),
            ("Anchor threshold", self._anchor_thr, "anchor_match_threshold"),
            ("Frames per detection", self._frames, "capture_frames_per_detection"),
            ("Poll interval (s)", self._poll_s, "poll_interval_s"),
            ("Game window title", self._game_title, "game_window_title"),
        ]))
        adv_lay = QVBoxLayout(adv)
        adv_lay.addWidget(adv_inner)
        adv_inner.setVisible(False)
        adv.toggled.connect(adv_inner.setVisible)
        root.addWidget(adv)

        apply_row = QHBoxLayout()
        apply_row.addWidget(self._btn_apply)
        apply_row.addWidget(self._result, 1)
        root.addLayout(apply_row)
        root.addStretch(1)

    # ------------------------------------------------------------------ values
    def values(self) -> dict:
        return {
            "capcom_email": self._email.text().strip() or None,
            "capcom_password": self._pwd.text() or None,  # not stripped: passwords are literal
            "your_fighter_name": self._fighter.text().strip() or None,
            "your_cfn_id": self._cfn.text().strip() or None,
            "play_mode": self._mode.currentText(),
            "your_side": self._side.currentText(),
            "capture_backend": self._backend.currentText(),
            "capture_fps": self._fps.value(),
            "ocr_engine": self._engine.currentText(),
            "ocr_lang": self._lang.text().strip(),
            "ocr_min_confidence": round(self._min_conf.value(), 3),
            "ocr_upscale": round(self._upscale.value(), 2),
            "anchor_match_threshold": round(self._anchor_thr.value(), 3),
            "capture_frames_per_detection": self._frames.value(),
            "poll_interval_s": round(self._poll_s.value(), 1),
            "game_window_title": self._game_title.text().strip(),
        }

    @Slot()
    def refresh_from_settings(self) -> None:
        s = self.settings
        self._email.setText(s.capcom_email or "")
        self._pwd.setText(s.capcom_password.get_secret_value() if s.capcom_password else "")
        self._fighter.setText(s.your_fighter_name or "")
        self._cfn.setText(s.your_cfn_id or "")
        self._mode.setCurrentText(s.play_mode)
        self._side.setCurrentText(s.your_side)
        self._backend.setCurrentText(s.capture_backend)
        self._fps.setValue(s.capture_fps)
        self._engine.setCurrentText(s.ocr_engine)
        self._lang.setText(s.ocr_lang)
        self._min_conf.setValue(s.ocr_min_confidence)
        self._upscale.setValue(s.ocr_upscale)
        self._anchor_thr.setValue(s.anchor_match_threshold)
        self._frames.setValue(s.capture_frames_per_detection)
        self._poll_s.setValue(s.poll_interval_s)
        self._game_title.setText(s.game_window_title)
        self._baseline = self.values()
        self.refresh_calibration_status()

    def refresh_calibration_status(self) -> None:
        """Report what the app would ACTUALLY use on this screen, not what files exist.

        This used to answer by looking for a ``<W>x<H>.json`` and calling the trigger
        MISSING when there wasn't one. Since the universal reference shipped, not having
        one is the normal, correct state for every 16:9 player — so the line told the
        majority of users their auto-trigger was broken and told them to recalibrate,
        which would have replaced a working packaged trigger with a hand-cut one. Ask
        ``resolve_regions`` instead: it is the same call the capture loop makes, so the
        answer cannot disagree with reality.
        """
        from .capture import resolve_regions  # lazy: pulls in cv2

        w, h = physical_screen_size()
        try:
            regions, source = resolve_regions(self.settings, w, h)
        except (OSError, ValueError, KeyError) as e:  # a hand-edited profile
            self._cal_status.setText(f"Screen {w}x{h} · calibration unreadable: {e}")
            return
        if regions is None:
            self._cal_status.setText(
                f"Screen {w}x{h} · <b>no reading areas</b> — {source}. "
                "Calibrate to use the scout on this screen.")
            return
        reading = ("your own calibration ✓" if source.startswith("calibration:")
                   else "auto-scaled from the packaged 16:9 reference ✓")
        anchor = regions.anchor
        if anchor is None:
            trigger = "<b>none</b> — calibrate to enable the auto-trigger (the poller still runs)"
        elif anchor.require_both_sides:
            trigger = "packaged, both players' labels required ✓"
        else:
            trigger = ("single-label ✓ — recalibrate to get the stricter both-sides "
                       "trigger that keeps it out of the training room")
        self._cal_status.setText(
            f"Screen {w}x{h} · Reading areas: {reading} · Trigger: {trigger}")

    # ------------------------------------------------------------------ apply
    def collect_changes(self) -> dict:
        vals = self.values()
        return {k: v for k, v in vals.items() if v != self._baseline.get(k)}

    def _on_apply(self) -> None:
        changes = self.collect_changes()
        if not changes:
            self._result.setText("no changes")
            return
        self.settingsApplied.emit(changes)

    def mark_applied(self) -> None:
        self._baseline = self.values()
        self.refresh_calibration_status()

    @Slot(str, str)
    def set_identity(self, short_id: str, fighter_name: str) -> None:
        """Offer what was read off the account, for the user to keep with APPLY.

        Blank means "not found" — and must not wipe a value the user set by hand."""
        if short_id:
            self._cfn.setText(short_id)
        if fighter_name:
            self._fighter.setText(fighter_name)

    @Slot(str, str)
    def adopt_identity(self, short_id: str, fighter_name: str) -> None:
        """Show an identity that has already been *saved* (confirmed against the account).

        Same fill as :meth:`set_identity`, but it also moves the APPLY baseline, because
        nothing here is pending — the value came from the account and is already in .env.
        Leaving the baseline behind would show a phantom "changed" field that the user has
        to press APPLY on to clear. Only these two keys move, so edits in progress
        elsewhere on the form stay pending, as the user left them.
        """
        self.set_identity(short_id, fighter_name)
        if short_id:
            self._baseline["your_cfn_id"] = short_id
        if fighter_name:
            self._baseline["your_fighter_name"] = fighter_name

    @Slot(str)
    def show_result(self, text: str) -> None:
        self._result.setText(text)
