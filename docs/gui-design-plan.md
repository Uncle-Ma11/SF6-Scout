# GUI Design & Implementation Plan — SF6 Live Opponent Scout

*Drafted 2026-07-18. Companion to [`live-scout-implementation-plan.md`](live-scout-implementation-plan.md).
The scouting pipeline (trigger → capture → OCR → resolve → fetch → overlay) is live-verified;
this doc covers the product GUI built on top of it.*

---

## 1. Goals

Give the scout a real user interface, styled after **Buckler's Boot Camp**
(www.streetfighter.com/6/buckler), that lets the player:

1. **Set capture/read specs** — calibration profile & anchor, capture backend/FPS,
   OCR knobs (resolution itself is auto-detected; reading areas auto-scale to any
   16:9 screen from the normalized reference).
2. **Set their identity** — Fighter name (`SF6_YOUR_FIGHTER_NAME`, how the scout
   tells which VS-screen side is the opponent) and CFN id (for the battle-log poller).
3. **Choose the behavioral stats** shown in-game, from the core-7 options.

### The hard requirement (acceptance criteria)

> During actual gameplay the GUI must be minimized, take minimum screen space,
> be semi-transparent, and never block the game.

Concretely:

- [ ] When SF6 is the foreground window while scouting runs, the full window
      auto-collapses; all that remains is a **compact bar ≈ 260×36 px** plus the
      existing stats overlay card.
- [ ] Compact bar and overlay are frameless, semi-transparent (same rgba family,
      alpha ≈ 225/255), always-on-top, and created with `WA_ShowWithoutActivating`
      — they never steal focus or input from the game.
- [ ] The overlay card stays fully **click-through** (`WS_EX_TRANSPARENT|WS_EX_LAYERED`,
      as shipped today); the compact bar is the one small clickable exception (it
      must accept the restore click).
- [ ] Nothing owned by the app covers the center of the screen in-game.

## 2. Stack choice — PySide6/Qt (reconsidered, then confirmed)

Alternatives evaluated: Electron+React, Tauri, pywebview (WebView2), Flet, Dear PyGui.
Web stacks win only on CSS styling fidelity. They lose on the two axes that dominate
this app:

| Axis | PySide6 | Web stacks (Electron / WebView2) |
|---|---|---|
| Game-overlay behavior (click-through, per-pixel translucent, focus-safe, always-on-top over a borderless-windowed game) | Native, **already verified live in this repo** | Transparency over games is glitch-prone (DWM composition, black-background artifacts); needs win32 HWND hacks |
| Latency & in-game overhead | In-process with the Python workers: sub-ms signal delivery; repaints only on card updates; ~0 cost while playing | IPC hop (websocket+JSON) to the Python backend; a Chromium/WebView2 compositor stays alive under the game (~50–150 MB + continuous GPU compositor work) |
| Integration | `app.py` Qt signal wiring already exists | Backend must be split into a service; wiring rewritten |
| Styling | QSS + custom painting — adequate for this design (proven by the current stats card) | Best-in-class |

The end-to-end scouting latency (~25–30 s) is dominated by OCR + network; no frontend
choice moves it. What the frontend must not do is tax the game — which is precisely
where Qt wins. **Decision: stay on PySide6.**

## 3. UX structure — two modes, three surfaces

```
                 ┌──────────────────────────┐   game foreground (auto)
                 │  BOOT CAMP WINDOW        │   or "Compact" button
                 │  (setup mode, tabbed)    │ ────────────────────────►┐
                 │  SCOUT · OVERLAY ·       │                          │
                 │  SETTINGS                │ ◄────────────────────────┘
                 └──────────────────────────┘   bar click / taskbar (manual only)
                              │
        always visible when a card is up (both modes)
                              ▼
   ┌───────────────────────────┐      ┌──────────────────────────────┐
   │ COMPACT BAR (in-game)     │      │ OVERLAY CARD (in-game)       │
   │ ●state · opponent ✓ · ⤢ 📌│      │ stats card — click-through   │
   └───────────────────────────┘      └──────────────────────────────┘
```

