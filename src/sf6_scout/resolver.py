"""Resolve an OCR'd (name, MR/LP) to a Buckler's ``short_id``.

Flow (plan §9): search Fighters-List by name -> candidate banners -> disambiguate by
MR/LP (exact, else nearest within tolerance to absorb OCR slips); single name match is
taken directly; character breaks ties. On failure (bad OCR name / no candidates) we mark
*unresolved* and defer to the poller rather than guess.

The search endpoint is CONFIRMED live (see the constants below): the results carry both
MR and LP per candidate, so the banner-expansion fallback is normally idle — it remains
for schema drift. The name search is a substring match server-side, which also absorbs
tail-truncated OCR names (long names overflow the fixed-width VS-screen crop).
"""

from __future__ import annotations

from dataclasses import dataclass

from . import extract as ex
from .config import Settings
from .fetcher import profile_url
from .log import get_logger
from .ocr import OcrResult
from .session import BUCKLER_BASE, BrowserSession

log = get_logger("resolver")

# --- Search endpoint — CONFIRMED live (2026-07-18, headed session): the Players search
# page /fighterslist/search navigates to
#     /fighterslist/search/result?fighter_id=<name>&page=1
# ``page`` is REQUIRED — omitting it returns HTTP 400. The UI enforces a >=4-char
# minimum for player-name search. Results come back both SSR (__NEXT_DATA__) and via the
# Next.js data route; pageProps carries ``fighter_banner_list`` — one banner per hit,
# with personal_info (short_id, fighter_id) and favorite_character_league_info carrying
# BOTH master_rating and league_point, so no banner expansion is normally needed.
_SEARCH_PATH = "/fighterslist/search/result"
_PARAM_NAME = "fighter_id"
_PARAM_PAGE = "page"
# Candidate list location + per-candidate field paths (first hit wins; the flat
# single-key fallbacks cover schema drift and older shapes).
_CANDIDATE_LIST_KEY = "fighter_banner_list"
_CAND_SHORT_ID = (("personal_info", "short_id"), ("short_id",), ("shortId",))
_CAND_NAME = (("personal_info", "fighter_id"), ("fighter_id",), ("personal_name",), ("name",))
_CAND_MR = (("favorite_character_league_info", "master_rating"), ("master_rating",), ("mr",))
_CAND_LP = (("favorite_character_league_info", "league_point"), ("league_point",), ("lp",))
_CAND_CHAR = (("favorite_character_name",), ("main_character_name",), ("character_name",))
# Leaf key names for deep-searching a fetched *profile banner* (rating expansion).
_MR_KEYS = ("master_rating", "mr")
_LP_KEYS = ("league_point", "lp")

# How many candidates we're willing to expand with a banner fetch when search lacks rating.
_MAX_BANNER_EXPANSIONS = 5


@dataclass
class Candidate:
    short_id: str
    name: str | None
    rating: int | None
    rating_kind: str | None
    character: str | None


@dataclass
class Resolution:
    short_id: str | None = None
    method: str = "none"     # 'single' | 'rating-match' | 'rating-nearest' | 'none'
    candidate: Candidate | None = None
    candidate_count: int = 0

    @property
    def ok(self) -> bool:
        return self.short_id is not None


def build_search_url(name: str, character: str | None = None,
                     league_min: int | None = None, league_max: int | None = None) -> str:
    """Confirmed-good search URL: only ``fighter_id`` + ``page`` are known-valid params
    (the endpoint 400s readily on malformed queries), so the unconfirmed character /
    league filters are accepted here for API stability but NOT sent — candidates are
    disambiguated client-side from the response instead."""
    from urllib.parse import urlencode

    params: dict[str, str] = {_PARAM_NAME: name, _PARAM_PAGE: "1"}
    return f"{BUCKLER_BASE}{_SEARCH_PATH}?{urlencode(params)}"


def _candidate_from(node: dict) -> Candidate | None:
    short_id = ex.first(node, _CAND_SHORT_ID)
    if not short_id:
        return None
    name = ex.first(node, _CAND_NAME)
    mr = ex.to_int(ex.first(node, _CAND_MR))
    lp = ex.to_int(ex.first(node, _CAND_LP))
    rating, kind = (mr, "MR") if mr else (lp, "LP") if lp is not None else (None, None)
    character = ex.first(node, _CAND_CHAR)
    return Candidate(str(short_id), name, rating, kind,
                     str(character) if character else None)


