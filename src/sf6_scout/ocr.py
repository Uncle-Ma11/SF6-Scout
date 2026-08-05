"""Local OCR pipeline: crop -> grayscale -> upscale -> contrast/threshold -> OCR -> postprocess.

Engines (PaddleOCR primary, EasyOCR alt, Tesseract baseline) are selected by config and
imported lazily — importing this module never forces an engine install. The names region
is read for text; the rating region is read numerically and tagged MR vs LP.

This is the module the M1 feasibility gate exercises (``sf6-scout ocr-test``).
"""

from __future__ import annotations

import difflib
import re
import threading
from dataclasses import dataclass, field
from typing import Protocol

import numpy as np

from .log import get_logger

log = get_logger("ocr")

# Common OCR digit confusions, applied only when a field is known-numeric (the rating).
_DIGIT_FIXUPS = str.maketrans({"O": "0", "o": "0", "l": "1", "I": "1", "|": "1",
                               "S": "5", "B": "8", "Z": "2", "g": "9"})

# Rating-label tokens. The Chinese UI shows "M评分" (Master Rating) rather than "MR", and
# "积分" (points) is an *accumulated-points* counter that sits next to the rating — it is
# NOT the rating and its 6-digit value must not be mistaken for one.
_MR_TOKENS = ("MR", "评分", "MASTER")
_LP_TOKENS = ("LP", "LEAGUE")
# Bare 积, not 积分: the rating box is narrow enough to clip the label's second glyph, and
# a cut "16675积" has to be recognised as the points counter it is (see the Master-only
# gate at the end of parse_rating). Nothing on a Master plate carries 积 but the counter.
_POINTS_TOKENS = ("积", "POINT", "PTS")
# Above this, a number is the 积分 points counter (≫ any real MR ~1000-3000 or LP ≤ ~30000).
_RATING_MAX = 50_000


@dataclass
class OcrResult:
    name: str | None = None
    rating: int | None = None
    rating_kind: str | None = None        # 'MR' | 'LP' | None
    character: str | None = None
    name_confidence: float = 0.0
    rating_confidence: float = 0.0
    reads: dict = field(default_factory=dict)  # raw per-region reads, for debugging/ocr-test

    @property
    def confidence(self) -> float:
        """Overall confidence keyed on the name (the search key)."""
        return self.name_confidence

    def is_weak(self, min_conf: float) -> bool:
        """Weak if we have no usable name, or the name read is below threshold."""
        return not self.name or self.name_confidence < min_conf


# --------------------------------------------------------------------------- engines


class OcrEngine(Protocol):
    def recognize(self, image: np.ndarray) -> list[tuple]:
        """Return one tuple per detected fragment of the (preprocessed) image.

        ``(text, confidence in 0..1)``, extended to ``(text, confidence, x0, x1)`` with
        the fragment's horizontal extent when the engine reports box geometry — which
        is how :func:`read_name` tells a name apart from background artwork sharing its
        crop. Consumers must tolerate the short form: geometry is best-effort.
        """
        ...


def _fragment(text: str, conf: float, poly) -> tuple:
    """A read, carrying its x-extent when the engine gave us one."""
    if poly is None:
        return (text, conf)
    try:
        xs = [float(p[0]) for p in poly]
    except (TypeError, IndexError, ValueError):
        return (text, conf)
    return (text, conf, min(xs), max(xs)) if xs else (text, conf)


class _PaddleEngine:
    """Adapter for PaddleOCR, robust across the 3.x and 2.x APIs.

    3.x: ``predict()`` returns ``[OCRResult]`` (dict-like) with parallel ``rec_texts`` /
    ``rec_scores`` lists; the old ``show_log`` / ``use_angle_cls`` kwargs are gone and
    doc-orientation/unwarping pre-models (irrelevant for tight game-text crops) default on.
    2.x: ``ocr(img, cls=True)`` returns ``[[ [box, (text, score)], ... ]]``.
    """

    def __init__(self, lang: str):
        import os

        # paddlepaddle 3.3.x's new PIR executor crashes on the oneDNN/MKLDNN path on some
        # CPUs (NotImplementedError: ConvertPirAttribute2RuntimeAttribute). Default MKLDNN
        # off so inference runs; the slowdown is negligible for our few small crops.
        # Override with PADDLE_PDX_ENABLE_MKLDNN_BYDEFAULT=True if your build handles it.
        os.environ.setdefault("PADDLE_PDX_ENABLE_MKLDNN_BYDEFAULT", "False")
        from paddleocr import PaddleOCR  # lazy

        try:  # 3.x signature
            self._ocr = PaddleOCR(
                lang=lang,
                use_doc_orientation_classify=False,
                use_doc_unwarping=False,
                use_textline_orientation=True,
            )
        except (TypeError, ValueError):  # 2.x signature
            self._ocr = PaddleOCR(use_angle_cls=True, lang=lang, show_log=False)

    def recognize(self, image: np.ndarray) -> list[tuple[str, float]]:
        import cv2

        # PaddleOCR expects a 3-channel image; our preprocess may hand it 2-D grayscale.
        if image is not None and getattr(image, "ndim", 3) == 2:
            image = cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)
        if hasattr(self._ocr, "predict"):  # 3.x — note: .ocr() forwards `cls` to predict()
            return _parse_paddle(self._ocr.predict(image))
        try:  # 2.x
            raw = self._ocr.ocr(image, cls=True)
        except TypeError:
            raw = self._ocr.ocr(image)
        return _parse_paddle(raw)


