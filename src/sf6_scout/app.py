"""Orchestration: the state machine + worker threads, wired through Qt signals/slots.

Threads (plan §12):
  - Qt main thread            — control window + overlay (GUI only)
  - browser thread            — Playwright (owned by BrowserSession)
  - capture/OCR worker thread — detect loading screen, OCR regions -> opponentDetected
  - poller worker thread      — ~10s battle-log poll -> pollOpponent
  - controller thread         — the data-flow brain (resolve/fetch/reconcile)

Workers only *emit* signals; the controller reacts on its own thread (so blocking
network calls never touch the GUI). Updates flow back to the overlay/control window as
queued signals.

State machine (plan §5):
  IDLE -> CAPTURED/OCR -> RESOLVING -> FETCHING -> DISPLAYING -> (new screen) IDLE
  POLLER (always-on) confirms or corrects the displayed opponent; covers OCR misses.
"""

from __future__ import annotations

import shutil
import sys
import threading
import time

from PySide6.QtCore import (
    Q_ARG,
    QAbstractNativeEventFilter,
    QMetaObject,
    QObject,
    Qt,
    QThread,
    QTimer,
    Signal,
    Slot,
)
from PySide6.QtWidgets import QApplication

from . import fetcher, poller, resolver, settings_store
from .capture import (
    AnchorMatcher,
    Regions,
    crop,
    imwrite_unicode,
    make_capturer,
    resolve_regions,
)
from .compact import ForegroundWatcher, should_autohide
from .tray import ScoutTray, make_app_icon
from .config import Settings
from .db import CONFIRMED, RESOLVED, Database
from .log import get_logger
from .ocr import (
    OcrAggregator,
    OcrResult,
    engine_for,
    identify_self,
    legibility,
    pick_opponent,
    recognize_regions,
)
from .ratelimit import CircuitOpenError
from .session import BrowserSession, SessionExpiredError

log = get_logger("app")

# Canned card for the OVERLAY tab's preview button (values in realistic ranges).
_SAMPLE_CARD = {
    "name": "Sample Opponent", "rating": 1650, "rating_kind": "MR",
    "main_character": "Akuma",
    "battle_stats": {"drive_reversal": 0.6, "drive_parry": 2.4, "drive_impact": 1.1,
                     "drive_impact_to_drive_impact": 0.2, "throw_count": 1.8,
                     "received_throw_count": 1.4, "throw_tech": 0.7},
}


def _keep_clearest(entries: list, score: float, plate, extra, want: int) -> bool:
    """Bank ``plate`` among the clearest crops seen for its slot; True if it improved.

    Crops are *copied*: ``crop`` returns a view into the frame, and holding a view would
    pin the whole 4K frame in memory long after the loop has moved on. ``extra`` rides
    along with the name crop so the character label stays paired with the frame it came
    from. With the gate off every crop scores 0.0, so this degrades to "keep the first
    ``want``" — the pre-legibility behaviour, minus the OCR passes in between.
    """
    if len(entries) >= want and score <= entries[-1][0]:
        return False
    entries.append((score,
                    plate.copy() if plate is not None and plate.size else plate,
                    extra.copy() if extra is not None and extra.size else extra))
    entries.sort(key=lambda e: e[0], reverse=True)
    del entries[want:]
    return True


def _legibility_verdict(trace: list[float], floor: float) -> tuple[int, str] | None:
    """(darkest frame, verdict) for a legibility trace; None when it never dipped.

    "Recovered by frame N" means the first frame from which the trace stays at or above
    the floor for the rest of the sample — i.e. how many frames the sampler has to skip.
    It used to report the *brightest* frame, which can sit before the dip: live at
    16:14:19 that printed "darkest at frame 3, recovered by frame 2", a recovery two
    frames before the thing it recovered from. "Clean from frame 1" was the same mistake
    in the other direction — it only tested frame #1, so `17 8 7 8 17` was called clean
    with three frames under the floor. A clean opening frame is still worth saying,
    because it dates the flash to *after* the trigger, so it rides along as a suffix.
    """
    if not trace or min(trace) >= floor:
        return None
    darkest = trace.index(min(trace)) + 1
    settled = next((i + 1 for i in range(len(trace))
                    if all(v >= floor for v in trace[i:])), None)
    verdict = f"recovered by frame {settled}" if settled else "never recovered"
    if trace[0] >= floor:
        verdict += " (frame 1 clean, dip arrived later)"
    return darkest, verdict


def _legibility_note(kept: dict | None, label: str) -> str:
    """' [name 31 rating 44]' for a dump's reads.txt — blank when nothing was measured."""
    banked = (kept or {}).get(label) or {}
    parts = [f"{field} {entries[0][0]:.0f}"
             for field in ("name", "rating") if (entries := banked.get(field))]
    return f"  [legibility {' '.join(parts)}]" if parts else ""


def _self_note(used: dict | None, label: str, me: str | None) -> str:
    """' [YOU — ...]' for the plate identified as the player's; blank for any other.

    Worth spelling out in the dump because this side is deliberately under-read: a thin
    read here is the design, not a failure, and the count says how thin.
    """
    if label != me:
        return ""
    depth = len(((used or {}).get(label) or {}).get("name") or [])
    return f"  [YOU — {depth} name read(s), no rating, not scouted]"


