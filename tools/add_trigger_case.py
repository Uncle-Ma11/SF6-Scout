"""Promote a saved detection frame into the committed trigger-regression corpus.

The trigger is the one decision in this app that no unit test could reach: it is a
template match against real game pixels, and every way it can be wrong looks like
ordinary code that passes. It shipped firing in the training room because the suite
only checked that the templates *load* and *rescale* — never that they fire on a VS
screen and stay quiet anywhere else.

So when a user reports a false trigger (or a missed match), the fix is not finished
until the frame that caused it is in ``tests/corpus/trigger``. Point this at the dump
the app already saved and it stores the anchor band — the only strip the trigger
looks at, ~70KB instead of a 2.6MB frame — plus a ground-truth label, and
``test_trigger_corpus`` picks it up automatically.

Usage
-----
    PYTHONPATH=src python tools/add_trigger_case.py <dump-dir>   --vs      "Master ranked VS banner"
    PYTHONPATH=src python tools/add_trigger_case.py <shot.png>   --not-vs  "training pause menu"

Takes either a ``data/debug/<timestamp>`` dump directory — on a packaged build, under
``%LOCALAPPDATA%\\sf6-scout\\data\\debug`` — or a plain full-screen screenshot. Both
appear in reports, and a screenshot is what you get when someone catches a screen the
app never fired on and so never dumped.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from sf6_scout.capture import (  # noqa: E402
    AnchorMatcher,
    crop,
    imread_unicode,
    load_reference,
    regions_from_reference,
)
from sf6_scout.config import Settings  # noqa: E402

CORPUS = Path(__file__).resolve().parent.parent / "tests" / "corpus" / "trigger"
MANIFEST = CORPUS / "cases.json"


def _load_manifest() -> dict:
    if MANIFEST.exists():
        return json.loads(MANIFEST.read_text(encoding="utf-8"))
    return {
        "_note": "Ground truth for the loading-screen trigger, one anchor band per case. "
                 "Bands are stored at their capture height (see source_height) because the "
                 "matcher scales its templates by it; a resized band would not measure the "
                 "live path. Add cases with tools/add_trigger_case.py.",
        "cases": [],
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("source", type=Path,
                    help="a data/debug/<timestamp> directory, or a full-screen screenshot")
    truth = ap.add_mutually_exclusive_group(required=True)
    truth.add_argument("--vs", action="store_true", help="this IS a VS screen (must fire)")
    truth.add_argument("--not-vs", action="store_true",
                       help="this is NOT a VS screen (must stay quiet)")
    ap.add_argument("screen", help="what the screen actually is, in a few words")
    ap.add_argument("--name", help="corpus filename stem (default: the source's own name)")
    args = ap.parse_args()

    frame_path = (args.source / "frame.jpg") if args.source.is_dir() else args.source
    frame = imread_unicode(frame_path) if frame_path.exists() else None
    if frame is None:
        print(f"no readable frame at {frame_path}")
        return 2
    h, w = frame.shape[:2]

    ref_path = Settings().find_reference()
    ref = load_reference(ref_path) if ref_path else None
    if not ref:
        print("no packaged reference.json to take the anchor band from")
        return 2
    regions = regions_from_reference(ref, w, h)
    if regions.anchor is None or regions.anchor.roi is None:
        print("the reference carries no anchor roi")
        return 2

    import cv2  # lazy, same as the package

    band = crop(frame, regions.anchor.roi)
    gray = cv2.cvtColor(band, cv2.COLOR_BGR2GRAY) if band.ndim == 3 else band
    CORPUS.mkdir(parents=True, exist_ok=True)
    stem = args.name or (args.source.name if args.source.is_dir() else args.source.stem)
    name = f"{'vs' if args.vs else 'not-vs'}-{stem}.jpg"
    cv2.imencode(".jpg", gray, [cv2.IMWRITE_JPEG_QUALITY, 85])[1].tofile(str(CORPUS / name))

    # Report what the CURRENT trigger says, so a case that is being added because it is
    # wrong is visibly wrong the moment it lands.
    m = AnchorMatcher(
        [Path(ref_path).parent / n for n in regions.anchor.all_templates],
        roi=None,  # the band IS the roi
        threshold=regions.anchor.threshold,
        source_height=regions.anchor.source_height, frame_height=h,
        require_both_sides=regions.anchor.require_both_sides)
    lo, ro = m.side_scores(gray)
    fires = m.matches(gray)

    manifest = _load_manifest()
    manifest["cases"] = [c for c in manifest["cases"] if c["file"] != name]
    manifest["cases"].append({
        "file": name,
        "fires": bool(args.vs),
        "screen": args.screen,
        "capture_height": h,
        "scores_when_added": [round(lo, 3), round(ro, 3)],
    })
    manifest["cases"].sort(key=lambda c: (not c["fires"], c["file"]))
    MANIFEST.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
                        encoding="utf-8")

    verdict = "as expected" if fires == bool(args.vs) else "** DISAGREES WITH THE TRIGGER **"
    print(f"added {name}  ({args.screen})")
    print(f"  sides {lo:.3f} / {ro:.3f}   fires={fires}   want={bool(args.vs)}   {verdict}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