def _parse_paddle(raw) -> list[tuple]:
    """Flatten PaddleOCR 3.x or 2.x output into [(text, score, x0, x1), ...]."""
    out: list[tuple] = []
    if not raw:
        return out
    for item in raw:
        # 3.x: OCRResult (dict subclass) with parallel rec_texts / rec_scores, and the
        # matching quads in rec_polys (dt_polys before recognition-time filtering).
        data = item if isinstance(item, dict) else getattr(item, "res", None)
        if isinstance(data, dict) and "rec_texts" in data:
            texts = data.get("rec_texts") or []
            scores = data.get("rec_scores") or []
            polys = data.get("rec_polys")
            if polys is None:
                polys = data.get("dt_polys")
            for i, t in enumerate(texts):
                score = float(scores[i]) if i < len(scores) else 0.0
                poly = polys[i] if polys is not None and i < len(polys) else None
                out.append(_fragment(str(t), score, poly))
            continue
        # 2.x: item is the per-image list of [box, (text, score)] lines.
        lines = item if isinstance(item, list) else [item]
        for line in lines or []:
            try:
                text, score = line[1]
                out.append(_fragment(str(text), float(score), line[0]))
            except (TypeError, IndexError, ValueError):
                continue
    return out


class _EasyOcrEngine:
    def __init__(self, lang: str):
        import easyocr  # lazy

        self._reader = easyocr.Reader([lang], gpu=False, verbose=False)

    def recognize(self, image: np.ndarray) -> list[tuple]:
        out: list[tuple] = []
        for box, text, conf in self._reader.readtext(image):
            out.append(_fragment(str(text), float(conf), box))
        return out


class _TesseractEngine:
    def __init__(self, lang: str):
        import pytesseract  # lazy

        self._pt = pytesseract
        self._lang = "eng" if lang == "en" else lang

    def recognize(self, image: np.ndarray) -> list[tuple]:
        from pytesseract import Output

        data = self._pt.image_to_data(image, lang=self._lang, output_type=Output.DICT)
        out: list[tuple] = []
        for text, conf, left, width in zip(data["text"], data["conf"], data["left"],
                                           data["width"], strict=False):
            text = text.strip()
            if not text:
                continue
            try:
                c = float(conf)
            except (TypeError, ValueError):
                c = -1.0
            out.append((text, max(0.0, c) / 100.0, float(left), float(left) + float(width)))
        return out


_ENGINE_CACHE: dict[tuple[str, str], OcrEngine] = {}


def make_engine(engine: str, lang: str = "ch") -> OcrEngine:
    """Build (and cache) an OCR engine. Engines are expensive to construct (model load)."""
    key = (engine, lang)
    if key in _ENGINE_CACHE:
        return _ENGINE_CACHE[key]
    log.info("loading OCR engine: %s (lang=%s)", engine, lang)
    if engine == "paddle":
        eng: OcrEngine = _PaddleEngine(lang)
    elif engine == "easyocr":
        eng = _EasyOcrEngine(lang)
    elif engine == "tesseract":
        eng = _TesseractEngine(lang)
    else:  # pragma: no cover - guarded by config Literal
        raise ValueError(f"unknown OCR engine: {engine!r}")
    _ENGINE_CACHE[key] = eng
    return eng


def _max_conf(reads: list[tuple]) -> float:
    return max((r[1] for r in reads), default=0.0)


