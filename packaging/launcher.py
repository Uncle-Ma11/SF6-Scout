"""Entry point for the packaged Windows build.

Double-clicking the exe should do what ``sf6-scout run`` does, so this is a thin shim over
``cli.main(["run"])``. Everything before that call exists because a frozen app cannot rely
on the things a developer install takes for granted:

* Two large asset trees — Chromium and the OCR models — normally live in per-user cache
  folders that are populated by ``playwright install`` and by PaddleOCR's first-run
  download. A packaged app has neither step, so both ship next to the exe and are pointed
  at with the environment variables their libraries read.
* Those variables must be set **before the libraries are imported**: PaddleX reads its
  cache location once, at import, into a module-level constant. Hence the deferred import
  of ``sf6_scout.cli`` at the bottom of :func:`main` rather than at the top of the file.
* A windowed build has no console, so an exception on the way up would otherwise be
  invisible — the app would simply fail to appear. Anything that escapes gets written down
  and shown in a message box.
"""

from __future__ import annotations

import os
import sys
import traceback
from pathlib import Path

APP_NAME = "SF6 Live Opponent Scout"


def app_dir() -> Path:
    """The folder the app was extracted to (the exe's own directory)."""
    return Path(sys.executable).resolve().parent


def local_app_data() -> Path:
    return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")


def _is_writable(path: Path) -> bool:
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / ".write-probe"
        probe.touch()
        probe.unlink()
        return True
    except OSError:
        return False


def prepare_runtime_assets() -> None:
    """Point Playwright and PaddleOCR at the copies bundled beside the exe."""
    root = app_dir()

    # Playwright resolves browsers from this variable before its default cache. setdefault,
    # not assignment, so anyone who already has a browser tree keeps pointing at it.
    browsers = root / "ms-playwright"
    if browsers.is_dir():
        os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(browsers))

    # PaddleX writes lock and temp files into its cache dir, so the bundled copy only works
    # if the app was extracted somewhere writable. If it was not — Program Files, say — fall
    # back to LOCALAPPDATA, where the models are absent and will be re-downloaded on first
    # OCR. That is slow and needs a connection, but it runs; failing to write a lock file
    # would not.
    bundled_models = root / "paddlex"
    if bundled_models.is_dir() and _is_writable(bundled_models):
        os.environ.setdefault("PADDLE_PDX_CACHE_HOME", str(bundled_models))
    else:
        os.environ.setdefault(
            "PADDLE_PDX_CACHE_HOME", str(local_app_data() / "sf6-scout" / "paddlex")
        )


def _report_crash(text: str) -> None:
    """Write the traceback down and say so — a windowed build has nowhere to print it."""
    target = local_app_data() / "sf6-scout"
    try:
        target.mkdir(parents=True, exist_ok=True)
        crash_file = target / "startup-crash.txt"
        crash_file.write_text(text, encoding="utf-8")
        where = str(crash_file)
    except OSError:
        where = "(could not be saved)"
    try:
        import ctypes

        ctypes.windll.user32.MessageBoxW(
            None,
            f"{APP_NAME} could not start.\n\nDetails written to:\n{where}\n\n"
            f"{text.strip().splitlines()[-1] if text.strip() else ''}",
            APP_NAME,
            0x10,  # MB_ICONERROR
        )
    except Exception:  # noqa: BLE001 - a failed message box must not mask the real error
        pass


