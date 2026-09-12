"""Dependency-free unit tests for the scout's core logic.

Covers the tolerant JSON extractors, the OCR text postprocessing (digit fixups,
multi-frame voting), the SQLite cache, name+MR/LP disambiguation, the /play flattener,
the battle-log parser, and the rate limiter. None of this needs cv2 / Qt / Playwright /
an OCR engine, so it runs anywhere pydantic+numpy are installed.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

import pytest

from sf6_scout import extract as ex
from sf6_scout import fetcher, ocr, poller, resolver
from sf6_scout.capture import (
    Regions,
    SideRegions,
    imread_unicode,
    is_16_9,
    regions_from_reference,
    resolve_regions,
)
from sf6_scout.config import Settings
from sf6_scout.db import CONFIRMED, RESOLVED, UNRESOLVED, Database
from sf6_scout.ocr import (
    OcrAggregator,
    OcrResult,
    _MultiLangEngine,
    identify_self,
    pick_opponent,
)
from sf6_scout.ratelimit import RateLimiter


# --------------------------------------------------------------------------- extract
def test_extract_dig_and_first():
    obj = {"a": {"b": [{"c": 1}, {"c": 2}]}}
    assert ex.dig(obj, "a", "b", 1, "c") == 2
    assert ex.dig(obj, "a", "x", default="z") == "z"
    assert ex.first(obj, [("nope",), ("a", "b", 0, "c")]) == 1


def test_find_key_prefers_top_level():
    obj = {"win": 1200, "table": [{"win": 5}]}
    assert ex.find_key(obj, "wins", "win") == 1200


def test_find_array_of():
    obj = {"x": {"list": [{"character_name": "Ken", "win": 1}]}}
    arr = ex.find_array_of(obj, ["character_name", "win"])
    assert arr and arr[0]["character_name"] == "Ken"
    assert ex.find_array_of(obj, ["missing"]) is None


# --------------------------------------------------------------------------- ocr parsing
def test_parse_rating_digit_fixups_and_kind():
    # "MR l85O" -> 1850 (l->1, O->0), kind MR
    val, kind, conf = ocr.parse_rating([("MR l85O", 0.9)])
    assert val == 1850 and kind == "MR"
    val, kind, _ = ocr.parse_rating([("LP 12,345", 0.8)])
    assert val == 12345 and kind == "LP"


def test_ocr_aggregator_votes_rating_and_best_name():
    agg = OcrAggregator()
    agg.add(OcrResult(name="Daigo", rating=1850, rating_kind="MR",
                      name_confidence=0.7, rating_confidence=0.6))
    agg.add(OcrResult(name="Daigo", rating=1850, rating_kind="MR",
                      name_confidence=0.9, rating_confidence=0.6))
    agg.add(OcrResult(name="Daigo", rating=1859, rating_kind="MR",  # single slip
                      name_confidence=0.5, rating_confidence=0.4))
    best = agg.best()
    assert best.name == "Daigo"
    assert best.name_confidence == pytest.approx(0.9)
    assert best.rating == 1850  # vote beats the one-frame 1859 slip
    assert best.rating_kind == "MR"


def test_ocr_result_is_weak():
    assert OcrResult(name=None).is_weak(0.5)
    assert OcrResult(name="x", name_confidence=0.3).is_weak(0.5)
    assert not OcrResult(name="x", name_confidence=0.8).is_weak(0.5)


def test_name_run_keeps_left_anchored_run():
    # Extents are real 2026-07-30 reads, in the upscaled crop space the boxes use
    # (an 84px name row at 2.5x -> a 210px line height).
    run = ocr._name_run
    h = 210.0
    # Character art inside a widened name box reads *confidently* — only its distance
    # from the name gives it away.
    assert run([("SlimeEva", 1.0, 3, 521), ("HECOKF", 0.959, 756, 1100)], h) == \
        [("SlimeEva", 1.0, 3, 521)]
    # Artwork can also land to the right of a short name and be returned first.
    assert run([("98", 0.987, 1060, 1250), ("Kenyoustop", 1.0, 0, 689)], h) == \
        [("Kenyoustop", 1.0, 0, 689)]
    # A faint speck overlapping the name's own box survives the gap walk -> conf floor.
    assert run([("上手くなりたい", 0.991, 0, 745), ("E", 0.349, 724, 777)], h) == \
        [("上手くなりたい", 0.991, 0, 745)]
    # A name that OCRs as two adjacent fragments must stay whole.
    two = [("oil up no", 0.98, 0, 400), ("diddy", 0.97, 430, 620)]
    assert run(two, h) == two
    # The leftmost fragment is kept whatever its confidence — a damaged name still reads.
    assert run([("T0m0rr", 0.31, 0, 300)], h) == [("T0m0rr", 0.31, 0, 300)]
    # Engines that report no geometry keep the old join-everything behaviour.
    assert run([("Daigo", 0.9), ("noise", 0.8)], h) == [("Daigo", 0.9), ("noise", 0.8)]


def _synthetic_name_strip(widths_and_gaps, height=84):
    """A grayscale strip with bright blocks of the given widths, separated by the given
    gaps — i.e. a name whose glyph geometry we control exactly."""
    import numpy as np

    spans, x = [], 0
    for i, n in enumerate(widths_and_gaps):
        if i % 2 == 0:
            spans.append((x, x + n))
        x += n
    img = np.zeros((height, x + 10), dtype=np.uint8)
    for a, b in spans:
        img[:, a:b] = 255
    return img


def _clusters_to_strip(clusters, height=84):
    """Same idea, but the ink runs are given as absolute (start, end) pixel spans — which
    is how a real frame's clusters are measured, so a live geometry can be replayed."""
    import numpy as np

    img = np.zeros((height, max(b for _, b in clusters) + 10), dtype=np.uint8)
    for a, b in clusters:
        img[:, a:b] = 255
    return img


def test_restore_spaces_reads_the_gaps_back_out():
    """PaddleOCR drops spaces at its own discretion — live 2026-07-31 it returned
    's a f  s带我去た' as 'safs带我去た' (one fragment, conf 0.99) while keeping the space in
    'Eternal Ingrid' on the same frame. The gaps survive in the pixels, but only the
    script of the neighbours can read them: a Latin pair holding ONE space is as wide as
    a CJK pair holding none, because CJK glyphs carry a side bearing in their em box.
    """
    # The real measured geometry of that name at 4K: ink 17 gap 13 ink 22 gap 13 ink 17
    # gap 22 ink 17 gap 4 ink 39 gap 14 ink 40 gap 13 ink 40 gap 16 ink 36.
    strip = _synthetic_name_strip([17, 13, 22, 13, 17, 22, 17, 4, 39, 14, 40, 13, 40, 16, 36])
    assert ocr._restore_spaces("safs带我去た", strip, [], 1.0) == "s a f  s带我去た"
    #                                                              ^^ the 22px gap is two

    # Same widths, but the run is all CJK: those same 13-16px gaps are side bearings, not
    # spaces, and inserting any would be wrong.
    cjk = _synthetic_name_strip([39, 14, 40, 13, 40, 16, 36])
    assert ocr._restore_spaces("带我去た", cjk, [], 1.0) == "带我去た"


def test_restore_spaces_declines_when_the_glyphs_do_not_line_up():
    # The guard: one ink cluster per character, or the read is left exactly as it was.
    # A dotted 'i', a 川, or two touching glyphs all break the alignment, and guessing
    # through it would corrupt reads that are already correct.
    strip = _synthetic_name_strip([17, 13, 22, 13, 17])          # 3 clusters
    assert ocr._restore_spaces("abcd", strip, [], 1.0) == "abcd"  # 4 characters
    assert ocr._restore_spaces("ab", strip, [], 1.0) == "ab"
    # Degenerate inputs are returned untouched rather than raising.
    assert ocr._restore_spaces("x", strip, [], 1.0) == "x"
    assert ocr._restore_spaces("ab", None, [], 1.0) == "ab"


def test_restore_spaces_declines_when_a_cluster_holds_two_glyphs():
    """The count guard alone is not safe: a merge and a split cancel out, leaving the
    total right and every character charged to the wrong ink.

    Live 2026-08-03, 'EGO_D3ATH' was recognised correctly (conf 0.9995) and then rewritten
    to 'EGO_D  3ATH'. The underscore lights 3 pixel rows against a 5-row bar so it left no
    cluster at all; on that frame 'E' and 'O' each split in two while 'A'+'T' merged — 9
    clusters for 9 characters. The 27px hole the underscore left was then billed to the
    'D|3' pair, all five search queries carried the injected spaces, and the player went
    unresolved for 2m34s until the battle-log poller healed it.
    """
    # The reconstructed geometry of that frame, in the crop's own pixel space.
    ego = _clusters_to_strip(
        [(12, 20), (23, 33), (36, 66), (70, 82), (86, 103),      # E|E G O|O  (E and O split)
         (130, 160), (163, 186), (189, 248), (250, 278)])        # D 3 A+T H  (A and T merged)
    # 9 clusters, 9 characters — the count guard passes it. The widths do not: the merged
    # 'A'+'T' runs 59px against a 23px median (2.57x), which no single glyph does.
    assert ocr._restore_spaces("EGO_D3ATH", ego, [], 1.0) == "EGO_D3ATH"

    # ...while the read this whole pass exists for still goes through. Its Latin+CJK mix
    # is the widest *legitimate* spread on record and still only reaches 1.38x.
    safs = _synthetic_name_strip(
        [17, 13, 22, 13, 17, 22, 17, 4, 39, 14, 40, 13, 40, 16, 36])
    assert ocr._restore_spaces("safs带我去た", safs, [], 1.0) == "s a f  s带我去た"

    # No *minimum* width is imposed: 'i', 'l' and '.' legitimately run 0.30x the median,
    # and rejecting a read for containing a thin letter would gut the pass for nothing.
    thin = _clusters_to_strip([(10, 40), (44, 53), (57, 87)])     # 30, 9, 30 -> 0.30x median
    assert ocr._restore_spaces("olo", thin, [], 1.0) == "olo"


def test_spaces_between_is_script_aware():
    h = 84.0
    assert ocr._spaces_between(4, "s", "a", h) == 0     # normal Latin letter spacing
    assert ocr._spaces_between(13, "s", "a", h) == 1
    assert ocr._spaces_between(22, "f", "s", h) == 2
    # The collision that forces the rule: the same 13px between CJK glyphs is no space.
    assert ocr._spaces_between(13, "带", "我", h) == 0
    assert ocr._spaces_between(16, "去", "た", h) == 0
    assert ocr._spaces_between(24, "带", "我", h) == 1   # ...but a real one still reads
    # A latin/CJK hand-off uses the tighter Latin floor (measured 4px, no space).
    assert ocr._spaces_between(4, "s", "带", h) == 0
    # Thresholds are fractions of the crop height, so a 1080p crop behaves the same.
    assert ocr._spaces_between(6.5, "s", "a", 42.0) == 1


def test_parse_rating_reads_tuples_with_or_without_geometry():
    # parse_rating shares the engine output with read_name, so it must tolerate the
    # 4-tuples the paddle/easyocr/tesseract adapters now emit.
    val, kind, _ = ocr.parse_rating([("M评分1635", 0.92, 0.0, 300.0)])
    assert val == 1635 and kind == "MR"


def test_engine_for_reuses_one_engine_and_tracks_the_configuration(monkeypatch):
    """The models cost ~700MB and ~6.6s warm to load, so a Start must not rebuild them —
    but the cache has to notice an OCR setting changing, or SETTINGS silently does
    nothing, and it must hold only ONE engine rather than 700MB per configuration tried.
    """
    built: list[tuple] = []

    def fake_build(engine, lang, fallback_langs=(), threshold=0.55):
        built.append((engine, lang, tuple(fallback_langs), threshold))
        return f"engine-{len(built)}"

    monkeypatch.setattr(ocr, "build_engine", fake_build)
    monkeypatch.setattr(ocr, "_engine_cached", None)

    first = ocr.engine_for("paddle", "en")
    assert ocr.engine_for("paddle", "en") is first        # a second Start reuses it
    assert len(built) == 1
    # ...every input is part of the identity, so changing one really does rebuild.
    assert ocr.engine_for("paddle", "ch") != first
    assert ocr.engine_for("paddle", "en", (), 0.9) != first
    assert len(built) == 3
    # Single slot: the superseded engine is gone, not parked next to the new one.
    assert ocr.engine_for("paddle", "en") not in (first,)
    assert len(built) == 4


def test_engine_for_does_not_cache_a_failed_build(monkeypatch):
    # A failed build must not poison the cache into a silent no-OCR run: the next Start
    # retries and gets the real error to show.
    calls: list[int] = []

    def flaky_build(engine, lang, fallback_langs=(), threshold=0.55):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("paddleocr not installed")
        return "engine"

    monkeypatch.setattr(ocr, "build_engine", flaky_build)
    monkeypatch.setattr(ocr, "_engine_cached", None)

    with pytest.raises(RuntimeError):
        ocr.engine_for("paddle", "en")
    assert ocr.engine_for("paddle", "en") == "engine" and len(calls) == 2


def test_parse_rating_chinese_ui_ignores_points():
    # "M评分1635  153497积分": the rating is 1635 (MR), NOT the larger 积分 points counter,
    # even though the points read has higher raw confidence.
    val, kind, _ = ocr.parse_rating([("M评分1635", 0.92), ("153497积分", 0.96)])
    assert val == 1635 and kind == "MR"


def test_parse_rating_handles_merged_line():
    # Whole rating line returned as ONE read -> still picks the 4-digit MR over the
    # 6-digit points counter (per-token split + long-number penalty).
    val, kind, _ = ocr.parse_rating([("M评分1601 242725积分", 0.9)])
    assert val == 1601 and kind == "MR"


def test_parse_rating_recovers_mr_when_points_digit_merges():
    # Low-res merge: "M评分16132" = MR 1613 + the first points digit fused on. MR is always
    # 4 digits, so recover 1613 (not 16132). The 6-digit 积分 counter must NOT be truncated.
    val, kind, _ = ocr.parse_rating([("M评分16132", 0.95)])
    assert val == 1613 and kind == "MR"
    # The label and the digits may come back as separate fragments, in either order.
    val, kind, _ = ocr.parse_rating([("16132", 0.95), ("M评分", 0.9)])
    assert val == 1613 and kind == "MR"
    # A real 6-digit points number with its label is still rejected, not truncated to 4.
    val, _, _ = ocr.parse_rating([("M评分1635", 0.9), ("153497积分", 0.95)])
    assert val == 1635


def test_parse_rating_refuses_to_invent_an_mr_for_a_sub_master_screen():
    """MASTER ONLY, by the user's call 2026-08-02: accuracy and latency beat rank coverage.

    Below Master the same box holds LP, and LP is 5-6 digits. Every way that read can
    arrive has to come back as *unknown* rather than as a plausible 4-digit MR, because a
    fabricated MR lands inside the resolver's +/-25 band and silently selects a real, wrong
    player — strictly worse than no rating, which merely makes the resolver demand a unique
    name and otherwise defer to the battle-log poller.
    """
    for read in ("16675积分", "16675积", "16675"):   # label whole, label clipped by the box, gone
        val, _, _ = ocr.parse_rating([(read, 0.99)], kind_hint="MR")
        assert val is None, f"{read!r} was turned into a rating"
    # The hint alone must not drive the merged-digit recovery: with no MR label on the crop
    # there is nothing to distinguish a merged MR from an LP that simply is five digits.
    assert ocr.parse_rating([("16132", 0.95)], kind_hint="MR")[0] is None
    # ...while a genuine Master read is untouched, hint or no hint.
    assert ocr.parse_rating([("M评分1638 233220积分", 0.99)], kind_hint="MR")[0] == 1638
    assert ocr.parse_rating([("1638", 0.99)], kind_hint="MR")[0] == 1638


