"""Promote a saved detection dump into the committed read-regression corpus.

The read path decides two things that no synthetic test can put real pressure on: **which
side of the VS screen is you**, and **what the opponent's plate says**. Both are functions
of real game pixels — a name half-eaten by banner art, your own Fighter ID come back
damaged, a rating over a bright costume — and both got cheaper to get wrong on 2026-08-05,
when the read stopped covering for itself by reading everything twice over
(``CaptureWorker._read_plates``).

So a dump that ever mattered belongs here. This stores the **crops** — the whole input to
everything up to the search, ~570KB against the 2.2MB frame beside them — plus the reads
the recogniser actually returned for each one, and ``test_detection_corpus`` picks the case
up automatically.

Why the reads are stored and not just the pixels: re-running the recogniser costs ~0.7s a
crop, which would put the suite in the minutes and make it depend on an OCR install. With
the reads on file the test can drive the real scheduling, aggregation, side-identification
and opponent-pick logic over real-world text in milliseconds. The crops stay for the other
job — replaying the actual recogniser after an upscale, engine or preprocessing change,
which is what ``tools/replay_detection.py`` is for.

Usage
-----
    PYTHONPATH=src python tools/add_detection_case.py <dump-dir> [<dump-dir> ...]
    PYTHONPATH=src python tools/add_detection_case.py --all
    PYTHONPATH=src python tools/add_detection_case.py <dump-dir> --you left

``--all`` sweeps every dump this installation has kept, which on a packaged build is
``%LOCALAPPDATA%\\sf6-scout\\data\\debug``. The "which side is you" label is derived from
``SF6_YOUR_FIGHTER_NAME`` and printed for review; ``--you`` overrides it when the derivation
is what you are trying to capture as wrong.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from sf6_scout.capture import imread_unicode  # noqa: E402
from sf6_scout.config import Settings  # noqa: E402
from sf6_scout.ocr import (  # noqa: E402
    OcrAggregator,
    engine_for,
    identify_self,
    pick_opponent,
    recognize_regions,
)

CORPUS = Path(__file__).resolve().parent.parent / "tests" / "corpus" / "detection"
MANIFEST = CORPUS / "cases.json"
SIDES = ("left", "right")
FIELDS = ("name", "rating")

_NOTE = (
    "Ground truth for the VS-screen read, one case per detection dump. Each case dir holds "
    "the crops the recogniser was given, clearest first ('-2', '-3' are the later ones); "
    "'reads' is what it returned for each, so test_detection_corpus can drive the real "
    "scheduling and side-identification logic without an OCR engine. Crops are PNG and must "
    "stay lossless — unlike the trigger's anchor bands, JPEG artifacts would change the "
    "text. 'you' and 'opponent' are derived from your_fighter_name and were cross-checked "
    "against the pre-2026-08-05 symmetric read, which agreed on all 40. Add cases with "
    "tools/add_detection_case.py."
)


def _crop_order(path: Path) -> int:
    """Dumps write the clearest crop unsuffixed and later ones '-2', '-3'."""
    m = re.search(r"-(\d+)\.png$", path.name)
    return int(m.group(1)) if m else 1


def _crop_files(dump: Path, side: str, field: str) -> list[Path]:
    return sorted(dump.glob(f"{side}-{field}*.png"), key=_crop_order)


def read_case(dump: Path, engine, settings: Settings) -> dict | None:
    """OCR every crop in ``dump`` and work out what the app would make of it."""
    reads: dict[str, dict] = {}
    aggs = {side: OcrAggregator() for side in SIDES}
    for side in SIDES:
        names = _crop_files(dump, side, "name")
        ratings = _crop_files(dump, side, "rating")
        if not names and not ratings:
            continue
        for i in range(max(len(names), len(ratings), 1)):
            name_img = imread_unicode(names[i]) if i < len(names) else None
            rating_img = imread_unicode(ratings[i]) if i < len(ratings) else None
            one = recognize_regions(
                name_crop=name_img, rating_crop=rating_img, character_crop=None,
                engine=engine, upscale=settings.ocr_upscale, rating_kind_hint="MR",
            )
            aggs[side].add(one)
            if i < len(names):
                reads[names[i].name] = {"name": one.name,
                                        "conf": round(one.name_confidence, 4)}
            if i < len(ratings):
                reads[ratings[i].name] = {"rating": one.rating, "kind": one.rating_kind,
                                          "conf": round(one.rating_confidence, 4)}
    if not reads:
        return None

    aggregate = {side: aggs[side].best() for side in SIDES}
    you = identify_self({s: aggregate[s].name for s in SIDES}, settings.your_fighter_name)
    picked = pick_opponent(aggregate,
                           your_name=None if you else settings.your_fighter_name,
                           your_side=you or settings.your_side)
    opponent = None
    if picked is not None:
        label, res = picked
        opponent = {"side": label, "name": res.name, "rating": res.rating,
                    "kind": res.rating_kind}
    return {"dir": dump.name, "you": you, "opponent": opponent, "reads": reads}


def store(dump: Path, case: dict) -> None:
    """Copy the crops in beside the manifest. The frame is deliberately left behind."""
    dest = CORPUS / case["dir"]
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    for side in SIDES:
        for field in FIELDS:
            for path in _crop_files(dump, side, field):
                shutil.copy2(path, dest / path.name)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dumps", type=Path, nargs="*", help="data/debug/<timestamp> directories")
    ap.add_argument("--all", action="store_true",
                    help="every dump this installation has kept")
    ap.add_argument("--you", choices=SIDES,
                    help="override the derived 'which side is you' label")
    args = ap.parse_args()

    dumps = list(args.dumps)
    if args.all:
        root = Path(os.environ.get("LOCALAPPDATA", "")) / "sf6-scout" / "data" / "debug"
        if not root.is_dir():
            root = Settings().data_dir / "debug"
        dumps += sorted(p for p in root.iterdir() if p.is_dir())
    if not dumps:
        print("nothing to add — pass a dump directory or --all")
        return 2

    s = Settings()
    print(f"your_fighter_name={s.your_fighter_name!r}  upscale={s.ocr_upscale}  "
          f"{len(dumps)} dump(s)")
    engine = engine_for(s.ocr_engine, s.ocr_lang, s.ocr_fallback_lang_list,
                        s.ocr_min_confidence)

    manifest = (json.loads(MANIFEST.read_text(encoding="utf-8"))
                if MANIFEST.exists() else {"_note": _NOTE, "cases": []})
    manifest["_note"] = _NOTE
    manifest["your_fighter_name"] = s.your_fighter_name

    added = 0
    for dump in dumps:
        if not dump.is_dir():
            print(f"  skip {dump} — not a directory")
            continue
        case = read_case(dump, engine, s)
        if case is None:
            print(f"  skip {dump.name} — no crops in it")
            continue
        if args.you:
            case["you"] = args.you
        store(dump, case)
        manifest["cases"] = [c for c in manifest["cases"] if c["dir"] != case["dir"]]
        manifest["cases"].append(case)
        added += 1
        opp = case["opponent"]
        print(f"  {case['dir']}  you={case['you'] or '-':5} "
              f"opponent={(opp['side'], opp['name'], opp['rating']) if opp else 'DROPPED'}")
        sys.stdout.flush()

    manifest["cases"].sort(key=lambda c: c["dir"])
    CORPUS.mkdir(parents=True, exist_ok=True)
    MANIFEST.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
                        encoding="utf-8")
    identified = sum(1 for c in manifest["cases"] if c["you"])
    print(f"\n{added} added; corpus now {len(manifest['cases'])} cases, "
          f"{identified} of them identifying a side "
          f"(left {sum(1 for c in manifest['cases'] if c['you'] == 'left')}, "
          f"right {sum(1 for c in manifest['cases'] if c['you'] == 'right')})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
