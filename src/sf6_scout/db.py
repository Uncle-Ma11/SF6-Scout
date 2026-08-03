"""Session-scoped opponent cache (SQLite, stdlib).

One row per opponent faced *this run*, keyed by the OCR signature ``(name, rating)``
until a ``short_id`` is resolved. Re-encounters (rematch, game 2/3) hit the cache and
are instant — no OCR, no refetch. The cache is started fresh each run (new
``session_id``); ``clear_other_sessions`` honours the "cleared each run" rule while
keeping the current session crash-durable on disk.

Thread-safe: a single connection guarded by a lock. Volume is tiny, so a global
lock is simpler and plenty fast.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from .log import get_logger

log = get_logger("db")


def _now_ms() -> int:
    return int(time.time() * 1000)


# Resolution levels for an opponent row.
UNRESOLVED = 0  # OCR captured, not yet mapped to a short_id
RESOLVED = 1    # mapped to short_id via search + MR/LP disambiguation (a guess)
CONFIRMED = 2   # short_id confirmed by the battle-log poller (authoritative)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS sessions (
    id             TEXT PRIMARY KEY,
    started_at     INTEGER NOT NULL,
    mode           TEXT,
    your_character TEXT
);

CREATE TABLE IF NOT EXISTS opponents (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id     TEXT NOT NULL,
    name           TEXT,
    rating         INTEGER,
    rating_kind    TEXT,          -- 'MR' | 'LP' | NULL
    character      TEXT,
    ocr_confidence REAL,
    short_id       TEXT,
    resolution     INTEGER NOT NULL DEFAULT 0,
    stats_json     TEXT,          -- flattened ScoutCard
    raw_json       TEXT,          -- raw props.pageProps blob (reparse-friendly)
    first_seen_at  INTEGER NOT NULL,
    last_seen_at   INTEGER NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_opp_sig ON opponents(session_id, name, rating);
CREATE INDEX IF NOT EXISTS idx_opp_short ON opponents(session_id, short_id);
"""