def test_parse_rating_lp_label():
    val, kind, _ = ocr.parse_rating([("LP 12,345", 0.8)])
    assert val == 12345 and kind == "LP"


# --------------------------------------------------------------------------- multilang OCR
class _FakeEng:
    def __init__(self, reads):
        self.reads = reads
        self.calls = 0

    def recognize(self, _image):
        self.calls += 1
        return self.reads


def test_multilang_skips_fallback_when_primary_confident():
    primary = _FakeEng([("Daigo", 0.95)])
    fb = _FakeEng([("WRONG", 0.99)])
    eng = _MultiLangEngine(primary, [lambda: fb], threshold=0.55)
    assert eng.recognize(None) == [("Daigo", 0.95)]
    assert fb.calls == 0  # lazy: fallback never consulted/loaded


def test_multilang_falls_back_when_primary_weak():
    primary = _FakeEng([("???", 0.2)])           # primary can't read the script
    fb = _FakeEng([("정훈", 0.9)])        # a Korean-model read
    eng = _MultiLangEngine(primary, [lambda: fb], threshold=0.55)
    assert eng.recognize(None) == [("정훈", 0.9)]


def test_multilang_keeps_best_when_all_weak():
    primary = _FakeEng([("a", 0.30)])
    fb = _FakeEng([("b", 0.40)])
    eng = _MultiLangEngine(primary, [lambda: fb], threshold=0.55)
    assert eng.recognize(None) == [("b", 0.40)]   # nothing clears the bar -> highest conf


# --------------------------------------------------------------------------- pick_opponent
def _r(name):
    return OcrResult(name=name, name_confidence=0.9)


def test_pick_opponent_by_your_name():
    sides = {"left": _r("theBCnation"), "right": _r("shinsangoku")}
    label, opp = pick_opponent(sides, your_name="shinsangoku")
    assert label == "left" and opp.name == "theBCnation"
    # fuzzy: a near match to our name still identifies us as the other side
    label, opp = pick_opponent(sides, your_name="theBCnaton")  # typo'd self
    assert label == "right" and opp.name == "shinsangoku"


def test_pick_opponent_by_your_side():
    sides = {"left": _r("me"), "right": _r("them")}
    label, opp = pick_opponent(sides, your_side="left")  # I'm on the left
    assert label == "right" and opp.name == "them"


def test_pick_opponent_single_side_and_empty():
    label, opp = pick_opponent({"left": _r("only")})
    assert label == "left" and opp.name == "only"
    assert pick_opponent({"left": None, "right": None}) is None


def test_pick_opponent_drops_a_screen_that_read_nothing():
    """An OcrResult that read nothing is not an opponent.

    The caller passes ``OcrAggregator.best()``, which returns an empty OcrResult rather
    than None when every frame came back blank — so the old ``res is not None`` test never
    fired and a blank screen became a detection with name=None, rating=None. Live
    2026-08-04 that row collided with the poller's own nameless row and the app served an
    unrelated player's card back out of the cache.
    """
    assert pick_opponent({"left": OcrResult(), "right": OcrResult()}) is None
    # A rating with no name is still a read — the resolver and the poller can both use it.
    label, opp = pick_opponent({"left": OcrResult(), "right": OcrResult(rating=1600)})
    assert label == "right" and opp.rating == 1600


def test_pick_opponent_will_not_scout_you():
    """If the only side that read is yours, there is nothing to scout.

    Your name reads while the opponent's is still animating in. Returning your own side
    spends a search on an answer already known and puts your own card on screen; the
    poller covers the match either way.
    """
    assert pick_opponent({"left": _r("shinsangoku"), "right": OcrResult()},
                         your_name="shinsangoku") is None
    assert pick_opponent({"left": _r("上手くなりたし"), "right": OcrResult()},
                         your_name="上手くなりたい") is None      # damaged read of your name
    assert pick_opponent({"left": _r("me"), "right": OcrResult()},
                         your_side="left") is None
    # A stranger alone on screen IS scoutable — that is a real opponent read.
    label, opp = pick_opponent({"left": _r("Daigo"), "right": OcrResult()},
                               your_name="shinsangoku")
    assert label == "left" and opp.name == "Daigo"


# --------------------------------------------------------------------------- identify_self
def test_identify_self_settles_on_one_read_per_side():
    """The premise of the asymmetric read: one name per plate is enough to answer this."""
    ours = "上手くなりたい"
    assert identify_self({"left": "G_Money", "right": ours}, ours) == "right"
    # Ranked seats you on either side from one match to the next — never assume one.
    assert identify_self({"left": ours, "right": "G_Money"}, ours) == "left"
    # Your own name comes back damaged like anyone else's and still wins by a mile.
    assert identify_self({"left": "G_Money", "right": "上手くなりたし"}, ours) == "right"
    assert identify_self({"left": "Daigo", "right": None}, "Daigo") == "left"


def test_identify_self_declines_when_the_name_fits_nobody():
    """A stale ``your_fighter_name`` is the live failure this has to survive.

    Renamed in game on 2026-07-31 while the configured name stayed behind; it then matched
    neither side. Picking the best of two bad scores would seat the player at random, so
    this declines and the caller reads both plates in full — what the app has always done.
    """
    assert identify_self({"left": "G_Money", "right": "上手くなりたい"}, "OldName") is None
    assert identify_self({"left": None, "right": None}, "上手くなりたい") is None
    assert identify_self({"left": "G_Money", "right": "Daigo"}, None) is None
    assert identify_self({}, "Daigo") is None


def test_identify_self_declines_when_both_sides_look_like_you():
    """Two similar Fighter IDs across the screen: one read each cannot separate them."""
    assert identify_self({"left": "Daigo", "right": "Daigo2"}, "Daigo") is None
    # A stranger alone is still not you, however alone.
    assert identify_self({"left": "Stranger", "right": None}, "Daigo") is None


# ------------------------------------------------------------------- asymmetric plate read
# (base crop width, what the recogniser returns for it). Widths are the crops' identity —
# see _WidthScriptedEngine — and are spaced so that no crop's width under one upscale can
# be mistaken for another's under the other.
_PLATES = {
    ("left", "name"): (100, "G_Money"),
    ("left", "rating"): (200, "MR1522"),
    ("right", "name"): (140, "上手くなりたい"),
    ("right", "rating"): (240, "MR1520"),
}


class _WidthScriptedEngine:
    """Recognises a synthetic crop by its width — the one property that survives preprocess.

    ``read_name``/``read_rating`` grayscale, upscale and filter a crop before the engine
    ever sees it, so the pixels cannot carry the answer; the width can, exactly. Names are
    upscaled by ``ocr_upscale`` and ratings by ``read_rating``'s own default, so both
    divisors are tried and an unscripted width is an error rather than a silent wrong read.

    ``seen`` is then the precise list of crops the read path chose to recognise, in order,
    which is the thing under test.
    """

    _UPSCALES = (2.0, 3.0)

    def __init__(self, script: dict | None = None):
        self.seen: list[int] = []
        self._script = script if script is not None else {
            base + i: (text, 0.95) for base, text in _PLATES.values() for i in range(8)}

    def recognize(self, image):
        for scale in self._UPSCALES:
            width = int(round(image.shape[1] / scale))
            if width in self._script:
                self.seen.append(width)
                return [self._script[width]]
        raise AssertionError(f"unscripted crop, preprocessed width {image.shape[1]}")


class _StubRegions:
    """The two things ``_read_plates`` asks a Regions for."""

    rating_kind_hint = "MR"
    sides = [("left", None), ("right", None)]


def _synthetic_plate(width: int):
    """A flat crop: no ink, so the space-repair pass declines and text passes through."""
    import numpy as np

    return np.full((8, width, 3), 40, dtype=np.uint8)


def _kept(want: int = 3) -> dict:
    """What the sampler banks — ``want`` crops per plate, clearest first."""
    return {
        side: {field: [(30.0, _synthetic_plate(_PLATES[(side, field)][0] + i), None)
                       for i in range(want)]
               for field in ("name", "rating")}
        for side in ("left", "right")
    }


def _capture_worker(**settings):
    pytest.importorskip("PySide6", reason="CaptureWorker is a QObject")
    pytest.importorskip("cv2", reason="the read path preprocesses every crop")
    from PySide6.QtWidgets import QApplication

    from sf6_scout.app import CaptureWorker
    _app = QApplication.instance() or QApplication([])  # noqa: F841 - lifetime
    return CaptureWorker(Settings(ocr_upscale=2.0, **settings))


def test_read_plates_reads_you_once_and_the_opponent_in_full():
    """Half the recognition budget used to go on the plate no card is ever built from."""
    worker = _capture_worker(your_fighter_name="上手くなりたい", your_side="auto")
    engine = _WidthScriptedEngine()
    reads, used, me, note = worker._read_plates(_StubRegions(), _kept(3), engine)

    assert me == "right"
    # The opponent's plate is read exactly as deep as it always was.
    assert reads["left"].name == "G_Money" and reads["left"].rating == 1522
    assert [len(used["left"][f]) for f in ("name", "rating")] == [3, 3]
    # Ours is read once, for the name, and never for the rating — which fed nothing.
    assert reads["right"].name == "上手くなりたい" and reads["right"].rating is None
    assert [len(used["right"][f]) for f in ("name", "rating")] == [1, 0]
    # The whole schedule: a name from each side, then the opponent alone — its first name
    # already read by the probe, so that pass takes only the rating.
    assert engine.seen == [100, 140, 200, 101, 201, 102, 202]
    assert "you = right" in note


def test_read_plates_leaves_the_opponent_read_unchanged():
    """The saving may shorten the read of the player's plate and nothing else."""
    symmetric = _capture_worker(your_fighter_name=None, your_side="auto")
    sym_engine = _WidthScriptedEngine()
    sym, _used, sym_me, _note = symmetric._read_plates(_StubRegions(), _kept(3), sym_engine)
    assert sym_me is None and len(sym_engine.seen) == 12   # both plates, as it always was

    asymmetric = _capture_worker(your_fighter_name="上手くなりたい", your_side="auto")
    asym, _u, _m, _n = asymmetric._read_plates(_StubRegions(), _kept(3),
                                               _WidthScriptedEngine())
    for field in ("name", "name_confidence", "rating", "rating_kind", "rating_confidence",
                  "character"):
        assert getattr(asym["left"], field) == getattr(sym["left"], field), field


def test_read_plates_re_asks_which_side_is_you_every_time():
    """Ranked seats the player left or right per match, so this is decided per detection."""
    worker = _capture_worker(your_fighter_name="G_Money", your_side="auto")
    engine = _WidthScriptedEngine()
    reads, used, me, _note = worker._read_plates(_StubRegions(), _kept(3), engine)

    assert me == "left"
    assert [len(used["left"][f]) for f in ("name", "rating")] == [1, 0]
    assert reads["right"].name == "上手くなりたい" and reads["right"].rating == 1520
    assert engine.seen == [100, 140, 240, 141, 241, 142, 242]


def test_read_plates_follows_a_rename_mid_session():
    """``your_fighter_name`` is live — renamed in game, then SETTINGS -> Refresh.

    A stale name costs the saving, never a card: the read falls back to both plates in
    full, and because the probe reads are kept it costs no more than it always did.
    """
    worker = _capture_worker(your_fighter_name="OldName", your_side="auto")
    stale = _WidthScriptedEngine()
    reads, _used, me, note = worker._read_plates(_StubRegions(), _kept(3), stale)
    assert me is None and "unsettled" in note
    assert len(stale.seen) == 12                       # exactly the symmetric read
    assert reads["left"].rating == 1522 and reads["right"].rating == 1520

    worker.settings.your_fighter_name = "上手くなりたい"   # what Refresh writes back
    renamed = _WidthScriptedEngine()
    _r, _u, me, _n = worker._read_plates(_StubRegions(), _kept(3), renamed)
    assert me == "right" and len(renamed.seen) == 7


def test_read_plates_takes_your_side_at_its_word():
    """With no name to compare against, a configured side settles it for free."""
    worker = _capture_worker(your_fighter_name=None, your_side="right")
    engine = _WidthScriptedEngine()
    reads, used, me, note = worker._read_plates(_StubRegions(), _kept(3), engine)

    assert me == "right" and "per your_side" in note
    assert used["right"] == {"name": [], "rating": []}   # not read at all, not even once
    assert reads["right"].name is None
    assert engine.seen == [100, 200, 101, 201, 102, 202]


def test_dump_saves_only_the_crops_that_were_read(tmp_path):
    """A dump holding crops the live read never made replays into a different answer.

    The two plates are now read to different depths, so "the crops on disk are the crops
    that produced this read" only stays true if the dump is written from what was read.
    """
    pytest.importorskip("PySide6", reason="CaptureWorker is a QObject")
    pytest.importorskip("cv2", reason="dumps are written with imwrite")
    import numpy as np

    worker = _capture_worker(your_fighter_name="上手くなりたい", your_side="auto",
                             data_dir=tmp_path)
    reads, used, me, _note = worker._read_plates(_StubRegions(), _kept(3),
                                                 _WidthScriptedEngine())
    regions, _source = resolve_regions(Settings(), 1920, 1080)
    worker._dump_detection(np.zeros((1080, 1920, 3), dtype=np.uint8),
                           regions, reads, used, me)

    dumps = list((tmp_path / "debug").iterdir())
    assert len(dumps) == 1
    saved = {p.name for p in dumps[0].iterdir()}
    # The opponent: every crop read, so a winning text from a later one stays reproducible.
    assert {"left-name.png", "left-name-2.png", "left-name-3.png",
            "left-rating.png", "left-rating-2.png", "left-rating-3.png"} <= saved
    # The player: the single name crop the side was identified from, and no rating at all.
    assert "right-name.png" in saved
    assert not [n for n in saved if n.startswith(("right-rating", "right-name-"))]
    assert "[YOU" in (dumps[0] / "reads.txt").read_text(encoding="utf-8")


# ------------------------------------------------------------------- detection corpus
def _corpus_crop_order(filename: str) -> int:
    """Dumps write the clearest crop unsuffixed and the later ones '-2', '-3'."""
    import re

    m = re.search(r"-(\d+)\.png$", filename)
    return int(m.group(1)) if m else 1


def _corpus_case(case: dict):
    """``(kept, engine)`` for a corpus case — stand-in crops carrying its recorded reads.

    The corpus keeps the real pixels so `tools/replay_detection.py` can put the *recogniser*
    back over them after an upscale or engine change. This test is about everything after
    recognition — which crops get read, how they aggregate, which side is you, which side
    gets scouted — so it replays the recorded text over synthetic crops instead, and stays
    an OCR-free millisecond test rather than a seven-minute one.
    """
    script, kept = {}, {}
    for side in ("left", "right"):
        kept[side] = {}
        for field in ("name", "rating"):
            base = _PLATES[(side, field)][0]
            files = sorted((f for f in case["reads"] if f.startswith(f"{side}-{field}")),
                           key=_corpus_crop_order)
            entries = []
            for i, filename in enumerate(files):
                read = case["reads"][filename]
                if field == "name":
                    text = read["name"] or ""
                else:
                    text = (f"{read['kind'] or 'MR'}{read['rating']}"
                            if read["rating"] is not None else "")
                script[base + i] = (text, read["conf"])
                entries.append((30.0, _synthetic_plate(base + i), None))
            kept[side][field] = entries
    return kept, _WidthScriptedEngine(script)


def _detection_corpus() -> dict:
    """The local detection corpus, or a skip when this machine has none.

    The crops are pictures of real players' Fighter IDs, so the corpus is gitignored and
    lives only where it was recorded — the same call `.gitignore` already makes for
    `raw_images/`. Build one from your own dumps with `tools/add_detection_case.py`.
    """
    manifest = Path(__file__).resolve().parent / "corpus" / "detection" / "cases.json"
    if not manifest.exists():
        pytest.skip("no local detection corpus — build one with tools/add_detection_case.py")
    return json.loads(manifest.read_text(encoding="utf-8"))