# =============================================================================
# Capture / OCR worker
# =============================================================================
class CaptureWorker(QObject):
    opponentDetected = Signal(object)  # OcrResult
    screenLeft = Signal()
    status = Signal(str)
    finished = Signal()  # loop exited (stop/error) — used for clean restarts

    def __init__(self, settings: Settings):
        super().__init__()
        self.settings = settings
        self._stop = threading.Event()
        self._running = False

    def request_stop(self) -> None:
        self._stop.set()

    @Slot()
    def start_loop(self) -> None:
        if self._running:
            return
        self._running = True
        self._stop.clear()
        try:
            self._loop()
        except Exception as e:  # noqa: BLE001 - keep the app alive
            log.exception("capture loop crashed: %s", e)
            self.status.emit(f"capture error: {e}")
        finally:
            self._running = False
            self.finished.emit()

    def _first_frame(self, cap, period: float, attempts: int = 30):
        """Grab the first non-None frame, to learn the capture resolution."""
        for _ in range(attempts):
            if self._stop.is_set():
                return None
            frame = cap.grab()
            if frame is not None:
                return frame
            time.sleep(period)
        return None

    def _say(self, message: str) -> None:
        """Tell the status bar *and* the log.

        Every outcome below used to be status-bar only, so a run that stalled left the
        log silent between "loading OCR engine" and whatever happened next — there was no
        way to tell afterwards whether the loop was scouting, had bailed on a missing
        anchor, or was never getting frames (2026-07-31).
        """
        self.status.emit(message)
        log.info("%s", message)

    def _loop(self) -> None:
        # Say so before blocking: loading the models is by far the longest step of a
        # start (measured 2026-07-31: ~6.6s warm, ~26s cold, against 0.35s for the
        # camera and its first frame), and it happens *before* the capturer is created,
        # so a silent status bar makes the whole wait read as the camera being stuck.
        # Only the first Start of a launch pays it — engine_for keeps the engine, so a
        # later Stop/Start is instant unless an OCR setting changed in between.
        self.status.emit(
            f"loading the {self.settings.ocr_engine} OCR engine — the first start after "
            "a launch can take ~30s; the camera opens once it's ready…")
        started = time.monotonic()
        try:
            engine = engine_for(
                self.settings.ocr_engine, self.settings.ocr_lang,
                self.settings.ocr_fallback_lang_list, self.settings.ocr_min_confidence,
            )
        except Exception as e:  # noqa: BLE001 - OCR engine not installed/loadable
            self._say(f"OCR engine '{self.settings.ocr_engine}' unavailable: {e}")
            return
        log.info("OCR engine ready in %.1fs", time.monotonic() - started)

        cap = make_capturer(self.settings.capture_backend)
        log.info("capture backend: %s (requested %s)",
                 type(cap).__name__, self.settings.capture_backend)
        period = 1.0 / max(1, self.settings.capture_fps)
        try:
            # Learn the actual capture resolution, then resolve the reading-area boxes for it
            # (exact calibration if present, else scaled from the normalized reference).
            frame = self._first_frame(cap, period)
            if frame is None:
                self._say("no frames from capture — is SF6 in borderless windowed?")
                return
            h, w = frame.shape[:2]
            regions, source = resolve_regions(self.settings, w, h)
            if regions is None:
                self._say(f"no reading-area for {w}x{h}: {source} (poller still runs)")
                return
            matcher = AnchorMatcher.from_regions(regions, self.settings.calibration_dir)
            if matcher is None:
                self._say(
                    f"reading-area ready ({w}x{h}, {source}) but no trigger anchor — run "
                    "Calibrate to enable the auto-trigger. Poller still runs."
                )
                return
            self._say(f"scouting ({w}x{h}, {source}) — watching for the loading screen…")
            detected = False
            while not self._stop.is_set():
                frame = cap.grab()
                if frame is None:
                    time.sleep(period)
                    continue
                # Strict to fire, loose to stay: `matches` is a decision to spend ~20s of
                # OCR, while `still_showing` only decides whether the screen we already
                # committed to is still up.
                on_screen = (matcher.still_showing(frame) if detected
                             else matcher.matches(frame))
                if on_screen:
                    if not detected:
                        detected = True
                        self._on_screen(cap, frame, regions, matcher, engine)
                else:
                    if detected:
                        detected = False
                        self.screenLeft.emit()
                time.sleep(period)
        finally:
            cap.close()

    # Sampling stops once the plates stop getting clearer, because every extra frame is
    # latency the player pays. Patience is scaled to how dark the frame is, because the two
    # cases want opposite things. A region merely *scoring* low is not damaged at all — the
    # score is a mean over the crop, so a short name in a wide box measures low simply by
    # covering less of it ("flux" 7.2 and "Caea" 9.0 both read perfectly). Waiting on that
    # buys nothing. A frame caught in the VS-onset flash is worth waiting on, and briefly:
    # measured 2026-08-03 across 30 traces, frames #1-#4 are all about equally dark (means
    # 8.9-9.5) and legibility only climbs at #5 (13.3) and #6 (15.6). Both patience values
    # clear that comfortably, so the flash is waited out either way; the split still earns
    # its keep because a merely *short* name never improves at all, and spending the deep
    # budget on one costs 3s of the player's time for a frame that was never coming.
    _STALL_FRAMES = 12          # ~1.5s: probably just a short name, nothing to wait for
    _STALL_FRAMES_DEEP = 25     # ~3.0s: caught in the flash, give it time to pass

    def _on_screen(self, cap, first_frame, regions: Regions, matcher, engine) -> None:
        """Loading screen detected: OCR both sides, pick the opponent.

        Frames are *sampled before they are read*. The name region is opaque — white text
        with a dark outline drawn straight onto the character render — and reads fine over
        the brightest art in the game (the whitest plate on file reads at conf 1.00). What
        destroys a read is a bright effect lasting a few milliseconds at the start of the
        VS moment, which lands exactly when the anchor fires and capture begins. It is a
        timing collision, not a property of the plate, the costume or the stage: live
        2026-08-03 across 30 traces, 29 recover to >=1.5x their darkest frame and not one
        ended below the floor. The dip is not pinned to the opening frame either — in 9 of
        the 30 frame #1 was already clean and the flash arrived after it.

        Catching that flash produces a confidently *wrong* read, not a weak one. Live
        2026-08-02: a name missing its entire leading word came back at conf 1.00 and the
        app resolved nobody; on a later detection the rating came back empty and the
        resolver lost its only tiebreaker. Neither confidence nor the trigger can see it —
        the trigger matches a corner of the screen nowhere near the name — so the only
        defence is to look at the pixels and wait the flash out.

        Measuring a crop is orders of magnitude cheaper than recognising one, so the loop
        grabs frames, scores every plate, and keeps the clearest crops it has seen; the OCR
        budget is then spent on those. A clean screen settles in the first frames and costs
        a tenth of a second — measured, scoring all four regions is 0.8ms against ~1.2s for
        one recognise pass. Note the floor is an early-exit signal, never a rejection: a
        region that never reaches it is still read, because an unreadable name beats no
        name — the resolver and the poller both cope with a bad read, while a detection
        that produced nothing at all is a lost match. It has to work that way regardless,
        because the score cannot tell damage from brevity: it is a mean over the crop, so a
        short name in the wide box scores low while reading perfectly.
        """
        self.status.emit("loading screen — reading opponent…")
        started = time.monotonic()
        want = max(1, self.settings.capture_frames_per_detection)
        floor = self.settings.ocr_legibility_floor
        deadline = started + self.settings.capture_read_budget_s
        # label -> field -> [(score, crop, character_crop)], clearest first, at most `want`
        kept: dict[str, dict[str, list]] = {
            label: {"name": [], "rating": []} for label, _ in regions.sides}
        frame = first_frame
        frames = stalled = 0
        trace: list[float] = []
        while True:
            frames += 1
            improved = False
            worst = float("inf")
            for label, side in regions.sides:
                name_crop, rating_crop = crop(frame, side.name), crop(frame, side.rating)
                char_crop = crop(frame, side.character) if side.character else None
                name_score = legibility(name_crop) if floor > 0 else 0.0
                rating_score = legibility(rating_crop) if floor > 0 else 0.0
                worst = min(worst, name_score, rating_score)
                if _keep_clearest(kept[label]["name"], name_score,
                                  name_crop, char_crop, want):
                    improved = True
                if _keep_clearest(kept[label]["rating"], rating_score,
                                  rating_crop, None, want):
                    improved = True
            trace.append(worst)
            stalled = 0 if improved else stalled + 1
            patience = (self._STALL_FRAMES_DEEP if floor > 0 and worst < floor / 2
                        else self._STALL_FRAMES)
            if self._plates_settled(kept, want, floor):
                break
            if stalled >= patience or time.monotonic() >= deadline:
                break
            time.sleep(0.12)
            nxt = cap.grab()
            if nxt is None or not matcher.still_showing(nxt):
                break  # screen gone — nothing left to wait for
            frame = nxt

        sampled_s = time.monotonic() - started
        reads, used, me, note = self._read_plates(regions, kept, engine)
        if floor > 0:
            # Sampling and recognising are reported separately because they differ by two
            # orders of magnitude and lumping them hid that: one merged number read as if
            # the frame sampler cost seconds. Measured 2026-08-03 — sampling a frame is
            # 123ms (120 of which is the sleep), scoring all four plates 0.8ms, the anchor
            # match 2.2ms; one recognise pass is ~1.2s. OCR is ~90% of time-to-card.
            total_s = time.monotonic() - started
            log.info("plates: %s — %d frame(s) in %.1fs sampling + %.1fs OCR (floor %.0f)",
                     ", ".join(f"{label} {field} {e[0][0]:.0f}" if (e := kept[label][field])
                               else f"{label} {field} -"
                               for label, _ in regions.sides for field in ("name", "rating")),
                     frames, sampled_s, total_s - sampled_s, floor)
            # A dip here is the VS-onset flash, not a washed-out plate: the name region is
            # opaque (white text, dark outline, drawn on the character render) and reads
            # fine over the brightest art in the game. What kills a read is a bright effect
            # at the start of the VS moment, which lands about when the anchor fires. Live
            # 2026-08-03, 30 traces — superseding an earlier 18-trace read of the same day
            # that had the flash confined to frames #1-#2 and gone by #3. It is not: the
            # per-frame means are #1 9.3, #2 8.9, #3 9.4, #4 9.5, #5 13.3, #6 15.6, so it
            # spans the first four frames (~0.4s) and clears around #5. The darkest frame
            # is #3 in 10 of the 30, and in 9 of them frame #1 was clean and the dip only
            # arrived after it. So this line reports *when* the frames were dark, which is
            # what the sampler steers by. The trace prints at one decimal because the
            # indices are computed on the raw scores: rounding to integers used to show
            # "7 7 7 8 -> darkest at frame 3" and leave no way to tell why.
            if (v := _legibility_verdict(trace, floor)) is not None:
                log.info("plate legibility per frame: %s -> darkest at frame %d, %s",
                         " ".join(f"{s:.1f}" for s in trace), v[0], v[1])

        if self.settings.debug_save_detections:
            self._dump_detection(frame, regions, reads, used, me)
        # `me` is the side identification `_read_plates` already had to make, and it is fed
        # in as the answer rather than left for pick_opponent to re-derive from `your_name`.
        # It has to be: the player's plate was read once and the opponent's in full, so
        # re-running the similarity test here would weigh a single read against a deeper one
        # and could hand back the side that was deliberately under-read. The guards that
        # matter are keyed on the side, not the name, and still apply — nothing readable at
        # all is still a drop, and so is "the only side that read is yours".
        picked = pick_opponent(
            reads,
            your_name=None if me else self.settings.your_fighter_name,
            your_side=me or self.settings.your_side,
        )
        if picked is None:
            # Say so in the LOG, not just the status bar. A dropped detection is the one
            # outcome with nothing downstream to leave a trace — no row, no card, no
            # resolver line — so a silent drop is indistinguishable from the trigger never
            # having fired, which is exactly the confusion the 2026-08-04 training-room
            # false triggers caused while they were being diagnosed.
            self._say(f"nothing readable on this screen — dropped (read: {reads}){note}")
            return
        label, best = picked
        log.info("opponent = %s side: name=%r rating=%s%s conf=%.2f  (read: %s)%s",
                 label, best.name, best.rating_kind or "", best.rating, best.confidence,
                 {k: (v.name, v.rating) for k, v in reads.items()}, note)
        self.opponentDetected.emit(best)

    def _read_plates(self, regions: Regions, kept: dict, engine
                     ) -> tuple[dict, dict, str | None, str]:
        """Recognise the banked crops: the opponent's plate in full, the player's barely.

        Returns ``(reads, used, me, note)`` — the per-side aggregate reads, the crops that
        were actually handed to the recogniser (per side and field, clearest first, which
        is what the dump is written from), which side is the player, and a line for the log.

        Recognition is ~90% of time-to-card, and half of it used to go on the player's own
        plate, which no card is ever built from. ``_on_screen`` emits one side; the other
        survives only in a log line. So of that half:

        * the player's own **rating** was read ``capture_frames_per_detection`` times and
          consumed by *nothing*;
        * the player's own **name** was read that many times to answer a single fuzzy
          yes/no — "is this side me?" — which one read settles by a mile. Your own name
          comes back damaged like anyone else's ('上手くなりたい' as '上手くなりたし') and
          still scores ~0.86 where a stranger scores ~0.1.

        Hence the asymmetry: one name read per side to learn who is who, then the opponent
        alone at full depth. At frames=3 that is 7 recognise passes against the symmetric
        read's 12; measured 2026-08-05 over 120 corpus crops at 0.78s a name and 0.61s a
        rating, **8.4s -> 5.0s** (41%). At frames=6 it is 16.8s -> 9.2s (45%) — the probe
        is a fixed two reads, so the deeper the read the better this pays.

        Replayed over the 40 detection dumps on file, the opponent's name and rating come
        back identical on all 40 while recognise passes fall 740 -> 454. The player was on
        the left in 12 of them and the right in 20, which is the constraint that shapes the
        whole ordering: there is no fixed side to skip, only a side to *identify*.

        The order is forced, not chosen: you cannot know which side is yours until you have
        read a name from each, so the cheap question comes first. Its answer is re-derived
        on every detection and cached nowhere — ranked seats the player left or right from
        one match to the next, and ``your_fighter_name`` changes underneath a running
        session when the player renames in game and hits SETTINGS -> Refresh.

        Nothing here can cost a card. When the identification does not settle, both plates
        are read in full and the outcome is exactly what it has always been.
        """
        labels = [label for label, _ in regions.sides]
        aggs = {label: OcrAggregator() for label in labels}
        # Only the crops that were READ, in the order they were read — so entry 0 is still
        # the clearest. The dump is written from this rather than from everything banked,
        # which keeps "the crops on disk are the crops that produced this read" true now
        # that the two sides are read to different depths, and keeps a replay of the dump
        # doing what the live detection did.
        used: dict[str, dict[str, list]] = {
            label: {"name": [], "rating": []} for label in labels}

        def read(label: str, i: int, *, name: bool = True, extras: bool = True) -> None:
            """Recognise crop ``i`` of ``label`` into that side's aggregate.

            ``name=False`` skips a name the probe below has already read (the opponent's
            first crop, which both passes want). ``extras=False`` makes this a probe: the
            name only, because the rating and the character label are worth nothing on a
            plate that is about to turn out to be the player's own.
            """
            banked = kept[label]
            n = banked["name"][i] if i < len(banked["name"]) else (0.0, None, None)
            r = (banked["rating"][i] if extras and i < len(banked["rating"])
                 else (0.0, None, None))
            name_crop = n[1] if name else None
            aggs[label].add(recognize_regions(
                name_crop=name_crop,
                rating_crop=r[1],
                character_crop=n[2] if extras else None,
                engine=engine,
                upscale=self.settings.ocr_upscale,
                rating_kind_hint=regions.rating_kind_hint,
            ))
            for field, entry in (("name", n if name else None), ("rating", r)):
                if entry is not None and entry[1] is not None and entry[1].size:
                    used[label][field].append(entry)

        your_name = (self.settings.your_fighter_name or "").strip() or None
        your_side = self.settings.your_side
        me: str | None = None
        if len(labels) < 2:
            pass                              # a single plate: nothing to tell apart
        elif your_name:
            # A name read per side, and a second one each only when the first two are too
            # close to call. That escalation is what stops one damaged read of your own
            # name from flipping the identification; it costs ~1.6s on the rare screen that
            # needs it, and fired on none of the 40 detections on file.
            for depth in (1, 2):
                if not any(len(kept[label]["name"]) >= depth for label in labels):
                    break
                for label in labels:
                    if len(kept[label]["name"]) >= depth:
                        read(label, depth - 1, extras=False)
                me = identify_self(
                    {label: aggs[label].best().name for label in labels}, your_name)
                if me is not None:
                    break
        elif your_side in ("left", "right"):
            me = your_side                    # configured outright, so it costs no read

        # Full depth for every side that is not the player's — which, when the question went
        # unsettled above, is both of them.
        for label in labels:
            if label == me:
                continue
            for i in range(max(len(kept[label]["name"]), len(kept[label]["rating"]), 1)):
                read(label, i, name=i >= len(used[label]["name"]))

        if me is None:
            note = "  [which side is you: unsettled — both plates read in full]"
        elif aggs[me].frames:
            note = f"  [you = {me}, on {aggs[me].frames} name read(s); your plate skipped]"
        else:
            note = f"  [you = {me} per your_side; your plate not read at all]"
        return {label: agg.best() for label, agg in aggs.items()}, used, me, note

    @staticmethod
    def _plates_settled(kept: dict, want: int, floor: float) -> bool:
        """Enough clear crops banked for every plate to stop sampling."""
        for fields in kept.values():
            for entries in fields.values():
                if len(entries) < want:
                    return False
                if floor > 0 and entries[-1][0] < floor:
                    return False
        return True

    # Detection dumps retained under data/debug. Raised from 12 on 2026-08-02: at ~5 minutes
    # a match, 12 covers barely an hour, and the rotation ate the BadGiefPlayer4 dump while
    # that very failure was still being investigated. A dump is ~2.6MB, so this is ~100MB —
    # cheap next to losing the only copy of a live edge case.
    _DEBUG_KEEP = 40

    def _dump_detection(self, frame, regions: Regions, reads: dict,
                        used: dict | None = None, me: str | None = None) -> None:
        """Save the frame + crops + reads for offline diagnosis of OCR edge cases.

        A confidently-wrong read is invisible in the moment (the resolver just comes
        up empty); the dump turns the next report into a reproducible case. The crops
        saved are the ones actually *read* — which after the legibility pass need not come
        from the frame saved alongside them — so a bad read stays reproducible from the
        exact pixels that produced it. Newest ``_DEBUG_KEEP`` detections are kept,
        best-effort, never fatal.

        That invariant is why this writes ``used`` and not everything the sampler banked.
        The two sides are read to different depths (``_read_plates``), so the player's own
        plate contributes one name crop and no rating — and a dump carrying the crops it
        never read would replay into a *fuller* read than the live one, which is precisely
        the trap the 'EGO_D  3ATH' fix below removed in the other direction. A side that
        appears here with one crop and no rating is the record of that decision."""
        try:
            root = self.settings.data_dir / "debug"
            d = root / time.strftime("%Y%m%d-%H%M%S")
            d.mkdir(parents=True, exist_ok=True)
            imwrite_unicode(d / "frame.jpg", frame)
            for label, side in regions.sides:
                banked = (used or {}).get(label) or {}
                for field, box in (("name", side.name), ("rating", side.rating)):
                    entries = banked.get(field) or []
                    if not entries:
                        # Nothing read for this plate. On the player's side that is the
                        # point and there is nothing to save; anywhere else it means the
                        # sampler banked nothing, and the live frame is the best evidence
                        # available of what the recogniser was looking at.
                        if label != me:
                            imwrite_unicode(d / f"{label}-{field}.png", crop(frame, box))
                        continue
                    # EVERY crop that was read, not just the clearest. The aggregator picks
                    # the highest-confidence read across all `capture_frames_per_detection`
                    # of them, so the winning text can come from any one — saving only the
                    # first made the 2026-08-03 'EGO_D  3ATH' corruption unreproducible:
                    # replaying the dump returned the correct name, because the crop that
                    # actually produced the bad read had never been written to disk.
                    # `-1` keeps the clearest at the plain name the replay tool expects.
                    for i, entry in enumerate(entries):
                        imwrite_unicode(
                            d / (f"{label}-{field}.png" if i == 0
                                 else f"{label}-{field}-{i + 1}.png"), entry[1])
            lines = [
                f"{k}: name={v.name!r} conf={v.name_confidence:.2f} "
                f"rating={v.rating_kind or ''}{v.rating}"
                f"{_self_note(used, k, me)}{_legibility_note(used, k)}"
                if v else f"{k}: <no read>"
                for k, v in reads.items()
            ]
            (d / "reads.txt").write_text("\n".join(lines), encoding="utf-8")
            for old in sorted(p for p in root.iterdir() if p.is_dir())[:-self._DEBUG_KEEP]:
                shutil.rmtree(old, ignore_errors=True)
        except Exception as e:  # noqa: BLE001 - diagnostics must never break scouting
            log.debug("detection debug dump failed: %s", e)


