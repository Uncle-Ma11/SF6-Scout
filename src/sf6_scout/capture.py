"""Screen capture, loading-screen trigger, and region cropping.

- Capture backend: ``dxcam`` (Windows Desktop Duplication, fastest) with ``mss`` as a
  cross-platform fallback. Both return BGR frames so OpenCV is happy.
- Trigger: template-match a saved anchor (a stable UI element of the "opponent found /
  loading" screen) over each frame; fire when the score clears the threshold.
- Regions: name / rating / character boxes are resolution-dependent and live in a
  calibration profile (set once via ``sf6-scout calibrate``).

Heavy deps (dxcam, mss, cv2) are imported lazily. SF6 must run **borderless windowed** —
Desktop Duplication cannot grab exclusive fullscreen.
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from .log import get_logger

log = get_logger("capture")

Box = tuple[int, int, int, int]  # (x, y, w, h)


# --------------------------------------------------------------------------- unicode-safe I/O


def imread_unicode(path, flags: int = 1) -> np.ndarray | None:
    """``cv2.imread`` that handles non-ASCII paths (Windows screenshots: "屏幕截图…").

    OpenCV routes file I/O through C++ ``fopen`` and silently returns ``None`` on
    Unicode paths. Reading bytes via numpy and decoding sidesteps that. ``flags`` matches
    cv2 (1 = color, 0 = grayscale).
    """
    import cv2

    try:
        data = np.fromfile(str(path), dtype=np.uint8)
    except OSError:
        return None
    if data.size == 0:
        return None
    return cv2.imdecode(data, flags)


def imwrite_unicode(path, image: np.ndarray) -> bool:
    """``cv2.imwrite`` that handles non-ASCII paths (encode in-memory, then ``tofile``)."""
    import cv2

    p = str(path)
    ext = os.path.splitext(p)[1] or ".png"
    ok, buf = cv2.imencode(ext, image)
    if not ok:
        return False
    buf.tofile(p)
    return True


# --------------------------------------------------------------------------- backends


class Capturer:
    """Grabs full-screen BGR frames from the primary monitor."""

    def grab(self) -> np.ndarray | None:  # pragma: no cover - interface
        raise NotImplementedError

    def close(self) -> None:  # pragma: no cover - interface
        pass


class _DxcamCapturer(Capturer):
    """dxcam frames, sharing the one camera this process is allowed to have.

    dxcam hands out a **singleton** per (device, output, backend): a second
    ``dxcam.create()`` logs "instance already exists" and returns the *first* camera
    rather than a new one. So two independent users — the scouting loop and the
    screenshot behind the Calibrate dialog — end up holding the same object, and
    whichever calls ``release()`` first invalidates it for the other. That is exactly how
    opening Calibrate during a live scout killed the capture loop mid-grab
    ("DXCamera has been released and cannot be reused", live 2026-07-31).

    Ownership is therefore counted here rather than assumed: every capturer takes a
    share, and the camera is released only when the **last** one closes. Grabs are
    serialised for the same reason — one duplicator pulled from two threads at once is
    not something dxcam promises to survive.
    """

    _lock = threading.RLock()          # guards the shared camera + its user count
    _cam = None                        # the process-wide DXCamera, or None
    _users = 0

    def __init__(self) -> None:
        with _DxcamCapturer._lock:
            _DxcamCapturer._acquire()
            _DxcamCapturer._users += 1
        self._closed = False
        self._last: np.ndarray | None = None

    @classmethod
    def _acquire(cls):
        """Return the shared camera, creating one if there isn't a usable one. Locked."""
        cam = cls._cam
        # getattr: stock dxcam has no is_released — there, a camera is never not-usable.
        if cam is not None and not getattr(cam, "is_released", False):
            return cam
        import dxcam  # lazy, Windows-only

        if cam is not None:
            # Released behind our back (dxcam's own teardown paths can do this). Nothing
            # can revive it, so drop it and start over rather than raise at every grab.
            log.warning("the shared DXCamera was released elsewhere — recreating it")
        cam = dxcam.create(output_color="BGR")
        if cam is None:
            raise RuntimeError("dxcam.create() returned None (no Desktop Duplication device)")
        cls._cam = cam
        return cam

    def grab(self) -> np.ndarray | None:
        with _DxcamCapturer._lock:
            if self._closed:
                return self._last
            # None when the frame hasn't changed since the last grab.
            frame = _DxcamCapturer._acquire().grab()
        if frame is not None:
            self._last = frame
        return self._last

    def close(self) -> None:
        with _DxcamCapturer._lock:
            if self._closed:
                return
            self._closed = True
            _DxcamCapturer._users -= 1
            if _DxcamCapturer._users > 0:
                return  # somebody else is still capturing — releasing would break them
            cam, _DxcamCapturer._cam = _DxcamCapturer._cam, None
        try:
            if cam is not None:
                cam.release()
        except Exception:  # noqa: BLE001 - best-effort teardown
            pass