class _MultiLangEngine:
    """Primary OCR model with confidence-gated fallback to other-language models.

    The primary (e.g. PP-OCR 'ch', which reads Latin + CJK) handles almost every name;
    only when its best read is below ``threshold`` are the fallback models tried (one per
    extra script — Korean, Cyrillic, …), and the highest-confidence result wins. Fallback
    models load lazily (their thunks aren't called until needed), so the common path stays
    single-model. Anything still unread is covered by the battle-log poller.
    """

    def __init__(self, primary: OcrEngine, fallbacks, threshold: float = 0.55):
        self._primary = primary
        self._fallbacks = list(fallbacks)  # list of () -> OcrEngine (lazy)
        self._threshold = threshold

    def recognize(self, image: np.ndarray) -> list[tuple[str, float]]:
        best = self._primary.recognize(image)
        best_c = _max_conf(best)
        if best_c >= self._threshold:
            return best
        for make in self._fallbacks:
            try:
                alt = make().recognize(image)
            except Exception as e:  # noqa: BLE001 - a missing model shouldn't kill OCR
                log.warning("fallback OCR model failed: %s", e)
                continue
            c = _max_conf(alt)
            if c > best_c:
                best, best_c = alt, c
                if best_c >= self._threshold:
                    break
        return best


def build_engine(
    engine: str, lang: str, fallback_langs=(), threshold: float = 0.55
) -> OcrEngine:
    """Primary engine, optionally wrapped with confidence-gated multilingual fallback."""
    primary = make_engine(engine, lang)
    extras = [lg for lg in fallback_langs if lg and lg != lang]
    if not extras:
        return primary
    thunks = [(lambda lg=lg: make_engine(engine, lg)) for lg in extras]
    return _MultiLangEngine(primary, thunks, threshold)


# Loading the models is the single longest step of starting a scout — measured
# 2026-07-31 on PP-OCRv6 medium: ~6.6s warm, ~26s cold, against 0.35s for the camera and
# its first frame. It used to be paid on *every* Start, so a Stop/Start cost it again.
# The engine holds ~700MB, so the cache is a single slot: a different configuration
# replaces the old engine rather than accumulating another 700MB beside it.
_engine_lock = threading.Lock()
_engine_cached: tuple[tuple, OcrEngine] | None = None


def engine_for(
    engine: str, lang: str, fallback_langs=(), threshold: float = 0.55
) -> OcrEngine:
    """:func:`build_engine`, reusing the last one built if the configuration matches.

    Keyed on every input, so changing the engine/language/fallbacks/threshold in SETTINGS
    really does take effect — a cache that ignored them would silently pin the old models,
    which is the same stale-copy bug class as a Fighter name that never refreshes.

    A build that raises is *not* cached: the next caller retries and gets the real error
    rather than inheriting a silent no-OCR run from whoever asked first.
    """
    global _engine_cached
    key = (engine, lang, tuple(fallback_langs), threshold)
    # Held across the build so two callers can never load two 700MB copies of the same
    # models; the second waits, then shares the first one's engine.
    with _engine_lock:
        if _engine_cached is not None and _engine_cached[0] == key:
            return _engine_cached[1]
        _engine_cached = None  # drop the old engine BEFORE building its replacement
        built = build_engine(engine, lang, fallback_langs, threshold)
        _engine_cached = (key, built)
        return built


# --------------------------------------------------------------------------- preprocessing


def preprocess(crop: np.ndarray, *, upscale: float = 2.5, binarize: bool = False) -> np.ndarray:
    """grayscale -> upscale -> CLAHE contrast -> (optional Otsu threshold) -> denoise."""
    import cv2  # lazy

    if crop is None or crop.size == 0:
        return crop
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY) if crop.ndim == 3 else crop
    if upscale and upscale > 1.0:
        gray = cv2.resize(gray, None, fx=upscale, fy=upscale, interpolation=cv2.INTER_CUBIC)
    clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
    gray = clahe.apply(gray)
    if binarize:
        gray = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)[1]
        gray = cv2.medianBlur(gray, 3)
    else:
        gray = cv2.bilateralFilter(gray, 5, 50, 50)
    return gray


def legibility(crop: np.ndarray | None) -> float:
    """How much glyph *edge* a plate crop still carries — its stroke energy.

    The name region is opaque — white text with a dark outline drawn straight onto the
    character render — and reads fine over the brightest art in the game, so a bright
    costume behind it is not what breaks a read. What empties a crop is a bright effect
    lasting a few hundred milliseconds at the start of the VS moment, which lands exactly
    when the anchor fires: a capture-timing collision, not a property of the plate, the
    costume or the stage. Measured live 2026-08-02: a caught crop scores 3-9 where a clean
    one scores 28-51, a 5-10x separation. Nothing else in the pipeline can see this —
    recogniser confidence is blind to it (the wrecked ``Conscript``, missing its whole
    first word, came back at conf 1.00) and so is the trigger, which matches a corner of
    the screen nowhere near the plates. One blur and a mean, cheap enough to run on every
    crop of every frame.
    """
    import cv2  # lazy

    if crop is None or crop.size == 0:
        return 0.0
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY) if crop.ndim == 3 else crop
    gray = gray.astype(np.float32)
    return float(np.abs(gray - cv2.GaussianBlur(gray, (0, 0), 9)).mean())


