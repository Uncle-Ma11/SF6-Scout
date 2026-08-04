# SF6 Live Opponent Scout — developer notes

Player-facing documentation is in the [top-level README](../README.md). This file is for
working on the code. The engineering log — the live-verified finding behind each design
decision, and what each one cost to learn — is in [`../docs/internals.md`](../docs/internals.md),
and it is worth reading before changing anything in `capture.py` or `ocr.py`.

---

## Getting set up

```powershell
git clone <this repo>
cd StreetFessor6
python -m venv .venv; .\.venv\Scripts\Activate.ps1
pip install -e ".[paddle,dev]"
playwright install chromium

$env:PYTHONPATH = "src"; python -m pytest tests/ -q     # 110 tests, ~1.5s
sf6-scout run
```

From a checkout the app keeps `.env`, `data/` and `calibration/` in the **working
directory**. A packaged build uses `%LOCALAPPDATA%\sf6-scout` instead — see
[`config.app_root`](sf6_scout/config.py). This difference matters when reproducing a user's
report: their dumps and logs are not where yours are.

> **A leftover `calibration/<W>x<H>.json` outranks the packaged reference.** If you have one
> from an old session, the app uses it and you are not testing what users run. Check the
> SETTINGS status line, or delete the file.

---

## How it fits together

Five threads, wired with Qt signals; workers only ever *emit*, and the controller does the
blocking work on its own thread so the GUI never stalls. See [`app.py`](sf6_scout/app.py).

```
 capture/OCR worker ─┐                                   ┌─→ overlay card
                     ├─→ controller (resolve → fetch) ───┤
 poller worker ──────┘                                   └─→ control window
```

```
IDLE ──trigger──→ OCR ──→ RESOLVING ──→ FETCHING ──→ DISPLAYING ──→ (screen gone) IDLE
                                  ↑
        poller (always on, ~10s) ─┘   confirms, corrects, or covers a miss entirely
```

| Module | Responsibility |
|---|---|
| [`capture.py`](sf6_scout/capture.py) | Screen grab, the VS-screen trigger (`AnchorMatcher`), region maths |
| [`ocr.py`](sf6_scout/ocr.py) | Preprocess → recognise → parse name/rating, multi-frame voting, `pick_opponent` |
| [`app.py`](sf6_scout/app.py) | Threads, state machine, frame sampling, detection dumps |
| [`resolver.py`](sf6_scout/resolver.py) | OCR name → Buckler's `short_id`, via a query ladder + MR/LP disambiguation |
| [`poller.py`](sf6_scout/poller.py) | Battle-log watch — the authoritative channel |
| [`session.py`](sf6_scout/session.py) | Playwright session; **must be headed**, the WAF 403s all headless Chromium |
| [`db.py`](sf6_scout/db.py) | Per-session SQLite cache, cleared each run |
| [`control.py`](sf6_scout/control.py), [`overlay.py`](sf6_scout/overlay.py), [`settings_page.py`](sf6_scout/settings_page.py) | GUI |
| [`calibrate.py`](sf6_scout/calibrate.py) | The calibration dialog and what it writes |

---

## The two boundaries

Almost every real bug this project has had lives at one of two edges, and **neither is
reachable by testing pure functions**:

1. **Game pixels** — does the trigger fire on a VS screen and stay quiet everywhere else?
2. **Buckler's HTML** — does the page still have the shape the parsers expect?

The suite was 101 tests green while the trigger was firing in the training room, because
every one of those tests checked that the anchor templates *load, rescale and are packaged*
— all true while the trigger was wrong. Guard the boundaries with real captured data, not
more unit tests.

### The trigger corpus

[`tests/corpus/trigger`](../tests/corpus/trigger) holds anchor bands cut from real frames
with a ground-truth label, asserted by `test_trigger_corpus` at 4K **and** downscaled to
1440p/1080p/900p/768p/720p (below 4K the matcher takes a different scaling path).

**A false trigger or a missed match is not fixed until its frame is in there.**

