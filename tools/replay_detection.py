"""Replay a saved detection dump through the live read -> gate -> resolve chain, offline.

A detection dump (``data/debug/<timestamp>/``) holds the exact crops the recogniser was
given, so a live failure stays reproducible long after the match: the pixels are the whole
input to everything up to the search. Point this at one and it reports, stage by stage,
what the *current* code does with it.

What a single dump can and cannot settle:

  * It CAN settle the read, the legibility gate, the query ladder, and whether the
    session-history lookup answers — every stage that is a pure function of those pixels.
  * It CANNOT settle whether a washed plate would have cleared. That needs a *later* frame
    from the same loading screen, and only one frame per detection is ever saved. The
    frame-sampling fix is the one thing here that a dump cannot prove; the live log line
    ("plates: ... N frame(s) sampled") is what reports on it.

Usage
-----
    PYTHONPATH=src python tools/replay_detection.py data/debug/20260802-155526
    PYTHONPATH=src python tools/replay_detection.py <dump> --known FallenConscript:2709203796:1551

``--known NAME:SHORT_ID:RATING`` seeds this session's history with a player already
scouted and battle-log-confirmed, which is what the history lookup is allowed to consult.
Pass it to reproduce a re-encounter; leave it off to see a first encounter.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from sf6_scout import resolver  # noqa: E402
from sf6_scout.capture import imread_unicode  # noqa: E402
from sf6_scout.config import Settings  # noqa: E402
from sf6_scout.db import Database  # noqa: E402
from sf6_scout.ocr import (  # noqa: E402
    OcrAggregator,
    engine_for,
    identify_self,
    legibility,
    pick_opponent,
    recognize_regions,
)

SIDES = ("left", "right")


def _load_all(dump: Path, side: str, field: str) -> list[tuple[str, object]]:
    """Every crop of this plate that the app READ, clearest first.

    The live loop OCRs ``capture_frames_per_detection`` crops of the *opponent's* plate and
    keeps the highest-confidence read across all of them, so the text that reached the card
    can come from any one — the clearest is merely the first tried. Dumps written before
    2026-08-03 saved only that one, which is why replaying the 'EGO_D  3ATH' corruption
    returned the *correct* name: the crop that produced the bad read had never been written
    to disk.

    A side holding one name crop and no rating is the player's own: since 2026-08-05 that
    plate is read once, to identify the side, and never scouted. Replaying what is on disk
    therefore reproduces the live read on both sides without needing to know which was which.
    """
    def index(p: Path) -> int:
        m = re.search(r"-(\d+)\.png$", p.name)
        return int(m.group(1)) if m else 1   # the unsuffixed file is the clearest

    out = []
    for p in sorted(dump.glob(f"{side}-{field}*.png"), key=index):
        img = imread_unicode(p)
        if img is not None and getattr(img, "size", 0):
            out.append((p.name, img))
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dump", type=Path, help="a data/debug/<timestamp> directory")
    ap.add_argument("--known", action="append", default=[],
                    metavar="NAME:SHORT_ID:RATING",
                    help="seed session history with a confirmed player (repeatable)")
    args = ap.parse_args()
    dump: Path = args.dump
    if not dump.is_dir():
        print(f"no such dump directory: {dump}")
        return 2

    s = Settings()
    print(f"dump    : {dump}")
    if (dump / "reads.txt").exists():
        for line in (dump / "reads.txt").read_text(encoding="utf-8").splitlines():
            print(f"  live  | {line}")

    # --- stage 1: the legibility gate ----------------------------------------------
    print(f"\n[1] legibility gate (floor {s.ocr_legibility_floor})")
    crops: dict = {}
    for side in SIDES:
        for field in ("name", "rating"):
            entries = _load_all(dump, side, field)
            crops[(side, field)] = entries
            if not entries:
                print(f"      {side}-{field}: <not in this dump>")
                continue
            for fname, img in entries:
                score = legibility(img)
                verdict = "ok" if score >= s.ocr_legibility_floor else "WASHED -> resample"
                print(f"      {fname:26} {score:6.1f}   {verdict}")

    # --- stage 2: the actual read ----------------------------------------------------
    print(f"\n[2] OCR ({s.ocr_engine}, lang={s.ocr_lang}) on those exact crops")
    engine = engine_for(s.ocr_engine, s.ocr_lang, s.ocr_fallback_lang_list,
                        s.ocr_min_confidence)
    reads = {}
    for side in SIDES:
        agg = OcrAggregator()
        names, ratings = crops[(side, "name")], crops[(side, "rating")]
        per_crop = []
        # Pair them exactly as the live loop does, so the aggregate below is the same
        # object the card was built from.
        for i in range(max(len(names), len(ratings), 1)):
            n = names[i] if i < len(names) else ("-", None)
            rt = ratings[i] if i < len(ratings) else ("-", None)
            one = recognize_regions(
                name_crop=n[1], rating_crop=rt[1], character_crop=None, engine=engine,
                upscale=s.ocr_upscale, rating_kind_hint="MR",
            )
            agg.add(one)
            per_crop.append((n[0], one))
            print(f"      {n[0]:26} name={one.name!r} conf={one.name_confidence:.4f} "
                  f"rating={one.rating_kind or ''}{one.rating}")
        reads[side] = agg.best()
        r = reads[side]
        print(f"      {'-> aggregate':26} name={r.name!r} conf={r.name_confidence:.4f} "
              f"rating={r.rating_kind or ''}{r.rating}")
        # The signature of the 2026-08-03 corruption: the winning text is NOT the one the
        # clearest crop produced, because confidence is scored before the spacing pass
        # rewrites the text and the aggregator keeps the highest confidence regardless.
        if per_crop and r.name and per_crop[0][1].name != r.name:
            print(f"      {'':26} ** winner came from a later crop; clearest read "
                  f"{per_crop[0][1].name!r} **")

    # Which side is the player — the question the live read answers *first*, on one name
    # per side, so it can then skip that plate (see CaptureWorker._read_plates). Replayed
    # here on the aggregate rather than on the probe crop, which is the same thing whenever
    # the dump came from the asymmetric read: that side has only the one crop.
    me = (identify_self({side: reads[side].name for side in SIDES}, s.your_fighter_name)
          or (s.your_side if s.your_side in SIDES else None))
    print(f"      {'-> you are':26} {me or '<unsettled — both plates read in full>'}"
          f"   (your_fighter_name={s.your_fighter_name!r})")
    picked = pick_opponent(reads,
                           your_name=None if me else s.your_fighter_name,
                           your_side=me or s.your_side)
    if picked is None:
        print("      -> no readable side; the detection would be dropped")
        return 1
    label, ocr = picked
    print(f"      -> opponent = {label} side: {ocr.name!r} "
          f"{ocr.rating_kind or ''}{ocr.rating}")

    # --- stage 3: what the resolver would ask the search ------------------------------
    print("\n[3] search ladder for that read")
    for i, q in enumerate(resolver.candidate_queries(ocr.name or "")):
        print(f"      {i}: {q!r}{'   (full read)' if i == 0 else ''}")

    # --- stage 4: the session-history lookup -----------------------------------------
    print("\n[4] session history (consulted before any network call)")
    fd, path = tempfile.mkstemp(suffix=".sqlite3")
    os.close(fd)
    db = Database(Path(path))
    db.start_session("rank", None)
    for spec in args.known:
        name, short_id, rating = spec.split(":")
        db.set_stats(db.create_for_short_id(short_id),
                     {"name": name, "rating": int(rating), "rating_kind": "MR"}, {"seed": 1})
        print(f"      on file: {name!r} -> {short_id} (MR{rating}, battle-log confirmed)")
    if not args.known:
        print("      on file: nothing (first encounter)")

    from PySide6.QtWidgets import QApplication  # noqa: PLC0415

    from sf6_scout.app import ScoutController  # noqa: PLC0415
    _app = QApplication.instance() or QApplication([])  # noqa: F841 - lifetime
    ctl = ScoutController(None, db, s)
    hit = ctl._known_short_id(ocr)
    if hit:
        print(f"      -> RESOLVED locally to {hit[0]} ({hit[1]!r}) — no search, no wait")
    else:
        print("      -> no local answer; falls through to the search ladder above, "
              "and to the poller if that misses")
    db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
