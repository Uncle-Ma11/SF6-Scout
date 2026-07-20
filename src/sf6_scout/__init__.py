"""SF6 Live Opponent Scout.

Reads the opponent off the SF6 loading/VS screen via local OCR and shows their
Buckler's Boot Camp stats live, overlaid on screen. See docs/live-scout-implementation-plan.md.

The package is import-light: heavy / platform-specific dependencies (dxcam, OpenCV,
PaddleOCR, Playwright, PySide6) are imported lazily inside the modules that need
them, so importing :mod:`sf6_scout` — or running CLI subcommands that don't touch
those subsystems — never forces the full stack to be installed.
"""

__version__ = "0.1.0"
