"""Authoritative opponent identification via your own battle-log.

Polls ``/profile/{your_id}/battlelog/{mode}?page=1`` (your own profile, tiny volume),
reads the newest replay, and returns the opponent's ``short_id`` — the one in
``player{1,2}_info.player.short_id`` that isn't you. This confirms or corrects the OCR
guess, and covers game-1 OCR misses for games 2/3+.

Confirmed fields (plan §13): ``player{1,2}_info.player.short_id``, replay URL shape.
Battle-log ingestion latency is **unconfirmed (~1–3 min — measure)**, which is why this
is the safety net, not the primary game-1 path.

This module holds the pure parse + a single-shot poll; the ~10s cadence/thread lives in
``app.py`` (PollerWorker).
"""

from __future__ import annotations

from . import extract as ex
from .log import get_logger
from .session import BUCKLER_BASE, BrowserSession

log = get_logger("poller")


def battlelog_url(your_id: str, mode: str, page: int = 1) -> str:
    return f"{BUCKLER_BASE}/profile/{your_id}/battlelog/{mode}?page={page}"


def _replays(props: dict) -> list[dict]:
    """Find the replay list (items carry player1_info / player2_info)."""
    arr = ex.find_array_of(props, ["player1_info"]) or ex.find_array_of(props, ["player2_info"])
    return arr or []


def _short_id_of(player_info: dict | None) -> str | None:
    sid = ex.dig(player_info, "player", "short_id")
    if sid is None:
        sid = ex.find_key(player_info or {}, "short_id", "shortId")
    return str(sid) if sid is not None else None


def opponent_from_replay(replay: dict, your_id: str) -> str | None:
    """Return the opponent short_id from one replay (the side that isn't you)."""
    p1 = _short_id_of(replay.get("player1_info"))
    p2 = _short_id_of(replay.get("player2_info"))
    your = str(your_id)
    if p1 and p1 != your:
        return p1
    if p2 and p2 != your:
        return p2
    return None


def latest_opponent_short_id(props: dict, your_id: str) -> str | None:
    replays = _replays(props)
    if not replays:
        return None
    return opponent_from_replay(replays[0], your_id)


def poll_once(session: BrowserSession, your_id: str, mode: str) -> str | None:
    """Single battle-log poll → newest opponent short_id (or None).

    Every failure here used to return a bare ``None``, which is also what "you haven't
    played yet" looks like — so a poller that had never once worked was indistinguishable
    from a quiet one, and stayed unnoticed until a deferred detection failed to recover.
    The three outcomes are now told apart in the log.
    """
    url = battlelog_url(your_id, mode)
    try:
        props = session.get_page_props(url)
    except Exception as e:  # noqa: BLE001
        log.warning("battle-log poll failed: %s", e)
        return None
    if not props:
        log.warning("battle-log carried no pageProps (%s) — the page is not serving them; "
                    "see the pageshape dump in data/debug/", url)
        return None
    sid = latest_opponent_short_id(props, your_id)
    if sid is None:
        log.info("battle-log had no usable replay yet (pageProps keys: %s)",
                 sorted(props)[:8] if isinstance(props, dict) else type(props).__name__)
    return sid
