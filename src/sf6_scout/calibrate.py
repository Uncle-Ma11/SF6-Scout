"""Interactive region calibration (PySide6).

Grabs a screenshot (or loads one), lets the operator drag a box over each field —
anchor (the loading-screen trigger), name, rating, character (optional) — then saves the
boxes (in native resolution coords) plus the cropped anchor template to
``calibration/<WxH>.json``. Region coords are resolution/UI dependent, so this replaces
hardcoding; ship presets cover common resolutions as a starting point.
"""

from __future__ import annotations

import numpy as np
from PySide6.QtCore import QPoint, QRect, Qt, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)

from .capture import AnchorSpec, Regions, SideRegions, grab_once, imread_unicode, imwrite_unicode
from .config import Settings
from .log import get_logger

log = get_logger("calibrate")

# The VS screen has two players; box both sides (the opponent can be on either side in
# ranked) plus the loading-screen anchor. ``right.*`` is optional — leave it blank to
# calibrate a single side. Each player's banner stacks 3 lines: PLAYER NAME (top) ->
# CLUB NAME (middle, with the club icon) -> comment (bottom). Box the **top** line (the
# searchable player name) — NOT the club line.
_FIELDS = [
    "anchor",
    "left.name", "left.rating", "left.character",
    "right.name", "right.rating", "right.character",
]
_REQUIRED = {"anchor", "left.name", "left.rating"}

# Both halves must reach _BOTH_SIDES_ENABLE on the operator's own screenshot before the
# strict trigger is written; the profile then RUNS at the lower _BOTH_SIDES_THRESHOLD.
#
# They differ because the calibration frame proves less than it appears to. The crop is
# tested against the one opponent who happened to be on screen, and the other player's
# number is different every match, so the cross-side score moves under the profile for the
# life of it. Measured 2026-08-04 over 13 4K VS frames: the packaged label-only template
# scores 0.789-0.820 on the far half, deliberately sloppy hand-drawn boxes 0.517-0.782, and
# non-VS screens 0.244-0.334. So the enable bar sits where a decent crop lands and the
# runtime bar keeps ~0.17 of clearance above anything non-VS while tolerating the drift.
#
# Biased toward enabling: a strict trigger that goes quiet costs a late card (the poller
# still reports the match ~10s later), while a loose one is the training-room bug.
_BOTH_SIDES_ENABLE = 0.60
_BOTH_SIDES_THRESHOLD = 0.50

# The packaged label templates, reused inside a calibrated band. Kept in step with
# presets/reference.json — the point is that a calibrated screen gets the SAME known-good
# templates, and only the band position is taken from the operator.
_PACKAGED_ANCHORS = ("anchor-points-zh.png", "anchor-points-en.png")
_PACKAGED_SOURCE_HEIGHT = 2160
_COLORS = {
    "anchor": QColor(120, 200, 255),
    "name": QColor(120, 220, 140),
    "rating": QColor(255, 209, 102),
    "character": QColor(220, 150, 220),
}


def _color_for(field: str) -> QColor:
    return _COLORS.get(field.split(".")[-1], QColor(255, 255, 255))


_MAX_DISPLAY = (1366, 768)


def _frame_to_pixmap(frame: np.ndarray) -> QPixmap:
    import cv2

    rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
    h, w, ch = rgb.shape
    qimg = QImage(rgb.data, w, h, ch * w, QImage.Format_RGB888).copy()
    return QPixmap.fromImage(qimg)


