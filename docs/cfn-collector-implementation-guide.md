# CFN Bulk Collector — Implementation Guide

A spec for a coding agent. Build a small, single-operator TypeScript tool that
assembles a **temporary, local, private** research dataset of Street Fighter 6
CFN player profiles, by automating Buckler's Boot Camp
(`https://www.streetfighter.com/6/buckler`).

There is no official Capcom API. Data lives behind a Capcom ID login and is
served by a Next.js app. This tool authenticates once, reuses the session, and
harvests profiles through the site's own internal JSON endpoints (with a
rendered-page fallback).

---

## 0. Hard constraints (non-negotiable — treat as acceptance criteria)

These are requirements, not suggestions. Do not implement the tool in a way that
violates them.

1. **Secondary Capcom account only.** Auth must read credentials/session from
   config/env. Never hardcode them. Assume the account can be banned; design so
   that losing it is annoying, not catastrophic.
2. **Concurrency = 1.** A single authenticated session. No parallel request fan-out.
3. **Rate limiting is mandatory and on by default.** Randomized delay between
   requests, exponential backoff on errors, and a per-run daily cap. The tool must
   not be able to run "as fast as possible" even via config.
4. **Local and private.** Data is written only to the local filesystem (SQLite +
   exports). No upload, no redistribution, no public endpoint.
5. **Minimize fields.** Persist only the fields the downstream analysis needs (plus
   the raw JSON blob for reparsing). Do not collect more than necessary.
6. **Temporary.** Provide a `purge` command that deletes the dataset. Document that
   the operator is expected to run it when analysis is done.
7. **Fail safe under blocking.** Repeated 403/429 must pause the whole run, not
   hammer through. See §7.

---

## 1. Tech stack

| Concern            | Choice                          | Notes                                              |
| ------------------ | ------------------------------- | -------------------------------------------------- |
| Runtime            | Node.js 20+ / TypeScript        | ESM modules                                        |
| Browser automation | `playwright` (Chromium)         | TS-native; persistent context                      |
| Anti-detection     | stealth layer for Playwright    | e.g. `rebrowser-playwright` or a stealth plugin    |
| HTML parsing       | `cheerio` (fallback path only)  | JSON path needs no parser                          |
| Storage            | `better-sqlite3`                | Synchronous, simple; also serves as the work queue |
| Config             | `zod` + a `.env` / `config.ts`  | Validate all knobs at startup                      |
| Logging            | `pino` (or console)             | Structured progress logs                           |
| Export             | `csv-stringify`; Parquet optional | Flat per-player feature table                     |
| CLI                | `commander` or a thin arg parser| Subcommands: `auth`, `seed`, `fetch`, `export`, `purge` |

---

## 2. Project structure

```
cfn-collector/
  src/
    config.ts          # zod-validated config + defaults
    db.ts              # better-sqlite3 connection, migrations, prepared statements
    session.ts         # Playwright persistent context, auth, re-auth detection
    buildId.ts         # extract + cache + refresh Next.js buildId
    fetcher.ts         # JSON-first profile fetch, page fallback
    ratelimit.ts       # delay+jitter, backoff, daily cap, circuit breaker
    seed.ts            # ranking-page crawler -> seeds table
    worker.ts          # queue consumer: seeds -> players
    export.ts          # players -> CSV/Parquet
    log.ts
    cli.ts             # subcommand dispatch
  data/                # gitignored: sqlite db, storageState.json, exports
  config.example.ts
  .gitignore           # MUST ignore data/, .env, storageState
  package.json
  tsconfig.json
  README.md
```

`data/` and any credential/session file must be gitignored from the first commit.

---

## 3. Configuration

Validate with zod at startup; fail fast on bad values. Defaults shown are
deliberately conservative — do not lower them without operator intent.

```ts
export const Config = {
  // identity
  capcomEmail: process.env.CAP_ID_EMAIL,        // secondary account
  capcomPassword: process.env.CAP_ID_PASSWORD,  // optional if using manual-login session
  storageStatePath: "./data/storageState.json",

  // pacing (milliseconds)
  delayMinMs: 3000,
  delayMaxMs: 6000,        // actual delay = random in [min,max]
  backoffBaseMs: 5000,
  backoffMaxMs: 300_000,
  dailyCap: 800,           // max profile fetches per calendar day
  circuitBreakerThreshold: 5, // consecutive hard-blocks before aborting the run

  // freshness
  refreshAfterDays: 14,    // skip players fetched more recently than this

  // browser
  headless: true,          // false while developing/debugging the selectors

  // scope of collection (seed crawler)
  seedRanks: ["master", "diamond"], // example bands; map to site filter values
  seedCharacters: [],      // empty = all
  seedMaxPages: 50,        // cap ranking pages crawled per band
};
```

---

## 4. Data model (SQLite)

Decouple discovery from fetching: `seeds` is the work queue, `players` is the
dataset. Store the raw JSON even when flattening columns — reparsing locally is
free, re-scraping is not.

