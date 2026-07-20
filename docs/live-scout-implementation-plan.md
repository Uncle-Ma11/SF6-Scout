# SF6 Live Opponent Scout — Implementation Plan

A PC desktop tool that, the moment you're matched against an opponent in Street
Fighter 6, **reads who they are off the loading/VS screen and shows their
Buckler's Boot Camp stats live** — overlaid on screen, in time to be useful from
game 1 of a set.

This supersedes `cfn-collector-implementation-guide.md` for the current goal. The
bulk-collection design there is **not** what we're building; however, its
**authenticated session, buildId handling, and single-player fetch** are reused
here almost verbatim.

---

## 0. What this is (and what changed)

| | Original guide (bulk) | **This plan (live scout)** |
| --- | --- | --- |
| Goal | Harvest ~85k players into a dataset | Scout **one** opponent, **live**, per match |
| Driver | Throughput within safe rate | **Latency** — stats on screen during game 1 |
| Discovery | Seed crawler over ranking pages | **OCR the loading screen** → resolve one ID |
| Volume | Thousands of fetches/day | A **handful** of fetches per play session |
| Platform | Any | **Windows PC only** (must capture the game window) |
| Risk profile | Volume/ban risk is the main concern | Volume is benign; **OCR accuracy** is the main risk |

**Core decisions (locked):**
- **Local OCR only** (no cloud, no vision-LLM) — PaddleOCR primary, EasyOCR alt.
- **Disambiguate by MR/LP** read off the loading screen (the screen shows the
  opponent's name + character + MR or LP when a match is found).
- **Hybrid identification:** OCR for *instant* (game 1), battle-log **polling**
  for *authoritative* correction/fallback.
- **Liveness is the top priority.** Everything else bends to "is it on screen in
  time."
- **Stack & GUI:** Python + **PySide6** (Qt) — one toolkit for the click-through
  overlay *and* the control/calibration window.
- **Account:** your **main** logged-in account (benign volume), used for testing.
- **History:** **session-scoped** opponent history, cleared each run.

---

## 1. End-to-end flow

```
                    ┌─────────────────────────── your PC ───────────────────────────┐
 SF6 (foreground) ─▶│ [1] detect "opponent found / loading" screen  (OpenCV match)   │
                    │ [2] capture name + MR/LP + character regions  (dxcam)          │
                    │ [3] OCR regions → {name, rating, character}    (PaddleOCR)      │
                    │           │                                                     │
                    │           ▼                                                     │
                    │ [4] resolve: search Buckler's by name → candidates             │
                    │     pick the one whose MR/LP matches the OCR'd rating           │
                    │           │ short_id                                            │
                    │           ▼                                                     │
                    │ [5] fetch /profile/{short_id}/play (Results) + banner          │
                    │           │                                                     │
                    │           ▼                                                     │
                    │ [6] OVERLAY: win rate, MR, mains, results-vs-YOUR-character     │
                    │                                                                 │
                    │ [P] in parallel: poll your own battle-log every ~10s ───────────┤
                    │     → authoritative opponent short_id; corrects a bad OCR read  │
                    └─────────────────────────────────────────────────────────────────┘
       Authenticated headless Chromium (Playwright + stealth, persistent session)
       runs in the background and serves steps [4][5][P]. Raw HTTP is 403 — must
       go through the logged-in browser context.
```

**Why hybrid:** OCR's job is *speed* (identify during game 1). Polling's job is to
be the *source of truth* — Buckler's logs the completed match within ~1–3 min and
gives the exact `short_id`, which confirms or corrects the OCR guess. If OCR fails
outright, polling still delivers the opponent for games 2/3+.

---

## 2. Constraints & responsible-use posture (lighter than the bulk tool)

The volume here is tiny (≈1 search + 1 profile fetch per opponent, a few per
session) — indistinguishable from you browsing Buckler's yourself. So the heavy
bulk machinery (daily cap of 800, seed queue, circuit breaker for mass scraping)
is **dropped**. What we keep:

1. **Credentials from env/config**, never hardcoded. This uses *your own* logged-in
   session (you're authed to play anyway), so a throwaway account isn't required —
   but keep the option.
2. **Concurrency = 1**, single session, no request fan-out.
3. **Polite spacing + light backoff** on the few network calls; a small circuit
   breaker that pauses on repeated 403/429.
4. **Local & private.** Cache is local SQLite. No upload, no redistribution.
5. **No game-client tampering.** Screen pixels only — **no memory reading, no
   packet interception** (those are ToS violations / bannable and are out of scope).
6. **PC-only, borderless-windowed.** Overlay + capture require the game not to be in
   exclusive fullscreen.

> Posture note (carry into README): this reads other players' public-on-Buckler's
> stats through an undocumented endpoint via an automated session. Keep volume
> modest, data local, and don't redistribute. Research-posture tradeoff, not legal
> advice.

---

## 3. Tech stack

**Language: Python 3.11+.** This is a deliberate change from the original guide's
TypeScript. Rationale: the new core (screen capture, computer vision, **local
OCR**) is Python-native — PaddleOCR/EasyOCR have no comparable JS equivalent, and
OpenCV/dxcam are first-class in Python. Playwright runs equally well in Python, so
the auth/fetch pieces port cleanly. *(This is the one reversible tech decision; if
you'd rather stay all-TypeScript, say so and I'll swap OCR for a Python sidecar.)*

| Concern | Choice | Notes |
| --- | --- | --- |
| Runtime | Python 3.11+ | |
| Screen capture | **`dxcam`** (Windows Desktop Duplication) | Fastest on Win11; `mss` as fallback |
| CV / screen trigger | **`opencv-python`** | Template-match the loading-screen anchor |
| OCR | **PaddleOCR** (primary), **EasyOCR** (alt), Tesseract (baseline) | Local, evaluated in the spike (§12, M1) |
| Browser / session | **`playwright`** (Python, Chromium) + stealth | Persistent context; carries cookies |
| Page/JSON parsing | stdlib `json` on `__NEXT_DATA__`; `selectolax`/`lxml` only if needed | JSON-first |
| GUI (overlay + control panel) | **PySide6** (Qt for Python) | One toolkit serves the click-through overlay *and* the control/calibration window; thread-safe signal/slot updates. PyQt6 is API-identical if preferred |
| Storage | `sqlite3` (stdlib) | Per-session opponent cache + optional history |
| Config | `pydantic-settings` + `.env` | Validate at startup |
| Logging | `logging` (or `structlog`) | |

---

## 4. Project structure

```
sf6-scout/
  src/sf6_scout/
    config.py        # pydantic settings + region presets
    log.py
    capture.py       # dxcam grab + OpenCV loading-screen detection + region crop
    ocr.py           # preprocess + OCR; returns {name, rating, character, conf}
    session.py       # Playwright persistent context, Capcom ID login, re-auth
    build_id.py      # extract/cache/refresh Next.js buildId
    resolver.py      # name -> search candidates -> disambiguate by MR/LP -> short_id
    fetcher.py       # short_id -> /play (Results) + banner -> flattened scouting dict
    poller.py        # poll own battle-log for authoritative opponent short_id
    overlay.py       # PyQt6 overlay rendering
    db.py            # session-scoped opponent cache + session history
    ratelimit.py     # polite spacing + light backoff + circuit breaker
    app.py           # the orchestration state machine (ties it together)
    cli.py           # subcommands: auth, calibrate, run, ocr-test, purge
  calibration/       # gitignored: saved screen-region coords + anchor templates
  data/              # gitignored: storageState, sqlite cache, logs
  .env.example
  .gitignore         # MUST ignore data/, calibration/, .env, storageState
  pyproject.toml
  README.md
```

`data/`, `calibration/`, `.env`, and any session file are gitignored from commit 1.

---

## 5. The orchestration state machine (`app.py`)

```
IDLE
  └─(loading screen detected)─▶ CAPTURED ─▶ OCR
                                              ├─ ocr OK  ─▶ RESOLVING ─▶ FETCHING ─▶ DISPLAYING
                                              └─ ocr weak ─▶ (retry across frames) ─▶ RESOLVING / give up to poller
DISPLAYING ─(match ends / new loading screen)─▶ IDLE
   ▲
   └── POLLER (always-on, parallel): newest battle-log replay → opponent short_id
         → if differs from displayed: correct overlay; if nothing displayed yet: drive FETCHING
```

- **Session-scoped opponent history:** every opponent faced **this run** is cached
  (`name+rating → short_id → stats`, with encounter time). Re-encounters (rematch,
  game 2/3, later in the session) are **instant** — no OCR, no refetch — and the
  whole list is surfaced in the control window's **session-history panel**. The cache
  is **cleared/started fresh each run** (new session id); back it with SQLite for
  crash-durability within the run.
- **Idempotent + crash-safe:** state lives in the cache DB; restarting mid-session
  loses nothing material.

---

## 6. `capture.py` — trigger + region grab

- **Detect the moment** "opponent found / loading" is on screen via OpenCV template
  matching against a saved anchor image (a stable UI element of that screen). Run a
  light ~5–10 fps capture loop; full-frame match is cheap.
- On detection, **crop the configured regions**: opponent **name**, opponent
  **MR/LP** (rating), and opponent **character** (portrait/label).
- **Calibration, not hardcoding:** region coordinates are resolution/UI dependent.
  Ship presets for 1920×1080 and 2560×1440, plus a `calibrate` command where the
  operator drags boxes over each field once; coords persist in `calibration/`.
- **Display-mode requirement:** SF6 must run **borderless windowed** (Desktop
  Duplication can't grab exclusive fullscreen). Verify SF6's display options and
  document the required setting.

## 7. `ocr.py` — local OCR pipeline

Pipeline per region: `crop → grayscale → upscale 2–3× → contrast/threshold →
denoise → OCR → postprocess`.
- **Name:** OCR to text; strip whitespace; keep confidence. Names can contain
  unusual glyphs — capture **multiple frames** during the window and keep the
  highest-confidence read.
- **Rating (MR/LP):** numeric OCR; parse int. The loading screen shows **MR** for
  Master opponents and **LP** otherwise — read whichever is present and tag which.
- **Character (secondary):** if shown as text, OCR it; if only a portrait, optional
  later enhancement (icon classifier). MR/LP is the primary disambiguator per your
  decision, so character is a bonus signal, not required.
- Return `{name, rating, rating_kind: "MR"|"LP", character?, confidence}`.

## 8. `session.py` / `build_id.py` — reused from the bulk design

- **Persistent Playwright Chromium** with stealth + a persistent user-data dir, so
  re-runs skip login.
- **Login flow** (confirmed from `cfn-tracker`): navigate
  `https://cid.capcom.com/ja/login/?guidedBy=web`, fill `input[name="email"]` /
  `input[name="password"]`, submit; handle the age-gate form if shown
  (`#country/#birthYear/#birthMonth/#birthDay`); wait out the Auth0 redirect
  (`auth.cid.capcom.com` leaves the URL); finalize at
  `https://www.streetfighter.com/6/buckler/auth/loginep?redirect_url=/`. Save
  `storageState`.
- **`ensureAuthed()`** prefers reusing the saved session; falls back to credential
  login. **`isSessionExpired()`** detects redirect-to-login / non-200 `statusCode`
  and triggers re-auth in place.
- **`get_build_id()`** reads `__NEXT_DATA__.buildId`; on a 404 from any
  `_next/data/...` request, treat as **rotation** → refresh buildId, retry once.

## 9. `resolver.py` — name + MR/LP → `short_id`

1. Query the Buckler's **Fighters-List search** with the OCR'd name (confirmed
   filters exist: `search_playername`, `search_usercode`, `search_character`,
   `search_league_min/max` — **exact endpoint URL/params are a discovery item**,
   §13).
2. Read candidate list (expected at `props.pageProps...fighter_banner_list[]`).
3. **Disambiguate:** pick the candidate whose **MR/LP matches the OCR'd rating**
   (exact, else nearest within a small tolerance to absorb OCR slips). If exactly
   one name match, take it. Use character as a tiebreaker if available.
4. **On failure** (bad OCR name → no/zero candidates): mark unresolved and **defer
   to the poller** — don't guess.
5. Cache `name+rating → short_id`.

> Open discovery: confirm the search **results include MR/LP** for matching. If they
> don't, fetch each (few) candidate's banner and match there — slightly more calls,
> still trivial volume.

## 10. `fetcher.py` — what to pull & show

Given `short_id`, fetch the **Stats → Results** page
`https://www.streetfighter.com/6/buckler/profile/{short_id}/play` and read
`__NEXT_DATA__ → props.pageProps`. Also grab the profile banner (often on the same
blob) for MR/LP/main character.

**Scouting fields to flatten/display (priority order for the overlay):**
1. **MR / LP + main character** (sanity vs what you read).
2. **Overall win rate** + win/loss/matches (by mode: ranked/casual/hub).
3. **★ Results vs YOUR character** — the single most useful scouting number; pull
   from the "Results vs Character" breakdown and **highlight your character's row**.
4. Their **most-played characters** (so you know if they're maining or counter-picking).
5. *(optional)* "past 100 battles" play-style trends — drive-gauge usage, parry/DI
   tendencies, throw/anti-air rates — good for deeper scouting, lower priority for
   the live glance.

Keep the **raw JSON blob** in the cache (reparse-friendly; the schema drifts).
Flattening degrades gracefully — **null over throw** on any missing field.

> Open discovery: exact `/play` Results JSON field names are **not confirmed** —
> capture one authenticated `/play` page and map them (§13).

## 11. `poller.py` — authoritative fallback

- Poll your own `https://www.streetfighter.com/6/buckler/profile/{your_id}/battlelog/{mode}?page=1`
  every ~10s while a session is active (`{mode}` = `rank`/`casual`/`hub` depending
  on what you play). Your own profile, tiny volume.
- Take the **newest replay**, read the opponent's `short_id` from
  `player{1,2}_info.player.short_id` (whichever isn't you).
- **Reconcile:** if it matches the displayed opponent → confirmed. If it differs →
  the OCR mis-resolved; **correct the overlay** and fix the cache entry. If nothing
  was displayed (OCR/search failed) → drive the fetch now so games 2/3+ are covered.
- Expect Capcom ingestion latency of **~1–3 min (unconfirmed — measure, §13)**: this
  is why polling can't be the *primary* path for game-1 liveness, only the safety net.

## 12. `overlay.py` — display

- **PySide6** frameless, `WA_TranslucentBackground`, always-on-top, and
  **click-through** (`WindowTransparentForInput` / `WS_EX_TRANSPARENT` on Windows) so
  it never steals input from the game.
- Compact card: opponent name · MR/LP · main · overall WR · **WR vs your character**
  · mains list. Auto-hide when back to IDLE.
- **Fallbacks:** a normal window for a **second monitor**, and/or an **OBS browser
  source** for streamers (reuses the same data).
- Caveat: a transparent overlay needs **borderless windowed** SF6 (same requirement
  as capture). Second-monitor mode sidesteps overlay-compositing entirely.

### Control window (same PySide6 app)

A normal window for everything that isn't the in-game glance:
- **Auth** (trigger login / show session status), **Calibrate** (drag region boxes
  over a screenshot), **Start/Stop**, and a live **status + log** view.
- **Session-history panel** — a list of every opponent faced **this run** with their
  key stats; click an entry to re-show its card. Backed by the session cache (§5).
- Runs on the Qt **main thread**; capture/OCR/session/poller run on **worker
  threads** and push updates via **signals/slots** — the integration pattern that
  makes Qt fit a live, async-data app. (Playwright runs in its own thread via the
  sync API to stay clear of the Qt event loop.)

## 13. Discovery checklist (confirm live before relying on it)

The exact paths/params/field names rotate (Next.js `buildId`, seasonal schema), so
verify in a logged-in **headed** browser and record findings in `README.md`:

- [ ] **Loading-screen layout** — anchor template + region coords per resolution;
      whether **MR or LP** (or both) is shown and its exact format/position.
- [ ] **Search endpoint** — URL + query params, and whether results carry **MR/LP**
      for matching.
- [ ] **`/profile/{id}/play` Results JSON** — the real field names under
      `props.pageProps` for: by-mode win/loss/matches/win-rate, the
      **results-vs-character** table, and the play-style trends.
- [ ] **Battle-log ingestion latency** — play one casual game, poll `/battlelog`,
      time until the entry appears (decides whether polling helps by game 2).
- [ ] **SF6 display modes** — confirm a borderless-windowed option for capture/overlay.
- [ ] **buildId** location/rotation behavior (already `__NEXT_DATA__.buildId`).

**Confirmed already (from the `cfn-tracker` reference + live probing):** login flow
& URLs (§8); `__NEXT_DATA__ → props.pageProps`; profile/battle-log URL shape
`/profile/{short_id}/battlelog/{mode}`; Stats route is `/profile/{short_id}/play`,
Results = `play_nav7`; replay fields `player{1,2}_info.player.short_id`,
`master_rating`, `league_point`, `character_name`, `round_results`; raw HTTP → **403**
(must use the authed stealth browser).

---

## 14. Build milestones (OCR de-risked first)

> **M1 is a GO/NO-GO feasibility gate** — it directly answers "does local OCR work
> well enough?" before any other effort is spent.

1. **OCR spike (feasibility gate).** Collect ~15–20 real SF6 loading-screen captures
   (varied names incl. non-Latin/stylized, varied resolutions). Run PaddleOCR vs
   EasyOCR (vs Tesseract) on the name + rating regions with the preprocessing
   pipeline. **Success metric:** rating (MR/LP) read correctly ≥ ~95%, name read
   exactly or close-enough-to-search ≥ ~80% (the poller covers the rest).
   `cli.py ocr-test <image>` prints reads + confidence. **Decide GO/NO-GO.**
2. **Session + fetch (reuse).** Manual-login `auth`; resolve a *known* name →
   `short_id` via search → fetch `/play` → print flattened scouting fields. Confirms
   §8–§10 + the discovery items.
3. **Trigger + capture.** Auto-detect the loading screen and grab the regions
   automatically (no manual screenshot). `calibrate` command for region coords.
4. **Resolver + disambiguation.** Wire OCR → search → MR/LP match → `short_id`, end
   to end, on live matches. Measure resolve success rate.
5. **Overlay.** Render the scouting card over the game (borderless windowed) +
   second-monitor fallback.
6. **Poller + reconciliation.** Background battle-log poll; confirm/correct the
   live ID; cover game-1 misses for games 2/3+.
7. **Polish.** Per-session cache, calibration UX, circuit breaker, `purge`,
   README with discovered shapes.

## 15. Risks & mitigations

| Risk | Mitigation |
| --- | --- |
| **OCR misreads the name** (stylized/non-Latin) | Multi-frame best-confidence; MR/LP disambiguation; **poller corrects authoritatively** |
| Name not unique | Match on **MR/LP** (+ character) from the loading screen |
| Liveness too slow for game 1 | Identify once per set; whole of game 1 (~1.5–3 min) is the window; cache makes games 2/3 instant |
| Exclusive fullscreen breaks capture/overlay | Require **borderless windowed**; offer second-monitor mode |
| Resolution/UI changes shift regions | `calibrate` command; presets |
| `buildId` rotation / session expiry | Refresh-and-retry on 404; re-auth on expiry (§8) |
| Schema drift in `/play` | Tolerant flattening (null > throw) + raw blob kept |
| Search rate-limited | One search per opponent; polite spacing + light backoff |

## 16. Out of scope

- Memory reading / packet interception (bannable, ToS) — **never**.
- Bulk dataset collection, ranking crawl, work queue, daily-cap machinery.
- Console support; cloud/vision-LLM OCR; any public service or data redistribution.

---

### Decisions locked
- **Stack & GUI:** Python + **PySide6** (Qt) for both the overlay and the control panel.
- **Account:** your **main** logged-in account (benign volume) — used for testing.
- **History:** **session-scoped** opponent history, cleared each run, surfaced in the
  control window; SQLite-backed for in-run durability.

### Still open
- **Streaming parity:** want the overlay as an **OBS browser source** too? If yes,
  we'd render it as local HTML (reused in OBS) instead of a native Qt window — I'll
  adjust §12. Default: native Qt overlay only.