# --------------------------------------------------------------------------- field readers


def _best(reads: list[tuple]) -> tuple[str, float]:
    if not reads:
        return "", 0.0
    frag = max(reads, key=lambda r: r[1])
    return frag[0].strip(), frag[1]


# The VS-screen name box has to be wide enough for the longest Fighter ID, which means
# it also contains character art. That art OCRs *confidently* ("HECOKF" at 0.96, "98" at
# 0.99 — 2026-07-30 frames), so confidence alone cannot filter it; position can. The name
# is a single run anchored at the box's left edge, and scenery sits well clear of it.
_NAME_GAP_RATIO = 0.75    # of line height — a word space is far tighter than this
_NAME_MIN_FRAGMENT_CONF = 0.50


def _name_run(reads: list[tuple], line_height: float) -> list[tuple]:
    """Keep the left-anchored run of fragments, dropping background artwork.

    Walks left to right from the leftmost fragment and stops at the first horizontal
    gap wider than ``_NAME_GAP_RATIO`` of the line height. Faint specks that overlap
    the name's own box (a stray "E" at 0.35) survive that walk, so trailing fragments
    also have to clear a confidence floor; the leftmost fragment is always kept, so a
    genuinely damaged name is never filtered away to nothing. Engines that report no
    geometry fall back to joining everything, as before.
    """
    if not reads or any(len(r) < 4 for r in reads):
        return reads
    ordered = sorted(reads, key=lambda r: r[2])
    max_gap = line_height * _NAME_GAP_RATIO
    run = [ordered[0]]
    right = ordered[0][3]
    for frag in ordered[1:]:
        if frag[2] - right > max_gap:
            break
        if frag[1] >= _NAME_MIN_FRAGMENT_CONF:
            run.append(frag)
            right = max(right, frag[3])
    return run


# --------------------------------------------------------------------------- space repair
# The recogniser decides for itself whether to emit a space, and sometimes drops every
# one: live 2026-07-31 it read "s a f  s带我去た" as "safs带我去た" (a single fragment at
# conf 0.99) while keeping the space in "Eternal Ingrid" on the same frame. The gaps are
# still in the pixels, so they can be measured back out — but only with the neighbouring
# characters' script in hand, because a Latin pair holding ONE space is exactly as wide
# as a CJK pair holding NONE (~13px at 4K): CJK glyphs are drawn in fixed-width em boxes
# and always carry a side bearing. A single threshold would either miss the Latin spaces
# or invent one between every CJK character.
#
# Fractions of the crop height, so they scale with resolution. Measured on the 4K VS
# screen (84px crop): a space widens a gap by ~9px; Latin glyphs sit 1-8px apart with no
# space and 13-17px with one — a band, not a ratio, because the base varies with the
# glyph pair (a narrow "l" bears wider than a round "s") — and CJK glyphs sit 13-16px
# apart with none.
_SPACE_STEP = 9 / 84
_SPACE_MIN_LATIN = 10 / 84
_SPACE_MIN_CJK = 20 / 84

# One cluster holding TWO glyphs is the failure a count guard cannot see. Live 2026-08-03,
# "EGO_D3ATH" was read correctly by the recogniser and then corrupted to "EGO_D  3ATH":
# the underscore lights 3 pixel rows against a 5-row bar so it left no cluster at all, and
# on that frame "E" and "O" each split in two while "A"+"T" merged — two errors against
# two, so the totals matched at 9 and every character was charged to the wrong ink. The
# 27px hole the underscore left was billed to the "D|3" pair, and all five search queries
# then carried the injected spaces (0 candidates; the poller healed it 2m34s later).
#
# A merged pair runs ~2x a single glyph, so this is really "no cluster holds two". Measured
# max/median: 1.02-1.81 across correctly-aligned live reads, 1.38 on the Latin+CJK mix of
# "s a f  s带我去た" (the case this whole pass exists for), 2.57 on the frame that corrupted.
# No *minimum* is imposed: "i", "l" and "." legitimately run 0.30x the median, so a floor
# would reject well-aligned reads for containing thin letters.
_MAX_CLUSTER_RATIO = 2.0
_GLYPH_LEVEL = 190  # glyph bodies are near-white over the banner art
_CJK_RANGES = ((0x3040, 0x30FF), (0x3400, 0x4DBF), (0x4E00, 0x9FFF),
               (0xF900, 0xFAFF), (0xAC00, 0xD7AF))