```sql
CREATE TABLE IF NOT EXISTS seeds (
  cfn_id       TEXT PRIMARY KEY,   -- the player's short/stable ID used in URLs
  handle       TEXT,
  source       TEXT NOT NULL,      -- e.g. 'ranking:master:luke:p3'
  discovered_at INTEGER NOT NULL,  -- unix ms
  status       TEXT NOT NULL DEFAULT 'pending', -- pending|done|error|skipped
  attempts     INTEGER NOT NULL DEFAULT 0,
  last_error   TEXT
);

CREATE TABLE IF NOT EXISTS players (
  cfn_id       TEXT PRIMARY KEY,
  handle       TEXT,
  fetched_at   INTEGER NOT NULL,
  -- flattened analysis features (extend as needed, keep minimal):
  lp           INTEGER,
  mr           INTEGER,
  rank_name    TEXT,
  main_char    TEXT,
  total_matches INTEGER,
  -- always keep the source of truth:
  raw_json     TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_seeds_status ON seeds(status);
```

All writes are **upserts**. Checkpoint after **every** item (not in batches): a
long run will be interrupted, and it must resume cheaply.

---

## 5. Endpoint discovery — DO NOT hardcode from this guide

The exact paths, query parameters, field names, and DOM selectors are **not**
specified here on purpose: Buckler's is a Next.js app, the `buildId` rotates on
every Capcom deploy, and the schema drifts. The agent must **discover the live
structure** before relying on it:

1. With a logged-in session, open a profile page in a headed browser and inspect
   the Network tab. The data arrives either embedded in the page's
   `__NEXT_DATA__` `<script id="__NEXT_DATA__">` tag, and/or via a data endpoint
   of the form `/<basePath>/_next/data/<buildId>/.../<id>.json`.
2. Read the `cfn-tracker` repo (`williamsjokvist/cfn-tracker`) as a reference for
   which pages hold which data and how login is driven (Capcom ID email/password,
   headless in prod). Note it parses rendered HTML via goquery; the JSON path here
   is the faster equivalent.
3. Confirm the ranking pages' pagination + filter params live, and how player IDs
   appear in the listing markup.

Record the discovered shapes in `README.md` so the tool is maintainable when the
schema next changes.

---

## 6. Core modules

### `session.ts`
- Launch a **persistent** Playwright Chromium context (stealth-wrapped) using
  `storageStatePath`.
- `ensureAuthed()`: if no valid session, perform login. Support two modes:
  - **Manual (preferred for personal use):** open headed, let the operator log in
    once, then save `storageState`. No stored password.
  - **Credential (for unattended runs):** log in programmatically from
    `CAP_ID_EMAIL`/`CAP_ID_PASSWORD`. Higher CAPTCHA/ban risk — see §7.
- `isSessionExpired(response/page)`: detect redirect-to-login or 401/403-auth.
  Used mid-run to trigger re-auth.

### `buildId.ts`
- `getBuildId()`: fetch any profile/listing page, extract `buildId` from
  `__NEXT_DATA__`, cache it in memory.
- On a `404` from a `_next/data/...` request, treat it as **rotation**: refresh the
  buildId and retry the same item once.

```ts
async function extractBuildId(page: Page): Promise<string> {
  const json = await page.locator("#__NEXT_DATA__").textContent();
  if (!json) throw new Error("no __NEXT_DATA__");
  return JSON.parse(json).buildId as string;
}
```

### `fetcher.ts`
- `fetchPlayer(cfnId)`: **JSON-first.**
  1. Try the `_next/data/<buildId>/.../<cfnId>.json` request using the
     authenticated context's `request` (carries cookies).
  2. On 404 → refresh buildId (§buildId) and retry once.
  3. On auth failure → throw a typed `SessionExpiredError`.
  4. On any other failure → fall back to navigating the full page and reading
     `__NEXT_DATA__` (then `cheerio` only if needed).
