"""Fetch a resolved opponent's Stats -> Results page and flatten it into a ScoutCard.

URL is confirmed: ``/profile/{short_id}/play`` (Results = ``play_nav7``), data under
``__NEXT_DATA__ -> props.pageProps``.

The exact *field names* under pageProps for win/loss/by-mode/results-vs-character are
**not confirmed** (plan §13). Everything below extracts defensively via candidate key
sets and deep search, and returns None on a miss. Map the real names once you've
captured a live ``/play`` page — the candidate lists are centralised here so it's a
one-spot edit. The raw blob is always kept in the cache for reparsing.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import extract as ex
from .log import get_logger
from .session import BUCKLER_BASE, BrowserSession

log = get_logger("fetcher")


# play.battle_stats field -> (group, human label), "average over last 100 matches".
# Confirmed by matching every value against the in-game Stats screen.
# Deliberately trimmed to the CORE behaviours the app focuses on (product decision
# 2026-07-18); the raw blob keeps every field, so re-adding one is a one-line edit here
# and it shows up in the control-window panel + overlay automatically.
BATTLE_STAT_GROUPS: list[tuple[str, list[tuple[str, str]]]] = [
    ("Drive Reversals", [("drive_reversal", "Times Used")]),
    ("Drive Parries", [("drive_parry", "Successful Uses")]),
    ("Drive Impacts", [
        ("drive_impact", "Performed"),
        ("drive_impact_to_drive_impact", "Opp DI Countered With Own"),
    ]),
    ("Throws", [
        ("throw_count", "Times Landed"),
        ("received_throw_count", "Times Hit By"),
        ("throw_tech", "Throw Escapes"),
    ]),
]


# Every stat key, in display order — the default "show everything" selection.
ALL_STAT_KEYS: list[str] = [key for _, fields in BATTLE_STAT_GROUPS for key, _ in fields]


def selected_stat_rows(
    battle_stats: dict | None, selected: Iterable[str] | None = None
) -> list[tuple[str, str, float]]:
    """(group, label, value) rows for the ``selected`` stat keys (None -> all),
    in BATTLE_STAT_GROUPS display order; stats absent from the data are skipped."""
    bs = battle_stats or {}
    want = set(ALL_STAT_KEYS if selected is None else selected)
    rows: list[tuple[str, str, float]] = []
    for group, fields in BATTLE_STAT_GROUPS:
        for key, label in fields:
            if key in want and bs.get(key) is not None:
                rows.append((group, label, bs[key]))
    return rows


def battle_stat_rows(card: ScoutCard) -> list[tuple[str, str, float]]:
    """Flatten a card's battle_stats into (group, label, value) rows for display."""
    return selected_stat_rows(card.battle_stats)


# ---- overlay stat-selection persistence (which behavioural stats to show) ----


