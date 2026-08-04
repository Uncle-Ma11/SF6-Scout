"""Build the distributable Windows folder.

    python packaging/build.py [--skip-pyinstaller] [--zip]

Three steps, in order:

1. PyInstaller freezes the app into ``dist/SF6Scout/`` using ``sf6_scout.spec``.
2. The two runtime asset trees are copied in beside the exe. Neither can be discovered by
   PyInstaller: Chromium is downloaded by ``playwright install`` into a per-user cache, and
   the OCR models are downloaded by PaddleOCR the first time it runs. A packaged app has
   neither opportunity, so both travel with it and ``launcher.py`` points the libraries at
   these copies.
3. Optionally zips the result, which is how it is meant to be handed out — extract and run,
   no installer, no elevation.

Run this on a machine where the app already works from source: the asset trees are taken
from that install's caches, so "it runs here" is the precondition for "it builds here".
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
SPEC = PROJECT / "packaging" / "sf6_scout.spec"
DIST = PROJECT / "dist" / "SF6Scout"


def _tree_size_mb(path: Path) -> float:
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file()) / 1e6


def run_pyinstaller() -> None:
    print("==> PyInstaller (this takes several minutes)")
    subprocess.run(
        [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", str(SPEC)],
        cwd=PROJECT,
        check=True,
    )


def copy_runtime_assets() -> None:
    """Bring Chromium and the OCR models into the dist folder."""
    browsers = Path(os.environ.get("LOCALAPPDATA", "")) / "ms-playwright"
    models = Path.home() / ".paddlex"

    for label, source, dest_name in (
        ("Chromium (playwright)", browsers, "ms-playwright"),
        ("OCR models (paddlex)", models, "paddlex"),
    ):
        dest = DIST / dest_name
        if not source.is_dir():
            raise SystemExit(
                f"{label} not found at {source}.\n"
                "Run the app from source once so the asset is downloaded, then rebuild."
            )
        if dest.exists():
            shutil.rmtree(dest)
        print(f"==> copying {label}: {_tree_size_mb(source):.0f} MB")
        # The model cache holds lock/temp dirs from previous runs; they are recreated on
        # demand and copying them would ship this machine's stale state.
        shutil.copytree(
            source, dest, ignore=shutil.ignore_patterns("locks", "temp", "func_ret")
        )


def make_zip() -> Path:
    archive = PROJECT / "dist" / "SF6Scout-windows"
    print("==> zipping (slow — a compressed archive of well over a gigabyte)")
    started = time.monotonic()
    path = Path(shutil.make_archive(str(archive), "zip", root_dir=DIST.parent,
                                    base_dir=DIST.name))
    print(f"    {path.name}: {path.stat().st_size / 1e6:.0f} MB "
          f"in {time.monotonic() - started:.0f}s")
    return path


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--skip-pyinstaller", action="store_true",
                    help="reuse the existing dist/SF6Scout and only refresh the assets")
    ap.add_argument("--zip", action="store_true", help="also produce the release archive")
    args = ap.parse_args()

    if not args.skip_pyinstaller:
        run_pyinstaller()
    if not DIST.is_dir():
        raise SystemExit(f"{DIST} does not exist — run without --skip-pyinstaller first.")

    copy_runtime_assets()
    print(f"==> dist/SF6Scout: {_tree_size_mb(DIST):.0f} MB")
    if args.zip:
        make_zip()
    print("\nDone. Test it with:")
    print(f"    {DIST / 'SF6Scout.exe'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