def _extract_candidates(props: dict) -> list[Candidate]:
    raw = ex.find_key(props, _CANDIDATE_LIST_KEY)
    if not isinstance(raw, list):
        raw = (ex.find_array_of(props, ["personal_info"])
               or ex.find_array_of(props, ["short_id"]) or [])
    out = [c for c in (_candidate_from(n) for n in raw if isinstance(n, dict)) if c]
    return out


def _expand_missing_ratings(session: BrowserSession, candidates: list[Candidate]) -> None:
    """If search results lacked MR/LP, fetch each candidate's banner to fill it in."""
    missing = [c for c in candidates if c.rating is None][:_MAX_BANNER_EXPANSIONS]
    for c in missing:
        try:
            props = session.get_page_props(profile_url(c.short_id))
            mr = ex.to_int(ex.find_key(props, *_MR_KEYS))
            lp = ex.to_int(ex.find_key(props, *_LP_KEYS))
            if mr:
                c.rating, c.rating_kind = mr, "MR"
            elif lp is not None:
                c.rating, c.rating_kind = lp, "LP"
        except Exception as e:  # noqa: BLE001
            log.debug("banner expand failed for %s: %s", c.short_id, e)


def _name_matches(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return False
    return a.strip().casefold() == b.strip().casefold()


def resolve(session: BrowserSession, ocr: OcrResult, settings: Settings) -> Resolution:
    """Resolve an OCR result to a short_id. Returns an unresolved Resolution on failure."""
    if not ocr.name:
        return Resolution(method="none")

    # Bias the search by rating band when we have one (narrows candidates server-side).
    band = settings.rating_match_tolerance * 4
    lo = hi = None
    if ocr.rating is not None and ocr.rating_kind == "LP":
        lo, hi = max(0, ocr.rating - band), ocr.rating + band

    url = build_search_url(ocr.name, character=ocr.character, league_min=lo, league_max=hi)
    try:
        props = session.get_page_props(url)
    except Exception as e:  # noqa: BLE001
        log.warning("search failed for %r: %s", ocr.name, e)
        return Resolution(method="none")

    candidates = _extract_candidates(props)
    res = Resolution(candidate_count=len(candidates))
    if not candidates:
        log.info("no candidates for %r — deferring to poller", ocr.name)
        return res

    # Prefer exact name matches; if the search is fuzzy, this trims the field.
    named = [c for c in candidates if _name_matches(c.name, ocr.name)] or candidates

    if len(named) == 1 and ocr.rating is None:
        c = named[0]
        return Resolution(short_id=c.short_id, method="single", candidate=c,
                          candidate_count=len(candidates))

    if ocr.rating is not None:
        if any(c.rating is None for c in named):
            _expand_missing_ratings(session, named)
        tol = settings.rating_match_tolerance
        rated = [c for c in named if c.rating is not None]
        exact = [c for c in rated if abs(c.rating - ocr.rating) <= tol]  # type: ignore[operator]
        if ocr.character:  # use character as a tiebreaker when present
            chosen = next((c for c in exact if c.character
                           and c.character.lower() == ocr.character.lower()), None)
            if chosen:
                return Resolution(short_id=chosen.short_id, method="rating-match",
                                  candidate=chosen, candidate_count=len(candidates))
        if exact:
            chosen = min(exact, key=lambda c: abs(c.rating - ocr.rating))  # type: ignore[operator]
            return Resolution(short_id=chosen.short_id, method="rating-match",
                              candidate=chosen, candidate_count=len(candidates))
        if rated:
            nearest = min(rated, key=lambda c: abs(c.rating - ocr.rating))  # type: ignore[operator]
            if abs(nearest.rating - ocr.rating) <= tol * 3:  # type: ignore[operator]
                return Resolution(short_id=nearest.short_id, method="rating-nearest",
                                  candidate=nearest, candidate_count=len(candidates))

    # Single name match with a rating we couldn't compare → still take it.
    if len(named) == 1:
        c = named[0]
        return Resolution(short_id=c.short_id, method="single", candidate=c,
                          candidate_count=len(candidates))

    log.info("ambiguous (%d candidates, %d name matches) for %r — deferring to poller",
             len(candidates), len(named), ocr.name)
    return res
