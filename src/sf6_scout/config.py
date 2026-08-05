"""Configuration — pydantic-settings validated at startup.

Env vars use the ``SF6_`` prefix (see ``.env.example``). Writable state — ``.env``,
``data/`` and ``calibration/`` — lives under :func:`app_root`, which is the working
directory from source and a per-user folder in a packaged build. Directories are created
on first access. Region/anchor calibration is stored *per profile* under ``calibration/``
(gitignored); shipped presets live in the package under ``presets/`` and are read from
there directly.
"""

from __future__ import annotations

import functools
import os
import sys
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

OcrEngine = Literal["paddle", "easyocr", "tesseract"]
CaptureBackend = Literal["dxcam", "mss"]
PlayMode = Literal["rank", "casual", "hub"]

APP_DIR_NAME = "sf6-scout"


def app_root() -> Path:
    """Where this installation keeps the files it writes.

    From source this is the working directory — ``Path()``, so every default below is
    byte-identical to the plain relative path it used to be, and running from a checkout
    behaves exactly as it always has.

    A frozen build cannot use the working directory. Windows hands a double-clicked
    executable whatever cwd its shortcut carries (often ``C:\\Windows\\System32``), so
    ``./data`` would land somewhere arbitrary and ``.env`` would be looked for somewhere
    the user never put it; and if the app is installed under Program Files, its own folder
    is not writable without elevation. LOCALAPPDATA is the per-user, always-writable,
    survives-a-reinstall answer, and is where a Windows app is expected to keep this.
    """
    if not getattr(sys, "frozen", False):
        return Path()
    base = os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local"
    return Path(base) / APP_DIR_NAME


