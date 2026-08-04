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
    """The loading-screen trigger: template(s) to look for, where, and how surely.

    ``templates`` holds any *additional* templates, matched any-of alongside ``template``
    — one per UI language, since the label the trigger keys on is localised. Anything
    that matches means the VS screen is up, so shipping several costs a little CPU and
    buys every locale.

    ``require_both_sides`` demands a hit in *each* half of ``roi`` rather than anywhere in
    it. The VS banner is symmetric — one points counter per player, near either screen
    edge — so a real loading screen scores in both halves and a lone label somewhere in
    the band does not. See :meth:`AnchorMatcher.side_scores` for why that is the only
    thing that separates a VS screen from the training room.

    ``source_height`` is the height of the frame the templates were cut from, which lets
    the matcher rescale them for a capture of any resolution instead of needing one set
    per screen size.
    """

    template: str           # filename, resolved against the calibration dir then presets
    roi: Box | None = None  # restrict the search to this region for speed/robustness
    threshold: float = 0.80
    templates: tuple[str, ...] = ()
    source_height: int | None = None
    require_both_sides: bool = False

    @property
    def all_templates(self) -> tuple[str, ...]:
        return (self.template, *self.templates) if self.template else tuple(self.templates)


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
            if self.anchor.templates:
                d["anchor"]["templates"] = list(self.anchor.templates)
            if self.anchor.source_height:
                d["anchor"]["source_height"] = self.anchor.source_height
            if self.anchor.require_both_sides:
                d["anchor"]["require_both_sides"] = True
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Regions":
        anchor = None
        if d.get("anchor"):
            a = d["anchor"]
            roi = tuple(a["roi"]) if a.get("roi") else None
            anchor = AnchorSpec(template=a["template"], roi=roi,
                                threshold=a.get("threshold", 0.80),
                                templates=tuple(a.get("templates") or ()),
                                source_height=a.get("source_height"),
                                require_both_sides=bool(a.get("require_both_sides")))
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
    derives correct boxes for any 16:9 capture — and, since the reference now carries an
    anchor too, a trigger with it. That is what lets a new user scout without calibrating
    anything: the boxes come from the fractions, the trigger from the packaged templates,
    and the resolution from the frame itself.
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
    anchor = None
    spec = ref.get("anchor") or {}
    names = list(spec.get("templates") or ())
    if names:
        anchor = AnchorSpec(
            template=names[0],
            templates=tuple(names[1:]),
            roi=scale(spec["roi"]) if spec.get("roi") else None,
            threshold=spec.get("threshold", 0.80),
            source_height=spec.get("source_height"),
            require_both_sides=bool(spec.get("require_both_sides")),
        )
    return Regions(
        resolution=(width, height),
        left=left,
        right=side("right"),
        rating_kind_hint=ref.get("rating_kind_hint"),
        anchor=anchor,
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


# Matching runs at half resolution *when there is detail to spare*: measured 36ms -> 10ms
# per 4K frame (29% -> 8% of a core at 8fps) while the VS/non-VS margin only narrows from
# +0.40 to +0.27. The trigger's whole justification is being far cheaper than OCR.
# But the label is physically small on a small screen — at 720p it is ~14px tall — and
# halving that leaves 7px, which discriminates nothing (measured: margin collapsed to
# +0.039 and a menu frame fired). So the halving is dropped once the scaled template
# would fall under _MIN_TMPL_PX, trading the saving for a usable margin.
_MATCH_HALF = 0.5
_MIN_TMPL_PX = 18
# The same label is drawn at different sizes by rank — the sub-Master line carries one
# number where Master carries two, so it is set larger. Without this ladder a template
# cut from one rank scores ~0.45 on another; with it, every rank clears 0.79.
_SIZE_LADDER = (0.8, 0.9, 1.0, 1.1, 1.25)


def find_anchor_file(name: str, calibration_dir: Path) -> Path | None:
    """A user's own anchor wins; otherwise fall back to the packaged ones."""
    for base in (Path(calibration_dir), Path(__file__).parent / "presets"):
        candidate = base / name
        if candidate.exists():
            return candidate
    return None


class AnchorMatcher:
    """Template-matches the loading-screen anchor over frames to fire the trigger.

    Several templates are matched *any-of* (one per UI language), each at a small ladder
    of sizes around the one implied by ``source_height`` vs the capture's own height. That
    is what makes a single shipped set work for any resolution and any rank, instead of
    requiring every user to cut their own.
    """

    def __init__(self, template_paths, roi: Box | None = None, threshold: float = 0.80,
                 *, source_height: int | None = None, frame_height: int | None = None,
                 require_both_sides: bool = False):
        import cv2

        if isinstance(template_paths, (str, Path)):
            template_paths = [template_paths]
        raw = []
        for path in template_paths:
            tmpl = imread_unicode(path, 0)  # 0 = grayscale
            if tmpl is None:
                raise FileNotFoundError(f"anchor template not found / unreadable: {path}")
            raw.append(tmpl)
        if not raw:
            raise ValueError("no usable anchor templates")

        base = (frame_height / source_height) if source_height and frame_height else 1.0
        nominal = min(t.shape[0] for t in raw) * base
        self._match_scale = _MATCH_HALF if nominal * _MATCH_HALF >= _MIN_TMPL_PX else 1.0
        self._tmpls: list[np.ndarray] = []
        for tmpl in raw:
            for step in _SIZE_LADDER:
                factor = base * step * self._match_scale
                scaled = cv2.resize(tmpl, None, fx=factor, fy=factor,
                                    interpolation=cv2.INTER_AREA)
                if scaled.shape[0] >= 6 and scaled.shape[1] >= 6:
                    self._tmpls.append(scaled)
        if not self._tmpls:
            raise ValueError("anchor templates scaled away to nothing")
        self._roi = roi
        self.threshold = threshold
        self.require_both_sides = require_both_sides

    @classmethod
    def from_regions(cls, regions: Regions, calibration_dir: Path) -> "AnchorMatcher | None":
        spec = regions.anchor
        if not spec:
            return None
        paths = [p for p in (find_anchor_file(n, calibration_dir) for n in spec.all_templates)
                 if p is not None]
        if not paths:
            raise FileNotFoundError(
                f"anchor template(s) not found: {', '.join(spec.all_templates)}")
        return cls(paths, roi=spec.roi, threshold=spec.threshold,
                   source_height=spec.source_height, frame_height=regions.resolution[1],
                   require_both_sides=spec.require_both_sides)

    def _band(self, frame: np.ndarray) -> np.ndarray | None:
        """The grayscale search band at match scale; None when there is nothing to search."""
        import cv2

        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY) if frame.ndim == 3 else frame
        if self._roi:
            gray = crop(gray, self._roi)
        if gray.size == 0:
            return None
        if self._match_scale != 1.0:
            gray = cv2.resize(gray, None, fx=self._match_scale, fy=self._match_scale,
                              interpolation=cv2.INTER_AREA)
        return gray

    def side_scores(self, frame: np.ndarray) -> tuple[float, float]:
        """Best match in the left half of the band, and in the right half.

        The VS banner is **symmetric**: each player's line carries its own points counter,
        one near either screen edge. Nothing else on screen is arranged that way, and that
        is the only property that survives contact with the training room.

        A single label matched anywhere in the band barely distinguishes the two, because
        the template is a picture of CJK glyphs and the training UI is full of CJK text —
        the pause menu draws a line of help text ("设置1P的生命槽恢复。…") straight through
        the band and the template finds a 0.73 match inside that glyph run. Measured live
        2026-08-04 over 25 frames (15 real VS; 10 non-VS — pause menu, two other menu tabs,
        matchmaking-while-training) the best-anywhere score runs 0.768-0.899 on VS against
        0.687-0.742 on non-VS. That IS separable, at 0.755 — but by **+0.026**, a margin
        thin enough that it is really just the sample's own gap, and the shipped 0.66 sat
        well inside the false range.

        Scored per half the same frames separate by **+0.123**, 4.7x wider: weaker half
        0.659-0.881 on VS against 0.439-0.535 on non-VS. The width is the lesser reason to
        prefer it. The real one is that it follows from what the screen *is* rather than
        from where one session's numbers happened to fall — every non-VS frame scores high
        on the left and low on the right, the signature of one accidental match where a VS
        banner has two real labels. It silences screens it was never fitted to: a training
        menu tab captured afterwards, with keyboard prompts putting different text in the
        band, scored 0.741/0.481 and needed no retuning.
        """
        import cv2

        gray = self._band(frame)
        if gray is None:
            return 0.0, 0.0
        left = right = 0.0
        for tmpl in self._tmpls:
            if gray.shape[0] < tmpl.shape[0] or gray.shape[1] < tmpl.shape[1]:
                continue
            # One match pass over the whole band, then split the RESPONSE map — half the
            # work of matching each half separately, and no seam a label could fall into.
            res = cv2.matchTemplate(gray, tmpl, cv2.TM_CCOEFF_NORMED)
            mid = res.shape[1] // 2
            if mid:
                left = max(left, float(res[:, :mid].max()))
            right = max(right, float(res[:, mid:].max()))
        return left, right

    def score(self, frame: np.ndarray) -> float:
        """Best match anywhere in the band — what one label on its own scores."""
        return max(self.side_scores(frame))

    def matches(self, frame: np.ndarray) -> bool:
        """Fire the trigger? The strict test, when the profile asks for it."""
        if not self.require_both_sides:
            return self.score(frame) >= self.threshold
        return min(self.side_scores(frame)) >= self.threshold

    def still_showing(self, frame: np.ndarray) -> bool:
        """Is the screen that already fired still up? Deliberately the LOOSE test.

        Strict on the way in, loose on the way out. Firing is a decision to spend ~20s of
        OCR and a search query, so it has to be sure; deciding the screen has *gone* only
        ends a sampling run early, and one occluded counter mid-animation is no reason to
        stop collecting frames for a detection that has already been confirmed.
        """
        return self.score(frame) >= self.threshold
