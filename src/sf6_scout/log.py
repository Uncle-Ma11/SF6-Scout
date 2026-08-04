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
    _log_build_banner(log_dir)


def _log_build_banner(log_dir: Path | None) -> None:
    """First line of every log: which build wrote it, and where its files are.

    The log file is the only artefact a remote user can send back, so it has to identify
    itself. The 2026-08-04 training-room report arrived as a screenshot of lines that
    named no version, no build type and no paths — and "packaged or from source?" changes
    where the config, the calibration and the detection dumps even live (see
    ``config.app_root``). Asking for that is a round trip; printing it is one line.

    Deliberately at the bottom of :func:`configure`, so it lands in the file handler too
    rather than only on a console nobody sees in a windowed build.
    """
    import platform

    from . import __version__

    log = logging.getLogger("build")
    log.info("sf6-scout %s (%s) — python %s, %s", __version__,
             "packaged build" if getattr(sys, "frozen", False) else "from source",
             platform.python_version(), platform.platform(terse=True))
    if log_dir is not None:
        # Where to look for this file and, beside it, the detection dumps a bug report
        # needs — neither is anywhere the user chose when the build is frozen.
        log.info("writable state: %s", log_dir.parent)


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)