def _is_cjk(ch: str) -> bool:
    return any(lo <= ord(ch) <= hi for lo, hi in _CJK_RANGES)


def _ink_clusters(gray: np.ndarray, x0: int, x1: int) -> list[tuple[int, int]]:
    """Column runs carrying glyph ink, within ``[x0, x1)`` of a grayscale crop."""
    strip = gray[:, max(0, x0):max(x0, x1)]
    if strip.size == 0:
        return []
    on_cols = (strip >= _GLYPH_LEVEL).sum(axis=0) >= max(2, int(0.06 * strip.shape[0]))
    out: list[tuple[int, int]] = []
    start: int | None = None
    for i, on in enumerate(on_cols):
        if on and start is None:
            start = i
        elif not on and start is not None:
            out.append((start + x0, i + x0))
            start = None
    if start is not None:
        out.append((start + x0, len(on_cols) + x0))
    return out


def _spaces_between(gap: float, left: str, right: str, height: float) -> int:
    """How many spaces a gap of ``gap`` px means, given who stands on either side."""
    floor_px = (_SPACE_MIN_CJK if _is_cjk(left) and _is_cjk(right)
                else _SPACE_MIN_LATIN) * height
    if gap < floor_px:
        return 0
    return int((gap - floor_px) // (_SPACE_STEP * height)) + 1


def _restore_spaces(text: str, crop: np.ndarray, reads: list[tuple], upscale: float) -> str:
    """Re-derive the spacing of ``text`` from the ink gaps in ``crop``.

    Returns ``text`` untouched unless every glyph is accounted for: the ink must resolve
    into exactly one cluster per character, which a dotted "i", a 川 or two touching
    glyphs will break. That guard is the whole safety story — it declines rather than
    guesses, so a read that is already right cannot be disturbed by a bad alignment.

    The count alone is not enough, though: a merge and a split cancel out, leaving the
    total right and the alignment wrong (see ``_MAX_CLUSTER_RATIO``). So the widths have
    to be plausible for single glyphs too.
    """
    import cv2  # lazy

    chars = text.replace(" ", "")
    if len(chars) < 2 or crop is None or crop.size == 0:
        return text
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY) if crop.ndim == 3 else crop
    h, w = gray.shape[:2]
    # Confine the scan to the text the fragment run kept, so banner art beyond it can
    # neither add clusters nor knock the guard out of alignment.
    extents = [r for r in reads if len(r) >= 4]
    if extents:
        x0 = max(0, int(min(r[2] for r in extents) / upscale) - 2)
        x1 = min(w, int(max(r[3] for r in extents) / upscale) + 2)
    else:
        x0, x1 = 0, w
    clusters = _ink_clusters(gray, x0, x1)
    if len(clusters) != len(chars):
        return text
    widths = [c[1] - c[0] for c in clusters]
    median = float(np.median(widths))
    if median <= 0 or max(widths) > _MAX_CLUSTER_RATIO * median:
        return text
    out = [chars[0]]
    for i in range(1, len(chars)):
        gap = clusters[i][0] - clusters[i - 1][1]
        out.append(" " * _spaces_between(gap, chars[i - 1], chars[i], h))
        out.append(chars[i])
    return "".join(out)


def read_name(crop: np.ndarray, engine: OcrEngine, *, upscale: float = 2.5) -> tuple[str, float]:
    """OCR a name region. Names can carry unusual glyphs — keep the raw highest-conf read."""
    img = preprocess(crop, upscale=upscale, binarize=False)
    reads = engine.recognize(img)
    if not reads:
        return "", 0.0
    # A name may OCR as multiple fragments; join the run in reading order, weight conf
    # by length. ``img`` is the upscaled crop, the same space the fragment boxes use.
    reads = _name_run(reads, img.shape[0])
    text = " ".join(r[0].strip() for r in reads if r[0].strip())
    text = re.sub(r"\s+", " ", text).strip()
    conf = sum(r[1] * max(1, len(r[0])) for r in reads) / sum(max(1, len(r[0])) for r in reads)
    # Spacing comes from the pixels, not the recogniser's opinion of them — but only when
    # the glyphs line up one-to-one with the ink (see _restore_spaces).
    return _restore_spaces(text, crop, reads, upscale), conf


