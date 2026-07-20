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
        layout.addWidget(QLabel("* = optional.  Box the player NAME (top line), "
                                "not the club name (middle, with club icon)."))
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

        kind = self._kind_combo.currentText()
        regions = Regions(
            resolution=(self.native_w, self.native_h),
            left=left,
            right=right or None,
            rating_kind_hint=None if kind == "auto" else kind,
            anchor=AnchorSpec(template=anchor_name, roi=None,
                              threshold=self.settings.anchor_match_threshold),
        )
        path = self.settings.calibration_path(profile)
        regions.save(path)
        self.saved_profile = profile
        QMessageBox.information(self, "Saved", f"Calibration saved to {path}")
        self.accept()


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
