"""Settings persistence + live-apply — deliberately Qt-free (unit-tested in core).

Three stores, three scopes (GUI design doc §5.3): this module owns the ``.env``
write-back (behavior settings, single source of truth shared with the CLI);
``data/overlay_stats.json`` keeps the stat selection (``fetcher``); ``QSettings``
keeps cosmetics (GUI modules).

Flow on Apply: write the changed keys with ``dotenv.set_key`` (preserves comments and
unrelated lines) → validate by constructing a fresh ``Settings`` from the file
(pydantic validation for free) → on error roll the written keys back; on success the
caller copies the changed fields onto the LIVE shared ``Settings`` instance
(``apply_live``) — never ``get_settings.cache_clear()``, existing holders would keep
the stale object. OS-level env vars silently override ``.env`` (pydantic precedence),
so ``shadowed_by_environ`` lets the GUI warn about that.
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from dotenv import get_key, set_key, unset_key
from pydantic import ValidationError

from .config import Settings, default_env_file
from .log import get_logger

log = get_logger("settings_store")

APPLY_LIVE = "live"        # read per-iteration/per-event by the workers
APPLY_RESTART = "restart"  # read once at CaptureWorker._loop start


@dataclass(frozen=True)
class FieldSpec:
    name: str    # Settings attribute name
    apply: str   # APPLY_LIVE | APPLY_RESTART

    @property
    def env_key(self) -> str:
        return "SF6_" + self.name.upper()


# The GUI-exposed fields. Classification is per where the code reads each value —
# see the design doc's live-vs-restart table.
FIELDS: dict[str, FieldSpec] = {f.name: f for f in [
    FieldSpec("capcom_email", APPLY_LIVE),
    FieldSpec("capcom_password", APPLY_LIVE),
    FieldSpec("your_fighter_name", APPLY_LIVE),
    FieldSpec("your_cfn_id", APPLY_LIVE),
    FieldSpec("play_mode", APPLY_LIVE),
    FieldSpec("your_side", APPLY_LIVE),
    FieldSpec("capture_backend", APPLY_RESTART),
    FieldSpec("capture_fps", APPLY_RESTART),
    FieldSpec("ocr_engine", APPLY_RESTART),
    FieldSpec("ocr_lang", APPLY_RESTART),
    FieldSpec("ocr_min_confidence", APPLY_LIVE),
    FieldSpec("ocr_upscale", APPLY_RESTART),
    FieldSpec("anchor_match_threshold", APPLY_RESTART),
    FieldSpec("capture_frames_per_detection", APPLY_LIVE),
    FieldSpec("poll_interval_s", APPLY_LIVE),
    FieldSpec("game_window_title", APPLY_LIVE),
    FieldSpec("overlay_opacity", APPLY_LIVE),
    FieldSpec("overlay_corner", APPLY_LIVE),
    FieldSpec("overlay_scale", APPLY_LIVE),
    FieldSpec("overlay_auto_hide_s", APPLY_LIVE),
]}


def _to_env_str(value) -> str:
    if value is None:
        return ""
    # Unwrap pydantic SecretStr so the real value reaches .env (str(SecretStr) is the
    # masked "**********"). GUI-entered secrets arrive as plain str and pass through.
    get_secret = getattr(value, "get_secret_value", None)
    if callable(get_secret):
        return str(get_secret())
    return str(value)


def shadowed_by_environ(changes: dict) -> list[str]:
    """Env keys whose OS-level value would override the .env write (pydantic
    precedence) — surfaced as a warning, the write still happens."""
    out = []
    for name, value in changes.items():
        key = FIELDS[name].env_key
        if key in os.environ and os.environ[key] != _to_env_str(value):
            out.append(key)
    return out


def save_changes(
    changes: dict, env_path: Path | str | None = None
) -> tuple[Settings | None, str | None]:
    """Write ``changes`` to the env file, validate, roll back on error.

    ``env_path`` defaults to the one this installation reads from — the working directory
    from source, LOCALAPPDATA in a packaged build. It has to be asked for at call time
    rather than bound as a default argument, which would freeze the answer at import.

    Returns ``(fresh_settings, None)`` on success or ``(None, error_text)`` after
    restoring the previous file content for every touched key."""
    env_path = Path(env_path) if env_path is not None else default_env_file()
    # First launch of a packaged build has no app folder yet, and touch() will not make one.
    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.touch(exist_ok=True)
    previous: dict[str, str | None] = {}
    for name, value in changes.items():
        key = FIELDS[name].env_key
        previous[key] = get_key(str(env_path), key, encoding="utf-8")
        set_key(str(env_path), key, _to_env_str(value), encoding="utf-8")
    try:
        fresh = Settings(_env_file=env_path)
    except ValidationError as e:
        for key, old in previous.items():
            if old is None:
                unset_key(str(env_path), key, encoding="utf-8")
            else:
                set_key(str(env_path), key, old, encoding="utf-8")
        log.warning("settings rejected, .env rolled back: %s", e)
        return None, str(e)
    return fresh, None


def apply_live(
    live: Settings, fresh: Settings, changed: Iterable[str]
) -> tuple[list[str], list[str]]:
    """Copy the changed fields onto the LIVE shared instance (scalar assignment is
    GIL-atomic; capture-scoped fields only take effect at the next loop start).
    Returns ``(applied_live, needs_restart)`` field-name lists."""
    applied, restart = [], []
    for name in changed:
        spec = FIELDS[name]
        setattr(live, name, getattr(fresh, name))
        (applied if spec.apply == APPLY_LIVE else restart).append(name)
    return applied, restart