Auto-collapse fires when the game is foreground **and** scouting is running (or the
bar is pinned). **Restore is manual-only** (clicking the bar or the taskbar entry) —
auto-restore on focus-loss oscillates, because clicking the bar itself takes
foreground from the game. Optional polish: auto-restore when the game window
disappears entirely (process exit — no focus fight possible).

### 3.1 Boot Camp window (setup mode)

`ControlWindow` restructured into a `QTabWidget`; every existing signal
(`startRequested/stopRequested/authRequested/calibrateRequested/reshowRequested/
statSelectionChanged`) is kept so `app.py` wiring survives.

```
┌─────────────────────────────────────────────────────────────────┐
│ ⬛ SF6 LIVE SCOUT                                     ─  □  ✕  │
│ ┏━━━━━━━┓┌─────────┐┌──────────┐                                │
│ ┃ SCOUT ┃│ OVERLAY ││ SETTINGS │          ← gold active tab     │
│ ┗━━━━━━━┛└─────────┘└──────────┘                                │
│ ▰▰ SESSION ▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰      ← AngledHeader banner  │
│  [Auth] [Calibrate]  [▶ START] [⏹ Stop] [▾ Compact]             │
│  status: scouting (3840x2160) — watching for the loading screen │
│ ▰▰ SESSION HISTORY ▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰   (double-click = reshow) │
│  Thinkspaghetti  MR1601 · WR 45% ✓                              │
│  VScar1221       MR1778 · WR 53% ✓                              │
│ ▰▰ LOG ▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰   (collapsible)           │
│  16:40:24 INFO app opponent = right side …                      │
└─────────────────────────────────────────────────────────────────┘
```

**OVERLAY tab** — the core-7 stat checkboxes (existing panel, restyled; persistence
via `fetcher.save_stat_selection` → `data/overlay_stats.json` and the
`statSelectionChanged` signal, both unchanged), plus:
overlay **opacity slider** (60–100 %, live), **corner picker** (TL/TR/BL/BR), and a
**live preview** — an embedded `OverlayWindow`-rendered sample card that re-renders
as boxes are toggled.

**SETTINGS tab** — see §5.

### 3.2 Compact bar (the in-game GUI) — NEW

```
┌──────────────────────────────────────┐
│ ● FETCHING   Thinkspaghetti ✓   ⤢ 📌 │   ≈260×36 px, rgba(16,18,24,225)
└──────────────────────────────────────┘
  │            │              │   │  └ pin: stay compact even out of game
  │            │              │   └ restore glyph (click → full window)
  │            │              └ confirmed check (poller-confirmed identity)
  │            └ opponent name from cardReady (elided)
  └ state dot: gray idle · gold pulse OCR/RESOLVING/FETCHING · green DISPLAYING
```

- `CompactBar(QWidget)` in new `compact.py`: `Qt.Tool | FramelessWindowHint |
  WindowStaysOnTopHint`, `WA_TranslucentBackground`, `WA_ShowWithoutActivating`.
  **Not click-through** — it accepts drag (reposition, remembered in QSettings) and
  the restore/pin clicks. Rounded 8 px rect, thin gold border in the working state.
- Inputs: `set_state(str)` (from `controller.stateChanged`), `set_opponent(dict)`
  (from `cardReady`), `set_confirmed(bool)`.

### 3.3 Overlay card

Unchanged behavior (frameless, translucent, click-through, behavioral-stats body).
Gains: opacity + corner from settings; colors move to the shared theme.

### 3.4 ForegroundWatcher

