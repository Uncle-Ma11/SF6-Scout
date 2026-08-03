# SF6 Live Opponent Scout

A Windows desktop tool that, the moment you're matched in **Street Fighter 6**, reads who
your opponent is off the loading/VS screen via **local OCR** and shows their Buckler's Boot
Camp stats **live**, overlaid on screen — in time to be useful from game 1.

Built from [`docs/live-scout-implementation-plan.md`](docs/live-scout-implementation-plan.md)
(reusing the authenticated-session / fetch design from
[`docs/cfn-collector-implementation-guide.md`](docs/cfn-collector-implementation-guide.md)).

> **Responsible-use posture.** This reads other players' public-on-Buckler's stats through
> an undocumented endpoint via your own logged-in session. Volume is tiny (≈1 search + 1
> profile fetch per opponent, a few per session) — indistinguishable from browsing Buckler's
> yourself. Keep it that way: data stays **local** (SQLite), nothing is uploaded or
> redistributed. **No game-client tampering** — screen pixels only, *no memory reading, no
> packet interception* (those are bannable ToS violations and are out of scope). A
> research-posture tradeoff, not legal advice.

---

## How it works

```
SF6 (borderless windowed)
  └─ capture loop (dxcam) ──▶ anchor template match ──▶ loading screen detected
        └─ OCR name + MR/LP + character (PaddleOCR, multi-frame best-confidence)
              └─ resolve: search Buckler's by name, disambiguate by MR/LP ─▶ short_id
                    └─ fetch /profile/{short_id}/play ─▶ flatten ─▶ OVERLAY card
  in parallel: poll YOUR battle-log every ~10s ─▶ authoritative opponent short_id
        └─ confirms a good OCR read, or corrects/drives a bad/missed one (games 2/3+)
```

- **OCR is for speed** (identify during game 1). **Polling is the source of truth** — Buckler's
  logs the finished match within ~1–3 min and hands back the exact `short_id`.
- **Session-scoped history:** every opponent this run is cached; rematches are instant and
  listed in the control window. The cache is cleared each run.

---

## Requirements

- **Windows** (Win11 recommended). The overlay + Desktop Duplication capture need the game
  **not** in exclusive fullscreen — set SF6 to **Borderless windowed** in display options.
- **Python 3.11+**.
- A **Capcom ID** — email + password (your main account is fine; volume is benign). The app
  reads Buckler's *as you*, so signing in is a launch requirement, not a setting: `run`
  opens a sign-in gate and starts nothing without a session.

## Install

```powershell
python -m venv .venv; .\.venv\Scripts\Activate.ps1
pip install -e ".[paddle]"      # core + PaddleOCR (primary engine)
# alternatives: .[easyocr]  or  .[tesseract]   (tesseract also needs the system binary)
playwright install chromium     # one-time browser download for the authed session
```

Then copy `.env.example` → `.env`. Nothing in it is required up front — the sign-in gate
collects your Capcom ID on first launch and writes it back here:

```powershell
Copy-Item .env.example .env
```

## Quick start

```powershell
sf6-scout calibrate             # drag boxes over BOTH players' name/rating + the trigger anchor
# in .env: SF6_YOUR_FIGHTER_NAME (your in-game player name — it's how the scout tells
#          which side is you; read off your account at sign-in, and re-readable any time
#          with SETTINGS → Refresh) and SF6_YOUR_CFN_ID (the number in your profile URL,
#          fixed for the account — read once at sign-in, or paste it by hand)
sf6-scout run                   # sign in to Capcom ID, then the overlay + control window
```

**The sign-in gate.** `run` asks for your Capcom ID email + password before the app exists,
because that account *is* the data path. It resolves in this order:

1. a still-valid saved session (the Chromium profile under `data/`) — a two-second splash,
   no typing, which is the usual launch;
2. saved credentials (`SF6_CAPCOM_EMAIL` / `SF6_CAPCOM_PASSWORD`, or *Remember this account*
   from a previous launch) — submitted unattended;
3. what you type. Leave *Remember this account* ticked and it's asked once, ever.