class _ImageCanvas(QLabel):
    rectDrawn = Signal(QRect)  # in displayed (scaled) coords

    def __init__(self, pixmap: QPixmap):
        super().__init__()
        self.setPixmap(pixmap)
        self.setFixedSize(pixmap.size())
        self.boxes: dict[str, QRect] = {}
        self.active = "anchor"
        self._origin: QPoint | None = None
        self._cur: QRect | None = None

    def mousePressEvent(self, e) -> None:  # noqa: N802
        self._origin = e.position().toPoint()
        self._cur = QRect(self._origin, self._origin)
        self.update()

    def mouseMoveEvent(self, e) -> None:  # noqa: N802
        if self._origin is not None:
            self._cur = QRect(self._origin, e.position().toPoint()).normalized()
            self.update()

    def mouseReleaseEvent(self, e) -> None:  # noqa: N802
        if self._origin is not None and self._cur is not None and self._cur.width() > 3:
            self.boxes[self.active] = self._cur
            self.rectDrawn.emit(self._cur)
        self._origin = None
        self._cur = None
        self.update()

    def paintEvent(self, e) -> None:  # noqa: N802
        super().paintEvent(e)
        p = QPainter(self)
        for field, rect in self.boxes.items():
            p.setPen(QPen(_color_for(field), 2))
            p.drawRect(rect)
            p.drawText(rect.topLeft() + QPoint(2, -4), field)
        if self._cur is not None:
            p.setPen(QPen(_color_for(self.active), 1, Qt.DashLine))
            p.drawRect(self._cur)
        p.end()