def self_test() -> int:
    """Check the things that only a packaged build can get wrong, and report them.

    Every check here is something that is guaranteed present in a source install and can
    quietly go missing when frozen — a data file that is not an import, a browser that
    normally arrives via ``playwright install``, a model tree that normally downloads on
    first use. Each one fails *late* in normal use: the app starts, signs in, and only then
    cannot read a screen or fetch a profile. Running this after a build turns that into an
    answer in twenty seconds, and gives a user hitting trouble something to send back.
    """
    results: list[tuple[bool, str, str]] = []

    failures: list[str] = []

    def check(label: str):
        def record(fn):
            try:
                results.append((True, label, fn()))
            except Exception as exc:  # noqa: BLE001 - the report is the point
                results.append((False, label, f"{type(exc).__name__}: {exc}"))
                # The one-line message is rarely enough to act on — these failures are
                # missing-file and missing-metadata errors raised deep inside a dependency,
                # and the frame that names the missing thing is what identifies it.
                failures.append(f"--- {label} ---\n{traceback.format_exc()}")
        return record

    @check("reading-area presets")
    def _presets() -> str:
        from sf6_scout.capture import resolve_regions
        from sf6_scout.config import Settings

        regions, source = resolve_regions(Settings(), 1920, 1080)
        if regions is None:
            raise FileNotFoundError("no regions derived — presets missing from the bundle")
        return f"{source}, {len(regions.sides)} sides"

    @check("bundled Chromium")
    def _chromium() -> str:
        from playwright.sync_api import sync_playwright

        base = Path(os.environ.get("PLAYWRIGHT_BROWSERS_PATH", ""))
        exes = list(base.glob("chromium-*/chrome-win*/chrome.exe")) if base else []
        if not exes:
            raise FileNotFoundError(f"no chrome.exe under {base or '(unset)'}")
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page()
            page.route('**/*', lambda route: route.abort())
            page.set_content('<title>SF6Scout packaged browser check</title>')
            assert page.title() == 'SF6Scout packaged browser check'
            browser.close()
        return str(exes[0].relative_to(base))

    @check("playwright-stealth assets")
    def _stealth() -> str:
        import playwright_stealth

        js = Path(playwright_stealth.__file__).parent / "js"
        found = sorted(p.name for p in js.glob("*.js")) if js.is_dir() else []
        if not found:
            raise FileNotFoundError(
                f"no .js under {js} — stealth will not apply and Buckler's will 403"
            )
        return ", ".join(found)

    @check("OCR engine (paddle)")
    def _ocr() -> str:
        import cv2
        import numpy as np

        from sf6_scout.ocr import engine_for

        image = np.full((100, 500, 3), 255, dtype=np.uint8)
        cv2.putText(image, '12345', (20, 70), cv2.FONT_HERSHEY_SIMPLEX, 2, (0, 0, 0), 3)
        for language in ('ch', 'en'):
            result = engine_for('paddle', language).recognize(image)
            if not any('12345' in str(part[0]).replace(' ', '') for part in result):
                raise RuntimeError(f'{language} OCR failed known-digit inference: {result}')
        return f"loaded from {os.environ.get('PADDLE_PDX_CACHE_HOME', '(default)')}"

    ok = all(passed for passed, _, _ in results)
    print(f"{APP_NAME} — self test\n")
    for passed, label, detail in results:
        print(f"  [{'PASS' if passed else 'FAIL'}]  {label:26} {detail}")
    if failures:
        print("\n" + "\n".join(failures))
    print("\n" + ("All checks passed." if ok else "FAILURES ABOVE — this build is not usable."))
    return 0 if ok else 1


def main() -> int:
    prepare_runtime_assets()
    args = sys.argv[1:]
    # Two executables are built from this one file, and each has a different sensible
    # default when double-clicked: the windowed one scouts, the console one reports on the
    # install. Given an explicit command, though, both just run it — the console build is
    # also the only way to reach a subcommand that prints, since a windowed process has no
    # stdout for `purge` or `ocr-test` to write to.
    if "--self-test" in args or (not args and Path(sys.executable).stem.endswith("selftest")):
        return self_test()
    from sf6_scout.cli import main as cli_main  # imported late: see module docstring

    # A packaged install keeps the whole CLI — `calibrate` in particular, without which an
    # ultrawide user has no way to set their reading areas.
    return cli_main(args or ["run"])


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except BaseException:  # noqa: BLE001 - last line before the process dies silently
        _report_crash(traceback.format_exc())
        sys.exit(1)