def parse_rating(
    reads: list[tuple], kind_hint: str | None = None
) -> tuple[int | None, str | None, float]:
    """Parse numeric rating + MR/LP tag from a set of OCR reads.

    Robust to the Chinese UI ("M评分 1635   153497积分"): detects the kind from MR/LP/评分
    labels, and scores candidate numbers so the rating wins over the much larger 积分
    points counter — by penalising points-labelled / out-of-range values and nudging
    toward the typical MR band. Also recovers the MR when, at low resolution, the first
    points digit merges onto it ("M评分16132" -> 1613), since MR is always 4 digits — but
    only on a crop that actually carried an MR label, never on ``kind_hint`` alone.
    ``kind_hint`` says what the calibration *expects*; a sub-Master screen shows LP in the
    same box, and letting an expectation drive the recovery turns "16675" into a
    plausible-looking MR1667. Returns ``(value, kind, confidence)``.
    """
    kind: str | None = None
    # Did the crop actually carry an MR label anywhere, as opposed to the caller merely
    # expecting one? Computed over every read up front, because the label and the digits
    # can come back as separate fragments in either order.
    has_mr_label = any(
        any(tok in str(text).upper() for tok in _MR_TOKENS) for text, *_rest in reads)
    candidates: list[tuple[int, float, float]] = []  # (value, confidence, score)
    for text, conf, *_extent in reads:
        upper = text.upper()  # .upper() leaves CJK label chars (评分/积分) unchanged
        # Kind from labels — independent of the points counter, since a merged read
        # ("M评分1601 242725积分") carries both 评分 (MR) and 积分 (points).
        if any(tok in upper for tok in _MR_TOKENS):
            kind = kind or "MR"
        elif any(tok in upper for tok in _LP_TOKENS):
            kind = kind or "LP"
        # Split on whitespace so a single read like "M评分1601 242725积分" yields the
        # rating and the points as *separate* numbers (strip thousands separators within
        # each token, e.g. "12,345" -> 12345).
        for token in text.translate(_DIGIT_FIXUPS).split():
            digits = re.sub(r"[^\d]", "", token)
            if not digits:
                continue
            points_label = any(tok in token.upper() for tok in _POINTS_TOKENS)
            val = int(digits)
            # The 积分 points counter is a long (≥6-digit) and/or 积分-labelled number —
            # never the rating. Penalise per-token so a clean MR token isn't dragged down.
            is_points = points_label or len(digits) >= 6 or val > _RATING_MAX
            score = conf - (1.0 if is_points else 0.0)
            if 1000 <= val <= 3500:        # typical MR band — a gentle nudge, not a gate
                score += 0.25
            candidates.append((val, conf, score))
            # MR is always 4 digits; if points digits merged onto it ("16132"), recover the
            # MR as the leading 4 (but never from the labelled 积分 counter itself).
            if has_mr_label and len(digits) > 4 and not points_label:
                pref = int(digits[:4])
                candidates.append((pref, conf, conf + (0.25 if 1000 <= pref <= 3500 else 0.0)))
    if not candidates:
        return None, kind, 0.0
    best_value, best_conf, _ = max(candidates, key=lambda c: c[2])
    # MASTER ONLY, by the user's call 2026-08-02: reading accuracy and latency beat rank
    # coverage. An MR is always 4 digits, so a value that isn't cannot be one — it is a
    # sub-Master screen where the box holds LP instead, and the parser would otherwise
    # hand back that LP labelled "MR" (16675 -> a plausible-looking MR1667). A fabricated
    # MR is worse than no MR: it lands inside the resolver's +/-25 band and selects a
    # real, wrong player, silently. Unknown makes the resolver demand a unique name match
    # and, failing that, defer to the battle-log poller — which is the correct outcome.
    if (kind or kind_hint) == "MR" and not (1000 <= best_value <= 9999):
        return None, kind, 0.0
    return best_value, kind, best_conf