class CalibrateDialog(QDialog):
    def __init__(self, settings: Settings, frame: np.ndarray | None = None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Calibrate regions — drag a box over each field")
        self.settings = settings
        if frame is None:
            frame = grab_once(settings.capture_backend)
        if frame is None:
            raise RuntimeError("could not capture a screenshot to calibrate against")
        self.frame = frame
        self.native_h, self.native_w = frame.shape[:2]

        pixmap = _frame_to_pixmap(frame)
        self._scale = min(_MAX_DISPLAY[0] / pixmap.width(), _MAX_DISPLAY[1] / pixmap.height(), 1.0)
        if self._scale < 1.0:
            pixmap = pixmap.scaled(
                int(pixmap.width() * self._scale), int(pixmap.height() * self._scale),
                Qt.KeepAspectRatio, Qt.SmoothTransformation,
            )
        self.canvas = _ImageCanvas(pixmap)
        self.saved_profile: str | None = None

        # field selector buttons (anchor on its own row; left/right sides below)
        self._field_buttons: dict[str, QPushButton] = {}

        def _make_button(f: str) -> QPushButton:
            b = QPushButton(f + ("" if f in _REQUIRED else "*"))
            b.setCheckable(True)
            b.clicked.connect(lambda _c, fld=f: self._set_active(fld))
            self._field_buttons[f] = b
            return b

        top_row = QHBoxLayout()
        top_row.addWidget(_make_button("anchor"))
        kind_label = QLabel("rating is:")
        self._kind_combo = QComboBox()
        self._kind_combo.addItems(["auto", "MR", "LP"])
        top_row.addWidget(kind_label)
        top_row.addWidget(self._kind_combo)
        top_row.addStretch(1)

        left_row = QHBoxLayout()
        left_row.addWidget(QLabel("LEFT:"))
        for f in ("left.name", "left.rating", "left.character"):
            left_row.addWidget(_make_button(f))
        right_row = QHBoxLayout()
        right_row.addWidget(QLabel("RIGHT:"))
        for f in ("right.name", "right.rating", "right.character"):
            right_row.addWidget(_make_button(f))

        self._field_buttons["anchor"].setChecked(True)

        self._hint = QLabel()
        self._update_hint()

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addLayout(top_row)
        layout.addLayout(left_row)
        layout.addLayout(right_row)
        guidance = QLabel(
            "* = optional.  Calibrate on a live <b>VS screen</b>, not a menu.<br>"
            "<b>anchor</b> — box only the POINTS LABEL at the bottom (<b>积分</b> / "
            "<b>LP</b> / <b>PTS</b>), <i>not</i> the number before it. The label is the "
            "same for both players, which is what lets the scout require it on both "
            "sides and stay quiet in the training room; the number is different for "
            "each, and boxing it gets you the looser trigger.<br>"
            "<b>name</b> — box the player NAME (top line), not the club name "
            "(middle, with the club icon).")
        guidance.setWordWrap(True)
        layout.addWidget(guidance)
        layout.addWidget(self._hint)
        layout.addWidget(self.canvas)
        layout.addWidget(buttons)

        self.canvas.rectDrawn.connect(self._advance)

    def _set_active(self, field: str) -> None:
        self.canvas.active = field
        for f, b in self._field_buttons.items():
            b.setChecked(f == field)
        self._update_hint()

    def _advance(self, _rect: QRect) -> None:
        # auto-advance to the next unset field
        for f in _FIELDS:
            if f not in self.canvas.boxes:
                self._set_active(f)
                return
        self._update_hint()

    def _update_hint(self) -> None:
        done = ", ".join(sorted(self.canvas.boxes))
        self._hint.setText(
            f"Active: <b>{self.canvas.active}</b> — drag a box on the image.  Set: [{done}]"
        )

    def _to_native(self, rect: QRect) -> tuple[int, int, int, int]:
        s = self._scale or 1.0
        return (int(rect.x() / s), int(rect.y() / s),
                int(rect.width() / s), int(rect.height() / s))

    def _side_from(self, prefix: str) -> SideRegions | None:
        """Build a SideRegions from the boxes under ``prefix`` (e.g. 'left'), or None.

        Requires both name and rating for the side; warns and returns ``False`` if only
        one was drawn (an incomplete side).
        """
        boxes = self.canvas.boxes
        has_name = f"{prefix}.name" in boxes
        has_rating = f"{prefix}.rating" in boxes
        if not has_name and not has_rating:
            return None
        if has_name != has_rating:
            QMessageBox.warning(self, "Incomplete side",
                                f"{prefix}: needs both name and rating (or neither).")
            return False  # type: ignore[return-value]
        char = boxes.get(f"{prefix}.character")
        return SideRegions(
            name=self._to_native(boxes[f"{prefix}.name"]),
            rating=self._to_native(boxes[f"{prefix}.rating"]),
            character=self._to_native(char) if char else None,
        )

    def _save(self) -> None:
        missing = _REQUIRED - set(self.canvas.boxes)
        if missing:
            QMessageBox.warning(self, "Incomplete", f"Still need: {', '.join(sorted(missing))}")
            return
        left = self._side_from("left")
        right = self._side_from("right")
        if left is False or right is False or left is None:
            return  # incomplete-side warning already shown (left is required)

        self.settings.ensure_dirs()
        profile = f"{self.native_w}x{self.native_h}"
        anchor_box = self._to_native(self.canvas.boxes["anchor"])
        ax, ay, aw, ah = anchor_box
        anchor_crop = self.frame[ay:ay + ah, ax:ax + aw]
        anchor_name = f"{profile}.anchor.png"
        imwrite_unicode(self.settings.calibration_dir / anchor_name, anchor_crop)

        anchor_spec, trigger_note = self._build_anchor(anchor_name, anchor_box)

        kind = self._kind_combo.currentText()
        regions = Regions(
            resolution=(self.native_w, self.native_h),
            left=left,
            right=right or None,
            rating_kind_hint=None if kind == "auto" else kind,
            anchor=anchor_spec,
        )
        path = self.settings.calibration_path(profile)
        regions.save(path)
        self.saved_profile = profile
        QMessageBox.information(self, "Saved",
                                f"Calibration saved to {path}\n\n{trigger_note}")
        self.accept()

    def _build_anchor(self, template_name: str, box: tuple[int, int, int, int]
                      ) -> tuple[AnchorSpec, str]:
        """Turn the drawn anchor box into a spec, preferring the strict both-sides trigger.

        A calibrated profile OUTRANKS the packaged reference, so whatever this writes is
        what that user's trigger becomes. Until 2026-08-04 it wrote a full-frame, any-of,
        single-template anchor — i.e. exactly the trigger that fired nine times in the
        training room — so calibrating silently undid that fix for the very users who have
        no choice but to calibrate.

        What the drawn box is really needed for is *where*, not *what*. The label sits on
        one screen row, so the box gives a full-width band containing both players' labels
        and little else; on a non-16:9 screen that row is the one thing the packaged
        reference cannot predict. The **templates** are better taken from the package than
        from the operator: they are cut to the label alone and nothing else, which is what
        makes them match both players (the number in front differs per player, so a crop
        holding it matches only the player it came from).

        So the packaged templates are tried in the operator's band first, and their own
        crop is the fallback for a UI language that isn't packaged. Measured 2026-08-04
        over 13 4K VS frames, the difference is not subtle: the packaged label templates
        cross-match at 0.789-0.820, while a hand-drawn box reused as a template — the thing
        this used to save — fires on 10 of 13 and silently misses the rest.
        """
        from .capture import AnchorMatcher, find_anchor_file  # lazy: cv2

        _ax, ay, _aw, ah = box
        band = (0, ay, self.native_w, ah)

        packaged = [p for p in (find_anchor_file(n, self.settings.calibration_dir)
                                for n in _PACKAGED_ANCHORS) if p is not None]
        if packaged:
            scores = self._score_band(packaged, band, _PACKAGED_SOURCE_HEIGHT)
            if scores and min(scores) >= _BOTH_SIDES_ENABLE:
                return (
                    AnchorSpec(template=_PACKAGED_ANCHORS[0],
                               templates=tuple(_PACKAGED_ANCHORS[1:]),
                               roi=band, threshold=_BOTH_SIDES_THRESHOLD,
                               source_height=_PACKAGED_SOURCE_HEIGHT,
                               require_both_sides=True),
                    "Trigger: the built-in points-label templates matched BOTH players "
                    f"on your screen ({scores[0]:.2f} / {scores[1]:.2f}). Saved the strict "
                    "trigger — this is what keeps the scout out of the training room.",
                )

        # No packaged template fits (a UI language we don't ship): fall back to the
        # operator's own crop. Only the FAR half is evidence — the near half is the crop
        # matching the pixels it was cut from, which is 1.00 by construction and says
        # nothing about the next opponent.
        own = self.settings.calibration_dir / template_name
        scores = self._score_band([own], band, None)
        far = min(scores) if scores else 0.0
        if scores:
            near_i = 0 if scores[0] >= scores[1] else 1
            far = scores[1 - near_i]
        if far >= _BOTH_SIDES_ENABLE:
            return (
                AnchorSpec(template=template_name, roi=band,
                           threshold=_BOTH_SIDES_THRESHOLD, require_both_sides=True),
                f"Trigger: your own crop matched the other player too ({far:.2f}), so the "
                "strict trigger is on. If the card stops appearing, recalibrate and box "
                "the label more tightly.",
            )
        return (
            AnchorSpec(template=template_name, roi=band,
                       threshold=self.settings.anchor_match_threshold),
            f"Trigger: your crop matched only one player's line ({far:.2f}), so the looser "
            "single-label trigger was saved. It works, but it can also fire on menus "
            "containing similar text. For the strict one, recalibrate on a VS screen and "
            "box only the POINTS LABEL itself (积分 / LP / PTS) — not the number in front "
            "of it, which is different for each player.",
        )

    def _score_band(self, templates: list, band: tuple[int, int, int, int],
                    source_height: int | None) -> tuple[float, float] | None:
        """(left, right) best match for ``templates`` in ``band``; None if it can't run."""
        from .capture import AnchorMatcher  # lazy: cv2

        try:
            m = AnchorMatcher(templates, roi=band, threshold=_BOTH_SIDES_ENABLE,
                              source_height=source_height, frame_height=self.native_h,
                              require_both_sides=True)
            left, right = m.side_scores(self.frame)
        except Exception as e:  # noqa: BLE001 - never lose a calibration over the check
            log.warning("could not test the anchor band %s: %s", band, e)
            return None
        log.info("anchor band %s scored %.3f / %.3f (%d template(s))",
                 band, left, right, len(templates))
        return left, right


def run_calibration_dialog(
    settings: Settings, parent=None, image_path: str | None = None
) -> str | None:
    """Open the calibration dialog modally; return the saved profile name (or None).

    Uses ``QDialog.exec()`` so it works both standalone (``sf6-scout calibrate`` creates
    the QApplication) and nested inside the already-running ``run`` app. Pass
    ``image_path`` to calibrate against a saved screenshot file instead of a live grab —
    useful for tuning region boxes against captures collected for the M1 OCR test.
    """
    _app = QApplication.instance()
    if _app is None:  # standalone `sf6-scout calibrate` — theme our own QApplication
        from .theme import apply_theme

        _app = QApplication([])
        apply_theme(_app)
    frame = None
    if image_path is not None:
        frame = imread_unicode(image_path)
        if frame is None:
            raise RuntimeError(f"could not read image for calibration: {image_path}")
    dlg = CalibrateDialog(settings, frame=frame, parent=parent)
    dlg.exec()
    return dlg.saved_profile