`ForegroundWatcher(QObject)` in `compact.py`, main thread: `QTimer` every **750 ms**
→ ctypes `user32.GetForegroundWindow()` + `GetWindowTextW` → case-insensitive
substring match against new config field **`game_window_title`**
(`SF6_GAME_WINDOW_TITLE`, default `"Street Fighter 6"`) → emits
`gameForeground(bool)` on change. Pure helper `title_matches(title, pattern)` for
unit tests. Cost: 2 win32 calls per tick ≈ nothing.
**Testability without the game**: point `SF6_GAME_WINDOW_TITLE` at a Notepad window
title and alt-tab.

## 4. Visual language — Buckler theme

### 4.1 Tokens (provenance: Buckler's own CSS bundle `0b6910f7f73a7c66.css` + pixel-sampling the site)

| Token | Value | Use |
|---|---|---|
| `GOLD` | `#dfbc23` | signature accent: active tab fill, headings, focus borders (site's exact logo gold) |
| `GOLD_DEEP` | `#d5a613` | gradients, pressed states |
| `GOLD_LIGHT` | `#ffdf7b` | hover text, highlights |
| `GOLD_HILITE` | `#ffec56` | inactive-tab text on dark |
| `TAB_GRAD` | `#af9a3e → #d9b722` | AngledHeader / active-tab gradient (sampled from site tabs) |
| `BG_BASE` | `#0b111b` | window background |
| `BG_PANEL` | `#191919` | panels |
| `BG_ELEV` | `#1f1917` | elevated cards / inputs |
| `TEXT` | `#fffae5` | primary text (site cream) |
| `MUTED` | `#a7a7a7` | secondary text |
| `DANGER` | `#b12138` | errors/warnings |
| Overlay rgba | `rgba(16,18,24,225)` | translucent surfaces (bar + overlay), alpha user-tunable |
| Heading font | `Oswald, Bahnschrift SemiCondensed, Segoe UI` | uppercase condensed (site uses Oswald; Bahnschrift ships with Win 11) |
| Body font | `Noto Sans, Segoe UI` | body text (site uses Noto Sans/JP) |

No font bundling in v1 — the chain picks up Oswald if installed, else Bahnschrift.
Optional polish: bundle Oswald/Noto (SIL OFL) under `presets/fonts/` via
`QFontDatabase.addApplicationFont`.

### 4.2 Qt realization — new `theme.py`

- Palette constants exported **both** as hex strings (for QSS) and `QColor`s —
  `overlay.py` drops its private `_BG/_ACCENT/_HILITE/_WIN/_LOSS` for theme imports.
- `apply_theme(app)`: **`app.setStyle("Fusion")` first** (load-bearing — the native
  windowsvista style ignores several QSS states on Win 11: tab bars, check
  indicators), then one app-wide QSS from `build_qss()` covering: `QTabBar::tab`
  (uppercase bold; selected = gold fill + black text; hover = gold underline),
  `QPushButton` (dark, 1 px gold-dim border, gold hover) + a solid-gold/black
  `primary` dynamic-property variant for **START**, `QCheckBox::indicator` (gold
  check), `QLineEdit/QComboBox/QSpinBox/QListWidget/QPlainTextEdit` (dark, thin
  scrollbars), `QGroupBox`, `QSplitter::handle`.
- `AngledHeader(QWidget)` — QSS cannot skew, so the parallelogram section banner is
  a custom `paintEvent`: `QPolygonF` skewed quad, `TAB_GRAD` gradient, black
  uppercase condensed text. Used for every section banner. Tabs stay rectangular in
  v1 (palette + banners carry the look; a skew-painted `QTabBar` is future polish).
- Applied in `cli.cmd_run` right after `QApplication(sys.argv)`, and in
  `calibrate.run_calibration_dialog` when it owns the QApplication.

## 5. Settings model

### 5.1 Exposed fields (SETTINGS tab, grouped under AngledHeaders)

| Group | Field (env key) | Widget | Applies |
|---|---|---|---|
| PLAYER | `your_fighter_name` | QLineEdit + **Refresh** (re-reads it off the account via `app._adopt_identity`) | live |
| | `your_cfn_id` | QLineEdit (fixed for the account — read at sign-in, no button) | live¹ |
| | `play_mode` | combo rank/casual/hub | live |
| | `your_side` (labeled "fallback") | combo auto/left/right | live |
| CAPTURE | *(detected resolution — read-only status)* | label | — |
| | `capture_backend` | combo dxcam/mss | next Start |
| | `capture_fps` | spin 1–60 | next Start |
| | *(calibration status: "Reading areas: auto-scaled ✓ · Anchor: **missing** — recalibrate", via `settings.find_calibration(f"{w}x{h}")`)* | label + **Recalibrate…** → existing `run_calibration_dialog` | next Start |
| ADVANCED (collapsed) | `ocr_engine`, `ocr_lang`, `ocr_min_confidence`, `ocr_upscale`, `anchor_match_threshold`, `capture_frames_per_detection`, `poll_interval_s`, `game_window_title` | per type | mixed² |

¹ also assigns `pollerw.your_id` (the poller copies it at construction — see
`app._persist_identity`).
² live: `ocr_min_confidence`, `capture_frames_per_detection`, `poll_interval_s`,
`game_window_title`; next-Start: `ocr_engine/lang/upscale`, `anchor_match_threshold`.

**Hidden (env-file only, deliberately):** credentials (secrets stay out of the GUI),
pacing/backoff, paths, `headless`/`use_stealth`, `rating_match_tolerance`, `log_level`.

Each field carries a small badge — `live` or `applies on next Start`. If scouting is
running and a next-Start field changed, offer one-click **Restart scouting** (must
wait for the new `CaptureWorker.finished` signal — `start_loop`'s re-entry guard
silently drops an immediate re-invoke).

### 5.2 Persistence mechanics — new Qt-free `settings_store.py`

1. On **Apply**: for each changed field, `dotenv.set_key(".env", "SF6_"+KEY, value)`
   (python-dotenv is already a core dep; `set_key` preserves comments and unrelated
   lines; create `.env` if absent — same CWD-relative path pydantic-settings reads).
2. **Validate** by constructing a fresh `Settings()` (re-reads `.env` → full
   pydantic validation for free). On error: show it, roll back the written keys,
   don't touch live state.
3. On success: `setattr` each changed field onto the **live shared `Settings`
   instance** (every worker/controller holds that same object; scalar assignment is
   GIL-atomic). Do **not** use `get_settings.cache_clear()` — existing holders would
   keep the stale instance.
4. **Precedence guard**: if `os.environ` already carries the key with a different
   value, warn — an OS-level env var silently overrides `.env` (pydantic priority).

### 5.3 Three stores, clear scopes

| Store | Holds |
|---|---|
| `.env` | behavior settings (single source of truth, shared with the CLI) |
| `data/overlay_stats.json` | core-7 stat selection (existing, unit-tested — **not** migrated) |
| `QSettings("sf6-scout","gui")` | cosmetics: window geometry, last tab, compact-bar position, pin |

## 6. Architecture & wiring

### 6.1 Modules

| Module | Status | Contents |
|---|---|---|
| `theme.py` | NEW | palette (hex + QColor), `build_qss()`, `apply_theme(app)`, `AngledHeader` |
| `compact.py` | NEW | `CompactBar`, `ForegroundWatcher`, pure `title_matches()` |
| `settings_store.py` | NEW, **no Qt imports** | field metadata (env key + live/restart class), `.env` write-back, validation, `apply_live()` |
| `settings_page.py` | NEW | `SettingsPage(QWidget)` form; emits `settingsApplied(dict)` |
| `control.py` | CHANGED | tab restructure; all existing signals kept; new `compactRequested` |
| `overlay.py` | CHANGED | theme colors; opacity + corner support |
| `config.py` | CHANGED | add `game_window_title`, `overlay_opacity`, `overlay_corner` |
| `app.py` | CHANGED | build bar + watcher; wiring below; `CaptureWorker.finished` signal |
| `cli.py` | CHANGED | `theme.apply_theme(app)` in `cmd_run` |
| `.env.example` | CHANGED | document the new keys |

Reused as-is: `CalibrateDialog`, `fetcher.BATTLE_STAT_GROUPS` /
`selected_stat_rows()` / `load_stat_selection()` / `save_stat_selection()`, all
controller/worker signals, the db/session/poller layers.

### 6.2 New wiring in `ScoutApp` (all main-thread; existing connections untouched)

```
controller.stateChanged   → compact.set_state          (alongside → control.set_status)
controller.cardReady      → compact.set_opponent       (alongside → overlay.show_card)
controller.confirmed      → compact.set_confirmed
watcher.gameForeground    → ScoutApp._on_game_foreground   # collapse if running/pinned; never auto-restore
control.compactRequested  → collapse
compact.restoreRequested  → control.showNormal()+raise_(); compact.hide()
settings_page.settingsApplied → settings_store persist/apply → status msg / restart prompt
```

## 7. Implementation phases (follow-up task)

| Phase | Scope | Effort | Verified by |
|---|---|---|---|
| P1 Theme foundation | `theme.py`, Fusion+QSS in `cmd_run`, restyle current window in place, unify overlay colors | 0.5–1 d | visual smoke PNGs of every surface |
| P2 Tab restructure | ControlWindow → QTabWidget (SCOUT/OVERLAY/SETTINGS-stub), move stats panel, QSettings geometry | 0.5 d | tabs render; existing signals still fire (history reshow, stat toggles) |
| P3 Settings | `settings_store.py` + unit tests, `settings_page.py`, apply/propagation, cfn-id → poller, badges + restart prompt | 1 d | Qt-free tests green; .env round-trip; live-apply observed in log |
| P4 Compact mode | `compact.py`, `game_window_title` config, collapse/restore/pin, `CaptureWorker.finished` | 0.5–1 d | Notepad-title test; focus never stolen |
| P5 Polish | calibration status line, overlay opacity/corner + preview, README | 0.5 d | preview matches overlay; docs updated |

## 8. Verification plan

- **Unit tests (Qt-free, extend `tests/test_core.py` — PySide6 stays un-imported):**
  `settings_store` .env round-trip via `tmp_path` + fresh `Settings(_env_file=…)`;
  live-vs-restart classification table; os.environ precedence warning;
  `title_matches()`; overlay-corner geometry math.
- **Visual smoke scripts** (the pattern already used in this repo's testing:
  render → `widget.grab()` → PNG review): Boot Camp window per tab, compact bar per
  state, themed overlay; checked at 150 % DPI on the 4K monitor.
- **Live checklist:** auto-collapse with `SF6_GAME_WINDOW_TITLE` pointed at a
  Notepad title; bar drag + restore + pin; no focus steal
  (`WA_ShowWithoutActivating`); overlay unchanged over a fullscreen-displayed VS
  capture (the harness from the E2E test).

## 9. Risks & mitigations

| Risk | Mitigation |
|---|---|
| Skipping `app.setStyle("Fusion")` → QSS renders inconsistently on Win 11 | hard rule in `apply_theme`, noted in code |
| OS-level `SF6_*` env vars silently shadow `.env` writes | save-time warning (§5.2.4) |
| `.env`/`data/`/`calibration/` are CWD-relative | unchanged behavior; documented ("run from repo root") |
| Capture restart race (`start_loop` re-entry guard drops calls) | new `finished` signal; restart helper waits on it |
| Auto-restore oscillation | restore is manual-only by design |
| Settings mutated while workers read them | scalars only, GIL-atomic; capture-scoped fields require restart anyway; commented in code |
| Exclusive fullscreen (no capture, no overlay) | unchanged requirement: borderless windowed; stated in README |

## 10. Out of scope (this design)

GUI implementation itself (phased follow-up above); font bundling; skew-painted
QTabBar; any change to scouting logic, endpoints, or the stat pipeline.