class _MssCapturer(Capturer):
    def __init__(self) -> None:
        import mss  # lazy

        self._sct = mss.mss()
        self._monitor = self._sct.monitors[1]  # primary monitor

    def grab(self) -> np.ndarray | None:
        import cv2

        shot = self._sct.grab(self._monitor)
        frame = np.asarray(shot)  # BGRA
        return cv2.cvtColor(frame, cv2.COLOR_BGRA2BGR)

    def close(self) -> None:
        try:
            self._sct.close()
        except Exception:  # noqa: BLE001
            pass


def make_capturer(backend: str = "dxcam") -> Capturer:
    """Create a capturer, falling back to mss if dxcam is unavailable."""
    if backend == "dxcam":
        try:
            return _DxcamCapturer()
        except Exception as e:  # noqa: BLE001 - fall back gracefully
            log.warning("dxcam unavailable (%s); falling back to mss", e)
    return _MssCapturer()


def grab_once(backend: str = "dxcam", attempts: int = 10) -> np.ndarray | None:
    """One-shot grab (used by calibration). Retries because dxcam may return None initially."""
    import time

    cap = make_capturer(backend)
    try:
        frame = None
        for _ in range(attempts):
            frame = cap.grab()
            if frame is not None:
                return frame
            time.sleep(0.05)
        return frame
    finally:
        cap.close()


# --------------------------------------------------------------------------- regions


def crop(frame: np.ndarray, box: Box) -> np.ndarray:
    x, y, w, h = box
    h_img, w_img = frame.shape[:2]
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(w_img, x + w), min(h_img, y + h)
    if x1 <= x0 or y1 <= y0:
        return np.empty((0, 0, 3), dtype=frame.dtype)
    return frame[y0:y1, x0:x1]


@dataclass
class AnchorSpec:
    template: str           # filename (relative to calibration dir) of the anchor PNG
    roi: Box | None = None  # restrict the search to this region for speed/robustness
    threshold: float = 0.80


@dataclass
class SideRegions:
    """The name / rating / character boxes for one player on the VS screen."""

    name: Box
    rating: Box
    character: Box | None = None

    def to_dict(self) -> dict:
        d: dict = {"name": list(self.name), "rating": list(self.rating)}
        if self.character:
            d["character"] = list(self.character)
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "SideRegions":
        char = d.get("character")
        return cls(
            name=tuple(d["name"]),       # type: ignore[arg-type]
            rating=tuple(d["rating"]),   # type: ignore[arg-type]
            character=tuple(char) if char else None,  # type: ignore[arg-type]
        )


@dataclass
class Regions:
    """A calibration profile: resolution + per-side field boxes + the trigger anchor.

    The VS screen shows two players, and (in ranked) the opponent can be on either
    side, so we calibrate both ``left`` and ``right`` and pick the opponent at OCR time
    by elimination (see ``ocr.pick_opponent``). ``right`` is optional for single-side
    calibration. The legacy flat ``{"regions": {...}}`` format loads as ``left`` only.
    """

    resolution: tuple[int, int]
    left: SideRegions
    right: SideRegions | None = None
    rating_kind_hint: str | None = None  # 'MR' | 'LP' | None — fallback if label unreadable
    anchor: AnchorSpec | None = None

    @property
    def sides(self) -> list[tuple[str, SideRegions]]:
        out = [("left", self.left)]
        if self.right:
            out.append(("right", self.right))
        return out

    # ---- (de)serialization ----
    def to_dict(self) -> dict:
        d: dict = {
            "resolution": list(self.resolution),
            "sides": {"left": self.left.to_dict()},
            "rating_kind_hint": self.rating_kind_hint,
        }
        if self.right:
            d["sides"]["right"] = self.right.to_dict()
        if self.anchor:
            d["anchor"] = {
                "template": self.anchor.template,
                "roi": list(self.anchor.roi) if self.anchor.roi else None,
                "threshold": self.anchor.threshold,
            }
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Regions":
        anchor = None
        if d.get("anchor"):
            a = d["anchor"]
            roi = tuple(a["roi"]) if a.get("roi") else None
            anchor = AnchorSpec(template=a["template"], roi=roi, threshold=a.get("threshold", 0.80))
        if "sides" in d:
            sides = d["sides"]
            left = SideRegions.from_dict(sides["left"])
            right = SideRegions.from_dict(sides["right"]) if sides.get("right") else None
        else:  # legacy single-side format
            left = SideRegions.from_dict(d["regions"])
            right = None
        return cls(
            resolution=tuple(d["resolution"]),  # type: ignore[arg-type]
            left=left,
            right=right,
            rating_kind_hint=d.get("rating_kind_hint"),
            anchor=anchor,
        )

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_dict(), indent=2), encoding="utf-8")
        log.info("saved calibration -> %s", path)

    @classmethod
    def load(cls, path: Path) -> "Regions":
        return cls.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))