# =============================================================================
# Poller worker
# =============================================================================
class PollerWorker(QObject):
    pollOpponent = Signal(str)
    status = Signal(str)

    def __init__(self, session: BrowserSession, settings: Settings, your_id: str | None):
        super().__init__()
        self.session = session
        self.settings = settings
        self.your_id = your_id
        self._stop = threading.Event()
        self._running = False

    def request_stop(self) -> None:
        self._stop.set()

    @Slot()
    def start_loop(self) -> None:
        if self._running:
            return
        if not self.your_id:
            # Resolve our own id once, here on the poller thread (whoami is thread-safe).
            try:
                self.your_id = self.session.whoami()
            except Exception:  # noqa: BLE001
                self.your_id = None
        if not self.your_id:
            self.status.emit("poller disabled — set SF6_YOUR_CFN_ID (your own profile id).")
            return
        self.status.emit(f"poller active (you = {self.your_id})")
        self._running = True
        self._stop.clear()
        last_seen: str | None = None
        try:
            while not self._stop.is_set():
                sid = poller.poll_once(self.session, self.your_id, self.settings.play_mode)
                if sid and sid != last_seen:
                    last_seen = sid
                    self.pollOpponent.emit(sid)
                # interruptible wait
                self._stop.wait(self.settings.poll_interval_s)
        except Exception as e:  # noqa: BLE001
            log.exception("poller crashed: %s", e)
            self.status.emit(f"poller error: {e}")
        finally:
            self._running = False


