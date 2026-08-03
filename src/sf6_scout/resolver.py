"""Resolve an OCR'd (name, MR/LP) to a Buckler's ``short_id``.

Flow (plan §9): search Fighters-List by name -> candidate banners -> disambiguate by
MR/LP (exact, else nearest within tolerance to absorb OCR slips); single name match is
taken directly; character breaks ties. On failure (bad OCR name / no candidates) we mark
*unresolved* and defer to the poller rather than guess.

The search endpoint is CONFIRMED live (see the constants below): the results carry both
MR and LP per candidate, so the banner-expansion fallback is normally idle — it remains
for schema drift. The name search is a substring match server-side, which also absorbs
tail-truncated OCR names (long names overflow the fixed-width VS-screen crop).

OCR damage tolerance (added after a live miss, 2026-07-24: ``MiR_BlitZKrieG`` read as
``MiRBlitZKrieC`` at conf 1.0 — dropped ``_`` + edge-clipped G): a substring search
fails when the damage sits *inside* the query, so ``resolve`` walks a small query
ladder (full read → read minus the suspect tail glyph → an inner window that dodges
either end) and accepts candidates by a separator-insensitive fuzzy match
(``_name_hit``) instead of exact equality. Wrong-player risk stays gated by the
MR/LP tolerance and, for retry queries, by requiring the fuzzy name hit.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from . import extract as ex
from .config import Settings
from .fetcher import profile_url
from .log import get_logger
from .ocr import OcrResult
from .ratelimit import CircuitOpenError
from .session import BUCKLER_BASE, BrowserSession, SessionExpiredError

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

# When the OCR read is LONGER than a candidate's name, how much of the read the candidate
# must still cover to count as a hit. Decor adds a word or two; it does not leave a
# six-letter candidate explaining a seventeen-character read.
_MIN_COVER = 0.6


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


# Separator glyphs OCR most often drops or mangles (baseline-hanging / thin marks).
_SEPARATORS = "_-.· "


def _normalize_name(s: str) -> str:
    return "".join(ch for ch in s.casefold() if ch not in _SEPARATORS)


def edit_distance(a: str, b: str, cap: int = 2) -> int:
    """Levenshtein distance with an early exit: returns ``cap + 1`` once it exceeds cap."""
    if abs(len(a) - len(b)) > cap:
        return cap + 1
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        row_min = cur[0]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[-1] + 1, prev[j - 1] + (ca != cb)))
            row_min = min(row_min, cur[-1])
        if row_min > cap:
            return cap + 1
        prev = cur
    return prev[-1]


def _name_hit(candidate: str | None, ocr_name: str | None) -> bool:
    """Does a search candidate's name plausibly BE the OCR'd name?

    Separator-insensitive (``MiR_BlitZKrieG`` ≡ ``MiRBlitZKrieG``), absorbs tail
    truncation via containment, and allows a small edit distance for clipped glyphs
    (G→C). Short names get no fuzz — one wrong char on a 4-char name is a different
    player; the MR/LP gate downstream is the second lock either way.

    Truncation and glyph damage also arrive *together*: the crop edge lands mid-glyph,
    so the read is a prefix whose own last character is wrong (2026-07-30 live miss:
    ``Tomorrow Comes`` read as ``Tomorrow Cor``). Containment misses that, and plain
    edit distance can't rescue it either — the length gap alone trips the cap — so the
    last check compares the read against the candidate's *same-length prefix*.
    """
    if not candidate or not ocr_name:
        return False
    ca, ob = _normalize_name(candidate), _normalize_name(ocr_name)
    if not ca or not ob:
        return False
    if ca == ob or ob in ca:
        return True
    # The read also comes back LONGER than the true name: banner artwork butts up against
    # the name plate at the same size and baseline and OCRs as extra glyphs (live
    # 2026-08-02, "BadGiefPlayer4" + decor -> "BadGiefPlayer4EOK"). That contamination
    # lands on an EDGE, so an *interior* match is not evidence of anything — accepting one
    # let a real stranger whose whole name is "Player" win the 8-char window query, and the
    # overlay showed their stats. Require the candidate to sit at one end of the read and
    # to account for most of it. Head contamination is real too (the platform icon bled in
    # as "FFrogLodge"), which is why a suffix counts as well as a prefix.
    if ca in ob and (ob.startswith(ca) or ob.endswith(ca)) and len(ca) >= _MIN_COVER * len(ob):
        return True
    shorter = min(len(ca), len(ob))
    limit = 0 if shorter < 6 else 1 if shorter < 12 else 2
    if limit == 0:
        return False
    if edit_distance(ca, ob, cap=limit) <= limit:
        return True
    return len(ca) > len(ob) and edit_distance(ca[: len(ob)], ob, cap=limit) <= limit


# Public aliases: the controller reuses both to match a fresh OCR read against a Fighter ID
# already on file for this session, before it goes anywhere near the network.
name_hit = _name_hit
normalize_name = _normalize_name


# Where a name can gain or lose a separator without the OCR noticing. The recogniser
# decides for itself whether to emit a space: live 2026-07-31 it returned "9 Graves"
# with one and "IraqLobster" without, both as a single fragment at conf >= 0.98, so
# there is no gap left in the geometry to recover. Splitting here yields a query lying
# wholly on ONE side of the doubt, which a substring search still matches.
# Kana, CJK ideographs and Hangul kept as ONE class on purpose: Japanese names mix kanji
# and kana mid-word ("上手くなりたい"), so splitting between them would shred them into
# pieces below the 4-char search minimum.
_CJK = r"぀-ヿ㐀-䶿一-鿿豈-﫿가-힯"
_TOKEN_BOUNDARY_RE = re.compile(
    r"[\s_\-.·]+"                                  # a separator that IS there
    r"|(?<=[a-z0-9])(?=[A-Z])"                     # camelCase -> camel | Case
    r"|(?<=[A-Za-z])(?=\d)|(?<=\d)(?=[A-Za-z])"    # letter <-> digit hand-off
    rf"|(?<=[A-Za-z0-9])(?=[{_CJK}])"              # script change: latin -> CJK
    rf"|(?<=[{_CJK}])(?=[A-Za-z0-9])"              # ...and back
)


def candidate_queries(name: str) -> list[str]:
    """Ordered search-query ladder for a possibly-damaged OCR name.

    The fixed-width VS-screen crop damages glyph *edges*: the last character can lose
    its right side (G reads as C) and thin separators can be mangled. A server-side
    substring search only misses when the damage sits inside the query, so after the
    full read we retry with substrings that dodge it.

    Separators are their own failure, and a nastier one: a dropped space is invisible in
    the read but splits the true name in two, so *every* query spanning it misses — live
    2026-07-31, ``Iraq Lobster`` read as ``IraqLobster`` and all four queries came back
    empty, though the player was found 90s later by the poller. The word tokens go next
    in the ladder because they beat the blind windows whenever a separator is at fault:
    ``Lobster`` is a substring of the real name and the windows can never be. They cost
    nothing on a clean read — the tokens of an unbroken name dedupe against it.

    Spacing fails in BOTH directions, so the ladder has to cover both. A dropped space is
    handled by the word tokens below. A *gained* one is the mirror image and needs the
    opposite move — live 2026-08-03 a clean "EGO_D3ATH" reached the search as
    "EGO_D  3ATH" (the glyph-gap space repair mis-aligned on a merged cluster), and every
    query carried the two spaces, so all five came back empty even though the downstream
    name gate is separator-insensitive and would have accepted the player. The de-spaced
    read goes second, right behind the full one: on a name whose spaces are real the full
    read already matched and this is never reached, so it costs a search only when the
    spacing is in doubt anyway.

    Everything under the 4-char search minimum is dropped.
    """
    raw = [name, re.sub(r"\s+", "", name), name[:-1]]
    ordered = [t for t in _TOKEN_BOUNDARY_RE.split(name) if t]
    pool = list(ordered)
    # Banner decor does not append a character, it appends a WORD, so the read *minus its
    # last token* is the query that reaches the real player ("BadGiefPlayer4EOK" ->
    # "BadGiefPlayer4"). The one-char trim above cannot get there — it is three glyphs
    # short — while the tokens alone offer "Player", which is somebody else's entire name.
    # On a clean read the trimmed head just dedupes against the tokens.
    if len(ordered) > 1:
        cut = name.rfind(ordered[-1])
        if cut > 0:
            pool.append(name[:cut].strip())
    # Longest first: the more specific the query, the fewer candidates come back — which
    # also ranks a de-contaminated head above the bare token a stranger may own outright.
    raw.extend(sorted(pool, key=len, reverse=True)[:2])
    if len(name) >= 10:
        raw.append(name[-9:-1])
        raw.append(name[1:9])
    out: list[str] = []
    for q in (x.strip() for x in raw):
        if len(q) >= 4 and q not in out:
            out.append(q)
    return out


def resolve(session: BrowserSession, ocr: OcrResult, settings: Settings) -> Resolution:
    """Resolve an OCR result to a short_id. Returns an unresolved Resolution on failure.

    Walks the ``candidate_queries`` ladder; retry queries (anything but the full read)
    require a fuzzy name hit so a broad window can never latch onto a stranger.
    """
    if not ocr.name:
        return Resolution(method="none")
    best = Resolution(method="none")
    queries = candidate_queries(ocr.name)
    for i, query in enumerate(queries):
        try:
            res = _resolve_query(session, ocr, settings, query, strict=i > 0)
        except (SessionExpiredError, CircuitOpenError):
            raise  # the app reports these distinctly — never retry into them
        except Exception as e:  # noqa: BLE001
            log.warning("search failed for %r: %s", query, e)
            break  # network trouble; further queries would only pile on
        if res.ok:
            if i:
                log.info("resolved %r via retry query %r", ocr.name, query)
            return res
        if res.candidate_count > best.candidate_count:
            best = res
    log.info("unresolved %r (%d quer%s, best %d candidates) — deferring to poller",
             ocr.name, len(queries), "y" if len(queries) == 1 else "ies",
             best.candidate_count)
    return best


def _resolve_query(session: BrowserSession, ocr: OcrResult, settings: Settings,
                   query: str, *, strict: bool) -> Resolution:
    """One search + disambiguation pass. ``strict`` = only fuzzy name hits count."""
    # Bias the search by rating band when we have one (narrows candidates server-side).
    band = settings.rating_match_tolerance * 4
    lo = hi = None
    if ocr.rating is not None and ocr.rating_kind == "LP":
        lo, hi = max(0, ocr.rating - band), ocr.rating + band

    url = build_search_url(query, character=ocr.character, league_min=lo, league_max=hi)
    props = session.get_page_props(url)

    candidates = _extract_candidates(props)
    res = Resolution(candidate_count=len(candidates))
    if not candidates:
        return res

    # Fuzzy name hits trim the field; the full-read query keeps the old behaviour of
    # falling back to all candidates (the server matched them for a reason).
    hits = [c for c in candidates if _name_hit(c.name, ocr.name)]
    named = hits or ([] if strict else candidates)
    if not named:
        return res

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

    log.debug("ambiguous (%d candidates, %d name hits) for query %r",
              len(candidates), len(named), query)
    return res