class Database:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        with self._lock:
            self._conn.executescript(_SCHEMA)
            self._conn.commit()
        self._session_id: str | None = None

    # ---- lifecycle --------------------------------------------------------
    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @property
    def session_id(self) -> str:
        if self._session_id is None:
            raise RuntimeError("no active session; call start_session() first")
        return self._session_id

    def start_session(self, mode: str | None, your_character: str | None = None) -> str:
        sid = uuid.uuid4().hex
        with self._lock:
            self._conn.execute(
                "INSERT INTO sessions(id, started_at, mode, your_character) VALUES (?,?,?,?)",
                (sid, _now_ms(), mode, your_character),
            )
            self._conn.commit()
        self._session_id = sid
        log.info("started session %s (mode=%s, char=%s)", sid[:8], mode, your_character)
        return sid

    def clear_other_sessions(self) -> None:
        """Drop opponent rows that don't belong to the current session ('fresh each run')."""
        with self._lock:
            self._conn.execute(
                "DELETE FROM opponents WHERE session_id != ?", (self.session_id,)
            )
            self._conn.execute(
                "DELETE FROM sessions WHERE id != ?", (self.session_id,)
            )
            self._conn.commit()

    # ---- opponent cache ---------------------------------------------------
    def record_ocr(
        self,
        name: str | None,
        rating: int | None,
        rating_kind: str | None,
        character: str | None,
        confidence: float | None,
    ) -> int:
        """Upsert the OCR signature for the current session; returns the row id.

        On a repeat signature we bump ``last_seen_at`` and keep the higher-confidence
        name/character read.
        """
        now = _now_ms()
        with self._lock:
            cur = self._conn.execute(
                "SELECT id, ocr_confidence FROM opponents "
                "WHERE session_id=? AND name IS ? AND rating IS ?",
                (self.session_id, name, rating),
            )
            row = cur.fetchone()
            if row is None:
                cur = self._conn.execute(
                    "INSERT INTO opponents("
                    " session_id, name, rating, rating_kind, character, ocr_confidence,"
                    " resolution, first_seen_at, last_seen_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (self.session_id, name, rating, rating_kind, character,
                     confidence, UNRESOLVED, now, now),
                )
                self._conn.commit()
                return int(cur.lastrowid)
            # update existing
            keep_better = (confidence or 0) > (row["ocr_confidence"] or 0)
            if keep_better:
                self._conn.execute(
                    "UPDATE opponents SET ocr_confidence=?, character=COALESCE(?, character),"
                    " rating_kind=COALESCE(?, rating_kind), last_seen_at=? WHERE id=?",
                    (confidence, character, rating_kind, now, row["id"]),
                )
            else:
                self._conn.execute(
                    "UPDATE opponents SET last_seen_at=? WHERE id=?", (now, row["id"])
                )
            self._conn.commit()
            return int(row["id"])

    def create_for_short_id(self, short_id: str, resolution: int = CONFIRMED) -> int:
        """Insert a fresh opponent row keyed only by short_id (poller-discovered)."""
        now = _now_ms()
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO opponents(session_id, short_id, resolution, first_seen_at, last_seen_at)"
                " VALUES (?,?,?,?,?)",
                (self.session_id, short_id, resolution, now, now),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def set_resolved(self, row_id: int, short_id: str, resolution: int = RESOLVED) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE opponents SET short_id=?, resolution=MAX(resolution, ?), last_seen_at=? "
                "WHERE id=?",
                (short_id, resolution, _now_ms(), row_id),
            )
            self._conn.commit()

    def set_stats(self, row_id: int, stats: dict[str, Any] | None, raw: Any | None) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE opponents SET stats_json=?, raw_json=?, last_seen_at=? WHERE id=?",
                (
                    json.dumps(stats) if stats is not None else None,
                    json.dumps(raw) if raw is not None else None,
                    _now_ms(),
                    row_id,
                ),
            )
            self._conn.commit()

    def get_cached(self, name: str | None, rating: int | None) -> dict[str, Any] | None:
        with self._lock:
            cur = self._conn.execute(
                "SELECT * FROM opponents WHERE session_id=? AND name IS ? AND rating IS ?",
                (self.session_id, name, rating),
            )
            row = cur.fetchone()
        return _row_to_dict(row)

    def get_by_short_id(self, short_id: str) -> dict[str, Any] | None:
        with self._lock:
            cur = self._conn.execute(
                "SELECT * FROM opponents WHERE session_id=? AND short_id=? "
                "ORDER BY last_seen_at DESC LIMIT 1",
                (self.session_id, short_id),
            )
            row = cur.fetchone()
        return _row_to_dict(row)

    def known_players(self) -> list[dict[str, Any]]:
        """This session's CONFIRMED opponents that already have stats on file.

        Their rows carry the opponent's *real* Fighter ID — the fetch wrote it, whether the
        row started from an OCR read or from the battle-log poller. That makes them a local
        answer to a mangled read of somebody already played today; see
        ``ScoutController._known_short_id``. Newest first, so a re-encounter matches against
        the freshest copy.
        """
        with self._lock:
            cur = self._conn.execute(
                "SELECT * FROM opponents WHERE session_id=? AND resolution>=? "
                "AND short_id IS NOT NULL AND stats_json IS NOT NULL "
                "ORDER BY last_seen_at DESC",
                (self.session_id, CONFIRMED),
            )
            rows = cur.fetchall()
        return [_row_to_dict(r) for r in rows if r is not None]  # type: ignore[misc]

    def claim_unresolved(self, short_id: str, within_ms: int) -> dict[str, Any] | None:
        """Attach ``short_id`` to the newest still-unresolved OCR row, if it is recent.

        An unresolved row has no short_id, so ``get_by_short_id`` can never reach it. Left
        alone it stays orphaned for the life of the session while the poller confirms some
        *other* row for the same player — live 2026-08-02 that happened twice in one
        session ('Conscript' and 'FishBird'), and both times the card the player saw came
        from the older row's long-stale blob. The window stops a forgotten row from
        swallowing an unrelated match an hour later.
        """
        cutoff = _now_ms() - max(0, within_ms)
        with self._lock:
            cur = self._conn.execute(
                "SELECT id FROM opponents WHERE session_id=? AND resolution=? "
                "AND short_id IS NULL AND first_seen_at>=? "
                "ORDER BY first_seen_at DESC LIMIT 1",
                (self.session_id, UNRESOLVED, cutoff),
            )
            row = cur.fetchone()
            if row is None:
                return None
            row_id = int(row["id"])
            self._conn.execute(
                "UPDATE opponents SET short_id=?, resolution=?, last_seen_at=? WHERE id=?",
                (short_id, CONFIRMED, _now_ms(), row_id),
            )
            self._conn.commit()
            return self.get_row(row_id)

    def get_row(self, row_id: int) -> dict[str, Any] | None:
        with self._lock:
            cur = self._conn.execute("SELECT * FROM opponents WHERE id=?", (row_id,))
            row = cur.fetchone()
        return _row_to_dict(row)

    def list_opponents(self) -> list[dict[str, Any]]:
        with self._lock:
            cur = self._conn.execute(
                "SELECT * FROM opponents WHERE session_id=? ORDER BY last_seen_at DESC",
                (self.session_id,),
            )
            rows = cur.fetchall()
        return [_row_to_dict(r) for r in rows if r is not None]  # type: ignore[misc]

    # ---- kv (buildId cache, misc counters) --------------------------------
    def kv_get(self, key: str) -> str | None:
        with self._lock:
            cur = self._conn.execute("SELECT value FROM kv WHERE key=?", (key,))
            row = cur.fetchone()
        return row["value"] if row else None

    def kv_set(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO kv(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )
            self._conn.commit()

    # ---- purge ------------------------------------------------------------
    def purge(self) -> None:
        with self._lock:
            self._conn.executescript(
                "DELETE FROM opponents; DELETE FROM sessions; DELETE FROM kv;"
            )
            self._conn.commit()


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    d = dict(row)
    for blob_key in ("stats_json", "raw_json"):
        if d.get(blob_key):
            try:
                d[blob_key.removesuffix("_json")] = json.loads(d[blob_key])
            except (ValueError, TypeError):
                d[blob_key.removesuffix("_json")] = None
    return d