# =============================================================================
# Controller (data-flow brain)
# =============================================================================
class ScoutController(QObject):
    cardReady = Signal(dict)
    confirmed = Signal(bool)
    statusMessage = Signal(str)
    stateChanged = Signal(str)
    historyChanged = Signal()

    def __init__(self, session: BrowserSession, db: Database, settings: Settings):
        super().__init__()
        self.session = session
        self.db = db
        self.settings = settings
        self._current_short_id: str | None = None

    def _set_state(self, state: str) -> None:
        self.stateChanged.emit(state)

    # ---- from CaptureWorker ----------------------------------------------
    @Slot(object)
    def on_opponent_detected(self, ocr: OcrResult) -> None:
        self._set_state("OCR")
        cached = self.db.get_cached(ocr.name, ocr.rating)
        if cached and cached.get("short_id") and cached.get("stats"):
            self.statusMessage.emit(f"re-encounter (cached): {ocr.name}")
            self._display(cached["stats"], cached["short_id"])
            return

        row_id = self.db.record_ocr(ocr.name, ocr.rating, ocr.rating_kind,
                                    ocr.character, ocr.confidence)
        if ocr.is_weak(self.settings.ocr_min_confidence):
            self.statusMessage.emit(
                f"weak OCR (conf {ocr.confidence:.2f}) — deferring to poller"
            )
            return

        # Feedback in seconds, not after resolve+fetch: pop the card immediately with
        # the OCR identity ("opponent detected"); the stats land on the same card when
        # the fetch completes ("data fetched").
        self.cardReady.emit({"name": ocr.name, "rating": ocr.rating,
                             "rating_kind": ocr.rating_kind, "_stage": "detected"})

        # Ask this session's own history before asking the network. Every confirmed row
        # carries the opponent's REAL Fighter ID, so a read the OCR mangled today is often
        # already on file under its true spelling. Live 2026-08-02: 'FishBird' had been
        # resolved *and* poller-confirmed 75 minutes earlier, and the second encounter
        # still went to the search, came back with 100 candidates and no rating to break
        # the tie, and resolved to nothing. Local, instant, and the poller still gets the
        # last word.
        known = self._known_short_id(ocr)
        if known:
            short_id, real_name, cached = known
            self.db.set_resolved(row_id, short_id, RESOLVED)
            self.statusMessage.emit(
                f"already scouted this session: {real_name} -> {short_id}")
            if cached:
                self._display(cached, short_id)  # instant; the fetch below refreshes it
            self._fetch_and_display(row_id, short_id)
            return

        self._set_state("RESOLVING")
        try:
            res = resolver.resolve(self.session, ocr, self.settings)
        except SessionExpiredError:
            self.statusMessage.emit("session expired — run `sf6-scout auth`")
            return
        except CircuitOpenError:
            self.statusMessage.emit("network paused (circuit breaker tripped)")
            return
        if not res.ok:
            self.statusMessage.emit(
                f"unresolved: {ocr.name!r} ({res.candidate_count} candidates) — poller will cover it"
            )
            return
        self.db.set_resolved(row_id, res.short_id, RESOLVED)
        self.statusMessage.emit(f"resolved {ocr.name!r} via {res.method} -> {res.short_id}")
        self._fetch_and_display(row_id, res.short_id)

    @Slot()
    def on_screen_left(self) -> None:
        self._set_state("IN-MATCH")  # card stays up through the set

    def _known_short_id(self, ocr: OcrResult) -> tuple[str, str, dict | None] | None:
        """Match this read against a Fighter ID already confirmed in this session.

        Fuzzy on the name — the same test the resolver applies to search candidates — but
        only when a rating is there to corroborate it; with no rating the name has to match
        exactly. The asymmetry is deliberate, and each live failure satisfies one half of
        it: 'Conscript' lost its leading word but kept MR1539, twelve points off the rating
        on file for 'FallenConscript', while 'FishBird' lost its rating outright and read
        its name perfectly. Neither needs the loose case where both are in doubt, and
        allowing it would let one mangled read inherit another player's row.
        """
        if not ocr.name:
            return None
        # The stored rating came from a profile fetched earlier in this session, so it has
        # had time to move; give it more room than the search-candidate tolerance.
        tol = self.settings.rating_match_tolerance * 2
        for row in self.db.known_players():
            stats = row.get("stats") or {}
            real, short_id = stats.get("name"), row.get("short_id")
            if not real or not short_id:
                continue
            if ocr.rating is None:
                if resolver.normalize_name(str(real)) != resolver.normalize_name(ocr.name):
                    continue
            else:
                if not resolver.name_hit(str(real), ocr.name):
                    continue
                known_rating = stats.get("rating")
                known_kind = stats.get("rating_kind")
                if known_rating is None or (known_kind and ocr.rating_kind
                                            and known_kind != ocr.rating_kind):
                    continue
                if abs(int(known_rating) - ocr.rating) > tol:
                    continue
            return str(short_id), str(real), stats
        return None

    # ---- from PollerWorker -----------------------------------------------
    _HEAL_WINDOW_MS = 10 * 60 * 1000  # a VS screen and its battle-log entry, generously

    @Slot(str)
    def on_poll_opponent(self, short_id: str) -> None:
        if not short_id:
            return
        # Heal first. An unresolved OCR row has no short_id, so no lookup below can ever
        # reach it: left alone it stays orphaned for the whole session while the poller
        # confirms some *other* row for the same player. Live 2026-08-02 that happened
        # twice, and both times the card came from the older row's stale blob (75 minutes
        # stale, in the FishBird case) instead of a fresh fetch against the row that the
        # player was actually looking at.
        healed = self.db.claim_unresolved(short_id, self._HEAL_WINDOW_MS)
        if healed:
            log.info("battle-log filled in unresolved read %r -> %s",
                     healed.get("name"), short_id)
            self.historyChanged.emit()
        if short_id == self._current_short_id:
            self.confirmed.emit(True)
            row = self.db.get_by_short_id(short_id)
            if row:
                self.db.set_resolved(row["id"], short_id, CONFIRMED)
                self.historyChanged.emit()
            self.statusMessage.emit("opponent confirmed by battle-log ✓")
            return

        # Authoritative: corrects a bad OCR resolve, or covers an OCR miss.
        self.statusMessage.emit(f"poller authoritative: {short_id} (correcting/driving)")
        row = self.db.get_by_short_id(short_id)
        if row and row.get("stats"):
            self.db.set_resolved(row["id"], short_id, CONFIRMED)
            self._display(row["stats"], short_id)
            self.historyChanged.emit()
            return
        row_id = row["id"] if row else self.db.create_for_short_id(short_id)
        self._fetch_and_display(row_id, short_id)

    # ---- from ControlWindow (re-show a cached card) ----------------------
    @Slot(int)
    def on_reshow(self, row_id: int) -> None:
        row = self.db.get_row(row_id)
        if row and row.get("stats"):
            self._display(row["stats"], row.get("short_id") or "")

    # ---- shared ----------------------------------------------------------
    def _fetch_and_display(self, row_id: int, short_id: str) -> None:
        self._set_state("FETCHING")
        try:
            card, raw = fetcher.fetch_scouting(self.session, short_id)
        except SessionExpiredError:
            self.statusMessage.emit("session expired — run `sf6-scout auth`")
            return
        except CircuitOpenError:
            self.statusMessage.emit("network paused (circuit breaker tripped)")
            return
        except Exception as e:  # noqa: BLE001
            log.exception("fetch failed for %s: %s", short_id, e)
            self.statusMessage.emit(f"fetch failed: {e}")
            return
        stats = card.to_overlay_dict()
        self.db.set_stats(row_id, stats, raw)
        self._display(stats, short_id)
        self.historyChanged.emit()

    def _display(self, stats: dict, short_id: str) -> None:
        self._current_short_id = short_id or None
        payload = dict(stats)
        payload["_stage"] = "fetched"
        self.cardReady.emit(payload)
        self._set_state("DISPLAYING")