Otherwise the browser stays hidden throughout. It surfaces only when the page needs *you* — a
CAPTCHA, a verification code, a form we couldn't fill, or a stall past 20s — then re-hides.
*Use the browser window* signs in on Capcom's own page if the automatic fill can't get through.
Cancel or quit the gate and nothing launches. For layout/settings work without any of this,
`sf6-scout gui` runs the whole GUI offline.

**Your Fighter name is re-read from the account, never guessed.** It's a copy of something
you can change in-game at any time, and a stale copy is worse than none: the side-picker
decides which VS name is *you* by similarity, so a name matching neither side leaves the
choice to noise and the scout reports the wrong player about half the time. It is re-read at
exactly four moments and nowhere else — **launch** (after the gate, including an automatic
sign-in), a mid-run **Log in**, **Switch account**, and **SETTINGS → Refresh** for a rename
you make while the app is open. With a CFN id on file each of those is a single profile
fetch. The status bar says `Fighter name updated: old → new` when it changed, and if the
account can't be reached it keeps what it has and says so rather than clearing it.

Your **CFN id** has no such button: it belongs to the account and never changes, so it's read
once when you sign in and then left alone.

**Switching accounts.** SETTINGS → **Switch account…**. Editing the email/password fields
alone can't do it: being signed in is a cookie in the browser profile, and `is_authed()` only
checks that one *exists*, not whose — so the button signs out (clearing cookies, keeping your
calibration) and reopens the gate for fresh credentials. Your **CFN id** and **Fighter name**
are then re-read from the new account, because they describe the account rather than the app:
a leftover CFN id makes the poller report a stranger's matches as yours, and a leftover Fighter
name makes the side-picker mistake *you* for the opponent. If the account's identity can't be
read, both are cleared and you're told to set them — never left silently wrong.

**M1 — prove OCR works first** (the feasibility gate, before anything else): collect ~15–20
real loading-screen captures and run

```powershell
sf6-scout ocr-test path\to\capture.png    # auto-detects resolution, derives the reading areas,
                                          # prints both sides + the picked opponent
sf6-scout ocr-test path\to\capture.png --whole   # or dump ALL text on the image (debugging)
```

No calibration needed: the **reading areas are stored as screen fractions** (a normalized
reference, OCR-verified at 3840×2160 / 2560×1440 / 1920×1080 / 1280×720) and **auto-scaled to
whatever resolution the capture is** — so any 16:9 monitor works out of the box. `--profile WxH`
forces a specific saved calibration if you have one.

**Capture format:** feed full-screen **PNG** captures (the live capturer grabs the whole primary
monitor). `Win+PrtScn` (lossless full-screen PNG → `Pictures\Screenshots`) is ideal; `Win+Shift+S`
works only in its **Fullscreen** snip mode — a partial snip changes the aspect ratio so the
fractions won't line up. Non-16:9 monitors (ultrawide/16:10) need an explicit `calibrate`.

Target: rating (MR/LP) correct ≥ ~95%, name exact/close ≥ ~80%. If that holds, proceed.

## CLI

| Command | What it does |
| --- | --- |
| `sf6-scout auth` | Sign in from the terminal and persist the session — uses saved credentials if set, else a headed manual login. Optional: `run` has its own gate. Prints your CFN id. |
| `sf6-scout calibrate [--image <file>]` | Drag region boxes + anchor over a screenshot; saves `calibration/<WxH>.json`. `--image` calibrates against a saved capture instead of a live grab. |
| `sf6-scout run` | Launch the live scout: Capcom ID sign-in gate, then the overlay + control window. Exits 1 if the sign-in is cancelled. |
| `sf6-scout gui` | The whole GUI offline — no browser, no sign-in, no game. For layout, theme and settings work. |
| `sf6-scout ocr-test <img> [--profile P] [--whole]` | OCR a still image (M1 tool). Auto-detects resolution and derives the reading areas; `--profile` forces a saved one, `--whole` dumps all text. |
| `sf6-scout purge [--all] [-y]` | Delete the cache/session. `--all` also removes calibration + browser profile (logs out). |