# --------------------------------------------------------------------------- resolution scaling

_ASPECT_16_9 = 16 / 9


def is_16_9(width: int, height: int, tol: float = 0.02) -> bool:
    """True if (width, height) is ~16:9 (SF6's native UI aspect). 1366x768 etc. pass."""
    return height > 0 and abs(width / height - _ASPECT_16_9) <= tol


def regions_from_reference(ref: dict, width: int, height: int) -> Regions:
    """Scale a NORMALIZED reference (fractions of screen w/h) to absolute-pixel Regions.

    SF6's 16:9 UI scales proportionally with resolution, so a single normalized reference
    derives correct boxes for any 16:9 capture. The derived Regions carry no anchor (the
    live-trigger template is resolution-specific; calibrate to add one).
    """
    def scale(box: list[float]) -> Box:
        x, y, w, h = box
        return (round(x * width), round(y * height), round(w * width), round(h * height))

    def side(key: str) -> SideRegions | None:
        s = ref.get("sides", {}).get(key)
        if not s:
            return None
        return SideRegions(
            name=scale(s["name"]),
            rating=scale(s["rating"]),
            character=scale(s["character"]) if s.get("character") else None,
        )

    left = side("left")
    if left is None:
        raise ValueError("reference has no 'left' side")
    return Regions(
        resolution=(width, height),
        left=left,
        right=side("right"),
        rating_kind_hint=ref.get("rating_kind_hint"),
        anchor=None,
    )


def load_reference(path: Path) -> dict | None:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def resolve_regions(settings, width: int, height: int) -> tuple[Regions | None, str]:
    """Get reading-area Regions for an actual capture resolution.

    Order: (1) an exact per-resolution calibration/preset file (``WxH.json`` — also the
    only thing that carries an anchor), else (2) derive from the normalized reference if
    the resolution is ~16:9. Returns ``(regions, source)``; ``regions`` is None when
    nothing applies (e.g. a non-16:9 monitor with no calibration).
    """
    profile = f"{width}x{height}"
    path = settings.find_calibration(profile)
    if path is not None:
        return Regions.load(path), f"calibration:{path.name}"
    ref_path = settings.find_reference()
    if ref_path is not None:
        ref = load_reference(ref_path)
        if ref is not None:
            if is_16_9(width, height):
                return regions_from_reference(ref, width, height), "derived-from-reference"
            return None, f"{profile} is not 16:9 — run `sf6-scout calibrate` for this monitor"
    return None, f"no reference/calibration for {profile}"


# --------------------------------------------------------------------------- anchor matcher


class AnchorMatcher:
    """Template-matches the loading-screen anchor over frames to fire the trigger."""

    def __init__(self, template_path: Path, roi: Box | None = None, threshold: float = 0.80):
        tmpl = imread_unicode(template_path, 0)  # 0 = grayscale
        if tmpl is None:
            raise FileNotFoundError(f"anchor template not found / unreadable: {template_path}")
        self._tmpl = tmpl
        self._roi = roi
        self.threshold = threshold

    @classmethod
    def from_regions(cls, regions: Regions, calibration_dir: Path) -> "AnchorMatcher | None":
        if not regions.anchor:
            return None
        return cls(
            calibration_dir / regions.anchor.template,
            roi=regions.anchor.roi,
            threshold=regions.anchor.threshold,
        )

    def score(self, frame: np.ndarray) -> float:
        import cv2

        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY) if frame.ndim == 3 else frame
        if self._roi:
            gray = crop(gray, self._roi)
        if gray.shape[0] < self._tmpl.shape[0] or gray.shape[1] < self._tmpl.shape[1]:
            return 0.0
        res = cv2.matchTemplate(gray, self._tmpl, cv2.TM_CCOEFF_NORMED)
        return float(cv2.minMaxLoc(res)[1])  # max_val

    def matches(self, frame: np.ndarray) -> bool:
        return self.score(frame) >= self.threshold