```powershell
# from a dump the app saved (data/debug/<timestamp>/)
python tools/add_trigger_case.py <dump-dir> --not-vs "training pause menu"
# or from a plain screenshot — the only option for a screen that never fired, and so
# never produced a dump
python tools/add_trigger_case.py shot.png --vs "Master ranked VS banner"
```

It stores the band (~70 KB, not a 2.6 MB frame), records the scores, and tells you
immediately if the current trigger disagrees with your label.

### Replaying an OCR failure

A detection dump holds the exact crops the recogniser was given, so a live misread stays
reproducible long after the match:

```powershell
python tools/replay_detection.py data/debug/20260804-123240
```

It reports each stage — legibility gate, per-crop reads, the aggregate, the search-query
ladder, and whether session history would have answered. It cannot tell you whether a
*later* frame would have been cleaner; only the live log line reports on the sampler.

---

## Things that will bite you

Each of these cost a live session to learn. Full accounts in
[`../docs/internals.md`](../docs/internals.md).

- **The trigger needs the points label on BOTH players' lines.** Any-of over the band is not
  enough: the training pause menu draws help text through it and the template — a picture of
  CJK glyphs — scores 0.73 inside that glyph run. Strict to fire, loose to stay
  (`still_showing`); a mid-animation occlusion is no reason to abandon a sampling run.
- **A calibrated profile outranks the packaged reference.** Whatever `calibrate.py` writes
  *becomes* that user's trigger, so it has to be at least as good as the shipped one. It
  reuses the packaged templates inside the operator's band for exactly this reason.
- **The VS flash, not a washed plate.** A bright effect at VS onset lands right when the
  anchor fires and empties the name crop. Confidence cannot see it — a name missing its whole
  first word came back at 1.00 — so frames are scored by stroke energy and the clearest kept.
- **`OcrAggregator.best()` never returns None.** It returns an *empty* result, which is how a
  screen that read nothing still became a detection. Test emptiness on the read, not the
  object.
- **Absence is not an identity.** `(NULL, NULL)` was a valid cache key and matched a
  poller-created row, so a blank read served a stranger's card as a "re-encounter".
- **dxcam hands out one camera per output, not per caller.** A second `create()` returns the
  first camera; whoever calls `release()` first breaks everyone. `_DxcamCapturer` counts
  users.
- **Headless is 403.** Buckler's WAF blocks all headless Chromium. The session is headed and
  hidden off-screen instead.
- **Master only, deliberately.** A fabricated MR lands inside the resolver's tolerance and
  selects a real, wrong player. Unknown is the correct answer — the poller covers it.

---

## Building the distributable

```powershell
python packaging/build.py --zip
```

PyInstaller freezes the app, then two runtime asset trees are copied in beside the exe:
Chromium (from `%LOCALAPPDATA%\ms-playwright`) and the OCR models (from `~/.paddlex`).
Neither can be discovered by PyInstaller — both are normally downloaded on first use, and a
packaged app has no such opportunity. **Build on a machine where the app already works from
source**, because that is where those trees come from.

Only `presets/` ships as loose files inside `_internal/sf6_scout/`; every module is compiled
into the exe. So **a code fix requires a rebuild** — but a change to `presets/reference.json`
can reach an installed build by dropping a copy into
`%LOCALAPPDATA%\sf6-scout\calibration\`, which `Settings.find_reference` prefers.

> That hot-fix path only works when the installed code already understands the keys you are
> changing. An older build silently ignores an unknown key such as `require_both_sides` while
> still honouring `threshold`, which can leave it **looser** than it shipped.

---

## Releasing

1. `python -m pytest tests/ -q` and `ruff check src/ tests/ tools/` clean.
2. Bump `__version__` in [`sf6_scout/__init__.py`](sf6_scout/__init__.py) and `version` in
   `pyproject.toml` together — the log banner prints the former, and it is the first thing
   you will want from a report.
3. Commit, tag `vX.Y.Z`, build, then **run the packaged exe yourself** before handing it out.
   Everything the suite checks is offline; the exe itself is never exercised by it, and its
   worst failure mode is silent — no card appears and testers conclude it doesn't work.
   Thirty minutes of ranked plus two minutes deliberately sitting in the training room.