Configuration is via env vars (`SF6_` prefix) / `.env` — see `.env.example` and
`src/sf6_scout/config.py`.

---

## ⚠️ Discovery checklist — confirm live before relying on it

The site is a Next.js app whose `buildId` and seasonal schema rotate, so several exact
shapes are **best-effort guesses** in code, isolated behind tolerant extractors (null over
throw) and centralised constants. Confirm each in a logged-in **headed** browser (run with
`SF6_HEADLESS=false`, open DevTools) and fix the one spot noted:

- [ ] **Loading-screen layout** — anchor + region coords per resolution. The VS screen shows
      **two players** (the scout reads both sides and picks the opponent — the side that isn't
      you, via `SF6_YOUR_FIGHTER_NAME` / `SF6_YOUR_SIDE`). Each banner stacks 3 lines: **player
      name** (top) → **club name** (middle, with the club icon) → comment (bottom). Box the
      **top/name** line (e.g. `上手くなりたい`), *not* the club line (e.g. `shinsangoku`).
      Player names are often CJK; the default `SF6_OCR_LANG=ch` reads Latin + Chinese +
      Japanese in one PP-OCR model. For the long tail of other scripts, set
      `SF6_OCR_FALLBACK_LANGS` (e.g. `korean,cyrillic`) — those models are tried only when
      the primary read is weak, and the battle-log poller backstops anything still unread. The
      Chinese UI labels MR as `M评分` (handled) and shows a separate `积分` points counter
      (ignored) — pick `MR`/`LP` in the calibrate dialog if the label can't be auto-read. → the
      reading areas live as screen fractions in `presets/reference.json` (OCR-verified, derived
      from a real 4K capture) and auto-scale to any 16:9 resolution; the trigger **anchor** still
      needs a per-monitor `calibrate`.
- [x] **Search endpoint** — **confirmed live (2026-07-18).**
      `/fighterslist/search/result?fighter_id=<name>&page=1` — `page` is **required**
      (400 without it); name search needs ≥4 chars (UI rule). Results (SSR *and* data
      route) carry `fighter_banner_list[]` with `personal_info.{short_id,fighter_id}`,
      `favorite_character_league_info.{master_rating,league_point}`,
      `favorite_character_name` — MR/LP included, so no banner expansion needed. The
      name match absorbs **tail-truncated** OCR names. It does **not** appear to match
      mid-name: live 2026-07-31 the token query `Lobster` returned 0 candidates for
      `Iraq Lobster`, and live 2026-08-02 `Conscript` never returned `FallenConscript`
      (the poller had to name him). Treat it as **prefix / word-start** until a direct
      test says otherwise — a read that lost its *leading* word is unreachable by search
      and has to defer to the poller. → `resolver.py`.
- [x] **`/play` Results JSON** — **confirmed against a live page.** `fighter_banner_info`
      (`personal_info.fighter_id`, `favorite_character_id`, `favorite_character_league_info`,
      `main_circle.circle_name`) + `play` (`character_win_rates[]`, `character_win_rates_by_rival_character[]`).
      Overall = the `character_id:253` "Any" row; `254` "Random" is excluded. → `fetcher.py`.
- [x] **OCR → resolve → fetch, end-to-end** — verified live on 9 real 4K captures
      (2026-07-18): 9/9 MR reads exact, 9/9 opponent-side picks, 9/9 resolved to the
      right `short_id` (incl. two tail-truncated long names and a 100-candidate common
      name disambiguated by MR), 9/9 `/play` fetches with overall/top-character/vs-your-
      character/battle stats populated.
- [ ] **Battle-log ingestion latency** — play one game, poll `/battlelog`, time until the
      replay appears (decides whether polling helps by game 2). → tune `SF6_POLL_INTERVAL_S`.