def default_env_file() -> Path:
    """The ``.env`` this installation reads and writes back to."""
    return app_root() / ".env"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="SF6_",
        env_file=str(default_env_file()),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- identity / account ------------------------------------------------
    capcom_email: str | None = None
    capcom_password: SecretStr | None = None

    @field_validator("capcom_email", "capcom_password", mode="before")
    @classmethod
    def _blank_credential_is_none(cls, v: object) -> object:
        """Treat a blank/whitespace value (e.g. ``SF6_CAPCOM_PASSWORD=`` in .env, or a
        credential cleared in the GUI) as unset, so "have credentials?" checks are simple
        truthiness and a blank never becomes a truthy ``SecretStr('')``."""
        if isinstance(v, str) and v.strip() == "":
            return None
        return v
    your_cfn_id: str | None = Field(
        default=None, description="Your own profile short_id, for the battle-log poller."
    )
    play_mode: PlayMode = "rank"
    your_fighter_name: str | None = Field(
        default=None,
        description="Your in-game Fighter ID (display name). Lets the scout tell which side "
                    "of the VS screen is the opponent (the side whose name isn't yours).",
    )
    your_side: Literal["auto", "left", "right"] = Field(
        default="auto",
        description="Which side of the VS screen YOU appear on; the opponent is the other. "
                    "Fallback used only when your_fighter_name is unset.",
    )

    # --- paths -------------------------------------------------------------
    # default_factory, not a bare default: app_root() has to be asked at construction so a
    # frozen build resolves against LOCALAPPDATA rather than baking in an import-time cwd.
    data_dir: Path = Field(default_factory=lambda: app_root() / "data")
    calibration_dir: Path = Field(default_factory=lambda: app_root() / "calibration")

    # --- OCR ---------------------------------------------------------------
    ocr_engine: OcrEngine = "paddle"
    # Primary recognition language. PaddleOCR's PP-OCRv5/v6 "ch" model reads Latin +
    # Simplified/Traditional Chinese + Japanese in one model, so it covers EN/JP/CH names.
    ocr_lang: str = "ch"
    # Comma-separated extra language models tried ONLY when the primary read is weak — for
    # the long tail of names in other scripts (e.g. "korean,cyrillic,arabic,te,ka").
    ocr_fallback_langs: str = ""
    # Recognition time scales almost linearly with this, and it is ~90% of time-to-card:
    # read_name 1041ms + read_rating 515ms at 2.5x, times capture_frames_per_detection
    # times two sides. Measured 2026-08-03 over the 90 name and 90 rating crops in the
    # detection corpus, every read at 2.0x is BYTE-IDENTICAL to 2.5x while costing 31%
    # less (1698 -> 1171 ms per call, 6.8s -> 4.7s per detection).
    #
    # 2.0 is the floor, not a starting point for further tuning — below it the reads that
    # break are precisely the ones earlier fixes recovered: at 1.5x "ufo cult" loses its
    # real space (feeding the glyph-gap repair its worst input) and "Harumaki" gains decor;
    # at 1.0x the FishBird rating goes MR1537 -> None, undoing the Otsu removal.
    ocr_upscale: float = Field(default=2.0, ge=1.0, le=5.0)
    # Minimum confidence below which a read is treated as "weak" (retry / defer to poller).
    ocr_min_confidence: float = Field(default=0.55, ge=0.0, le=1.0)

    # --- capture / trigger -------------------------------------------------
    capture_backend: CaptureBackend = "dxcam"
    capture_fps: int = Field(default=8, ge=1, le=60)
    calibration_profile: str = "1920x1080"
    # OpenCV template-match score [0..1] required to fire the loading-screen trigger.
    anchor_match_threshold: float = Field(default=0.80, ge=0.0, le=1.0)
    # How many frames to OCR across the loading window before picking best-confidence.
    #
    # 6 -> 3 on 2026-08-05. This is the single biggest term in time-to-card: recognition is
    # ~90% of it and scales linearly here, so 6 costs ~20s against ~10s at 3. The 6 was set
    # before ocr_upscale dropped to 2.0 and halved the per-call cost, and was never
    # re-derived afterwards.
    #
    # What the extra frames were buying, measured over the 160 plates on file: mostly
    # nothing. 23% of the crops the app OCR'd were *pixel-identical* to one it had already
    # read — once the VS banner settles, dxcam keeps handing back the same frame and the
    # sampler banks it again. Replaying real dumps at 1/2/3/6 returned byte-identical names
    # and ratings on every settled plate.
    #
    # Where it does buy something is the plates whose crops genuinely differ, and the cost
    # is bounded and one-sided: across 6 such plates, 3 vs 6 never changed the OPPONENT's
    # name or any rating — the two differences were both on the player's own kana name
    # ('上手くなりたし' for '上手くなりたい'), which is only ever fed to a fuzzy similarity
    # test that a damaged read still wins by ~0.86 against a stranger's ~0.1. A worse read
    # costs latency, never a wrong card: the resolver declines to guess and the poller
    # names the opponent ~10s later regardless.
    capture_frames_per_detection: int = Field(default=3, ge=1, le=30)
    # Stroke energy a plate crop must carry before it is worth OCR'ing at all. The name
    # region is opaque (white text, dark outline, over the character render) and reads over
    # the brightest art in the game; what darkens a crop is the bright effect at the start
    # of the VS moment, a capture-timing collision that never touches confidence.
    # Live 2026-08-02: flashed 3-9, readable 28-51.
    # 0 disables the gate entirely (read every frame, as before).
    ocr_legibility_floor: float = Field(default=12.0, ge=0.0)
    # How long a detection may keep re-grabbing while the flash is still on screen. Spent
    # only when something is actually unreadable; a clean loading screen never touches it.
    # On expiry every side is read anyway, so this can delay a card but never lose one.
    capture_read_budget_s: float = Field(default=5.0, ge=0.0, le=30.0)
    # Save each detection (frame + crops + reads) under data/debug/ — newest 12 kept.
    # Confidently-wrong OCR is invisible live; a dump makes the edge case reproducible.
    debug_save_detections: bool = True

    # --- browser / session -------------------------------------------------
    # Buckler's WAF 403-blocks ALL headless Chromium (verified 2026-07-18), so the
    # session must be headed; hide_browser keeps the headed window out of sight instead
    # (off-screen + no taskbar entry + minimized, Windows-only; auto-revealed for login).
    headless: bool = False
    hide_browser: bool = True
    # Persistent Chromium user-data dir (cookies/session survive restarts).
    browser_profile_dir: Path | None = None  # default derived under data_dir
    use_stealth: bool = True

    # --- resolver ----------------------------------------------------------
    # MR/LP tolerance when matching an OCR'd rating to a search candidate (absorbs OCR slips).
    rating_match_tolerance: int = Field(default=25, ge=0)

    # --- poller ------------------------------------------------------------
    poll_interval_s: float = Field(default=10.0, ge=2.0)

    # --- pacing / circuit breaker (light) ----------------------------------
    delay_min_s: float = Field(default=1.0, ge=0.0)
    delay_max_s: float = Field(default=2.5, ge=0.0)
    backoff_base_s: float = Field(default=3.0, ge=0.0)
    backoff_max_s: float = Field(default=120.0, ge=0.0)
    circuit_breaker_threshold: int = Field(default=5, ge=1)

    # --- GUI ----------------------------------------------------------------
    game_window_title: str = Field(
        default="Street Fighter 6",
        description="Foreground-window title substring that means the game is active "
                    "(triggers auto-compact; point it at any window title to test).",
    )
    overlay_opacity: float = Field(default=0.88, ge=0.5, le=1.0)
    overlay_corner: Literal["TL", "TR", "BL", "BR"] = "TL"
    overlay_scale: float = Field(
        default=1.0, ge=0.5, le=1.3,
        description="Size multiplier for the in-game stats card (0.5–1.3). Shrink it "
                    "so it takes less of the screen during a match.",
    )
    overlay_auto_hide_s: int = Field(
        default=0, ge=0, le=120,
        description="Seconds the stats card stays up before hiding itself (0 = keep it "
                    "until the next opponent). The compact bar remains as the minimal "
                    "glance, and Ctrl+Alt+O recalls the card.",
    )

    # --- logging -----------------------------------------------------------
    log_level: str = "INFO"

    # ---- derived paths ----------------------------------------------------
    @property
    def db_path(self) -> Path:
        return self.data_dir / "scout.sqlite3"

    @property
    def log_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def resolved_browser_profile_dir(self) -> Path:
        return self.browser_profile_dir or (self.data_dir / "user-data-dir")

    @property
    def storage_state_path(self) -> Path:
        return self.data_dir / "storageState.json"

    @property
    def ocr_fallback_lang_list(self) -> list[str]:
        return [x.strip() for x in self.ocr_fallback_langs.split(",") if x.strip()]

    def calibration_path(self, profile: str | None = None) -> Path:
        """Where ``calibrate`` *writes* a profile (user calibration dir)."""
        return self.calibration_dir / f"{profile or self.calibration_profile}.json"

    def find_calibration(self, profile: str | None = None) -> Path | None:
        """Locate a profile to *load*: user calibration first, then a packaged preset."""
        user = self.calibration_path(profile)
        if user.exists():
            return user
        preset = Path(__file__).parent / "presets" / f"{profile or self.calibration_profile}.json"
        return preset if preset.exists() else None

    def find_reference(self) -> Path | None:
        """Locate the normalized reading-area reference (scaled to any 16:9 resolution).

        User override in the calibration dir wins, else the packaged reference."""
        user = self.calibration_dir / "reference.json"
        if user.exists():
            return user
        ref = Path(__file__).parent / "presets" / "reference.json"
        return ref if ref.exists() else None

    def ensure_dirs(self) -> None:
        for d in (self.data_dir, self.calibration_dir, self.log_dir,
                  self.resolved_browser_profile_dir):
            d.mkdir(parents=True, exist_ok=True)


@functools.lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Cached settings accessor. Call :meth:`Settings.ensure_dirs` after first load."""
    s = Settings()
    s.ensure_dirs()
    return s