# =============================================================================
# Global hotkey (Windows) — toggle the overlay without stealing game focus
# =============================================================================
class _OverlayHotkey(QAbstractNativeEventFilter):
    """Registers Ctrl+Alt+O as a system-wide hotkey and calls ``callback`` when it
    fires — so the player can dismiss/recall the stats card mid-match with the
    keyboard, never touching the mouse or pulling focus off the game.

    Windows-only; a no-op (and never raises) on other platforms or if the combo is
    already claimed. The native-event body is guarded so it can never disturb normal
    message processing.
    """

    _WM_HOTKEY = 0x0312
    _ID = 0xB16  # app-unique hotkey id

    def __init__(self, callback) -> None:
        super().__init__()
        self._cb = callback
        self._registered = False

    def register(self) -> bool:
        if sys.platform != "win32":
            return False
        try:
            import ctypes

            mod_alt, mod_control, mod_norepeat = 0x0001, 0x0002, 0x4000
            vk_o = 0x4F
            ok = ctypes.windll.user32.RegisterHotKey(
                None, self._ID, mod_alt | mod_control | mod_norepeat, vk_o
            )
            self._registered = bool(ok)
        except Exception:  # noqa: BLE001 - hotkey is a convenience, never fatal
            self._registered = False
        return self._registered

    def unregister(self) -> None:
        if not (self._registered and sys.platform == "win32"):
            return
        try:
            import ctypes

            ctypes.windll.user32.UnregisterHotKey(None, self._ID)
        except Exception:  # noqa: BLE001
            pass
        self._registered = False

    def nativeEventFilter(self, event_type, message):  # noqa: N802 - Qt override
        if self._registered and event_type == b"windows_generic_MSG":
            try:
                import ctypes.wintypes

                msg = ctypes.wintypes.MSG.from_address(int(message))
                if msg.message == self._WM_HOTKEY and msg.wParam == self._ID:
                    self._cb()
            except Exception:  # noqa: BLE001 - must never disturb the event loop
                pass
        return False, 0