- [ ] **Own CFN id path** — the pageProps location of the logged-in user. → `session.py`
      `own_id_candidates` offers every "me"-shaped source (top-level `sid`, `common.user.*`,
      any node with an explicit me-marker) and `fetcher.detect_identity` confirms each by
      fetching its profile — a candidate that returns a name is real, and the name is the
      other half of the identity. **Ids merely sitting beside `fighter_id`/`personal_info`
      are excluded on purpose**: on the home page those are rankings, so accepting one
      would adopt a stranger. When nothing is found the home pageProps is dumped to
      `data/debug/whoami-<ts>.json` — that dump is how this path gets confirmed, since it
      can't be reproduced without a live logged-in session. **As of 2026-07-31 the home
      page carries no id at all** (dump `whoami-20260731-142503.json`): pageProps is `{}`
      and its only profile links are `/profile/auth` and a placeholder `/profile/0/…`.
      So when the home page comes up empty the lookup now goes where a human would —
      `/profile/auth`, the account menu's own "Profile" link, which is the signed-in
      user's page and prints the id on its face as `User Code: NNNNNNNNNN`.
      `session.own_id_from_profile_page` reads it three ways, most trustworthy first:
      the URL landed on (if `/profile/auth` redirects to `/profile/<id>`, no parsing and
      no language), then that `User Code` line, then the id this page's own tabs agree
      on — requiring a strict plurality, since a page that also lists opponents must not
      hand back a passer-by. Every candidate is still confirmed by fetching its profile,
      so a wrong guess costs a request rather than an identity. Once an id is on file
      none of this runs again: `detect_identity(known=…)` uses it as the fast path (one
      request, no navigation). Fallback: set `SF6_YOUR_CFN_ID` by hand (it's the number
      in your profile URL, and the `User Code` on your profile page); the Fighter name
      then follows from the confirmed `personal_info.fighter_id` field
      (`fetcher.fetch_own_identity`).

**Confirmed live:**
- **Headless is hard-blocked**: Buckler's WAF returns **403 for headless Chromium on
  every request** — page navigations *and* `context.request` data-route fetches, classic
  headless-shell and new-headless (`channel="chromium"`) alike (verified 2026-07-18).
  Run with `SF6_HEADLESS=false`; headed passes with stealth. The headed window is kept
  invisible automatically (`SF6_HIDE_BROWSER`, default on): launched off-screen, no
  taskbar/Alt-Tab entry, parked minimized, auto-revealed only for manual login
  (CAPTCHA/2FA). Set `SF6_HIDE_BROWSER=false` to watch it while debugging.
- **The loading-screen trigger ships with the app — 16:9 players never calibrate.** The
  reading boxes were always derived from the normalized reference (they reproduce a
  hand-calibrated 4K profile *byte-identically*); what forced calibration was the anchor,
  a cropped bitmap. It is now packaged, and keyed on the **points label** — the only text
  on the banner present at every rank. Master shows `M评分NNNN  NNNNN积分`, Diamond and
  Platinum show only `NNNNN积分`, so a template of the rank label fires for Master **and
  nothing else**: the old hand-cut `M评分` anchor scored **0.49 on Platinum, i.e. no
  trigger at all**, meaning the scout only ever worked when the left player was Master.
  One template per UI language (`积分`, `LP`) is matched any-of over the **full width**,
  so either player's line can fire — you are always on screen, so your own rank's label
  is always there whatever the opponent's rank. Each is tried at a ladder of sizes
  (the sub-Master line is drawn larger) around the one implied by your capture
  resolution, which is what makes one packaged set work on any screen. Measured over 25
  VS frames (zh Master/High Master/Platinum/Diamond + en Master) and 2 non-VS frames
  (mid-match, menu tip): **25/25 fire, 0/2 false, at 4K/1440p/1080p/720p**, margin +0.22
  to +0.40, for 6–7% of a core at 8fps. Calibration remains for non-16:9, a
  non-maximised window, or a UI language not yet packaged.