def load_stat_selection(path: Path) -> list[str]:
    """The persisted selection of stat keys; unknown keys dropped, missing/invalid
    file -> all stats (the out-of-the-box default)."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return list(ALL_STAT_KEYS)
    if not isinstance(data, list):
        return list(ALL_STAT_KEYS)
    known = set(ALL_STAT_KEYS)
    return [k for k in data if k in known]


def save_stat_selection(path: Path, keys: Iterable[str]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(list(keys), indent=1), encoding="utf-8")


def play_url(short_id: str) -> str:
    return f"{BUCKLER_BASE}/profile/{short_id}/play"


def profile_url(short_id: str) -> str:
    return f"{BUCKLER_BASE}/profile/{short_id}"


# /play pageProps schema — confirmed against a live logged-in page:
#   fighter_banner_info.personal_info.fighter_id           -> player name
#   fighter_banner_info.favorite_character_id              -> main character (numeric id)
#   fighter_banner_info.favorite_character_league_info     -> {master_rating, league_point, ...}
#   fighter_banner_info.main_circle.circle_name            -> club name (NOT the player name)
#   play.character_win_rates[]   = {character_id, character_name, battle_count, win_count}
#   play.character_win_rates_by_rival_character[] = per-character vs-rival matchup table


@dataclass
class CharStat:
    character: str
    wins: int | None = None
    losses: int | None = None
    matches: int | None = None
    win_rate: float | None = None


@dataclass
class ScoutCard:
    short_id: str
    name: str | None = None
    rating: int | None = None
    rating_kind: str | None = None       # 'MR' | 'LP'
    main_character: str | None = None
    overall_wins: int | None = None
    overall_losses: int | None = None
    overall_matches: int | None = None
    overall_win_rate: float | None = None
    vs_your_character: CharStat | None = None
    your_character: str | None = None
    top_characters: list[CharStat] = field(default_factory=list)
    # Behavioural stats, avg over last 100 matches (raw play.battle_stats; see
    # BATTLE_STAT_GROUPS for the field->label map). Throw escapes = battle_stats["throw_tech"].
    battle_stats: dict | None = None
    partial: bool = False                # True if key fields could not be extracted

    def to_overlay_dict(self) -> dict:
        d = asdict(self)
        return d


# "Any" (all-characters total) and "Random" are pseudo-characters in character_win_rates:
# exclude them from the per-character list; "Any" doubles as the authoritative overall.
_ANY_CHAR_ID = 253
_RANDOM_CHAR_ID = 254


def _is_pseudo_char(c: dict) -> bool:
    return (c.get("character_id") in (_ANY_CHAR_ID, _RANDOM_CHAR_ID)
            or str(c.get("character_alpha") or "").upper() in ("ANY", "RANDOM"))


def _char_win_stat(c: dict) -> CharStat:
    """One entry of play.character_win_rates -> CharStat."""
    b = ex.to_int(c.get("battle_count")) or 0
    w = ex.to_int(c.get("win_count")) or 0
    return CharStat(
        character=c.get("character_name") or "?",
        wins=w if b else None,
        losses=(b - w) if b else None,
        matches=b or None,
        win_rate=round(w / b * 100, 1) if b else None,
    )


def _vs_character(play: dict, opp_char_id, your_character: str) -> CharStat | None:
    """Opponent's record (on their main character) vs ``your_character``, from the
    play.character_win_rates_by_rival_character matchup table."""
    yc = your_character.lower()
    for entry in play.get("character_win_rates_by_rival_character") or []:
        if not isinstance(entry, dict) or entry.get("character_id") != opp_char_id:
            continue
        for r in entry.get("rival_character_win_rates") or []:
            if str(r.get("rival_character_name") or "").lower() == yc:
                b = ex.to_int(r.get("battle_count")) or 0
                w = ex.to_int(r.get("win_count")) or 0
                return CharStat(
                    character=r.get("rival_character_name") or your_character,
                    wins=w if b else None, losses=(b - w) if b else None,
                    matches=b or None, win_rate=round(w / b * 100, 1) if b else None,
                )
    return None


def flatten_play(props: dict, *, short_id: str, your_character: str | None = None) -> ScoutCard:
    """Flatten the /play pageProps into a ScoutCard (schema confirmed live). Null over throw.

    ``your_character`` is optional: when provided (e.g. derived from the VS screen) it adds
    the opponent's record vs that character; the scout never requires it as input.
    """
    card = ScoutCard(short_id=short_id, your_character=your_character)
    try:
        banner = props.get("fighter_banner_info") or {}
        play = props.get("play") or {}
        card.name = (banner.get("personal_info") or {}).get("fighter_id") or None

        league = banner.get("favorite_character_league_info") or {}
        mr = ex.to_int(league.get("master_rating"))
        lp = ex.to_int(league.get("league_point"))
        if mr:
            card.rating, card.rating_kind = mr, "MR"
        elif lp is not None:
            card.rating, card.rating_kind = lp, "LP"

        win_rates = [c for c in (play.get("character_win_rates") or []) if isinstance(c, dict)]
        id_to_name = {c.get("character_id"): c.get("character_name") for c in win_rates}
        card.main_character = id_to_name.get(banner.get("favorite_character_id"))

        real = [c for c in win_rates if not _is_pseudo_char(c)]
        any_row = next((c for c in win_rates if c.get("character_id") == _ANY_CHAR_ID
                        or str(c.get("character_alpha") or "").upper() == "ANY"), None)
        # Overall = the "Any" aggregate row if present, else the sum across real characters.
        if any_row is not None:
            ow = ex.to_int(any_row.get("win_count")) or 0
            ob = ex.to_int(any_row.get("battle_count")) or 0
        else:
            ow = sum(ex.to_int(c.get("win_count")) or 0 for c in real)
            ob = sum(ex.to_int(c.get("battle_count")) or 0 for c in real)
        if ob:
            card.overall_wins, card.overall_losses, card.overall_matches = ow, ob - ow, ob
            card.overall_win_rate = round(ow / ob * 100, 1)

        stats = [_char_win_stat(c) for c in real if (ex.to_int(c.get("battle_count")) or 0) > 0]
        card.top_characters = sorted(stats, key=lambda c: c.matches or 0, reverse=True)[:5]

        # Behavioural stats (avg over last 100 matches) — kept raw; see BATTLE_STAT_GROUPS.
        card.battle_stats = play.get("battle_stats") or None

        if your_character:
            card.vs_your_character = _vs_character(
                play, banner.get("favorite_character_id"), your_character)

        card.partial = card.overall_win_rate is None and not card.top_characters
        if card.partial:
            log.warning("flatten_play: no stats parsed for %s — schema may have drifted", short_id)
    except Exception as e:  # noqa: BLE001 - never let flattening crash the scout
        log.exception("flatten_play failed for %s: %s", short_id, e)
        card.partial = True
    return card


def fetch_scouting(
    session: BrowserSession, short_id: str, your_character: str | None = None
) -> tuple[ScoutCard, dict]:
    """Fetch /play and return (flattened ScoutCard, raw pageProps blob)."""
    props = session.get_page_props(play_url(short_id))
    card = flatten_play(props, short_id=short_id, your_character=your_character)
    return card, props


def fetch_own_identity(session: BrowserSession, short_id: str) -> str | None:
    """Your own Fighter ID (display name), read from your own profile.

    Exactly the field the overlay shows for opponents
    (``fighter_banner_info.personal_info.fighter_id``) — so this adds no new schema
    surface: if opponent names work, this works. It exists because the scout needs your
    display name to tell which VS-screen side is *you*, and a name left over from a
    previous account makes it pick the wrong side.
    """
    card, _props = fetch_scouting(session, short_id)
    return card.name


# At most this many *discovered* candidates are fetched before giving up (each is one
# request). An id already on file is tried on top of that, and costs nothing to try.
ID_CANDIDATE_LIMIT = 4


def _name_of(session: BrowserSession, short_id: str) -> str | None:
    """The Fighter name on ``short_id``'s profile, or None if it can't be read."""
    try:
        return fetch_own_identity(session, short_id)
    except Exception as e:  # noqa: BLE001 - a candidate that won't fetch isn't ours
        log.warning("profile fetch failed for candidate %s: %s", short_id, e)
        return None


def detect_identity(
    session: BrowserSession, *, known: str | None = None, known_first: bool = False
) -> tuple[str | None, str | None]:
    """``(short_id, fighter_name)`` for the signed-in account; either may be None.

    Only the *id* is uncertain — Buckler's own-user pageProps path is unconfirmed, so the
    session offers several candidates. Each is confirmed by fetching its profile: a
    candidate that yields a display name is a real profile, and the name is exactly what
    we needed anyway, from the same field the overlay uses for opponents. So the fetch is
    validation and payload in one, and nothing is adopted unverified.

    ``known`` is an id already on file, which discovery has no need to rediscover. Where
    it sits in the order is the whole point:

    * ``known_first`` — a *refresh* of the same account, where the id is settled and only
      the name may have gone stale. Tried alone, returning before the home page is even
      opened. That matters: discovery costs a navigation plus up to 11s waiting on props
      and a header which, as of 2026-07-31, no longer carry an id at all (the account
      menu links ``/profile/auth`` and a placeholder ``/profile/0/…``), so it would fail
      slowly on every launch and dump a whoami diagnostic each time.
    * otherwise — the Detect button, whose job is to *find* the id, including correcting
      one typed wrong. A real discovery has to win, so the known id is the last resort:
      better than telling the user to paste an id that is already in the box.

    Blocking network work — call it off the GUI thread.
    """
    if known and known_first:
        name = _name_of(session, known)
        if name:
            log.info("identity confirmed from the id on file: %s = %r", known, name)
            return known, name
        log.info("id on file (%s) gave no profile name — falling back to discovery", known)
    try:
        candidates = session.own_id_candidates()
    except Exception as e:  # noqa: BLE001 - discovery is optional when an id is on file
        log.warning("own-id lookup failed: %s", e)
        candidates = []
    first: str | None = None
    for sid in candidates[:ID_CANDIDATE_LIMIT]:
        first = first or sid
        name = _name_of(session, sid)
        if name:
            log.info("identity confirmed: %s = %r", sid, name)
            return sid, name
        log.info("candidate %s has no profile name — trying the next", sid)
    if known and not known_first:
        name = _name_of(session, known)
        if name:
            log.info("identity confirmed from the id on file: %s = %r", known, name)
            return known, name
    # Nothing confirmed. Hand back the best guess (if any) with no name, so the caller
    # can offer it for confirmation rather than pretending it's verified.
    return first, None
