"""Next.js ``buildId`` extraction + cache.

The primary fetch path here navigates full pages and reads ``__NEXT_DATA__`` directly,
so a rotated ``buildId`` does not 404 us the way the bulk tool's ``_next/data`` requests
did. We still extract and cache it: it's the rotation signal, and ``next_data_url`` is
kept available should a JSON-endpoint fast-path be wired in later.
"""

from __future__ import annotations

from .db import Database
from .log import get_logger

log = get_logger("build_id")

_KEY = "build_id"


def extract_build_id(next_data: dict | None) -> str | None:
    if not next_data:
        return None
    bid = next_data.get("buildId")
    return str(bid) if bid else None


class BuildIdCache:
    def __init__(self, db: Database):
        self._db = db

    def get(self) -> str | None:
        return self._db.kv_get(_KEY)

    def update(self, next_data: dict | None) -> str | None:
        bid = extract_build_id(next_data)
        if bid and bid != self.get():
            log.info("buildId -> %s", bid)
            self._db.kv_set(_KEY, bid)
        return bid


def next_data_url(base: str, build_id: str, page_path: str, query: str = "") -> str:
    """Construct a ``/_next/data/<buildId>/<page>.json`` URL (optional JSON fast-path)."""
    page_path = page_path.strip("/")
    url = f"{base}/_next/data/{build_id}/{page_path}.json"
    return f"{url}?{query}" if query else url