def read_rating(
    crop: np.ndarray, engine: OcrEngine, *, upscale: float = 3.0, kind_hint: str | None = None
) -> tuple[int | None, str | None, float]:
    """OCR a rating region. Deliberately NOT binarized.

    Otsu is a single global threshold, so it needs the crop to be bimodal — and the rating
    plate is a translucent panel over the character render, which it often is not. When the
    background is bright the threshold lands inside the *background gradient* instead of
    between text and plate, and the median blur then finishes off whatever thin strokes
    survived: the crop comes back as noise and the rating as ``None``. Scored across the 24
    rating crops of the 2026-08-02 session, binarizing was never better and twice worse —
    identical on 22, and on the other two it returned None where the plain path read the
    correct value (one of them was that session's third failed detection). The rating gate
    downstream is a 4-digit check, and multi-frame voting absorbs a digit slip, so the
    risk this step was insuring against is already covered twice over.
    """
    img = preprocess(crop, upscale=upscale, binarize=False)
    reads = engine.recognize(img)
    return parse_rating(reads, kind_hint=kind_hint)


def read_character(
    crop: np.ndarray, engine: OcrEngine, *, upscale: float = 2.5
) -> tuple[str, float]:
    """Secondary signal: OCR the character label if shown as text."""
    img = preprocess(crop, upscale=upscale, binarize=False)
    return _best(engine.recognize(img))


# --------------------------------------------------------------------------- single-frame


def recognize_regions(
    *,
    name_crop: np.ndarray | None,
    rating_crop: np.ndarray | None,
    character_crop: np.ndarray | None,
    engine: OcrEngine,
    upscale: float = 2.5,
    rating_kind_hint: str | None = None,
) -> OcrResult:
    """Read one frame's crops into an :class:`OcrResult`."""
    res = OcrResult()
    if name_crop is not None and name_crop.size:
        res.name, res.name_confidence = read_name(name_crop, engine, upscale=upscale)
        res.name = res.name or None
        res.reads["name"] = res.name
    if rating_crop is not None and rating_crop.size:
        res.rating, res.rating_kind, res.rating_confidence = read_rating(
            rating_crop, engine, kind_hint=rating_kind_hint
        )
        res.reads["rating"] = (res.rating, res.rating_kind)
    if res.rating_kind is None:
        res.rating_kind = rating_kind_hint
    if character_crop is not None and character_crop.size:
        ch, _conf = read_character(character_crop, engine, upscale=upscale)
        res.character = ch or None
        res.reads["character"] = res.character
    return res


# --------------------------------------------------------------------------- multi-frame


class OcrAggregator:
    """Accumulate reads across frames in the loading window; pick best-confidence per field.

    Name: highest single-frame confidence. Rating: value with the greatest summed
    confidence (a vote — robust to a single-frame digit slip). Character/kind: first
    non-null, preferring higher confidence.
    """

    def __init__(self) -> None:
        self._best_name: tuple[str, float] | None = None
        self._rating_votes: dict[int, float] = {}
        self._rating_kind: str | None = None
        self._best_char: tuple[str, float] | None = None
        self._frames = 0

    def add(self, result: OcrResult) -> None:
        self._frames += 1
        if result.name and (self._best_name is None or result.name_confidence > self._best_name[1]):
            self._best_name = (result.name, result.name_confidence)
        if result.rating is not None:
            self._rating_votes[result.rating] = (
                self._rating_votes.get(result.rating, 0.0) + max(result.rating_confidence, 0.01)
            )
        if result.rating_kind and self._rating_kind is None:
            self._rating_kind = result.rating_kind
        if result.character and (
            self._best_char is None or len(result.character) > len(self._best_char[0])
        ):
            self._best_char = (result.character, 0.0)

    @property
    def frames(self) -> int:
        return self._frames

    def best(self) -> OcrResult:
        res = OcrResult(reads={"frames": self._frames})
        if self._best_name:
            res.name, res.name_confidence = self._best_name
        if self._rating_votes:
            rating = max(self._rating_votes, key=lambda v: self._rating_votes[v])
            res.rating = rating
            total = sum(self._rating_votes.values())
            res.rating_confidence = self._rating_votes[rating] / total if total else 0.0
        res.rating_kind = self._rating_kind
        if self._best_char:
            res.character = self._best_char[0]
        return res


# --------------------------------------------------------------------------- opponent pick


def _name_similarity(a: str | None, b: str | None) -> float:
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a.lower().strip(), b.lower().strip()).ratio()


def _readable(res: OcrResult | None) -> bool:
    """Did this side yield anything at all? A name or a rating counts; nothing does not."""
    return bool(res is not None and (res.name or res.rating is not None))


# How similar a read has to be to your own Fighter name to be YOU rather than a stranger.
# Your own name comes back damaged like any other ('上手くなりたい' read as '上手くなりたし'
# and '上手 なりたい' on 2026-08-04, both ~0.86 similar), while a stranger's sits near 0.
_SELF_SIMILARITY = 0.6