def test_detection_corpus():
    """Real VS-screen reads: still the same side identified, still the same opponent.

    Every case here is a detection this installation actually made, stored by
    `tools/add_detection_case.py`. The labels are not hand-written — they are what the code
    produced — but they were cross-checked once against the pre-2026-08-05 symmetric read,
    which agreed on all 40. So this locks in a verified answer: a change that moves any of
    it has to be justified rather than merely noticed, which is the whole reason the plates
    can now be read to different depths at all.
    """
    manifest = _detection_corpus()
    corpus = Path(__file__).resolve().parent / "corpus" / "detection"
    cases = manifest["cases"]
    assert cases, "the detection corpus is empty"
    worker = _capture_worker(your_fighter_name=manifest["your_fighter_name"],
                            your_side="auto")

    for case in cases:
        where = case["dir"]
        kept, engine = _corpus_case(case)
        reads, used, me, _note = worker._read_plates(_StubRegions(), kept, engine)
        assert me == case["you"], f"{where}: which side is you changed"
        if me:
            # The point of the whole exercise: your plate costs one name read and no
            # rating read, whatever capture_frames_per_detection says.
            assert used[me]["rating"] == [], f"{where}: read your own rating"
            assert len(used[me]["name"]) <= 2, f"{where}: read your own name too often"

        picked = pick_opponent(reads,
                               your_name=None if me else manifest["your_fighter_name"],
                               your_side=me or "auto")
        if case["opponent"] is None:
            assert picked is None, f"{where}: a dropped screen now produces a detection"
            continue
        label, res = picked
        assert (label, res.name, res.rating) == (
            case["opponent"]["side"], case["opponent"]["name"],
            case["opponent"]["rating"]), where
        # The pixels the case was recorded from are still on disk, so the recogniser can
        # be put back over them when the reads themselves come into question.
        missing = [f for f in case["reads"] if not (corpus / where / f).exists()]
        assert not missing, f"{where}: crops missing from the corpus: {missing}"


def test_detection_corpus_covers_both_seatings_and_a_drop():
    """A corpus of one seating would pass under code that assumed a fixed side.

    Ranked reseats the player per match, so both have to be represented — and so does the
    screen that yields nothing, which is the only case that exercises reading both plates
    in full.
    """
    cases = _detection_corpus()["cases"]
    seatings = {c["you"] for c in cases}
    assert {"left", "right"} <= seatings, f"only seen on {seatings}"
    assert any(c["you"] is None for c in cases), "no case where the side goes unidentified"
    assert any(c["opponent"] is None for c in cases), "no case that drops the detection"


# --------------------------------------------------------------------------- capture backend
class _FakeDxCam:
    """Stands in for a DXCamera, including the released-and-cannot-be-reused rule."""

    def __init__(self):
        self.is_released = False

    def grab(self):
        if self.is_released:
            raise RuntimeError("DXCamera has been released and cannot be reused.")
        return "frame"

    def release(self):
        self.is_released = True


def _fake_dxcam_module(created: list):
    """A dxcam whose create() is a singleton per output, exactly like the real one."""
    import types

    def create(**_kw):
        if created and not created[-1].is_released:
            return created[-1]          # the real dxcam warns and hands back this one
        created.append(_FakeDxCam())
        return created[-1]

    module = types.ModuleType("dxcam")
    module.create = create
    return module


def test_dxcam_capturer_shares_the_singleton_and_releases_on_the_last_close(monkeypatch):
    """Live 2026-07-31: opening Calibrate mid-scout killed the capture loop.

    dxcam.create() returns ONE camera per output, so the calibration screenshot and the
    scouting loop hold the same object; the screenshot's close() released it and the
    loop's next grab() raised "DXCamera has been released". Closing a capturer may only
    release the camera when nobody else is still holding it.
    """
    import sys

    from sf6_scout.capture import _DxcamCapturer

    created: list = []
    monkeypatch.setitem(sys.modules, "dxcam", _fake_dxcam_module(created))
    monkeypatch.setattr(_DxcamCapturer, "_cam", None)
    monkeypatch.setattr(_DxcamCapturer, "_users", 0)

    loop = _DxcamCapturer()                  # the scouting loop
    shot = _DxcamCapturer()                  # grab_once() behind the Calibrate dialog
    assert len(created) == 1                 # ...both got the same camera, as dxcam does
    assert shot.grab() == "frame"
    shot.close()                             # calibration is done with it...
    assert created[0].is_released is False   # ...but the loop is still capturing
    assert loop.grab() == "frame"
    loop.close()
    assert created[0].is_released is True    # last one out turns the lights off
    # A released camera is never handed back out — the next capturer gets a fresh one.
    again = _DxcamCapturer()
    assert len(created) == 2 and again.grab() == "frame"
    again.close()
    assert _DxcamCapturer._cam is None and _DxcamCapturer._users == 0


def test_dxcam_capturer_recreates_a_camera_released_behind_its_back(monkeypatch):
    # dxcam's own teardown paths can release the camera; a live capturer must recover
    # rather than raise on every grab for the rest of the run.
    import sys

    from sf6_scout.capture import _DxcamCapturer

    created: list = []
    monkeypatch.setitem(sys.modules, "dxcam", _fake_dxcam_module(created))
    monkeypatch.setattr(_DxcamCapturer, "_cam", None)
    monkeypatch.setattr(_DxcamCapturer, "_users", 0)

    cap = _DxcamCapturer()
    created[0].release()
    assert cap.grab() == "frame"
    assert len(created) == 2
    cap.close()
    # close() must not double-count: the replacement is released, the user count is clean.
    assert created[1].is_released is True and _DxcamCapturer._users == 0


# --------------------------------------------------------------------------- Regions schema
def test_regions_dual_side_round_trip():
    r = Regions(
        resolution=(3840, 2160),
        left=SideRegions(name=(1, 2, 3, 4), rating=(5, 6, 7, 8)),
        right=SideRegions(name=(9, 10, 11, 12), rating=(13, 14, 15, 16),
                          character=(17, 18, 19, 20)),
        rating_kind_hint="MR",
    )
    back = Regions.from_dict(r.to_dict())
    assert back.left.name == (1, 2, 3, 4)
    assert back.right.character == (17, 18, 19, 20)
    assert back.rating_kind_hint == "MR"
    assert [lbl for lbl, _ in back.sides] == ["left", "right"]


def test_regions_loads_legacy_single_side():
    legacy = {"resolution": [1920, 1080],
              "regions": {"name": [1, 2, 3, 4], "rating": [5, 6, 7, 8]}}
    r = Regions.from_dict(legacy)
    assert r.left.name == (1, 2, 3, 4)
    assert r.right is None
    assert [lbl for lbl, _ in r.sides] == ["left"]


# --------------------------------------------------------------------- resolution scaling
def test_is_16_9():
    for w, h in [(1920, 1080), (2560, 1440), (3840, 2160), (1280, 720), (1366, 768)]:
        assert is_16_9(w, h), (w, h)
    assert not is_16_9(2560, 1080)   # 21:9 ultrawide
    assert not is_16_9(1920, 1200)   # 16:10


def test_regions_from_reference_scales_and_has_no_anchor():
    ref = {"rating_kind_hint": "MR", "sides": {
        "left": {"name": [0.1, 0.8, 0.05, 0.03], "rating": [0.0, 0.9, 0.06, 0.02]},
        "right": {"name": [0.7, 0.8, 0.05, 0.03], "rating": [0.87, 0.9, 0.06, 0.02]}}}
    r = regions_from_reference(ref, 1920, 1080)
    assert r.resolution == (1920, 1080)
    assert r.left.name == (192, 864, 96, 32)
    assert r.right.rating == (1670, 972, 115, 22)
    assert r.rating_kind_hint == "MR"
    assert r.anchor is None


def test_resolve_regions_derives_from_packaged_reference():
    s = Settings()
    regions, source = resolve_regions(s, 1920, 1080)
    assert regions is not None and source == "derived-from-reference"
    assert regions.left.name[0] == round(0.16927083 * 1920)
    assert [lbl for lbl, _ in regions.sides] == ["left", "right"]


def test_reference_ships_a_universal_trigger_so_nobody_has_to_calibrate():
    """A 16:9 player must get reading boxes AND a trigger with no calibration at all.

    The trigger keys on the POINTS label, the only banner text present at every rank:
    Master shows 'M评分NNNN  NNNNN积分', Diamond/Platinum only 'NNNNN积分'. A template of
    the rank label alone fires for Master and nothing else (measured 0.49 on Platinum).
    """
    from sf6_scout.capture import AnchorMatcher, find_anchor_file

    for w, h in ((3840, 2160), (2560, 1440), (1920, 1080), (1280, 720)):
        regions, source = resolve_regions(Settings(calibration_dir=Path("no-such-dir")), w, h)
        assert source == "derived-from-reference"
        assert regions.anchor is not None, f"{w}x{h} derived no trigger"
        # One template per UI language, matched any-of, and every one is packaged.
        names = regions.anchor.all_templates
        assert len(names) >= 2
        for name in names:
            assert find_anchor_file(name, Path("no-such-dir")) is not None, name
        # The search spans the FULL width because it has to see BOTH players' counters.
        x, _y, box_w, _h = regions.anchor.roi
        assert x == 0 and box_w == w
        m = AnchorMatcher.from_regions(regions, Path("no-such-dir"))
        assert m is not None and m.threshold == pytest.approx(0.60)
        # ...and each side must clear that on its own. Matched any-of anywhere in the band
        # the training-room pause menu scores 0.73, so the shipped 0.66 fired on it. Any-of
        # is separable after retuning (0.755, margin +0.026) but per-half separates by
        # +0.123 and follows from the banner being symmetric rather than from one session's
        # numbers (2026-08-04; see test_trigger_corpus).
        assert m.require_both_sides


def test_trigger_corpus():
    """The trigger must fire on real VS bands and stay quiet on real training-room bands.

    The only test in this suite that looks at game pixels, and the one whose absence let
    the 2026-08-04 build ship firing in the training room: everything else here checks
    that the templates load, rescale and are packaged, all of which was true while the
    trigger was wrong. Cases are anchor bands lifted from detections the app itself saved
    (``tools/add_trigger_case.py``); a new false trigger or missed match belongs here
    before its fix does.
    """
    from sf6_scout.capture import AnchorMatcher

    corpus = Path(__file__).resolve().parent / "corpus" / "trigger"
    manifest = json.loads((corpus / "cases.json").read_text(encoding="utf-8"))
    presets = Path(__file__).resolve().parents[1] / "src" / "sf6_scout" / "presets"
    ref = json.loads((presets / "reference.json").read_text(encoding="utf-8"))
    spec = ref["anchor"]

    failures = []
    for case in manifest["cases"]:
        band = imread_unicode(corpus / case["file"], 0)   # 0 = grayscale, as stored
        assert band is not None, f"missing corpus band {case['file']}"
        m = AnchorMatcher(
            [presets / n for n in spec["templates"]],
            roi=None,                       # the band IS the anchor roi, already cut
            threshold=spec["threshold"],
            source_height=spec["source_height"],
            frame_height=case["capture_height"],
            require_both_sides=bool(spec.get("require_both_sides")),
        )
        fired = m.matches(band)
        if fired != case["fires"]:
            lo, hi = m.side_scores(band)
            failures.append(
                f"{case['file']} ({case['screen']}): expected "
                f"{'FIRE' if case['fires'] else 'quiet'}, got "
                f"{'FIRE' if fired else 'quiet'} — sides {lo:.3f}/{hi:.3f}")
        # Whatever the trigger decides, a screen already being sampled counts as still up:
        # strict to fire, loose to stay (see AnchorMatcher.still_showing).
        if case["fires"]:
            assert m.still_showing(band), case["file"]
    assert not failures, "trigger regressions:\n  " + "\n  ".join(failures)


def test_trigger_corpus_covers_both_verdicts():
    """A corpus of only-VS or only-training cases would pass under a trigger stuck on."""
    corpus = Path(__file__).resolve().parent / "corpus" / "trigger"
    cases = json.loads((corpus / "cases.json").read_text(encoding="utf-8"))["cases"]
    assert sum(c["fires"] for c in cases) >= 3
    assert sum(not c["fires"] for c in cases) >= 3


