"""Tolerant JSON-extraction helpers.

The Buckler's ``props.pageProps`` schema drifts between seasons/patches and several
exact field names are unconfirmed (plan §13). These helpers let the domain parsers
degrade gracefully — *null over throw* — by trying multiple candidate key paths and
by deep-searching for keys/arrays when the exact nesting is unknown.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from typing import Any


def dig(obj: Any, *keys: Any, default: Any = None) -> Any:
    """Follow ``keys`` through nested dicts/lists; return ``default`` on any miss."""
    cur = obj
    for k in keys:
        if isinstance(cur, dict):
            cur = cur.get(k)
        elif isinstance(cur, list) and isinstance(k, int) and -len(cur) <= k < len(cur):
            cur = cur[k]
        else:
            return default
        if cur is None:
            return default
    return cur


def first(obj: Any, paths: Iterable[tuple], default: Any = None) -> Any:
    """Return the first non-None value among several candidate key-paths."""
    for path in paths:
        v = dig(obj, *path)
        if v is not None:
            return v
    return default


def walk_dicts(obj: Any) -> Iterator[dict]:
    """Yield every dict node in a nested structure (depth-first)."""
    stack: list[Any] = [obj]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            yield node
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)


def find_key(obj: Any, *keys: str, default: Any = None) -> Any:
    """Deep-search for the first non-null value stored under any of ``keys``."""
    for node in walk_dicts(obj):
        for k in keys:
            if k in node and node[k] is not None:
                return node[k]
    return default


def find_array_of(obj: Any, must_have_keys: Iterable[str], min_len: int = 1) -> list | None:
    """Find the first list whose dict items carry all of ``must_have_keys``."""
    required = set(must_have_keys)
    stack: list[Any] = [obj]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            if len(node) >= min_len and isinstance(node[0], dict) and required <= set(node[0].keys()):
                return node
            stack.extend(node)
        elif isinstance(node, dict):
            stack.extend(node.values())
    return None


def to_int(value: Any) -> int | None:
    try:
        if value is None or isinstance(value, bool):
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def winrate(wins: int | None, losses: int | None) -> float | None:
    """Win rate as a percentage (0..100), or None if undeterminable."""
    if wins is None or losses is None:
        return None
    total = wins + losses
    if total <= 0:
        return None
    return round(100.0 * wins / total, 1)