# How far clear of the other side your side has to be before ONE read each has settled it.
# The two scores are normally nowhere near each other: across the 32 detections on file
# that identified a side, the gap runs 0.86 to 1.00 (median 1.00), because a stranger's
# name scores near 0 against yours. So this leaves ample room for a damaged read of your
# own name while still catching what it is for — two genuinely similar Fighter IDs, e.g.
# 'Daigo' against a 'Daigo2' across the screen, which sit 0.09 apart. It never fired on
# any of the 40 dumps.
_SELF_MARGIN = 0.25


def identify_self(names: dict[str, str | None], your_name: str | None) -> str | None:
    """Which side of the VS screen is the PLAYER, judged on one name per side.

    Returns the label, or ``None`` when these reads do not settle it — the caller is then
    expected to read more (a second crop per side) or to fall back to reading both sides in
    full and letting :func:`pick_opponent` decide on the deeper evidence.

    This is the same question :func:`pick_opponent` answers, asked earlier and on less: the
    point is to reach it after one cheap name read per side rather than after reading both
    plates in full, because everything read for the player's own side past this question is
    thrown away (see ``CaptureWorker._read_plates``). Two ways it declines to answer:

    * **Neither side looks like you** — the best score is under :data:`_SELF_SIMILARITY`.
      Usually a stale ``your_fighter_name``: rename in game and the configured name matches
      neither side (live 2026-07-31). Guessing from a name that fits nobody is worse than
      reading both sides.
    * **Both sides look like you** — the scores are within :data:`_SELF_MARGIN`. Similar
      Fighter IDs, or your own name damaged into the shape of your opponent's.

    ``your_name`` is passed in per call and deliberately never cached anywhere: it is live
    (rename in game, then SETTINGS -> Refresh) and ranked seats you on either side from one
    match to the next, so both halves of this question are re-asked every detection.
    """
    if not your_name:
        return None
    scored = sorted(((_name_similarity(name, your_name), label)
                     for label, name in names.items()), reverse=True)
    if not scored or scored[0][0] < _SELF_SIMILARITY:
        return None
    runner_up = scored[1][0] if len(scored) > 1 else 0.0
    return scored[0][1] if scored[0][0] - runner_up >= _SELF_MARGIN else None


def pick_opponent(
    sides: dict[str, OcrResult | None],
    *,
    your_name: str | None = None,
    your_side: str = "auto",
) -> tuple[str, OcrResult] | None:
    """Choose which OCR'd side of the VS screen is the opponent.

    ``sides`` maps a label ("left"/"right") to its :class:`OcrResult` (a value may be
    ``None``). Strategy, in order:

    1. If ``your_name`` is known, the opponent is the side whose name is *least* similar
       to yours (the more-similar side is you).
    2. Else if ``your_side`` is 'left'/'right' (which side **you** occupy), the opponent
       is the other side.
    3. Else (auto, no name): prefer the only side with a usable name; default to 'right'.

    Returns ``(label, OcrResult)`` for the opponent, or ``None`` if nothing was read.

    "Nothing was read" used to be unreachable, which is how a screen that yielded no text
    at all still produced a detection. The caller passes ``OcrAggregator.best()``, and that
    always returns an :class:`OcrResult` — an empty one when every frame came back blank —
    so the ``res is not None`` test below was never false and this returned a nameless,
    ratingless result as if it were an opponent. Live 2026-08-04 the app then recorded it
    under the OCR signature ``(NULL, NULL)``, which is also the signature of a
    poller-created row, and the next such detection served that unrelated player's stats
    back out of the cache as a "re-encounter". Emptiness is now measured on the read, not
    on the object.
    """
    items = [(label, res) for label, res in sides.items() if _readable(res)]
    if not items:
        return None
    if len(items) == 1:
        # The one side we could read may be *yours* — your name reads while the opponent's
        # is still animating in. Scouting yourself is worse than not scouting: it burns a
        # search on a known answer and puts your own card on screen. The poller covers it.
        if your_name and _name_similarity(items[0][1].name, your_name) >= _SELF_SIMILARITY:
            return None
        if your_side in ("left", "right") and items[0][0] == your_side:
            return None
        return items[0]

    if your_name:
        me_label = max(items, key=lambda kv: _name_similarity(kv[1].name, your_name))[0]
        for label, res in items:
            if label != me_label:
                return label, res

    if your_side in ("left", "right"):
        for label, res in items:
            if label != your_side:
                return label, res

    named = [(label, res) for label, res in items if res.name]
    if len(named) == 1:
        return named[0]
    by_label = dict(items)
    if "right" in by_label:
        return "right", by_label["right"]
    return items[0]