def test_trigger_corpus_holds_at_every_resolution():
    """The same verdicts at 1440p/1080p/900p/768p/720p, not just at the captured 4K.

    Every band on file was captured at 4K, and 4K is the one resolution that takes a
    *different* path: the matcher halves the frame before matching only while the label
    stays above ``_MIN_TMPL_PX``, so at 1080p — where most players are — the halving is
    off and both the template ladder and the scores differ. A corpus that only ever
    exercises the author's own monitor is how a trigger ships working for one person.
    """
    import cv2

    from sf6_scout.capture import AnchorMatcher

    corpus = Path(__file__).resolve().parent / "corpus" / "trigger"
    manifest = json.loads((corpus / "cases.json").read_text(encoding="utf-8"))
    presets = Path(__file__).resolve().parents[1] / "src" / "sf6_scout" / "presets"
    spec = json.loads((presets / "reference.json").read_text(encoding="utf-8"))["anchor"]

    failures = []
    for case in manifest["cases"]:
        band = imread_unicode(corpus / case["file"], 0)
        for height in (1440, 1080, 900, 768, 720):
            scale = height / case["capture_height"]
            small = cv2.resize(band, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
            m = AnchorMatcher([presets / n for n in spec["templates"]], roi=None,
                              threshold=spec["threshold"],
                              source_height=spec["source_height"], frame_height=height,
                              require_both_sides=bool(spec.get("require_both_sides")))
            if m.matches(small) != case["fires"]:
                lo, hi = m.side_scores(small)
                failures.append(f"{case['file']} at {height}p: "
                                f"expected {'FIRE' if case['fires'] else 'quiet'}, "
                                f"sides {lo:.3f}/{hi:.3f}")
    assert not failures, "trigger differs by resolution:\n  " + "\n  ".join(failures)


def test_anchor_requires_a_label_on_each_side_of_the_band():
    """Synthetic proof of the rule the corpus measures: one label is not a VS screen.

    A real banner carries a points counter per player, near either screen edge. Pasting
    the template once — anywhere — is what the training room does by accident, and must
    not fire; pasting it at both edges must.
    """
    import numpy as np

    from sf6_scout.capture import AnchorMatcher

    presets = Path(__file__).resolve().parents[1] / "src" / "sf6_scout" / "presets"
    tmpl = imread_unicode(presets / "anchor-points-zh.png", 0)
    th, tw = tmpl.shape[:2]
    rng = np.random.default_rng(7)

    def band(*xs):
        b = rng.integers(0, 60, size=(th + 20, 3000), dtype=np.uint8)
        for x in xs:
            b[10:10 + th, x:x + tw] = tmpl
        return b

    def matcher(both):
        return AnchorMatcher([presets / "anchor-points-zh.png"], roi=None, threshold=0.60,
                             source_height=th, frame_height=th, require_both_sides=both)

    strict, loose = matcher(True), matcher(False)
    assert strict.matches(band(60, 3000 - tw - 60))     # both players' counters
    assert not strict.matches(band(60))                 # left only  — not a VS screen
    assert not strict.matches(band(3000 - tw - 60))     # right only — nor is this
    # ...while the loose test — used to decide a screen is still up, never to fire —
    # is satisfied by either one on its own.
    assert loose.matches(band(60)) and strict.still_showing(band(60))


def _synthetic_vs_band(*label_xs: int):
    """A 4K-sized frame with the packaged points label pasted at each x on one row."""
    import numpy as np

    presets = Path(__file__).resolve().parents[1] / "src" / "sf6_scout" / "presets"
    tmpl = imread_unicode(presets / "anchor-points-zh.png", 0)
    th, tw = tmpl.shape[:2]
    frame = (np.random.default_rng(3).integers(0, 45, size=(2160, 3840), dtype=np.uint8))
    for x in label_xs:
        frame[1987:1987 + th, x:x + tw] = tmpl
    return frame, (295, 1985, 92, 46)   # the operator's drawn box, on that row


def test_calibration_keeps_the_both_sides_trigger():
    """Calibrating must not hand a user the trigger that fired in the training room.

    A calibrated profile OUTRANKS the packaged reference, so this used to be a silent
    downgrade: the dialog wrote a full-frame, any-of, single-template anchor — exactly
    what fired nine times in training on 2026-08-04 — and the only people who ever run it
    are the non-16:9 users who cannot fall back on the reference.
    """
    pytest.importorskip("PySide6")
    from sf6_scout.calibrate import CalibrateDialog

    frame, box = _synthetic_vs_band(300, 3400)   # both players' labels present
    dlg = CalibrateDialog.__new__(CalibrateDialog)   # no Qt widgets needed
    dlg.settings = Settings(calibration_dir=Path("no-such-dir"))
    dlg.frame, (dlg.native_h, dlg.native_w) = frame, frame.shape[:2]

    spec, note = dlg._build_anchor("mine.png", box)
    assert spec.require_both_sides, note
    # The band is taken from the operator's row and spans the full width, so BOTH
    # players' labels are inside it and nothing above or below can contribute.
    assert spec.roi == (0, 1985, 3840, 46)
    # Templates come from the PACKAGE, not the drawn crop: they are cut to the label
    # alone, so they match either player. A crop carrying the number in front matches
    # only the player it came from, and a hand-drawn box usually carries it.
    assert spec.template.startswith("anchor-points")
    assert spec.source_height == 2160


def test_calibration_says_so_when_it_can_only_manage_the_loose_trigger():
    """One label on screen -> no strict trigger, and the operator is told why."""
    pytest.importorskip("PySide6")
    from sf6_scout.calibrate import CalibrateDialog

    frame, box = _synthetic_vs_band(300)   # only the left label
    dlg = CalibrateDialog.__new__(CalibrateDialog)
    dlg.settings = Settings(calibration_dir=Path("no-such-dir"))
    dlg.frame, (dlg.native_h, dlg.native_w) = frame, frame.shape[:2]

    spec, note = dlg._build_anchor("mine.png", box)
    assert not spec.require_both_sides
    assert "one player" in note.lower()
    # Even the fallback is better than what shipped: the search is confined to the
    # operator's row instead of hunting the whole screen.
    assert spec.roi == (0, 1985, 3840, 46)


def test_anchor_matcher_rescales_templates_for_the_capture_resolution():
    # The packaged templates are cut from a 4K frame; a 1080p player's label is half the
    # size. Without rescaling the shipped trigger would only work on 4K screens.
    from sf6_scout.capture import AnchorMatcher

    src = Path(__file__).resolve().parents[1] / "src" / "sf6_scout" / "presets"
    tmpl = src / "anchor-points-zh.png"
    # Compared at equal match scale, so the rescaling is what is being measured (at 4K
    # the halving and the resolution ratio cancel out, which is exactly the intent).
    at_1080 = AnchorMatcher([tmpl], source_height=2160, frame_height=1080)
    at_720 = AnchorMatcher([tmpl], source_height=2160, frame_height=720)
    assert at_1080._match_scale == at_720._match_scale == 1.0
    assert max(t.shape[0] for t in at_720._tmpls) < max(t.shape[0] for t in at_1080._tmpls)
    big = AnchorMatcher([tmpl], source_height=2160, frame_height=2160)
    # Half-resolution matching is dropped when the label is physically small: at 720p it
    # is ~14px tall and halving that discriminates nothing (margin fell to +0.04).
    assert big._match_scale == 0.5
    assert AnchorMatcher([tmpl], source_height=2160, frame_height=720)._match_scale == 1.0


def test_reference_round_trips_to_verified_4k():
    # The normalized reference must reproduce the OCR-verified 3840x2160 boxes exactly.
    # Name heights include the +18px bottom extension (2026-07-24) that keeps
    # baseline-hanging '_' inside the crop (0/40 regressions on the raw corpus).
    # Name widths are the 2026-07-30 widening: the old boxes started on the platform
    # icon and cut long IDs mid-glyph. Scored 24/24 exact on the detection corpus
    # (was left 5/12, right 11/12) — see _name_run, which keeps the wider crop clean.
    regions, _ = resolve_regions(Settings(), 3840, 2160)
    assert regions.left.name == (650, 1812, 500, 80)
    assert regions.right.name == (2698, 1808, 562, 84)
    assert regions.left.rating == (15, 1992, 260, 58)
    assert regions.right.rating == (3360, 1992, 262, 58)


def test_resolve_regions_rejects_non_16_9():
    regions, source = resolve_regions(Settings(), 2560, 1080)  # 21:9
    assert regions is None
    assert "16:9" in source


# --------------------------------------------------------------------------- db
def _temp_db() -> Database:
    fd, path = tempfile.mkstemp(suffix=".sqlite3")
    os.close(fd)
    db = Database(Path(path))
    db.start_session("rank", "Ken")
    return db


def test_db_record_dedup_and_resolve():
    db = _temp_db()
    rid1 = db.record_ocr("Daigo", 1850, "MR", "Ken", 0.6)
    rid2 = db.record_ocr("Daigo", 1850, "MR", "Ken", 0.9)  # same signature -> same row
    assert rid1 == rid2
    cached = db.get_cached("Daigo", 1850)
    assert cached["ocr_confidence"] == pytest.approx(0.9)  # kept higher conf
    assert cached["resolution"] == UNRESOLVED

    db.set_resolved(rid1, "ABC123", RESOLVED)
    db.set_stats(rid1, {"overall_win_rate": 60.0}, {"raw": True})
    row = db.get_by_short_id("ABC123")
    assert row["short_id"] == "ABC123"
    assert row["stats"]["overall_win_rate"] == 60.0
    assert row["resolution"] == RESOLVED

    # MAX(resolution): confirming never downgrades
    db.set_resolved(rid1, "ABC123", CONFIRMED)
    assert db.get_row(rid1)["resolution"] == CONFIRMED
    db.close()


def test_db_create_for_short_id_distinct_rows():
    db = _temp_db()
    a = db.create_for_short_id("AAA")
    b = db.create_for_short_id("BBB")
    assert a != b
    assert len(db.list_opponents()) == 2
    db.close()


def test_db_empty_ocr_signature_never_hits_the_cache():
    """(NULL, NULL) is not an identity, so it must not match a row.

    A poller-discovered row starts with a short_id and no name until its fetch lands, and
    a detection that read nothing has the same signature. Live 2026-08-04 a blank
    training-room read looked that row up, found a real opponent's stats and put their
    card on screen as a "re-encounter" — an hour after the match it belonged to.
    """
    db = _temp_db()
    row_id = db.create_for_short_id("AAA")
    db.set_stats(row_id, {"name": "Daigo", "overall_win_rate": 60.0}, None)
    assert db.get_cached(None, None) is None
    # A half-known signature is still a signature and must keep working.
    db.record_ocr("Broly", None, "MR", None, 1.0)
    assert db.get_cached("Broly", None)["name"] == "Broly"
    db.close()


def test_db_clear_other_sessions():
    db = _temp_db()
    db.record_ocr("Old", 100, "LP", None, 0.5)
    db.start_session("rank", "Ken")  # new session
    db.record_ocr("New", 200, "LP", None, 0.5)
    db.clear_other_sessions()
    names = {o["name"] for o in db.list_opponents()}
    assert names == {"New"}
    db.close()


# --------------------------------------------------------------------------- fetcher
def _play_props():
    """Minimal real-shaped /play pageProps (confirmed schema)."""
    return {
        "fighter_banner_info": {
            "personal_info": {"fighter_id": "Daigo", "short_id": 99},
            "favorite_character_id": 2,
            "favorite_character_league_info": {"master_rating": 1850, "league_point": 25000},
            "main_circle": {"circle_name": "SomeClub"},
        },
        "play": {
            "character_win_rates": [
                {"character_id": 1, "character_name": "Ryu", "battle_count": 100, "win_count": 80},
                {"character_id": 2, "character_name": "Ken", "battle_count": 200, "win_count": 110},
                # "Any" aggregate (must be excluded from per-char, used as overall):
                {"character_id": 253, "character_alpha": "ANY", "character_name": "Any",
                 "battle_count": 300, "win_count": 190},
                {"character_id": 254, "character_alpha": "RANDOM", "character_name": "Random",
                 "battle_count": 7, "win_count": 1},
            ],
            "character_win_rates_by_rival_character": [
                {"character_id": 2, "rival_character_win_rates": [
                    {"rival_character_id": 1, "rival_character_name": "Ryu",
                     "battle_count": 40, "win_count": 30}]},
            ],
            "battle_stats": {"throw_count": 2, "throw_tech": 0.3, "corner_time": 11.9},
        },
    }


def test_flatten_play_real_schema():
    card = fetcher.flatten_play(_play_props(), short_id="X1", your_character="Ryu")
    assert card.name == "Daigo"
    assert (card.rating, card.rating_kind) == (1850, "MR")       # master_rating > 0 -> MR
    assert card.main_character == "Ken"                          # favorite_character_id=2
    assert (card.overall_wins, card.overall_matches) == (190, 300)  # the "Any" row
    assert card.overall_win_rate == pytest.approx(63.3)
    names = [t.character for t in card.top_characters]
    assert "Any" not in names and "Random" not in names         # pseudo-chars excluded
    assert card.top_characters[0].character == "Ken"            # most matches
    # opponent's main (Ken) vs your Ryu: 30/40 = 75%
    assert card.vs_your_character.character == "Ryu"
    assert card.vs_your_character.win_rate == pytest.approx(75.0)
    assert not card.partial


def test_flatten_play_captures_battle_stats():
    card = fetcher.flatten_play(_play_props(), short_id="X1")
    assert card.battle_stats["throw_tech"] == 0.3      # "Throw Escapes"
    assert card.battle_stats["corner_time"] == 11.9    # raw blob keeps non-core fields
    # selected_stat_rows is what the overlay and the control window both call; going
    # through it here means the test exercises the display path that actually runs.
    rows = fetcher.selected_stat_rows(card.battle_stats)
    assert ("Throws", "Throw Escapes", 0.3) in rows
    # Corner Pressure is not one of the core-7 focus stats -> never a display row.
    assert all(g != "Corner Pressure" for g, _, _ in rows)


def test_flatten_play_lp_when_not_master():
    props = _play_props()
    props["fighter_banner_info"]["favorite_character_league_info"] = {
        "master_rating": 0, "league_point": 12500}
    card = fetcher.flatten_play(props, short_id="X3")
    assert (card.rating, card.rating_kind) == (12500, "LP")


def test_flatten_play_partial_on_unknown_schema():
    card = fetcher.flatten_play({"totally": {"different": "shape"}},
                                short_id="X2", your_character="Ken")
    assert card.partial is True
    assert card.short_id == "X2"  # never throws


def test_fetch_own_identity_reads_your_fighter_id():
    """Your own display name comes from the same confirmed field as every opponent's,
    so an account switch can re-derive it instead of leaving a wrong name behind."""
    sess = _FakeSession({"profile/2761268143": _play_props()})
    assert fetcher.fetch_own_identity(sess, "2761268143") == "Daigo"
    # unknown/foreign shape: None rather than a wrong name
    assert fetcher.fetch_own_identity(_FakeSession({}), "123") is None


class _IdentitySession:
    """Fake session for detect_identity: profile pages + the own-id discovery probe."""

    def __init__(self, pages: dict[str, dict], candidates=(), raises: bool = False):
        self.pages = pages
        self.calls: list[str] = []
        self._candidates = list(candidates)
        self._raises = raises
        self.discovery_calls = 0

    def get_page_props(self, url: str) -> dict:
        self.calls.append(url)
        for key, props in self.pages.items():
            if key in url:
                return props
        return {}

    def own_id_candidates(self) -> list[str]:
        self.discovery_calls += 1
        if self._raises:
            raise RuntimeError("home page did not load")
        return list(self._candidates)


def test_detect_identity_refresh_uses_the_id_on_file_without_discovery():
    # The launch refresh: the id is settled, only the NAME can have gone stale (the
    # player renamed in-game). Discovery is a navigation plus ~11s of waiting that, as of
    # 2026-07-31, returns nothing at all — so it must not run when the answer is on file.
    sess = _IdentitySession({"profile/2761268143": _play_props()}, candidates=["999999"])
    assert fetcher.detect_identity(sess, known="2761268143", known_first=True) == \
        ("2761268143", "Daigo")
    assert sess.discovery_calls == 0


def test_detect_identity_refresh_falls_back_to_discovery():
    # ...but an id on file that no longer resolves is not the end of the road.
    sess = _IdentitySession({"profile/555555": _play_props()}, candidates=["555555"])
    assert fetcher.detect_identity(sess, known="111111", known_first=True) == \
        ("555555", "Daigo")
    assert sess.discovery_calls == 1


def test_detect_identity_button_prefers_discovery_over_the_id_on_file():
    # Detect exists to FIND the id, including correcting one typed wrong, so a real
    # discovery outranks whatever is in the box. Both ids resolve here; order decides.
    sess = _IdentitySession({"profile/": _play_props()}, candidates=["555555"])
    assert fetcher.detect_identity(sess, known="111111") == ("555555", "Daigo")


def test_detect_identity_button_falls_back_to_the_id_on_file():
    # Buckler's stopped publishing an own-id (2026-07-31: the account menu links
    # /profile/auth and a placeholder /profile/0/…). Detect must not dead-end by telling
    # the user to paste an id that is already in the box — nor be stopped by a probe that
    # throws rather than returning nothing.
    pages = {"profile/2761268143": _play_props()}
    assert fetcher.detect_identity(_IdentitySession(pages), known="2761268143") == \
        ("2761268143", "Daigo")
    assert fetcher.detect_identity(_IdentitySession(pages, raises=True),
                                   known="2761268143") == ("2761268143", "Daigo")


def test_detect_identity_offers_an_unconfirmed_candidate_without_a_name():
    # An id whose profile has no name is offered for confirmation, never adopted, and
    # only the first few candidates are ever fetched (one request each).
    sess = _IdentitySession({}, candidates=[str(500000 + i) for i in range(6)])
    assert fetcher.detect_identity(sess) == ("500000", None)
    assert len(sess.calls) == fetcher.ID_CANDIDATE_LIMIT
    assert fetcher.detect_identity(_IdentitySession({})) == (None, None)


# --------------------------------------------------------------------------- resolver
class _FakeSession:
    def __init__(self, pages: dict[str, dict]):
        self.pages = pages
        self.calls: list[str] = []

    def get_page_props(self, url: str) -> dict:
        self.calls.append(url)
        for key, props in self.pages.items():
            if key in url:
                return props
        return {}


def test_resolver_disambiguates_by_rating():
    search = {
        "fighter_banner_list": [
            {"short_id": "LOW", "fighter_id": "Daigo", "master_rating": 1200},
            {"short_id": "HIGH", "fighter_id": "Daigo", "master_rating": 1850},
        ]
    }
    sess = _FakeSession({"/search/": search})
    s = Settings(rating_match_tolerance=25)
    res = resolver.resolve(sess, OcrResult(name="Daigo", rating=1845, rating_kind="MR",
                                           name_confidence=0.9), s)
    assert res.ok and res.short_id == "HIGH"
    assert res.method == "rating-match"


def test_resolver_single_name_match():
    search = {"fighter_banner_list": [{"short_id": "ONLY", "fighter_id": "Rare"}]}
    sess = _FakeSession({"/search/": search})
    res = resolver.resolve(sess, OcrResult(name="Rare", name_confidence=0.9), Settings())
    assert res.ok and res.short_id == "ONLY" and res.method == "single"


def test_resolver_defers_when_no_candidates():
    sess = _FakeSession({"/search/": {"fighter_banner_list": []}})
    res = resolver.resolve(sess, OcrResult(name="Ghost", name_confidence=0.9), Settings())
    assert not res.ok and res.method == "none"


def test_candidate_queries_ladder():
    qs = resolver.candidate_queries("MiRBlitZKrieC")
    assert qs[0] == "MiRBlitZKrieC"          # full read always first
    assert qs[1] == "MiRBlitZKrie"           # tail glyph may be edge-clipped
    assert "litZKrie" in qs and "iRBlitZK" in qs  # windows dodging either end
    assert all(len(q) >= 4 for q in qs)
    assert resolver.candidate_queries("HUNG") == ["HUNG"]  # never under the 4-char minimum
    short = resolver.candidate_queries("ABCDE")
    assert short == ["ABCDE", "ABCD"] and len(short) == len(set(short))


def test_name_hit_fuzzy():
    hit = resolver._name_hit
    assert hit("MiR_BlitZKrieG", "MiRBlitZKrieG")   # dropped separator
    assert hit("MiR_BlitZKrieG", "MiRBlitZKrieC")   # dropped '_' AND clipped G→C
    assert hit("Thinkspaghetti", "Thinkspaghett")   # tail truncation (containment)
    assert hit("Tomorrow Comes", "Tomorrow Cor")    # truncated AND last glyph damaged
    assert hit("HUNG", "HUNG")
    assert not hit("HANG", "HUNG")                  # short names get zero fuzz
    assert not hit("SomebodyElse", "MiRBlitZKrieC")
    assert not hit("Tomorrow Never", "Tomorrow Cor")  # prefix fuzz is not a free pass
    assert not hit(None, "x") and not hit("x", None)


def test_resolver_retry_ladder_recovers_damaged_name():
    # Full damaged read finds nothing server-side (damage is inside the substring);
    # the tail-trimmed retry matches, and the fuzzy hit + MR gate pick the player.
    empty = {"fighter_banner_list": []}
    hit = {"fighter_banner_list": [
        {"short_id": "MIR", "fighter_id": "MiR_BlitZKrieG", "master_rating": 1497}]}
    sess = _FakeSession({"fighter_id=MiRBlitZKrieC": empty, "litZKrie": hit})
    res = resolver.resolve(
        sess, OcrResult(name="MiRBlitZKrieC", rating=1504, rating_kind="MR",
                        name_confidence=1.0), Settings(rating_match_tolerance=25))
    assert res.ok and res.short_id == "MIR" and res.method == "rating-match"


def test_resolver_recovers_truncated_name_with_damaged_tail():
    # Live miss, 2026-07-30: the VS crop cut "Tomorrow Comes" mid-glyph, so OCR read
    # "Tomorrow Cor" — a prefix whose own last char is wrong. The full read finds
    # nothing server-side; the tail-trimmed retry does, and must survive the strict
    # name gate on a prefix match rather than containment.
    empty = {"fighter_banner_list": []}
    hit = {"fighter_banner_list": [
        {"short_id": "TMRW", "fighter_id": "Tomorrow Comes", "master_rating": 1632}]}
    sess = _FakeSession({"fighter_id=Tomorrow+Cor&": empty, "fighter_id=Tomorrow+Co&": hit})
    res = resolver.resolve(
        sess, OcrResult(name="Tomorrow Cor", rating=1632, rating_kind="MR",
                        name_confidence=0.97), Settings(rating_match_tolerance=25))
    assert res.ok and res.short_id == "TMRW" and res.method == "rating-match"


def test_candidate_queries_survive_a_separator_the_ocr_got_wrong():
    """PaddleOCR decides for itself whether to emit a space — live 2026-07-31 it returned
    '9 Graves' with one and 'IraqLobster' without, both one fragment at conf >= 0.98. A
    dropped space splits the real name in two, so every query spanning it misses; a word
    token lies wholly on one side and the substring search still finds it."""
    q = resolver.candidate_queries
    # The live miss. Before the token queries, NONE of these was a substring of the
    # real name, so all four searches came back empty.
    queries = q("IraqLobster")
    assert "Lobster" in queries and "Iraq" in queries
    assert any(x.lower() in "iraq lobster" for x in queries)
    assert queries[0] == "IraqLobster" and queries.index("Lobster") == 2  # after the read
    # The reverse damage — a spurious space — splits the same way.
    assert "くなりたい" in q("上手 くなりたい")
    # A leading glyph picked up from the platform icon leaves the tail token clean.
    assert "Lodge" in q("FFrogLodge")
    # A clean name costs nothing extra: its own token is the read, and dedupes.
    assert q("Bobette") == ["Bobette", "Bobett"]
    # A name holding a real space also gets the de-spaced retry (see the test below), but
    # behind the full read — which is what matches, so the retry is never reached.
    assert q("9 Graves") == ["9 Graves", "9Graves", "9 Grave", "Graves"]
    # Sub-minimum tokens are still dropped (the endpoint needs 4 chars).
    assert all(len(x) >= 4 for x in q("A B Cd Efgh"))
    # A script change is a word boundary too. Live 2026-07-31: "s a f s带我去た" read as
    # "safs带我去た" (one fragment, conf 0.99) — no separator, no case change and no digit
    # left in the read, so the CJK run is the only query that can still match.
    assert "带我去た" in q("safs带我去た")
    # ...but kana and kanji are ONE class: splitting them would shred a Japanese name
    # into pieces below the 4-char minimum. This one yields no tokens at all — just the
    # read and its tail-trimmed retry.
    assert q("上手くなりたい") == ["上手くなりたい", "上手くなりた"]


def test_candidate_queries_recover_a_name_that_gained_a_space():
    """The mirror of a dropped space, and the one the ladder had no answer for.

    Live 2026-08-03 the glyph-gap space repair mis-aligned on a merged cluster and turned
    a correctly-recognised 'EGO_D3ATH' into 'EGO_D  3ATH'. Every query carried the two
    spaces, so all five came back empty — even though the name gate downstream is
    separator-insensitive and would have accepted the player on sight.
    """
    q = resolver.candidate_queries
    queries = q("EGO_D  3ATH")
    # The de-spaced read is the true name here, and it goes second — behind only the read
    # itself, so the recovery costs one search rather than falling through the ladder.
    assert queries[0] == "EGO_D  3ATH"
    assert queries[1] == "EGO_D3ATH"
    # The gate was never the problem: it already collapses separators.
    assert resolver.name_hit("EGO_D  3ATH", "EGO_D3ATH")
    # A name whose spaces are REAL still leads with the full read, so the de-spaced retry
    # is never reached — it costs a search only when the spacing is already in doubt.
    assert q("Iraq Lobster")[0] == "Iraq Lobster"
    assert "IraqLobster" in q("Iraq Lobster")
    # A read with no whitespace gains no extra query: the de-spaced form dedupes away.
    assert q("Bobette") == ["Bobette", "Bobett"]


def test_resolver_recovers_a_name_whose_space_the_ocr_dropped():
    # End to end for the live case: only a query on one side of the missing space finds
    # the player, and the separator-insensitive gate then accepts them.
    hit = {"fighter_banner_list": [
        {"short_id": "2221305656", "fighter_id": "Iraq Lobster", "master_rating": 1658}]}
    sess = _FakeSession({"fighter_id=Lobster&": hit})   # every other query -> {}
    res = resolver.resolve(
        sess, OcrResult(name="IraqLobster", rating=1658, rating_kind="MR",
                        name_confidence=1.0), Settings(rating_match_tolerance=25))
    assert res.ok and res.short_id == "2221305656"


def test_resolver_window_query_is_strict_on_names():
    # A retry-window query must never latch onto a stranger the window happens to match.
    empty = {"fighter_banner_list": []}
    stranger = {"fighter_banner_list": [
        {"short_id": "NOPE", "fighter_id": "TotallyDifferent", "master_rating": 1500}]}
    sess = _FakeSession({"fighter_id=MiRBlitZKrieC": empty, "litZKrie": stranger})
    res = resolver.resolve(
        sess, OcrResult(name="MiRBlitZKrieC", rating=1504, rating_kind="MR",
                        name_confidence=1.0), Settings(rating_match_tolerance=25))
    assert not res.ok


def test_resolver_parses_live_search_schema():
    # The confirmed live fighter_banner_list node shape: identity nested under
    # personal_info, ratings under favorite_character_league_info, and a decoy
    # short_id=0 inside main_circle.leader that must NOT be picked up.
    node = {
        "personal_info": {"fighter_id": "VScar1221", "short_id": 2423783763,
                          "platform_name": "Steam"},
        "favorite_character_league_info": {"master_rating": 1770, "league_point": 166531,
                                           "league_rank": 36},
        "favorite_character_name": "Sagat",
        "main_circle": {"leader": {"fighter_id": "", "short_id": 0}},
    }
    sess = _FakeSession({"/search/": {"fighter_banner_list": [node]}})
    res = resolver.resolve(sess, OcrResult(name="VScar1221", rating=1760, rating_kind="MR",
                                           name_confidence=0.9), Settings())
    assert res.ok and res.short_id == "2423783763" and res.method == "rating-match"
    assert res.candidate.rating == 1770 and res.candidate.rating_kind == "MR"
    assert res.candidate.character == "Sagat"
    # MR wins over LP; the search URL uses the confirmed params.
    assert "fighter_id=VScar1221" in sess.calls[0] and "page=1" in sess.calls[0]


def test_selected_stat_rows_filters_and_orders():
    bs = {"throw_tech": 0.4, "throw_count": 1.6, "drive_reversal": 0.9,
          "drive_impact": 2.0, "drive_impact_to_drive_impact": 0.2}
    rows = fetcher.selected_stat_rows(
        bs, ["throw_tech", "drive_impact_to_drive_impact", "drive_reversal"])
    # Display order follows BATTLE_STAT_GROUPS, not the selection order.
    assert [(g, lab) for g, lab, _ in rows] == [
        ("Drive Reversals", "Times Used"),
        ("Drive Impacts", "Opp DI Countered With Own"),
        ("Throws", "Throw Escapes"),
    ]
    assert fetcher.selected_stat_rows(bs, []) == []
    assert len(fetcher.selected_stat_rows(bs, None)) == 5   # None -> all present keys
    assert fetcher.selected_stat_rows(None, None) == []


def test_core_seven_stats_are_the_options():
    # The product focuses on these 7 core behaviours (2026-07-18 decision).
    assert fetcher.ALL_STAT_KEYS == [
        "drive_reversal", "drive_parry", "drive_impact", "drive_impact_to_drive_impact",
        "throw_count", "received_throw_count", "throw_tech",
    ]


def test_stat_selection_roundtrip(tmp_path):
    path = tmp_path / "overlay_stats.json"
    # Missing file -> everything selected (the default).
    assert fetcher.load_stat_selection(path) == fetcher.ALL_STAT_KEYS
    fetcher.save_stat_selection(path, ["throw_tech", "bogus_key", "drive_parry"])
    assert fetcher.load_stat_selection(path) == ["throw_tech", "drive_parry"]  # unknown dropped
    fetcher.save_stat_selection(path, [])
    assert fetcher.load_stat_selection(path) == []          # empty is a valid choice
    path.write_text("not json", encoding="utf-8")
    assert fetcher.load_stat_selection(path) == fetcher.ALL_STAT_KEYS


# --------------------------------------------------------------------------- settings store
def _clear_sf6_env(monkeypatch):
    import os

    for key in list(os.environ):
        if key.startswith("SF6_"):
            monkeypatch.delenv(key)


def test_settings_store_env_roundtrip(tmp_path, monkeypatch):
    from sf6_scout import settings_store as ss

    _clear_sf6_env(monkeypatch)
    env = tmp_path / ".env"
    fresh, err = ss.save_changes(
        {"your_fighter_name": "上手くなりたい", "capture_fps": 4}, env_path=env)
    assert err is None
    assert fresh.your_fighter_name == "上手くなりたい" and fresh.capture_fps == 4
    # the file itself round-trips (what the CLI will read next launch)
    again = Settings(_env_file=env)
    assert again.your_fighter_name == "上手くなりたい" and again.capture_fps == 4


def test_settings_store_rolls_back_invalid(tmp_path, monkeypatch):
    from sf6_scout import settings_store as ss

    _clear_sf6_env(monkeypatch)
    env = tmp_path / ".env"
    ss.save_changes({"capture_fps": 4}, env_path=env)
    fresh, err = ss.save_changes({"capture_fps": 999}, env_path=env)  # le=60
    assert fresh is None and err
    assert Settings(_env_file=env).capture_fps == 4   # previous value restored


def test_settings_store_live_vs_restart_classification():
    from sf6_scout import settings_store as ss

    live = Settings()
    fresh = Settings(your_fighter_name="X", capture_backend="mss")
    applied, restart = ss.apply_live(live, fresh, ["your_fighter_name", "capture_backend"])
    assert applied == ["your_fighter_name"] and restart == ["capture_backend"]
    # both land on the LIVE shared instance either way
    assert live.your_fighter_name == "X" and live.capture_backend == "mss"


def test_settings_store_environ_shadow_warning(monkeypatch):
    from sf6_scout import settings_store as ss

    monkeypatch.setenv("SF6_CAPTURE_FPS", "9")
    assert ss.shadowed_by_environ({"capture_fps": 4}) == ["SF6_CAPTURE_FPS"]
    assert ss.shadowed_by_environ({"capture_fps": 9}) == []  # same value: no warning


def test_settings_store_overlay_appearance_roundtrip(tmp_path, monkeypatch):
    from sf6_scout import settings_store as ss

    _clear_sf6_env(monkeypatch)
    env = tmp_path / ".env"
    fresh, err = ss.save_changes(
        {"overlay_scale": 0.7, "overlay_auto_hide_s": 12}, env_path=env)
    assert err is None
    assert fresh.overlay_scale == 0.7 and fresh.overlay_auto_hide_s == 12
    # out-of-range (scale le=1.3) rejects and restores the previous value
    rejected, err2 = ss.save_changes({"overlay_scale": 3.0}, env_path=env)
    assert rejected is None and err2
    assert Settings(_env_file=env).overlay_scale == 0.7


def test_settings_store_capcom_credentials_roundtrip(tmp_path, monkeypatch):
    from sf6_scout import settings_store as ss

    _clear_sf6_env(monkeypatch)
    env = tmp_path / ".env"
    fresh, err = ss.save_changes(
        {"capcom_email": "me@example.com", "capcom_password": "s3cr3t p@ss"}, env_path=env)
    assert err is None
    assert fresh.capcom_email == "me@example.com"
    # the REAL secret must land in .env (not the masked "**********") and round-trip
    assert fresh.capcom_password.get_secret_value() == "s3cr3t p@ss"
    assert "s3cr3t p@ss" in env.read_text(encoding="utf-8")
    assert "**********" not in env.read_text(encoding="utf-8")
    assert Settings(_env_file=env).capcom_password.get_secret_value() == "s3cr3t p@ss"
    # clearing the password (blank) is treated as unset (None), never SecretStr("")
    cleared, err3 = ss.save_changes({"capcom_password": None}, env_path=env)
    assert err3 is None and cleared.capcom_password is None


def test_overlay_scale_and_auto_hide():
    pytest.importorskip("PySide6", reason="overlay is a Qt widget")
    from PySide6.QtWidgets import QApplication

    from sf6_scout.overlay import _WIDTH, OverlayWindow

    _app = QApplication.instance() or QApplication([])  # noqa: F841 - lifetime
    ov = OverlayWindow()
    # the size multiplier drives the card width and is clamped to 0.5–1.3
    ov.set_scale(0.6)
    assert ov._card_width() == max(150, round(_WIDTH * 0.6))
    ov.set_scale(5.0)
    assert ov._scale == 1.3
    # auto-hide arms a single-shot timer only with a card up and seconds > 0
    ov._card = {"name": "X", "battle_stats": {}}
    ov.set_auto_hide_s(9)
    ov._arm_auto_hide()
    assert ov._auto_hide_ms == 9000 and ov._hide_timer.isActive()
    ov.set_auto_hide_s(0)
    ov._arm_auto_hide()
    assert not ov._hide_timer.isActive()
    ov.deleteLater()


# --------------------------------------------------------------------------- tray / auto-hide
def test_compact_pure_helpers():
    pytest.importorskip("PySide6", reason="compact helpers live beside the Qt widgets")
    from sf6_scout.compact import should_autohide, title_matches

    assert title_matches("STREET FIGHTER 6", "Street Fighter 6")
    assert title_matches("Street Fighter 6  (DirectX 12)", "street fighter 6")
    assert not title_matches("Untitled - Notepad", "Street Fighter 6")
    assert not title_matches(None, "x") and not title_matches("x", "")
    # auto-hide rule: game foreground AND a scout session running
    assert should_autohide(True, True)
    assert not should_autohide(True, False)
    assert not should_autohide(False, True)


def test_overlay_stage_badge_replaces_confirmed():
    pytest.importorskip("PySide6", reason="overlay is a Qt widget")
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication

    from sf6_scout.overlay import OverlayWindow

    _app = QApplication.instance() or QApplication([])  # noqa: F841 - lifetime
    ov = OverlayWindow()
    ov.setAttribute(Qt.WA_DontShowOnScreen, True)
    # detection preview: identity only, badge 'opponent detected', body says fetching
    ov.show_card({"name": "Edge_Case", "rating": 1500, "rating_kind": "MR",
                  "_stage": "detected"})
    assert ov._stage == "detected"
    assert ("note", "fetching data…") in [(l[0], l[1]) for l in ov._lines()]
    # fetched card (default stage): full body, no 'fetching' note
    ov.show_card({"name": "Edge_Case", "rating": 1500, "rating_kind": "MR",
                  "battle_stats": {"throw_count": 2.5}})
    assert ov._stage == "fetched"
    assert all(l[1] != "fetching data…" for l in ov._lines())
    assert not hasattr(ov, "set_confirmed")  # the confirmed badge is gone for good
    ov.hide_card()
    ov.deleteLater()


def test_controller_emits_detected_preview_before_resolve():
    pytest.importorskip("PySide6", reason="controller is a QObject")
    from PySide6.QtWidgets import QApplication

    from sf6_scout.app import ScoutController

    _app = QApplication.instance() or QApplication([])  # noqa: F841 - lifetime
    db = _temp_db()
    ctl = ScoutController(_FakeSession({}), db, Settings(_env_file=None))
    cards: list[dict] = []
    ctl.cardReady.connect(cards.append)
    # strong OCR read, nothing cached, search finds nothing -> the preview card must
    # still have fired the moment the opponent was detected
    ctl.on_opponent_detected(OcrResult(name="Edge_Case", rating=1500, rating_kind="MR",
                                       name_confidence=0.9))
    assert cards and cards[0]["_stage"] == "detected"
    assert cards[0]["name"] == "Edge_Case" and cards[0]["rating"] == 1500
    db.close()


def test_settings_page_identity_fill_and_switch_intent():
    pytest.importorskip("PySide6", reason="settings page is a Qt widget")
    from PySide6.QtWidgets import QApplication

    from sf6_scout.settings_page import SettingsPage

    _app = QApplication.instance() or QApplication([])  # noqa: F841 - lifetime
    page = SettingsPage(Settings(_env_file=None, your_fighter_name="TypedByHand"))
    # a detected id + name fills both fields (one lookup covers the whole identity)
    page.set_identity("2761268143", "上手くなりたい")
    assert page.values()["your_cfn_id"] == "2761268143"
    assert page.values()["your_fighter_name"] == "上手くなりたい"
    # a blank means "not found" and must never wipe what the user typed
    page.set_identity("999", "")
    assert page.values()["your_fighter_name"] == "上手くなりたい"
    assert page.values()["your_cfn_id"] == "999"
    # switching accounts is an explicit intent — editing the fields can't do it
    fired: list[str] = []
    page.switchAccountRequested.connect(lambda: fired.append("switch"))
    page._btn_switch.click()
    assert fired == ["switch"]
    page.deleteLater()


def test_settings_page_refresh_button_targets_the_name_not_the_id():
    """The PLAYER button re-reads the Fighter NAME: the CFN id is fixed for the account,
    the name is a copy of something the player can change in-game."""
    pytest.importorskip("PySide6", reason="settings page is a Qt widget")
    from PySide6.QtWidgets import QApplication

    from sf6_scout.settings_page import SettingsPage

    _app = QApplication.instance() or QApplication([])  # noqa: F841 - lifetime
    page = SettingsPage(Settings(_env_file=None, your_fighter_name="OldName",
                                 your_cfn_id="2761268143"))
    fired: list[str] = []
    page.refreshNameRequested.connect(lambda: fired.append("refresh"))
    page._btn_refresh.click()
    assert fired == ["refresh"]

    # An edit the user has in flight elsewhere on the form...
    page._game_title.setText("Practice Window")
    # ...survives a refresh, and the new name is NOT reported as pending: it came from
    # the account and is already saved, so APPLY has nothing left to do with it.
    page.adopt_identity("2761268143", "NewName")
    assert page.values()["your_fighter_name"] == "NewName"
    assert page.collect_changes() == {"game_window_title": "Practice Window"}
    # set_identity is the other half of the pair — an unconfirmed guess, offered for the
    # user to keep with APPLY, so that one *does* stay pending.
    page.set_identity("2761268143", "Guess")
    assert page.collect_changes()["your_fighter_name"] == "Guess"
    page.deleteLater()


def test_control_window_constructs_and_syncs_scouting():
    # Construction smoke: catches wiring to removed widgets (the old hide button);
    # ControlWindow is otherwise never instantiated by the suite.
    pytest.importorskip("PySide6", reason="control window is a Qt widget")
    from PySide6.QtWidgets import QApplication

    from sf6_scout.control import ControlWindow

    _app = QApplication.instance() or QApplication([])  # noqa: F841 - lifetime
    db = _temp_db()
    win = ControlWindow(db, Settings(_env_file=None))
    assert win.hide_to_tray_on_close is False  # app opts in only when a tray exists
    win.set_scouting(True)
    assert not win._btn_start.isEnabled() and win._btn_stop.isEnabled()
    win.set_scouting(False)
    assert win._btn_start.isEnabled() and not win._btn_stop.isEnabled()
    win.deleteLater()
    db.close()


def test_close_prompt_text_matches_actual_state():
    """The prompt must not promise "scouting continues" when nothing was started."""
    pytest.importorskip("PySide6", reason="lives beside the control window")
    from sf6_scout.control import close_prompt_text

    assert "Scouting continues" in close_prompt_text(True)
    idle = close_prompt_text(False)
    assert "continues" not in idle and "stays ready" in idle


def test_tray_tooltip_and_menu_state():
    pytest.importorskip("PySide6", reason="tray is a Qt object")
    from PySide6.QtWidgets import QApplication

    from sf6_scout.tray import ScoutTray, tooltip_text

    assert tooltip_text("IDLE", None) == "SF6 Live Scout — idle"
    assert tooltip_text("RESOLVING", None) == "SF6 Live Scout — RESOLVING"
    assert tooltip_text("IN-MATCH", "HUNG") == "SF6 Live Scout — vs HUNG (IN-MATCH)"

    _app = QApplication.instance() or QApplication([])  # noqa: F841 - lifetime
    tray = ScoutTray()
    # start enabled / stop disabled at rest; flipped while scouting
    assert tray._act_start.isEnabled() and not tray._act_stop.isEnabled()
    tray.set_scouting(True)
    assert not tray._act_start.isEnabled() and tray._act_stop.isEnabled()
    # menu intents surface as signals (what app.py wires the lifecycle to)
    fired: list[str] = []
    tray.startRequested.connect(lambda: fired.append("start"))
    tray.quitRequested.connect(lambda: fired.append("quit"))
    tray._act_start.trigger()  # disabled while scouting — must NOT fire
    tray.set_scouting(False)
    tray._act_start.trigger()
    exit_action = tray._menu.actions()[-1]
    assert exit_action.text() == "Exit"  # Windows tray convention, not "Quit"
    exit_action.trigger()
    assert fired == ["start", "quit"]
    tray.set_opponent({"name": "HUNG"})
    tray.set_state("IN-MATCH")
    assert "vs HUNG" in tray._icon.toolTip()
    tray.hide()


def test_data_route_url_preserves_query():
    from sf6_scout.ratelimit import RateLimiter
    from sf6_scout.session import BrowserSession

    sess = BrowserSession(Settings(), RateLimiter(0, 0, 1, 2, 5))
    base = "https://www.streetfighter.com/6/buckler"
    assert sess._data_route_url(f"{base}/profile/123/play", "BID") == (
        f"{base}/_next/data/BID/en/profile/123/play.json")
    assert sess._data_route_url(
        f"{base}/fighterslist/search/result?fighter_id=Ryu&page=1", "BID") == (
        f"{base}/_next/data/BID/en/fighterslist/search/result.json?fighter_id=Ryu&page=1")


def test_chromium_launch_args_hidden_mode():
    from sf6_scout.session import chromium_launch_args

    hidden = chromium_launch_args(headless=False, hide_browser=True)
    assert "--window-position=-32000,-32000" in hidden
    assert "--disable-backgrounding-occluded-windows" in hidden
    # headless (hide is moot) or hide disabled: no off-screen positioning
    for args in (chromium_launch_args(True, True), chromium_launch_args(False, False)):
        assert not any(a.startswith("--window-position") for a in args)
        assert "--no-first-run" in args  # base args always present


def test_hide_browser_config_defaults():
    s = Settings(_env_file=None)
    # Headless can never work against Buckler's WAF — headed+hidden is the default.
    assert s.headless is False
    assert s.hide_browser is True


# --------------------------------------------------------------------------- login gate
def test_is_login_url_treats_capcom_mypage_as_signed_in():
    """Regression: cid.capcom.com/ja/mypage/ is where a SUCCESSFUL login lands.

    It shares the host with the login form, so a host-only check called it "still logging
    in", the finalize hop that mints buckler_id never fired, and every credential login
    hung until timeout with the browser window stuck on screen.
    """
    from sf6_scout.session import BrowserSession

    is_login = BrowserSession._is_login_url
    assert not is_login("https://cid.capcom.com/ja/mypage/")
    assert not is_login("https://cid.capcom.com/en/mypage")
    # the login flow itself still reads as login
    assert is_login("https://cid.capcom.com/ja/login/?guidedBy=web")
    assert is_login("https://auth.cid.capcom.com/oauth/authorize?x=1")
    # Buckler's own pages never count (the /login clause must not catch them)
    assert not is_login("https://www.streetfighter.com/6/buckler/")
    assert not is_login("https://www.streetfighter.com/6/buckler/profile/123/play")
    assert not is_login("")


def test_own_id_candidates_never_returns_a_stranger():
    """Which pageProps field holds *your* short_id is unconfirmed, so several are offered
    and the caller validates. The hard rule: only "me"-shaped sources, because the home
    page is full of other players' ids and adopting one silently is the worst outcome."""
    from sf6_scout.session import own_id_candidates

    # the top-level identity slot wins, then common.loginUser (Buckler's own name for the
    # viewer), then common.user, then a me-marked node
    props = {
        "sid": "2761268143",
        "common": {"loginUser": {"short_id": 3000000009}, "user": {"short_id": 3000000001}},
        "panel": {"is_me": True, "short_id": "3000000002"},
    }
    assert own_id_candidates(props) == [
        "2761268143", "3000000009", "3000000001", "3000000002"]
    # the logged-out static home render: loginUser carries no id, so nothing is claimed
    assert own_id_candidates({"common": {"loginUser": {"flg": False}}}) == []
    # rankings/featured players: an id beside fighter_id or personal_info is NOT mine
    rankings = {"fighter_banner_list": [
        {"personal_info": {"fighter_id": "SomeoneElse", "short_id": 1234567890}},
        {"fighter_id": "AlsoNotMe", "short_id": 1234567891},
    ]}
    assert own_id_candidates(rankings) == []
    # junk shapes: no ids, no crash
    assert own_id_candidates({"sid": "", "common": {"sid": "abc"}}) == []
    assert own_id_candidates({"sid": 12}) == []          # too short to be a short_id
    assert own_id_candidates({}) == [] and own_id_candidates(None) == []


def test_own_id_from_profile_page():
    """Buckler's home page stopped publishing the signed-in user's id (2026-07-31), which
    left a fresh install unable to learn its own. The account's own profile page still
    shows it, three ways over."""
    from sf6_scout.session import own_id_from_profile_page as from_page

    auth_url = "https://www.streetfighter.com/6/buckler/profile/auth"
    # 1. the landed URL, if /profile/auth redirects — no parsing, no language
    assert from_page(
        "https://www.streetfighter.com/6/buckler/profile/2761268143", "", []) == "2761268143"
    # 2. the line printed on the page, as a human reads it
    page = ("Profile\nRenownedGrandDemon\nPC 上手くなりたい\n"
            "User Code:2761268143\nShoryuken moves are tough")
    assert from_page(auth_url, page, []) == "2761268143"
    assert from_page(auth_url, "ユーザーコード：2761268143", []) == "2761268143"
    assert from_page(auth_url, "user code 2761268143", []) == "2761268143"
    # 3. what this page's own tabs agree on, when there is no text to read
    tabs = ["/6/buckler/profile/2761268143/play",
            "/6/buckler/profile/2761268143/battlelog/rank",
            "/6/buckler/profile/999999/play"]          # a passer-by, mentioned once
    assert from_page(auth_url, "", tabs) == "2761268143"
    # ...but agreement means agreement: a tie or a single mention proves nothing, and
    # guessing here would adopt a stranger's identity as your own.
    assert from_page(auth_url, "", ["/6/buckler/profile/111111/play"]) is None
    assert from_page(auth_url, "", ["/profile/111111/a", "/profile/222222/b",
                                    "/profile/111111/c", "/profile/222222/d"]) is None
    # the placeholder the 2026-07-31 render actually serves is not an id
    assert from_page(auth_url, "", ["/6/buckler/profile/auth",
                                    "/6/buckler/profile/0/avatar?room=1"]) is None
    assert from_page("", "", []) is None and from_page(None, None, None) is None


def test_login_page_signal_separates_rejection_from_human_step():
    from sf6_scout.session import login_page_signal

    # a real rejection: surfaced (whitespace collapsed) so the gate can explain itself
    assert login_page_signal("  The email or password\n is incorrect. ") == (
        "reject", "The email or password is incorrect.")
    # human-in-the-loop steps must NOT end the wait — they reveal the window instead
    for text in ("Please complete the CAPTCHA",
                 "Enter the verification code we emailed you",
                 "認証コードを入力してください"):
        assert login_page_signal(text) == ("human", "")
    # empty / too-short / whole-page scrapes are not usable messages
    for text in ("", None, "x", "e" * 301):
        assert login_page_signal(text) == (None, "")


# --------------------------------------------------------------- the login wait loop
#
# Every test below drives the REAL BrowserSession._await_auth_cookie. The failures they
# lock down were all one shape: the app waiting on a human who could not act — told to
# finish a verification step in a window that was off-screen, or given a deadline shorter
# than an emailed code takes to arrive, or having the half-filled page navigated away.
# A stall like that is invisible in production (the dialog just spins), so it has to be
# impossible here.


class _LoopPage:
    """The Capcom page the loop is watching: a URL, the nodes on screen, and when the
    session cookie appears. ``wait_for_timeout`` advances the test clock, so a fifteen-
    minute wait runs in microseconds and every branch is deterministic."""

    class _Loc:
        def __init__(self, text):
            self._text = text

        @property
        def first(self):
            return self

        def is_visible(self):
            return self._text is not None

        def text_content(self, timeout=None):
            return self._text

    def __init__(self, clock, url, nodes=None, cookie_after=None):
        self.clock, self._url = clock, url
        self.nodes = nodes or {}
        self.cookie_after = cookie_after
        self.navigations = []

    @property
    def url(self):
        return self._url

    def wait_for_timeout(self, ms):
        self.clock[0] += ms / 1000.0

    def goto(self, url, **kw):
        self.navigations.append(url)
        self._url = url

    def locator(self, sel):
        return self._Loc(self.nodes.get(sel))

    def evaluate(self, *a, **kw):
        return None


def _login_loop(monkeypatch, page, clock, *, hwnds=(), findable=True):
    """A BrowserSession wired to ``page``, with winctl and the clock faked out.

    ``hwnds`` is what the startup park captured (empty = it lost the title race);
    ``findable`` is whether re-finding the window on demand works. Returns the session
    and a list that records every window action taken.
    """
    import types as _types

    from sf6_scout import session as _S

    events: list[str] = []
    monkeypatch.setattr(_S.winctl, "find_windows", lambda *a, **k: [7] if findable else [])
    monkeypatch.setattr(_S.winctl, "reveal_window",
                        lambda h, *a, **k: (events.append("reveal"), True)[1])
    monkeypatch.setattr(_S.winctl, "hide_window",
                        lambda h, *a, **k: (events.append("hide"), True)[1])
    monkeypatch.setattr(_S, "time", _types.SimpleNamespace(
        monotonic=lambda: clock[0], sleep=lambda *_: None))

    start = clock[0]

    class _Ctx:
        def cookies(self):
            after = page.cookie_after
            return ([{"name": "buckler_id", "value": "x"}]
                    if after is not None and clock[0] - start >= after else [])

    s = _S.BrowserSession.__new__(_S.BrowserSession)
    s._page, s._context, s._hidden_hwnds = page, _Ctx(), list(hwnds)
    s.headless = False
    s.settings = _types.SimpleNamespace(resolved_browser_profile_dir="p", hide_browser=True)
    return s, events


def _armed():
    """The parameters the credential path passes: errors armed late, window parked."""
    from sf6_scout.session import BrowserSession

    return dict(detect_errors_after_s=BrowserSession._ERROR_GRACE_S,
                reveal_after_s=BrowserSession._REVEAL_AFTER_S)


def _S_HUMAN_STEP_MAX_S():
    from sf6_scout.session import _HUMAN_STEP_MAX_S

    return _HUMAN_STEP_MAX_S


_OTP = "input[autocomplete='one-time-code']"
_LOGIN_URL = "https://cid.capcom.com/ja/login/"


def test_reveal_refinds_the_window_the_startup_park_missed(monkeypatch):
    """The park captures the window handle once, off a 2s race between document.title
    and the native title. Losing that race used to be permanent: reveal walked the empty
    list, did nothing, and said nothing — while the window sat at --window-position
    -32000,-32000. Users were told to finish a CAPTCHA in a window that could not exist,
    and waited out the whole timeout."""
    clock = [1000.0]
    page = _LoopPage(clock, _LOGIN_URL, {_OTP: ""}, cookie_after=200)
    s, events = _login_loop(monkeypatch, page, clock, hwnds=(), findable=True)

    res = s._await_auth_cookie(180.0, **_armed())
    assert res.ok and "reveal" in events            # re-found, not abandoned
    assert s._hidden_hwnds == [7]                   # ...and remembered, so the re-hide works


def test_login_never_waits_on_a_window_it_cannot_show(monkeypatch):
    """The invariant, swept over every way the window can go missing: the loop must never
    sit out its timeout while a verification step is up and nothing was revealed. Either
    the window comes on screen, or the attempt fails immediately saying so. Silence is
    the one outcome that is never allowed."""
    for hwnds in ((), (42,)):
        for findable in (True, False):
            clock = [1000.0]
            page = _LoopPage(clock, _LOGIN_URL, {_OTP: ""}, cookie_after=None)
            s, events = _login_loop(monkeypatch, page, clock,
                                    hwnds=hwnds, findable=findable)
            res = s._await_auth_cookie(180.0, **_armed())
            shown = "reveal" in events
            assert not res.ok
            if shown:
                # It was shown; nobody finished it, so the hard cap ends the attempt.
                assert "timed out" in res.message
            else:
                # It could not be shown: say so at once, and name the way out.
                assert "could not be brought on screen" in res.message
                assert "SF6_HIDE_BROWSER" in res.message
                assert clock[0] - 1000.0 < 30.0, "failed fast, not after a silent wait"


def test_a_human_step_does_not_spend_the_login_budget(monkeypatch):
    """180s was the budget for the whole sign-in, and the human's reading of their email
    was charged to it. An emailed code that landed at 200s therefore failed a login that
    was otherwise fine — and the finally re-parked the window mid-typing, then the gate
    blamed the password. The clock runs for us, not for the user."""
    clock = [1000.0]
    page = _LoopPage(clock, _LOGIN_URL, {"input[name*='otp']": ""}, cookie_after=200)
    s, _ = _login_loop(monkeypatch, page, clock, hwnds=(42,))

    res = s._await_auth_cookie(180.0, **_armed())
    assert res.ok, "a code entered past the automated budget is still a valid sign-in"
    assert clock[0] - 1000.0 >= 200.0

    # The roll-forward is bounded: a step nobody ever finishes still ends.
    clock = [1000.0]
    page = _LoopPage(clock, _LOGIN_URL, {"input[name*='otp']": ""}, cookie_after=None)
    s, _ = _login_loop(monkeypatch, page, clock, hwnds=(42,))
    res = s._await_auth_cookie(180.0, **_armed())
    assert not res.ok and "timed out" in res.message
    assert clock[0] - 1000.0 <= _S_HUMAN_STEP_MAX_S() + 5


def test_a_human_step_is_never_navigated_away(monkeypatch):
    """The finalize hop fires on any URL that doesn't look like the login flow — and
    /mypage reads as signed-in, so a verification page served under it had the user's
    half-entered code replaced by Buckler's home every two seconds, four times, then
    failed. Whatever Capcom's URLs do next, a visible code field means don't navigate."""
    clock = [1000.0]
    page = _LoopPage(clock, "https://cid.capcom.com/ja/mypage/auth/device",
                     {_OTP: ""}, cookie_after=200)
    s, _ = _login_loop(monkeypatch, page, clock, hwnds=(42,))

    res = s._await_auth_cookie(180.0, **_armed())
    assert res.ok
    assert page.navigations == [], "the page the user is typing into was navigated away"


def test_a_visible_code_field_outranks_an_unrecognised_message(monkeypatch):
    """_login_page_signal returned on the first error node it could classify and only
    looked at the widgets afterwards. So a 2FA page whose wording isn't in the hint list
    ("Please enter the 6-digit code") was called bad credentials eight seconds in, with
    the code box on screen. A real rejection must still be reported, though — that
    message is the actionable half of a failed sign-in."""
    clock = [1000.0]
    page = _LoopPage(clock, _LOGIN_URL,
                     {"[role='alert']": "Please enter the 6-digit code we sent you.",
                      _OTP: ""}, cookie_after=60)
    s, _ = _login_loop(monkeypatch, page, clock, hwnds=(42,))
    assert s._await_auth_cookie(180.0, **_armed()).ok

    # ...and with no human step on screen, a rejection is still a rejection.
    clock = [1000.0]
    page = _LoopPage(clock, _LOGIN_URL,
                     {"[role='alert']": "The email or password is incorrect."})
    s, _ = _login_loop(monkeypatch, page, clock, hwnds=(42,))
    res = s._await_auth_cookie(180.0, **_armed())
    assert not res.ok and "email or password is incorrect" in res.message
    assert clock[0] - 1000.0 < 30.0, "a wrong password must fail fast, not time out"


def test_an_ordinary_sign_in_still_never_shows_a_window(monkeypatch):
    """The whole point of hidden-browser mode: none of the above may cost a normal
    sign-in its silence."""
    clock = [1000.0]
    page = _LoopPage(clock, _LOGIN_URL, {}, cookie_after=6)
    s, events = _login_loop(monkeypatch, page, clock, hwnds=(42,))

    res = s._await_auth_cookie(180.0, **_armed())
    assert res.ok and events == [], "an uneventful login must not flash a browser window"


def test_login_job_timeouts_outlast_the_wait_they_submit(monkeypatch):
    """The job queue gives up on the browser thread independently of the loop's own
    deadline. If it gave up first the gate would report a failure while the sign-in was
    still running — and leave the thread busy, so the retry hits "browser is busy". Any
    change to the human-step grace has to keep this true."""
    from sf6_scout import session as S

    submitted = []

    s = S.BrowserSession.__new__(S.BrowserSession)
    monkeypatch.setattr(S.BrowserSession, "_submit",
                        lambda self, fn, timeout=90.0: submitted.append(timeout))

    s.login_with_credentials("a@b.c", "pw")
    s.login_interactive()
    assert submitted and all(t > S._HUMAN_STEP_MAX_S for t in submitted)


class _FakeLoginSession:
    """Stands in for BrowserSession in the login gate (no Playwright, no network)."""

    def __init__(self, authed=False, result=None, start_error=None):
        from sf6_scout.session import LoginResult

        self.authed = authed
        self.result = result if result is not None else LoginResult(True, "signed in")
        self.start_error = start_error
        self.calls: list = []

    def start(self) -> None:
        self.calls.append("start")
        if self.start_error:
            raise RuntimeError(self.start_error)

    sign_out_error: str | None = None

    def sign_out(self) -> None:
        self.calls.append("sign_out")
        if self.sign_out_error:
            from sf6_scout.session import BrowserBusyError

            raise BrowserBusyError(self.sign_out_error)
        self.authed = False

    def is_authed(self) -> bool:
        return self.authed

    def login_with_credentials(self, email, password, **_kw):
        self.calls.append(("credentials", email, password))
        return self.result

    def login_interactive(self, *_a, **_kw):
        self.calls.append("interactive")
        return self.result


def test_login_gate_paths(monkeypatch):
    """The three ways in, plus the two ways the gate refuses to let the app launch."""
    pytest.importorskip("PySide6", reason="the login gate is a Qt dialog")
    from PySide6.QtWidgets import QApplication

    from sf6_scout import login as login_mod
    from sf6_scout.session import LoginResult

    _clear_sf6_env(monkeypatch)
    _app = QApplication.instance() or QApplication([])  # noqa: F841 - lifetime

    # .env must never be touched by the suite: record what would have been written.
    saved: list[dict] = []

    def _fake_save(changes, env_path=None):
        saved.append(dict(changes))
        return Settings(_env_file=None, **changes), None

    monkeypatch.setattr(login_mod.settings_store, "save_changes", _fake_save)

    class _SyncDialog(login_mod.LoginDialog):
        """Runs the worker bodies inline, so signal -> slot is synchronous here."""

        def _run(self, fn, *args):
            fn(*args)

    # 1. a still-valid saved session: signed in without the form ever being used
    sess = _FakeLoginSession(authed=True)
    dlg = _SyncDialog(Settings(_env_file=None), sess)
    assert sess.calls == ["start"] and not saved
    assert "restored" in dlg._status.text()
    dlg.deleteLater()

    # 2. saved credentials: submitted unattended, and re-saved on success
    s = Settings(_env_file=None, capcom_email="me@example.com", capcom_password="pw")
    sess = _FakeLoginSession()
    dlg = _SyncDialog(s, sess)
    assert sess.calls == ["start", ("credentials", "me@example.com", "pw")]
    assert saved == [{"capcom_email": "me@example.com", "capcom_password": "pw"}]
    dlg.deleteLater()
    saved.clear()

    # 3. nothing saved: the form waits, and LOG IN needs BOTH fields
    sess = _FakeLoginSession()
    dlg = _SyncDialog(Settings(_env_file=None), sess)
    assert sess.calls == ["start"] and not dlg._busy
    assert not dlg._btn_login.isEnabled()
    dlg._email.setText("player@example.com")
    assert not dlg._btn_login.isEnabled()      # email alone is not enough
    dlg._pwd.setText("hunter2")
    assert dlg._btn_login.isEnabled()
    # opting out of Remember clears any stored pair instead of saving this one
    dlg._remember.setChecked(False)
    dlg._on_login_clicked()
    assert sess.calls[-1] == ("credentials", "player@example.com", "hunter2")
    assert saved == [{"capcom_email": None, "capcom_password": None}]
    assert dlg._settings.capcom_password.get_secret_value() == "hunter2"  # live, not stored
    dlg.deleteLater()
    saved.clear()

    # 4. rejected credentials: the reason is shown, the form comes back, nothing saved
    sess = _FakeLoginSession(result=LoginResult(False, "Capcom says: password incorrect"))
    dlg = _SyncDialog(Settings(_env_file=None, capcom_email="a@b.c", capcom_password="bad"), sess)
    assert not dlg._busy and not saved
    assert dlg._status.text() == "Capcom says: password incorrect"
    assert dlg._status.property("danger") is True
    # the browser-window fallback stays available for exactly this situation — and a
    # sign-in that succeeds there must NOT store the pair Capcom just rejected
    sess.result = LoginResult(True, "signed in")
    dlg._on_manual_clicked()
    assert sess.calls[-1] == "interactive"
    assert not saved
    dlg.deleteLater()

    # 5. the browser never starts: both sign-in paths are dead ends, so is the launch
    sess = _FakeLoginSession(start_error="chromium missing")
    dlg = _SyncDialog(Settings(_env_file=None), sess)
    assert "chromium missing" in dlg._status.text()
    assert not dlg._btn_login.isEnabled() and not dlg._btn_manual.isEnabled()
    dlg.deleteLater()

    # 6. switch mode: signs the old account out, and must NOT auto-submit its saved
    # credentials (that would just sign the same account back in)
    s = Settings(_env_file=None, capcom_email="old@example.com", capcom_password="old")
    sess = _FakeLoginSession(authed=True)
    dlg = _SyncDialog(s, sess, switch_account=True)
    assert sess.calls == ["start", "sign_out"]
    assert dlg._email.text() == "" and dlg._pwd.text() == ""   # nothing prefilled
    assert not dlg._busy and not dlg._btn_login.isEnabled()
    assert "Signed out" in dlg._status.text()
    assert not saved
    dlg.deleteLater()

    # 7. sign-out refused (browser thread busy): BOTH sign-in paths stay locked, because
    # either one would put the user back into the account they're trying to leave — and
    # typing credentials must not quietly re-enable LOG IN
    sess = _FakeLoginSession(authed=True)
    sess.sign_out_error = "the browser is still busy with an earlier request"
    dlg = _SyncDialog(Settings(_env_file=None), sess, switch_account=True)
    assert dlg._blocked and not dlg._busy
    assert "could not sign out" in dlg._status.text()
    dlg._email.setText("new@example.com")
    dlg._pwd.setText("pw")
    assert not dlg._btn_login.isEnabled() and not dlg._btn_manual.isEnabled()
    dlg._on_login_clicked()                      # even a forced click is a no-op
    assert sess.calls == ["start", "sign_out"]   # never attempted a login
    dlg.deleteLater()


def test_winctl_graceful_on_bad_input():
    from sf6_scout import winctl

    # Find with a sentinel no real window carries — empty, never raises.
    assert winctl.find_windows("sf6-test-no-such-window-9f3a") == []
    assert winctl.find_windows("") == []
    # hwnd 0 / stale hwnd: refused politely on and off Windows.
    assert winctl.hide_window(0) is False
    assert winctl.reveal_window(0) is False
    # The reveal invariant `sf6-scout doctor` asserts: no window is never "usable".
    assert winctl.window_state(0) is None
    assert winctl.is_usable(0) is False


# --------------------------------------------------------------------------- poller
def test_poller_picks_opponent_side():
    props = {
        "replay_list": [
            {
                "player1_info": {"player": {"short_id": "ME"}},
                "player2_info": {"player": {"short_id": "OPP"}},
            }
        ]
    }
    assert poller.latest_opponent_short_id(props, "ME") == "OPP"
    # opponent on the other side too
    props["replay_list"][0]["player1_info"]["player"]["short_id"] = "OPP2"
    props["replay_list"][0]["player2_info"]["player"]["short_id"] = "ME"
    assert poller.latest_opponent_short_id(props, "ME") == "OPP2"


def test_poller_empty():
    assert poller.latest_opponent_short_id({}, "ME") is None


def test_poll_once_distinguishes_its_three_outcomes(caplog):
    """A bare None meant "no replay yet", "the page served nothing" and "the fetch threw"
    all at once, so a poller that had never worked looked like a quiet one. Live: the
    battle-log route stopped carrying pageProps, and nothing said so."""
    import logging

    class _Session:
        def __init__(self, result):
            self._result = result

        def get_page_props(self, _url):
            if isinstance(self._result, Exception):
                raise self._result
            return self._result

    replay = {"player1_info": {"player": {"short_id": "ME"}},
              "player2_info": {"player": {"short_id": "OPP"}}}
    with caplog.at_level(logging.INFO, logger="poller"):  # get_logger uses bare names
        assert poller.poll_once(_Session({"replay_list": [replay]}), "ME", "rank") == "OPP"
        assert not caplog.records                      # the happy path stays quiet

        caplog.clear()
        assert poller.poll_once(_Session({}), "ME", "rank") is None
        assert "carried no pageProps" in caplog.text   # the live failure, now named

        caplog.clear()
        assert poller.poll_once(_Session({"common": {}}), "ME", "rank") is None
        assert "no usable replay yet" in caplog.text   # served, but nothing to read

        caplog.clear()
        assert poller.poll_once(_Session(RuntimeError("boom")), "ME", "rank") is None
        assert "poll failed" in caplog.text


# --------------------------------------------------------------------------- ratelimit
def test_ratelimit_backoff_and_breaker():
    rl = RateLimiter(0, 0, 1.0, 60.0, breaker_threshold=3)
    assert rl.backoff(0) == 1.0
    assert rl.backoff(2) == 4.0
    assert rl.backoff(100) == 60.0  # capped
    assert rl.record_block() is False
    assert rl.record_block() is False
    assert rl.record_block() is True   # trips at threshold
    assert rl.is_open
    with pytest.raises(Exception):
        rl.check()
    rl.reset()
    assert not rl.is_open


# ==========================================================================================
# 2026-08-02 live session: three failed detections in one sitting, five fixes.
# BadGiefPlayer4 -> a stranger's stats; FallenConscript -> no card; FishBird -> unresolved.
# ==========================================================================================
def test_name_hit_rejects_a_stranger_buried_inside_a_contaminated_read():
    """The banner artwork butts up against the name plate — same size, same baseline, a 6px
    gap — so it OCRs as extra glyphs on the end of the name ("BadGiefPlayer4" -> read
    "BadGiefPlayer4EOK"). Contamination lands on an EDGE, so an *interior* match proves
    nothing: accepting one let a real player whose whole name is "Player" win the 8-char
    window query, pass the +/-25 rating gate on a two-point coincidence, and put a
    stranger's stats on the overlay with nothing to signal doubt."""
    assert resolver.name_hit("Player", "BadGiefPlayer4EOK") is False
    assert resolver.name_hit("Bad", "BadGiefPlayer4EOK") is False      # an edge, but tiny
    # ...while every read the guard is *not* aimed at still resolves.
    assert resolver.name_hit("BadGiefPlayer4", "BadGiefPlayer4EOK")    # decor on the tail
    assert resolver.name_hit("FrogLodge", "FFrogLodge")                # icon bled onto the head
    assert resolver.name_hit("FallenConscript", "Conscript")           # read is the shorter one
    assert resolver.name_hit("MiR_BlitZKrieG", "MiRBlitZKrieC")        # separator + clipped glyph
    assert resolver.name_hit("Tomorrow Comes", "Tomorrow Cor")         # truncated mid-glyph


def test_candidate_queries_reach_the_name_under_the_decor():
    """Decor does not append a character, it appends a WORD, so the one-char trim lands three
    glyphs short of the real name while the bare tokens offer somebody else's whole name."""
    q = resolver.candidate_queries("BadGiefPlayer4EOK")
    assert "BadGiefPlayer4" in q, q
    assert q.index("BadGiefPlayer4") < q.index("Player"), q  # specific first: fewer candidates
    # A clean read gains nothing it did not already have: the trimmed head dedupes away and
    # the token order (longest first) is untouched.
    iraq = resolver.candidate_queries("IraqLobster")
    assert iraq[0] == "IraqLobster" and iraq.index("Lobster") < iraq.index("Iraq")


def test_next_data_read_waits_for_attached_not_visible():
    """``#__NEXT_DATA__`` is a <script> tag and script tags are never *visible*, so
    Playwright's default state can never be satisfied — the wait burns its entire timeout on
    a page that has been carrying the data all along. Live 2026-08-02 the page-shape dump
    proved it: tag present, replay fields present, and the read still 'failed' after 3x20s.
    This fallback had therefore never once worked, and every failure also cost the single
    browser thread a minute it owed to the next resolve."""
    import json as _json

    from sf6_scout.session import BrowserSession

    seen: list[dict] = []

    class _Loc:
        def text_content(self):
            return _json.dumps({"props": {"pageProps": {"battle_log": [1]}}})

    class _Page:
        def wait_for_selector(self, selector, **kw):
            seen.append(kw)
            if kw.get("state") != "attached":
                raise TimeoutError(f"{selector} is a script tag; it never becomes visible")

        def locator(self, selector):
            return _Loc()

    s = BrowserSession.__new__(BrowserSession)
    s._page = _Page()
    assert s._read_next_data("https://example/battlelog")["props"]["pageProps"]["battle_log"]
    assert seen and all(kw.get("state") == "attached" for kw in seen)


def test_claim_unresolved_heals_the_orphaned_row():
    """An unresolved row carries no short_id, so get_by_short_id can never reach it. Left
    alone it stays orphaned for the whole session while the poller confirms some *other* row
    for the same player — which is how both 'Conscript' and 'FishBird' ended the 2026-08-02
    session at resolution 0 while the card came from a 75-minute-old blob."""
    db = _temp_db()
    rid = db.record_ocr("Conscript", 1539, "MR", None, 1.0)
    assert db.get_row(rid)["resolution"] == UNRESOLVED

    healed = db.claim_unresolved("2709203796", 10 * 60 * 1000)
    assert healed and healed["id"] == rid
    assert healed["short_id"] == "2709203796" and healed["resolution"] == CONFIRMED
    # Idempotent: the poller re-reports the same opponent every tick until the next match.
    assert db.claim_unresolved("2709203796", 10 * 60 * 1000) is None

    # A row from long before this match must not be swallowed by it.
    stale = db.record_ocr("Ghost", 1400, "MR", None, 1.0)
    db._conn.execute("UPDATE opponents SET first_seen_at=0 WHERE id=?", (stale,))
    db._conn.commit()
    assert db.claim_unresolved("9999999999", 10 * 60 * 1000) is None
    assert db.get_row(stale)["resolution"] == UNRESOLVED
    db.close()


def test_known_short_id_answers_from_this_sessions_own_history():
    """Both live misses were players the app had already scouted and confirmed that session.

    Fuzzy on the name but only with a rating to corroborate it; exact when the rating is
    gone. Each failure satisfies one half: 'Conscript' lost its leading word to a washed-out
    plate but kept MR1539, twelve points off the rating on file for 'FallenConscript';
    'FishBird' lost its rating entirely and read its name perfectly, then drowned in 100
    search candidates with no tiebreaker left.
    """
    pytest.importorskip("PySide6", reason="controller is a QObject")
    from PySide6.QtWidgets import QApplication

    from sf6_scout.app import ScoutController

    _app = QApplication.instance() or QApplication([])  # noqa: F841 - lifetime
    db = _temp_db()
    # Poller-created rows: no OCR name at all, but the fetch wrote the real Fighter ID.
    db.set_stats(db.create_for_short_id("2709203796"),
                 {"name": "FallenConscript", "rating": 1551, "rating_kind": "MR"}, {"r": 1})
    db.set_stats(db.create_for_short_id("2749201247"),
                 {"name": "FishBird", "rating": 1517, "rating_kind": "MR"}, {"r": 1})
    ctl = ScoutController(_FakeSession({}), db, Settings(_env_file=None))

    hit = ctl._known_short_id(OcrResult(name="Conscript", rating=1539, rating_kind="MR"))
    assert hit and hit[0] == "2709203796" and hit[1] == "FallenConscript"

    hit = ctl._known_short_id(OcrResult(name="FishBird", rating=None))
    assert hit and hit[0] == "2749201247"

    # Fuzzy AND ratingless is the one combination that must not match — that is how a
    # mangled read would inherit an unrelated player's row.
    assert ctl._known_short_id(OcrResult(name="Conscript", rating=None)) is None
    # A rating that disagrees outright is not the same player either.
    assert ctl._known_short_id(
        OcrResult(name="Conscript", rating=1200, rating_kind="MR")) is None
    # An unconfirmed guess is not evidence: only CONFIRMED rows may answer.
    guess = db.record_ocr("Someone", 1500, "MR", None, 1.0)
    db.set_resolved(guess, "1111111111", RESOLVED)
    db.set_stats(guess, {"name": "Someone", "rating": 1500, "rating_kind": "MR"}, {})
    assert ctl._known_short_id(OcrResult(name="Someone", rating=1500, rating_kind="MR")) is None
    db.close()


def test_legibility_and_the_clearest_crop_bank():
    """The name region is opaque and reads over the brightest art in the game; what empties
    a crop is the bright flash at the start of the VS moment, landing exactly when the
    trigger fires. It returns a *confident* wrong read (the name missing its whole first
    word came back at conf 1.00), which is why confidence cannot be the filter and the
    pixels have to be."""
    import numpy as np

    from sf6_scout.app import _keep_clearest
    from sf6_scout.ocr import legibility

    clean = np.zeros((40, 200, 3), np.uint8)
    clean[10:30, 20:180] = 255                      # hard strokes
    washed = np.full((40, 200, 3), 250, np.uint8)
    washed[10:30, 20:180] = 245                     # same shape, five levels of contrast
    assert legibility(clean) > 5 * legibility(washed)
    assert legibility(None) == 0.0
    assert legibility(np.empty((0, 0, 3), np.uint8)) == 0.0

    entries: list = []
    assert _keep_clearest(entries, legibility(washed), washed, None, 2) is True
    assert _keep_clearest(entries, legibility(clean), clean, None, 2) is True
    assert [e[0] for e in entries] == sorted((e[0] for e in entries), reverse=True)
    assert _keep_clearest(entries, legibility(washed), washed, None, 2) is False  # none better
    assert len(entries) == 2

    # Crops must be copied: `crop` hands back a view, and the frame behind it is reused.
    frame = np.zeros((40, 200, 3), np.uint8)
    banked: list = []
    _keep_clearest(banked, 1.0, frame[0:20, 0:100], None, 1)
    frame[:] = 255
    assert banked[0][1].max() == 0


def test_legibility_verdict_dates_the_recovery_not_the_peak():
    """"Recovered by frame N" has to mean "clear from here on", because N is what the
    sampler steers by. Reporting the brightest frame instead let the recovery land
    *before* the dip it recovered from — these are real traces from the 2026-08-03
    afternoon session, floor 12, and the old code called the first one "recovered by
    frame 2" and the second "clean from frame 1" with three frames under the floor."""
    from sf6_scout.app import _legibility_verdict

    assert _legibility_verdict([8, 21, 8, 11, 13], 12) == (
        1, "recovered by frame 5")
    assert _legibility_verdict([17, 8, 7, 8, 17], 12) == (
        3, "recovered by frame 5 (frame 1 clean, dip arrived later)")
    # A late relapse pushes the answer out; the peak at #2 is irrelevant to it.
    assert _legibility_verdict([10, 7, 4, 10, 7, 14], 12) == (3, "recovered by frame 6")
    # Never coming back is its own verdict, not "recovered by" the least-bad frame.
    assert _legibility_verdict([9, 11, 4, 8], 12) == (3, "never recovered")
    # No dip at all is not this line's business, and an empty trace must not IndexError.
    assert _legibility_verdict([16, 13, 12], 12) is None
    assert _legibility_verdict([], 12) is None


def test_writable_paths_follow_the_install_kind(monkeypatch, tmp_path):
    """A packaged build cannot keep its state next to the working directory.

    Windows hands a double-clicked exe whatever cwd its shortcut carries — often
    System32 — so `./data` would land somewhere arbitrary and `.env` would be searched for
    somewhere the user never put it. From source, though, the relative paths are exactly
    right, and changing them would move every developer's data. So: identical to before
    when running from a checkout, LOCALAPPDATA when frozen."""
    import sys
    from pathlib import Path

    from sf6_scout import config as cfg

    monkeypatch.delattr(sys, "frozen", raising=False)
    assert cfg.app_root() == Path()
    # The point of returning Path() rather than Path.cwd(): these stay *relative*, byte
    # for byte what they were before this existed.
    assert cfg.app_root() / "data" == Path("data")
    assert cfg.default_env_file() == Path(".env")
    s = cfg.Settings()
    assert s.data_dir == Path("data") and s.calibration_dir == Path("calibration")

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert cfg.app_root() == tmp_path / cfg.APP_DIR_NAME
    assert cfg.default_env_file() == tmp_path / cfg.APP_DIR_NAME / ".env"
    frozen = cfg.Settings()
    assert frozen.data_dir == tmp_path / cfg.APP_DIR_NAME / "data"
    assert frozen.data_dir.is_absolute()

    # First launch of a packaged build: the app folder does not exist yet, and .env.touch()
    # would raise rather than create it.
    from sf6_scout import settings_store as ss

    assert not cfg.app_root().exists()
    fresh, err = ss.save_changes({"capture_fps": 5})
    assert err is None and fresh is not None
    assert cfg.default_env_file().exists()


def test_read_rating_does_not_binarize_the_plate():
    """Otsu needs a bimodal crop and the rating plate is a translucent panel over the
    character render, which often is not. Scored on the 24 rating crops of the 2026-08-02
    session, binarizing was never better and twice worse — it returned None where the plain
    path read the value, and one of those two was that session's third failed detection."""
    import inspect

    src = inspect.getsource(ocr.read_rating)
    assert "binarize=False" in src, "read_rating must not binarize"
    # A low-contrast plate: white-ish text on a near-white panel. Otsu splits the background
    # gradient instead of the strokes and the median blur removes what is left.
    import numpy as np

    plate = np.full((58, 260, 3), 246, np.uint8)
    plate[20:40, 10:60] = 232
    plate[20:40, 70:120] = 232
    assert ocr.preprocess(plate, upscale=2.0, binarize=True).std() > 0     # sanity
    keeps = ocr.preprocess(plate, upscale=2.0, binarize=False)
    assert keeps.min() < keeps.max(), "the plain path must preserve the strokes"