- Returns `{ raw, flattened }`. Flattening maps the discovered JSON to the
  `players` columns; keep it tolerant of missing fields (write null, don't crash).

### `ratelimit.ts`
- `await pace()` before each network action: sleep a random duration in
  `[delayMinMs, delayMaxMs]`.
- `backoff(attempt)`: `min(backoffBaseMs * 2**attempt, backoffMaxMs)` on
  429/403/5xx.
- **Circuit breaker:** track consecutive hard-blocks; once it hits
  `circuitBreakerThreshold`, abort the run with a clear message rather than
  continuing.
- **Daily cap:** count fetches per calendar day (persist the count); when the cap
  is reached, stop gracefully so the operator resumes another day.

```ts
const jitter = (min: number, max: number) =>
  min + Math.floor(Math.random() * (max - min));
const sleep = (ms: number) => new Promise(r => setTimeout(r, ms));
async function pace(c: typeof Config) { await sleep(jitter(c.delayMinMs, c.delayMaxMs)); }
```

### `seed.ts`
- Crawl the league ranking pages for each band in `seedRanks` (× `seedCharacters`
  if set), page by page up to `seedMaxPages`.
- For each listed player, upsert into `seeds` with `status='pending'` and a
  descriptive `source`. Apply `pace()` between page requests too.
- This stage is independently runnable and resumable.

### `worker.ts`
The producer/consumer loop. Pseudocode:

```ts
async function runFetchWorker() {
  await session.ensureAuthed();
  for (;;) {
    if (rateLimit.dailyCapReached()) { log.info("daily cap reached"); break; }
    const seed = db.nextPending();              // status='pending', oldest first
    if (!seed) { log.info("queue empty"); break; }

    if (db.isFresh(seed.cfn_id, Config.refreshAfterDays)) {
      db.markSeed(seed.cfn_id, "skipped");
      continue;
    }

    try {
      await rateLimit.pace(Config);
      const { raw, flattened } = await fetcher.fetchPlayer(seed.cfn_id);
      db.upsertPlayer(seed.cfn_id, flattened, raw);
      db.markSeed(seed.cfn_id, "done");
      rateLimit.recordSuccess();
    } catch (e) {
      if (e instanceof SessionExpiredError) {
        log.warn("session expired; re-authing");
        await session.ensureAuthed();
        continue;                                 // retry same seed
      }
      const block = rateLimit.recordFailure(e);   // returns true on hard-block
      db.bumpAttempt(seed.cfn_id, String(e));
      if (block) await sleep(rateLimit.backoff(seed.attempts));
      if (rateLimit.circuitOpen()) { log.error("circuit breaker tripped"); break; }
      if (seed.attempts + 1 >= Config.maxAttempts) db.markSeed(seed.cfn_id, "error");
    }
  }
}
```

### `export.ts`
- `export()`: dump `players` to CSV (and optionally Parquet) under `data/`.
  Flat numeric-feature table suited to clustering/embedding work. Include a row
  count and timestamp in the log.

### `cli.ts`
Subcommands:
- `auth` — establish/refresh the session (headed manual login).
- `seed` — run the ranking crawler.
- `fetch` — run the worker until queue empty / daily cap / circuit break.
- `export` — write CSV/Parquet.
- `purge` — delete the SQLite db and exports (the "temporary" guarantee).

---

## 7. Non-obvious behaviors / gotchas (get these right)

- **buildId rotation** is the most common silent breakage. A previously-working
  `_next/data` URL starts 404ing the moment Capcom redeploys. Always treat 404 on
  that path as "refresh buildId and retry," not "player not found."
- **Session expiry mid-run** is normal on long runs. Detect it explicitly and
  re-auth in place; never let it cascade into a wall of failures.
- **Anti-bot.** Naked `fetch` against the endpoints tends to get blocked, which is
  why everything goes through the authenticated browser context (with stealth).
  Programmatic login is the most CAPTCHA-prone step; prefer the manual-login +
  persisted-session mode unless unattended operation is required.
- **Schema tolerance.** Field names/nesting can change between seasons/patches.
  Flattening must degrade gracefully (null over throw); the raw blob is the
  safety net.
- **Resume must be free.** Crash at item 4,000 of 5,000 → re-running `fetch`
  continues from 4,001 because every item is checkpointed and freshness-skipped.
- **Off-peak, spread out.** A few thousand fetches across several off-peak days is
  far safer than one burst. The daily cap enforces this.

---

## 8. Build milestones (ordered; each independently testable)

1. **Scaffold + config + db.** Project structure, zod config, SQLite migrations,
   `.gitignore`. Test: `purge` then fresh init creates empty tables.
2. **Session.** Persistent context + manual-login `auth` command; persist and
   reload `storageState`. Test: re-running `auth` reuses the session without a new
   login.
3. **buildId + single fetch.** Implement `buildId.ts` and `fetchPlayer` for one
   hardcoded CFN id (JSON path + page fallback). Test: prints flattened fields and
   stores the row.
4. **Rate limiter.** Delay/jitter, backoff, daily cap, circuit breaker. Test:
   simulated 429s trigger backoff and eventually trip the breaker.
5. **Seed crawler.** Ranking-page harvester → `seeds`. Test: a small `seedMaxPages`
   populates pending seeds with sensible `source` tags.
6. **Worker.** The full loop wiring §6 together. Test: end-to-end on ~20 seeds,
   then kill mid-run and confirm clean resume.
7. **Export + purge.** CSV/Parquet out; purge deletes everything. Test: exported
   row count matches `players`.

---

## 9. Definition of done

- All §0 hard constraints hold in code (not just docs).
- `auth → seed → fetch → export` runs end-to-end and is interruptible/resumable at
  any point.
- buildId rotation and session expiry are handled live without manual restart.
- Repeated blocking aborts cleanly via the circuit breaker.
- `purge` fully removes the dataset.
- `README.md` documents the discovered endpoint/selector shapes and the
  responsible-use posture.

---

## 10. Out of scope (do not build)

- Any public-facing API, hosted service, or redistribution of collected data.
- Multi-account rotation or proxy pools to evade rate limits / bans.
- Parallel/high-throughput fetching.
- Persisting more player fields than the analysis requires.

---

### Note for the operator (carry into README)

This automates bulk collection of other players' data from a site whose terms do
not sanction it, using an undocumented endpoint. Keep it to a secondary account,
keep volume and rate modest, keep the dataset local, private, and temporary, and
delete it when the analysis is complete. This is a research-posture tradeoff, not
legal advice.