# =============================================================================
# Application wiring
# =============================================================================
class ScoutApp:
    def __init__(self, settings: Settings, db: Database, session: BrowserSession):
        self.settings = settings
        self.db = db
        self.session = session

        from .control import ControlWindow, QtLogBridge, _QtLogHandler
        from .overlay import OverlayWindow

        self.overlay = OverlayWindow()
        self.control = ControlWindow(db, settings)
        # Seed the overlay with the persisted selection + appearance settings.
        self.overlay.set_stat_selection(self.control.current_stat_selection())
        self.overlay.set_opacity(settings.overlay_opacity)
        self.overlay.set_corner(settings.overlay_corner)
        self.overlay.set_scale(settings.overlay_scale)
        self.overlay.set_auto_hide_s(settings.overlay_auto_hide_s)
        # System-wide Ctrl+Alt+O to dismiss/recall the card mid-match (Windows).
        self._hotkey = _OverlayHotkey(self.overlay.toggle_visible)

        # Tray presence + the game-foreground watcher (GUI auto-hides while playing;
        # only the overlay card stays in-game).
        self.tray = ScoutTray()
        self.control.setWindowIcon(make_app_icon())
        self.watcher = ForegroundWatcher(settings)
        self._scouting = False
        self._pending_capture_restart = False
        # One identity read at a time — Refresh is a button on a rate-limited, WAF-shy
        # session, and an impatient double-click should not become two fetches.
        self._identity_lock = threading.Lock()
        # Debounce for persisting overlay appearance while the slider drags.
        self._overlay_prefs_timer = QTimer()
        self._overlay_prefs_timer.setSingleShot(True)
        self._overlay_prefs_timer.setInterval(800)
        self._overlay_prefs_timer.timeout.connect(self._persist_overlay_prefs)

        # Route logs to the control window's log view.
        import logging

        self._log_bridge = QtLogBridge()
        self.control.attach_log_bridge(self._log_bridge)
        logging.getLogger().addHandler(_QtLogHandler(self._log_bridge))

        # Controller on its own thread.
        self.controller = ScoutController(session, db, settings)
        self._ctrl_thread = QThread()
        self._ctrl_thread.setObjectName("controller")
        self.controller.moveToThread(self._ctrl_thread)

        # Capture worker on its own thread.
        self.capture = CaptureWorker(settings)
        self._cap_thread = QThread()
        self._cap_thread.setObjectName("capture")
        self.capture.moveToThread(self._cap_thread)

        # Poller worker on its own thread (your_id resolved lazily at start).
        self._your_id = settings.your_cfn_id
        self.pollerw = PollerWorker(session, settings, self._your_id)
        self._poll_thread = QThread()
        self._poll_thread.setObjectName("poller")
        self.pollerw.moveToThread(self._poll_thread)

        self._wire()

    def _wire(self) -> None:
        # workers -> controller (auto-queued across threads)
        self.capture.opponentDetected.connect(self.controller.on_opponent_detected)
        self.capture.screenLeft.connect(self.controller.on_screen_left)
        self.pollerw.pollOpponent.connect(self.controller.on_poll_opponent)

        # controller -> GUI  (all receivers are QObjects on the main thread => queued)
        self.controller.cardReady.connect(self.overlay.show_card)
        self.controller.statusMessage.connect(self.control.set_status)
        self.controller.stateChanged.connect(self.control.set_status)
        self.controller.historyChanged.connect(self.control.refresh_history)

        # worker status -> GUI
        self.capture.status.connect(self.control.set_status)
        self.pollerw.status.connect(self.control.set_status)

        # control intents
        self.control.startRequested.connect(self._on_start)
        self.control.stopRequested.connect(self._on_stop)
        self.control.authRequested.connect(self._on_auth)
        self.control.calibrateRequested.connect(self._on_calibrate)
        self.control.reshowRequested.connect(self.controller.on_reshow)
        self.control.statSelectionChanged.connect(self.overlay.set_stat_selection)

        # tray: controller state mirrors into the tooltip; GUI hides while playing
        self.controller.stateChanged.connect(self.tray.set_state)
        self.controller.cardReady.connect(self.tray.set_opponent)
        self.capture.finished.connect(self._on_capture_finished)
        self.watcher.gameForeground.connect(self._on_game_foreground)
        self.control.hideRequested.connect(self._hide_to_tray)
        self.control.quitRequested.connect(self._quit)
        self.tray.showRequested.connect(self._restore)
        self.tray.startRequested.connect(self._on_start)
        self.tray.stopRequested.connect(self._on_stop)
        self.tray.toggleOverlayRequested.connect(self.overlay.toggle_visible)
        self.tray.quitRequested.connect(self._quit)

        # overlay appearance + preview
        self.control.overlayOpacityChanged.connect(self._on_overlay_opacity)
        self.control.overlayCornerChanged.connect(self._on_overlay_corner)
        self.control.overlayPreviewToggled.connect(self._on_overlay_preview)
        self.control.overlayScaleChanged.connect(self._on_overlay_scale)
        self.control.overlayAutoHideChanged.connect(self._on_overlay_auto_hide)

        # settings page: persist/apply + CFN-id detection
        if self.control.settings_page is not None:
            self.control.settings_page.settingsApplied.connect(self._on_settings_applied)
            self.control.settings_page.refreshNameRequested.connect(self._on_refresh_name)
            self.control.settings_page.switchAccountRequested.connect(self._on_switch_account)

        self.watcher.start()

        # System-wide overlay-toggle hotkey (best-effort; Windows only).
        qapp = QApplication.instance()
        if qapp is not None and self._hotkey.register():
            qapp.installNativeEventFilter(self._hotkey)
            log.info("overlay toggle hotkey active: Ctrl+Alt+O")

        # Tray icon: while it exists, closing the window hides the app instead of
        # quitting (quit lives in the tray menu), WireGuard-style.
        if self.tray.available:
            self.tray.show()
            self.control.hide_to_tray_on_close = True
            if qapp is not None:
                qapp.setQuitOnLastWindowClosed(False)
        else:  # pragma: no cover - no tray on this desktop
            log.warning("system tray unavailable — closing the window quits the app")

        self._ctrl_thread.start()
        self._cap_thread.start()
        self._poll_thread.start()

    # ---- control intents (main thread) -----------------------------------
    def _on_start(self) -> None:
        # Kick off both worker loops via queued invocation onto their threads.
        # The poller resolves your_id itself (via whoami) at loop start if it's unset.
        self._scouting = True
        self.tray.set_scouting(True)
        self.control.set_scouting(True)
        QMetaObject.invokeMethod(self.capture, "start_loop", Qt.QueuedConnection)
        QMetaObject.invokeMethod(self.pollerw, "start_loop", Qt.QueuedConnection)
        self.control.set_status("started")

    def _on_stop(self) -> None:
        self._scouting = False
        self.tray.set_scouting(False)
        self.control.set_scouting(False)
        self._pending_capture_restart = False
        self.capture.request_stop()
        self.pollerw.request_stop()
        self.control.set_status("stopped")

    # ---- tray / auto-hide (main thread) ------------------------------------
    def _on_game_foreground(self, foreground: bool) -> None:
        if should_autohide(foreground, self._scouting):
            self._hide_to_tray()

    def _hide_to_tray(self) -> None:
        self.control.hide()
        self.tray.notify_hidden()

    def _restore(self) -> None:
        self.control.showNormal()
        self.control.raise_()
        self.control.activateWindow()

    def _quit(self) -> None:
        qapp = QApplication.instance()
        if qapp is not None:
            qapp.quit()

    # ---- overlay appearance (main thread) ---------------------------------
    def _on_overlay_opacity(self, opacity: float) -> None:
        self.settings.overlay_opacity = opacity
        self.overlay.set_opacity(opacity)
        self._overlay_prefs_timer.start()  # debounce the .env write while dragging

    def _on_overlay_corner(self, corner: str) -> None:
        self.settings.overlay_corner = corner
        self.overlay.set_corner(corner)
        self._overlay_prefs_timer.start()

    def _on_overlay_scale(self, scale: float) -> None:
        self.settings.overlay_scale = scale
        self.overlay.set_scale(scale)
        self._overlay_prefs_timer.start()

    def _on_overlay_auto_hide(self, seconds: int) -> None:
        self.settings.overlay_auto_hide_s = int(seconds)
        self.overlay.set_auto_hide_s(int(seconds))
        self._overlay_prefs_timer.start()

    def _persist_overlay_prefs(self) -> None:
        settings_store.save_changes({
            "overlay_opacity": round(self.settings.overlay_opacity, 2),
            "overlay_corner": self.settings.overlay_corner,
            "overlay_scale": round(self.settings.overlay_scale, 2),
            "overlay_auto_hide_s": int(self.settings.overlay_auto_hide_s),
        })

    def _on_overlay_preview(self, on: bool) -> None:
        if on:
            card = dict(_SAMPLE_CARD)
            card["_stage"] = "fetched"
            self.overlay.show_card(card)
        else:
            self.overlay.hide_card()

    # ---- settings apply (main thread) -------------------------------------
    def _on_settings_applied(self, changes: dict) -> None:
        page = self.control.settings_page
        shadowed = settings_store.shadowed_by_environ(changes)
        fresh, err = settings_store.save_changes(changes)
        if err:
            page.show_result(f"rejected: {err.splitlines()[0]}")
            return
        _applied, restart = settings_store.apply_live(self.settings, fresh, changes)
        if "your_cfn_id" in changes:
            self._your_id = self.settings.your_cfn_id or None
            self.pollerw.your_id = self._your_id
        if "overlay_opacity" in changes:
            self.overlay.set_opacity(self.settings.overlay_opacity)
        if "overlay_corner" in changes:
            self.overlay.set_corner(self.settings.overlay_corner)
        if "overlay_scale" in changes:
            self.overlay.set_scale(self.settings.overlay_scale)
        if "overlay_auto_hide_s" in changes:
            self.overlay.set_auto_hide_s(self.settings.overlay_auto_hide_s)
        page.mark_applied()
        msg = f"saved {len(changes)} setting(s)"
        if shadowed:
            msg += f" — WARNING: OS env vars override {', '.join(shadowed)}"
        if restart and self._scouting:
            msg += " — restarting capture to apply: " + ", ".join(restart)
            self._restart_capture()
        elif restart:
            msg += " (capture-scoped: applies on next Start)"
        page.show_result(msg)
        self.control.set_status(msg)

    def _restart_capture(self) -> None:
        # start_loop's re-entry guard drops calls while the loop is alive, so wait
        # for `finished` before re-invoking (see _on_capture_finished).
        self._pending_capture_restart = True
        self.capture.request_stop()

    def _on_capture_finished(self) -> None:
        if self._pending_capture_restart and self._scouting:
            self._pending_capture_restart = False
            QMetaObject.invokeMethod(self.capture, "start_loop", Qt.QueuedConnection)

    # ---- account identity (who the signed-in account is) -------------------
    # The lookup itself lives in fetcher.detect_identity; what differs per caller is
    # only where an id already on file sits in the candidate order (see its docstring).

    def _persist_identity(self, short_id: str | None, fighter_name: str | None) -> None:
        """Write both identity fields to .env and adopt them live (None clears)."""
        changes = {"your_cfn_id": short_id, "your_fighter_name": fighter_name}
        fresh, err = settings_store.save_changes(changes)
        if err:
            log.warning("could not store your identity: %s", err)
            return
        settings_store.apply_live(self.settings, fresh, changes)
        self._your_id = self.settings.your_cfn_id or None
        self.pollerw.your_id = self._your_id

    def _on_refresh_name(self) -> None:
        """SETTINGS → Refresh: re-read the Fighter name from the account, on demand.

        The third and last trigger of the same read (launch and Switch account are the
        others). It exists because a rename happens between launches: the name the scout
        matches VS screens against is a copy, and this is how the player syncs it without
        restarting. The CFN id needs no such button — it is fixed for the account.
        """
        self._adopt_identity(switched=False, on_demand=True)

    def _on_switch_account(self) -> None:
        """Sign out and re-run the launch gate for a different Capcom ID.

        The gate owns every blocking step (sign-out, browser, login) on its own worker
        thread, so this stays a plain modal call from the GUI thread.
        """
        from .login import require_login

        if not self.control.confirm_switch_account():
            return
        if self._scouting:
            self._on_stop()
        if not require_login(self.settings, self.session, parent=self.control,
                             switch_account=True):
            self.control.set_status(
                "signed out — press Log in to sign in again, or Switch account to retry")
            return
        self._adopt_identity(switched=True)

    def _adopt_identity(self, *, switched: bool, on_demand: bool = False) -> None:
        """Read CFN id + Fighter name off the signed-in account and adopt them.

        The one implementation behind the three moments the identity is re-read: a
        **login** (the launch gate, or a mid-run Log in), **Switch account**, and the
        SETTINGS **Refresh** button. Nothing else re-reads it — in particular the poller
        and the capture loop never touch it, so the name can only change when the player
        asked for it or the account did.

        Both fields belong to the *account*, not to the app. After a switch a leftover
        pair is silently wrong rather than merely stale — the poller would report a
        stranger's matches as yours, and ``pick_opponent`` compares the VS names against
        your Fighter name, so the wrong one makes it scout YOU — hence ``switched``
        rewrites them wholesale, clearing them if the new account can't be read.

        Otherwise nothing is ever *cleared*: an unset CFN id is just unset, and wiping a
        Fighter name because the account couldn't be reached would be vandalism.
        Overwriting one with a name the account confirmed is the opposite — the account is
        what the name is a copy *of*, so a fresh read always wins.

        Safe to call from any thread (``on_demand`` says a human is waiting, which only
        changes the wording).
        """
        if not self._identity_lock.acquire(blocking=False):
            self.controller.statusMessage.emit("already reading your account's identity…")
            return
        page = self.control.settings_page
        self.controller.statusMessage.emit("reading your account's identity…")
        # An id on file is settled — unless the account just changed underneath it, in
        # which case it belongs to the PREVIOUS account and is the thing being replaced.
        known = None if switched else (self.settings.your_cfn_id or None)
        previous = self.settings.your_fighter_name

        def do_adopt() -> None:
            try:
                self._adopt_identity_blocking(
                    page, known=known, previous=previous, switched=switched,
                    on_demand=on_demand)
            finally:
                self._identity_lock.release()

        threading.Thread(target=do_adopt, name="adopt-identity", daemon=True).start()

    def _adopt_identity_blocking(
        self, page, *, known: str | None, previous: str | None,
        switched: bool, on_demand: bool,
    ) -> None:
        """The network half of :meth:`_adopt_identity`, on its worker thread."""
        sid, name = fetcher.detect_identity(self.session, known=known, known_first=True)
        # Only a *confirmed* pair is stored. An unconfirmed candidate is offered in the
        # form for the user to accept with APPLY — writing a guess to .env would be the
        # same silent-wrongness this whole flow exists to prevent.
        if name:
            self._persist_identity(sid, name)
            if page is not None:
                # Targeted, not refresh_from_settings: this can fire while the user is
                # part-way through editing the form, and a full reload would throw those
                # edits away.
                QMetaObject.invokeMethod(page, "adopt_identity", Qt.QueuedConnection,
                                         Q_ARG(str, sid or ""), Q_ARG(str, name))
        elif switched:
            self._persist_identity(None, None)
            if page is not None:
                # Both fields were deliberately cleared, and only a full reload can blank
                # a field (the identity slots refuse to write an empty value).
                QMetaObject.invokeMethod(page, "refresh_from_settings", Qt.QueuedConnection)
        if name:
            # A rename is the case this exists for, and the one the user has no other way
            # to notice — the field just quietly disagrees with the game.
            if previous and previous != name and not switched:
                msg = f"Fighter name updated: {previous} → {name}"
            elif switched:
                msg = f"switched to {name} ({sid})"
            elif on_demand:
                msg = f"Fighter name is already up to date: {name}"
            else:
                msg = f"signed in as {name} ({sid})"
            self.controller.statusMessage.emit(msg)
            return
        if known:
            # We still know who you are; only the re-read failed. Don't send the user to
            # SETTINGS to fix fields that are populated and probably fine.
            self.controller.statusMessage.emit(
                "could not re-read your Fighter name from your account — keeping "
                f"{previous!r} (details in the log)" if previous else
                "could not read your Fighter name from your account (details in the log)")
            return
        if sid and page is not None:
            QMetaObject.invokeMethod(page, "set_identity", Qt.QueuedConnection,
                                     Q_ARG(str, sid), Q_ARG(str, ""))
        self.controller.statusMessage.emit(
            f"is CFN id {sid} yours? confirm it and your Fighter name on SETTINGS, "
            "then APPLY" if sid else
            "could not read your CFN id or Fighter name from the account — set them "
            "on the SETTINGS tab before starting (details in the log)")

    def _on_auth(self) -> None:
        def do_auth() -> None:
            try:
                has_creds = bool(self.settings.capcom_email and self.settings.capcom_password)
                self.controller.statusMessage.emit(
                    "logging in with your saved Capcom ID…" if has_creds
                    else "opening a browser to sign in — complete the Capcom login there…")
                # With credentials we drive the login form (interactive=False -> credential
                # login); without them we open the page for a manual sign-in.
                ok = self.session.ensure_authed(interactive=not has_creds)
                if ok:
                    self.controller.statusMessage.emit("logged in ✓")
                    # A login is one of the moments the identity is re-read — whoever
                    # just signed in owns the name, and after a mid-run re-auth this is
                    # the only chance to notice it changed before the next launch.
                    self._adopt_identity(switched=False)
                elif has_creds:
                    self.controller.statusMessage.emit(
                        "login failed — check your Capcom email/password, or finish it in "
                        "the browser window (a CAPTCHA/2FA may be shown)")
                else:
                    self.controller.statusMessage.emit("login not completed")
            except Exception as e:  # noqa: BLE001
                self.controller.statusMessage.emit(f"login error: {e}")

        threading.Thread(target=do_auth, name="auth", daemon=True).start()

    def _on_calibrate(self) -> None:
        from .calibrate import run_calibration_dialog

        profile = run_calibration_dialog(self.settings, parent=self.control)
        if profile:
            self.control.set_status(f"calibration saved: {profile}")

    # ---- run --------------------------------------------------------------
    def show(self) -> None:
        self.control.show()
        # Re-read the identity on EVERY launch, not just when the CFN id is missing.
        # The id is stable, but the Fighter name is a copy of a value the player can
        # change in-game at any time, and a stale copy is worse than no copy: with a name
        # that matches neither VS-screen side, pick_opponent's "you are the more similar
        # side" test is decided by noise, so the scout reports the wrong player about
        # half the time (live 2026-07-31 — renamed in-game, .env kept the old name and
        # nothing ever refreshed it). With an id on file this is one profile fetch; with
        # none it is the first-run detection this used to do, unchanged.
        self._adopt_identity(switched=False)

    def shutdown(self) -> None:
        self.watcher.stop()
        qapp = QApplication.instance()
        if qapp is not None:
            qapp.removeNativeEventFilter(self._hotkey)
        self._hotkey.unregister()
        self.tray.hide()
        self.capture.request_stop()
        self.pollerw.request_stop()
        for t in (self._cap_thread, self._poll_thread, self._ctrl_thread):
            t.quit()
            t.wait(2000)
        self.session.stop()
        self.db.close()