- **dxcam hands out one camera per output, not one per caller** (live 2026-07-31):
  `dxcam.create()` is a *singleton* — a second call logs "DXCamera instance already
  exists … returning existing instance" and hands back the first camera. So the scouting
  loop and the screenshot behind the Calibrate dialog (`grab_once`) held the same object,
  and the screenshot's `close()` released it out from under the loop: `RuntimeError:
  DXCamera has been released and cannot be reused` on the very next `grab()`, crashing
  the capture loop mid-scout. `_DxcamCapturer` now counts users of the shared camera and
  releases it only when the last one closes, serialises grabs (one duplicator, two
  threads), and recreates the camera if it is ever released behind its back.
- **Edge-glyph damage on the name crop** (live 2026-07-24): the crop used to cut at the
  text baseline, so a baseline-hanging `_` could vanish (`MiR_BlitZKrieG` →
  `MiRBlitZKrieG` at conf 1.0) — fixed by extending the name boxes 18px down (0/40
  regressions on the raw-capture corpus; the club line is ~38px below, still clear).
  The LAST glyph can also clip mid-character at the fixed right edge (`…KrieG` →
  `…KrieC`); that plus any remaining slips are absorbed in `resolver.py`: a search
  retry ladder (`candidate_queries`) + separator-insensitive fuzzy candidate matching
  (`_name_hit`, edit distance ≤2, MR/LP-gated). Detections are dumped to `data/debug/`
  (`SF6_DEBUG_SAVE_DETECTIONS`) so the next edge case is reproducible offline.
- **Long names overflowed the name crop** (~13 chars at the old banner width), and the
  overflow is *not* always harmless (live 2026-07-30): a clean truncation
  (`Thinkspaghetti` → `Thinkspaghett`) is absorbed by the search endpoint's substring
  match, but when the crop edge lands **mid-glyph** the last character comes back
  *wrong* rather than missing — `Tomorrow Comes` → `Tomorrow Cor` — which no substring
  search can match. Fixed on three fronts: the name boxes were widened (at 4K: left
  635+340 → 650+500, right 2715+300 → 2698+562, both now starting clear of the platform
  icon that was reading as a leading glyph, `FrogLodge` → `FFrogLodge`); `ocr.read_name`
  keeps only the **left-anchored text run** so the banner decor art the wider box now
  contains is dropped by *position* — it OCRs confidently (`HECOKF` at 0.96, `98` at
  0.99) and so cannot be filtered on confidence; and `_name_hit` compares a truncated
  read against the candidate's same-length **prefix**, since containment and plain edit
  distance both fail once the read's own last character is damaged. Scored on the
  2026-07-30 detection corpus: left name 5/12 → 12/12 exact, right 11/12 → 12/12.
- **The VS-onset flash** (live 2026-08-02, the cause of 2 of that session's 3 failed
  detections). The name region is **opaque** — white text with a dark outline drawn onto
  the character render, no translucent panel — and it reads fine over the brightest art in
  the game: `raw_images/white_name_plate.png`, the whitest plate on file, reads `AAAAAA` at
  conf **1.000**. What destroys a read is a bright effect lasting a few **milliseconds** at
  the start of the VS moment, which lands exactly when the anchor fires and capture begins.
  It is a *screenshot-timing collision*, not a property of the plate, costume or stage.
  Catching it produces a **confidently wrong** read, not a weak one: `FallenConscript` came
  back as `Conscript` (leading word gone) at conf **1.00**, and on another detection the
  rating came back empty and the resolver lost its only tiebreaker. The trigger cannot see
  it either — it matches a bottom-left corner nowhere near the name, and both bad frames
  scored ~0.99. Fix: `ocr.legibility()` (mean |gray − blur|) and `CaptureWorker._on_screen`
  now **sample frames before reading them**, banking the clearest crops seen and spending
  the OCR budget on those. Measuring all four regions is 0.8ms against ~1.2s for one
  recognise pass, so waiting the flash out is nearly free. Live 2026-08-03 across **30
  traces** (34 reads, all resolved): per-frame means #1 9.3, #2 8.9, #3 9.4, #4 9.5, #5
  13.3, #6 15.6 — the flash spans the first four frames (~0.4s) and clears around #5, and
  29 of 30 recover to ≥1.5× their darkest. It is *not* pinned to the opening frame: the
  darkest frame is #3 in 10 of the 30, and in 9 of them frame #1 was clean and the dip
  arrived after it. (An earlier 18-trace sample from the same day read the flash as
  confined to frames #1–#2 and gone by #3; the larger sample supersedes it.)
  **The floor is an early-exit signal, never a rejection** — a
  region that never clears it is still read, because a bad read beats no read. It has to
  work that way regardless, because the score cannot tell damage from brevity: it is a mean
  over the crop, so `flux` (7.2) and `Caea` (9.0) sit in the same band as the genuinely
  destroyed `Conscript` (2.7) while reading perfectly. The metric is only meaningful
  ranking the *same* region across frames.
  `SF6_OCR_LEGIBILITY_FLOOR` / `SF6_CAPTURE_READ_BUDGET_S`.
- **Time-to-card is ~90% OCR** (measured 2026-08-03). Per sampled frame: scoring all four
  regions 0.8ms, the anchor template match 2.2ms, and a hardcoded 120ms sleep — 123ms
  total, so sampling three frames costs **0.4s**. One `recognize_regions` pass costs
  **~1.2s** (`read_name` 63%, `read_rating` 31%), and it runs
  `capture_frames_per_detection` × 2 sides times. Recognition scales almost linearly with
  `SF6_OCR_UPSCALE`, so that setting is the main latency lever: across the 90 name and 90
  rating crops in the corpus, **2.0× is byte-identical to 2.5×** for 31% less time (6.8s →
  4.7s per detection), and the default moved accordingly. 2.0 is a floor, not a starting
  point — below it the reads that break are the ones earlier fixes recovered (`ufo cult`
  loses its real space at 1.5×; the FishBird rating goes `MR1537` → `None` at 1.0×).
- **Banner decor abutting the name** (live 2026-08-02) — the 2026-07-30 position rule has
  a limit. A Zangief banner rendered `ЕСОКРУШИМЫЙ` at the *same size and baseline* with a
  **6px** gap after `BadGiefPlayer4`, so `_name_run`'s 0.75×line-height threshold could
  never cut it and the read became `BadGiefPlayer4EOK`. Two resolver-side guards, since
  position had failed: `_name_hit` no longer accepts a candidate matched *inside* a longer
  read — contamination lands on an **edge**, so the candidate must be a prefix or suffix
  and must cover ≥60% of the read (without this, a real player whose entire name is
  `Player` won the 8-char window query, passed the ±25 rating gate on a 2-point
  coincidence, and put a stranger's stats on the overlay); and `candidate_queries` now
  offers the read **minus its trailing token**, because decor appends a *word*, not a
  character, so the old one-char trim landed three glyphs short of the real name. Colour
  does separate them within a frame (name strokes achromatic at R−B ≈ −1, lum 173; decor
  chromatic at R−B +60, lum 76) but the absolute values drift frame to frame (name R−B
  ranged −23…+25 across one session), so any colour rule must be *relative* — noted as the
  durable fix if the resolver guards prove insufficient.
- **A space the OCR never dropped** (live 2026-08-03) — the glyph-gap space repair
  corrupted a read it should have left alone. `EGO_D3ATH` was recognised *correctly* at
  conf 0.9995 and reached the card as `EGO_D  3ATH`. The underscore lights **3 pixel rows**
  against `_ink_clusters`' 5-row bar, so it left no cluster at all; on that frame `E` and
  `O` each split in two while `A`+`T` merged, so the totals matched at 9 = 9 and the
  one-cluster-per-character guard passed on an alignment that was wrong by two positions.
  The 27px hole the underscore left was then billed to the `D|3` pair. All five queries
  carried the injected spaces and returned 0 candidates; the poller healed it 2m34s later.
  A count is not an alignment: a merge and a split cancel. `_restore_spaces` now also
  requires the cluster widths to be plausible for *single* glyphs — none wider than
  **2.0×** the median, which is really "no cluster holds two". Measured max/median is
  1.02–1.81 on correctly-aligned live reads and 1.38 on the Latin+CJK mix of
  `s a f  s带我去た` (the read this pass exists for, still repaired), against 2.57 on the
  frame that corrupted. No *minimum* is imposed — `i`, `l` and `.` legitimately run 0.30×
  the median. Lowering the row bar to reveal thin glyphs was tried and **rejected on
  measurement**: it makes neighbours merge instead (across 64 crops the count-match rate
  fell 15 → 3, and `AAAAAA` collapsed from 6 clusters to 1). Because spacing fails in both
  directions, `candidate_queries` now also offers the **de-spaced** read, second — a name
  whose spaces are real matches on the full read first, so it costs a search only when the
  spacing is already in doubt.
- **Detection dumps save every crop that was read**, not just the clearest — `_on_screen`
  OCRs `capture_frames_per_detection` (6) crops per plate and the aggregator keeps the
  highest-confidence *text*, so the winner can come from any of them. Saving only the first
  made the failure above unreproducible: replaying the dump returned the correct name,
  because the crop that produced the bad read was never written. Extra crops land as
  `<side>-<field>-2.png`…; the clearest keeps the plain name. ~0.8 MB per dump on top of
  the 2.2 MB frame. `tools/replay_detection.py` reads them all and flags when the winning
  text did not come from the clearest crop — the signature of this class of bug, since
  confidence is scored *before* the spacing pass rewrites the text.
- **Sub-Master ratings are deliberately unsupported** (product call 2026-08-02: reading
  accuracy and latency beat rank coverage). Below Master the same box shows LP, which is
  5–6 digits, and the parser used to hand that back labelled `MR` — `16675` → a
  plausible-looking `MR1667`. A **fabricated** MR is worse than none: it lands inside the
  resolver's ±25 band and silently selects a real, wrong player. `parse_rating` now returns
  **unknown** unless the value is a 4-digit MR, treats a box-clipped `积` as the points
  counter it is, and fires the merged-digit recovery only on a crop that actually carried
  an MR label — never on `kind_hint` alone, which says what the calibration *expects*, not
  what is on screen. Unknown makes the resolver demand a unique name match and otherwise
  defer to the poller, which is the correct outcome.
- **The `__NEXT_DATA__` fallback had never worked** (root-caused 2026-08-02). Every
  `no __NEXT_DATA__ at …` warning in the log — battle-log polls, whoami, the 62s stall that
  once broke sign-out — was one bug: `wait_for_selector("#__NEXT_DATA__")` used Playwright's
  default `state="visible"`, and a `<script>` tag is **never** visible, so the wait burned
  its whole timeout (3×20s) on a page that was carrying the data all along. The page-shape
  dump proved it: tag present, replay fields present, read "failed". `state="attached"`
  returns in ~10ms. Reproducible offline against `page.set_content()` — no Buckler, no WAF.
  The data route is still the primary path; this only fixes the fallback it drops to.
- **Unresolved rows could never be healed** (2026-08-02). An unresolved row has no
  `short_id`, so `get_by_short_id` cannot reach it: the poller would confirm some *other*
  row for the same player and the OCR row stayed orphaned for the life of the session —
  twice in one session, and both times the card shown came from the older row's stale blob
  (75 minutes stale in one case) instead of a fresh fetch. `db.claim_unresolved()` now
  attaches the poller's authoritative id to the newest unresolved row within a 10-minute
  window, so the record matches what actually happened and the fetch targets the right row.
- **The resolver never asked its own database** (2026-08-02). `FishBird` had been resolved
  *and* poller-confirmed 75 minutes earlier in the same session; the re-encounter still went
  to the network, came back with 100 candidates, and — its rating lost to a washed plate —
  resolved to nothing. `ScoutController._known_short_id` now matches the read against the
  **real Fighter ID** already on file (which poller-created rows carry even though they have
  no OCR name) before any search: fuzzy on the name when a rating corroborates it, exact
  when the rating is missing. Fuzzy *and* ratingless is refused — that is how one mangled
  read would inherit another player's row. Local, instant, and the poller still has the
  last word.
- Login: credential login (email/password + age-gate) works; the logged-in signal is the
  **`buckler_id` cookie** (the home page loads when logged out, so a URL check is a false
  positive — `is_authed` checks the cookie). A rejected sign-in has no event either, so
  `_await_auth_cookie` watches the login page for a visible error after an 8s grace —
  long enough that a CAPTCHA/2FA page isn't mistaken for a wrong password.
- Fetch: profile data comes from the **Next.js data route**
  `…/_next/data/{buildId}/en/profile/{id}/play.json` (reliable JSON; the HTML `__NEXT_DATA__`
  is flaky on deep-links). buildId is auto-refreshed on a 404. **stealth must be applied**
  (`Stealth().apply_stealth_sync`) or profile routes 403.
- Profile/stats route `…/profile/{short_id}/play`; battle-log `…/profile/{id}/battlelog/{mode}`.
- Replay fields `player{1,2}_info.player.short_id` — `poller.py`.

---

## Architecture

```
src/sf6_scout/
  config.py     pydantic-settings; region-preset lookup
  log.py        stdlib logging (console + rotating file)
  capture.py    dxcam/mss capture, anchor template match, region model + calibration I/O
  ocr.py        preprocess + Paddle/EasyOCR/Tesseract engines + multi-frame aggregator
  session.py    Playwright (persistent context) on its own thread; auth; __NEXT_DATA__ reads
  login.py      the launch gate (Qt): mandatory Capcom ID sign-in before the app exists —
                reuses a saved session, else saved/typed credentials, else Capcom's own page
  build_id.py   Next.js buildId extract/cache
  resolver.py   name + MR/LP -> short_id (search + disambiguation)
  fetcher.py    short_id -> /play -> flattened ScoutCard (tolerant)
  poller.py     battle-log parse -> authoritative opponent short_id
  extract.py    tolerant JSON helpers shared by the parsers
  db.py         session-scoped SQLite opponent cache
  ratelimit.py  polite spacing + light backoff + circuit breaker
  overlay.py    click-through, always-on-top scouting card (Qt): the opponent's
                behavioural battle stats (avg/match, last 100 games) — whichever
                you tick on the OVERLAY tab; opacity + screen corner configurable
  control.py    the Boot Camp window (Qt, Buckler-styled tabs): SCOUT (start/stop,
                history, log) · OVERLAY (stat selection, appearance, preview) ·
                SETTINGS (player identity + capture specs -> .env)
  theme.py      Buckler's Boot Camp look — site-verified tokens, app-wide QSS
                (Fusion), angled gold section headers
  tray.py       system-tray presence (WireGuard-style): the GUI hides to the tray —
                icon menu = show / start / stop / overlay toggle / quit
  compact.py    game-foreground watcher: auto-hides the GUI to the tray while SF6
                is focused (restore is manual, via the tray icon)
  settings_store.py  .env write-back + validation + live-vs-restart classification
                (Qt-free, unit-tested)
  settings_page.py   the SETTINGS tab form (emits changes; ScoutApp persists)
  calibrate.py  drag-box calibration dialog (Qt)
  app.py        the state machine + worker threads, wired via Qt signals/slots
  cli.py        subcommand dispatch
```

**Threads** (Qt signals/slots across them; see `app.py`): main/GUI · browser (Playwright,
sync API, concurrency 1) · capture+OCR · battle-log poller · controller (the data-flow
brain). Workers only emit signals; the controller does all blocking network work on its own
thread so the GUI never freezes.

## Tests

```powershell
pip install -e ".[dev]"
$env:PYTHONPATH = "src"; python -m pytest tests/ -q
```

`tests/test_core.py` covers the dependency-free core (extractors, OCR postprocessing, the
cache, MR/LP disambiguation, the `/play` flattener, the battle-log parser, the rate limiter)
— it runs without cv2/Qt/Playwright/an OCR engine.

## Out of scope

Memory reading / packet interception (**never**); bulk dataset collection; console support;
cloud / vision-LLM OCR; any public service or data redistribution.
