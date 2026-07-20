"""Logging setup — stdlib only, framework-agnostic.

The GUI attaches its own ``logging.Handler`` (see ``control.py``) to mirror records
into the on-screen log view; nothing here depends on Qt.
"""

from __future__ import annotations

import logging
import logging.handlers
import sys
from pathlib import Path

_CONFIGURED = False

_FMT = "%(asctime)s %(levelname)-7s %(name)-14s %(message)s"
_DATEFMT = "%H:%M:%S"


def configure(level: str = "INFO", log_dir: Path | None = None) -> None:
    """Configure root logging once. Console always; rotating file if ``log_dir`` given.

    Idempotent — safe to call from multiple entry points (cli, app).
    """
    global _CONFIGURED
    if _CONFIGURED:
        return

    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))

    fmt = logging.Formatter(_FMT, datefmt=_DATEFMT)

    console = logging.StreamHandler(stream=sys.stderr)
    console.setFormatter(fmt)
    root.addHandler(console)

    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)
        fileh = logging.handlers.RotatingFileHandler(
            log_dir / "sf6-scout.log",
            maxBytes=2_000_000,
            backupCount=3,
            encoding="utf-8",
        )
        fileh.setFormatter(fmt)
        root.addHandler(fileh)

    # Playwright/asyncio chatter is noisy at DEBUG; keep them at WARNING.
    for noisy in ("asyncio", "playwright", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    _CONFIGURED = True


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)
