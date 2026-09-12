"""Command-line entry point.

Subcommands:
  auth       log in once and persist the session (optional — ``run`` gates on login)
  calibrate  drag region boxes over a screenshot; saves a calibration profile
  run        launch the live scout (Capcom ID sign-in, then overlay + control window)
  gui        launch the GUI only, offline (no browser/auth) — for layout & settings
  ocr-test   run the OCR pipeline on a still image (the M1 feasibility tool)
  doctor     check that a login verification step could actually reach you
  purge      delete the local cache / session

Each subcommand imports only what it needs, so e.g. `auth` doesn't require an OCR
engine and `ocr-test` doesn't require Playwright.
"""

from __future__ import annotations

import argparse
import sys

from . import __version__
from .config import Settings, get_settings
from .log import configure, get_logger
from .ratelimit import RateLimiter

log = get_logger("cli")


def _make_ratelimiter(s: Settings) -> RateLimiter:
    return RateLimiter(
        delay_min_s=s.delay_min_s,
        delay_max_s=s.delay_max_s,
        backoff_base_s=s.backoff_base_s,
        backoff_max_s=s.backoff_max_s,
        breaker_threshold=s.circuit_breaker_threshold,
    )


# --------------------------------------------------------------------------- auth
def cmd_auth(args: argparse.Namespace, s: Settings) -> int:
    """Sign in from the terminal and persist the session.

    ``run`` has its own sign-in gate, so this is for setup and scripted use: with
    credentials in ``.env`` it signs in unattended, otherwise it opens the login page
    for a manual sign-in (which persists a session without storing a password).
    """
    from .session import BrowserSession

    session = BrowserSession(s, _make_ratelimiter(s), headless=False)
    session.start()
    try:
        has_creds = bool(s.capcom_email and s.capcom_password)
        ok = session.ensure_authed(interactive=not has_creds)
        if not ok:
            print("Login was not completed.", file=sys.stderr)
            return 1
        print("Logged in — session persisted to", s.resolved_browser_profile_dir)
        sid = session.whoami()
        if sid:
            print(f"Detected your CFN id: {sid}  (set SF6_YOUR_CFN_ID={sid} for the poller)")
        else:
            print("Could not auto-detect your CFN id; set SF6_YOUR_CFN_ID manually for the poller.")
        return 0
    finally:
        session.stop()


# --------------------------------------------------------------------------- doctor
def cmd_doctor(args: argparse.Namespace, s: Settings) -> int:
    """Check the one thing unit tests structurally cannot: that a verification step
    could actually reach this user.

    Capcom asks for a CAPTCHA or an emailed code whenever it feels like it, and the app's
    entire answer is "here is the browser window, finish it there". If that window can't
    make it onto a monitor on this PC, the sign-in stalls with nothing to see. This runs
    the real reveal against the real window and says whether it landed — no Capcom
    account, no network, nothing typed.
    """
    from .session import BrowserSession

    # Built exactly the way `run` builds it — settings-driven, no headless override. A
    # doctor that quietly forced a headed browser would pass on a machine where the app
    # itself launches headless and can show nobody anything.
    session = BrowserSession(s, _make_ratelimiter(s))
    session.start()
    try:
        rows = session.selftest_window()
    finally:
        session.stop()

    for name, ok, detail in rows:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}")
        if detail and not ok:
            print(f"         {detail}")
    if not rows or not all(ok for _, ok, _ in rows):
        sys.stdout.flush()  # so the checks above and this verdict stay in order
        print("\nA verification step (CAPTCHA / emailed code) would NOT be visible on "
              "this machine.\nFix the FAILED check above — in .env that is usually "
              "SF6_HEADLESS=false (a headless\nbrowser can show nobody anything) or "
              "SF6_HIDE_BROWSER=false (sign in with an\nordinary window).",
              file=sys.stderr)
        return 1
    print("\nOK — a CAPTCHA or verification code would appear in a window you can use.")
    return 0


# --------------------------------------------------------------------------- calibrate
def cmd_calibrate(args: argparse.Namespace, s: Settings) -> int:
    from .calibrate import run_calibration_dialog

    profile = run_calibration_dialog(s, image_path=getattr(args, "image", None))
    if profile:
        print(f"Saved calibration profile: {profile}")
        print(f"Set SF6_CALIBRATION_PROFILE={profile} (or it will be auto-used if it matches).")
        return 0
    print("Calibration cancelled.", file=sys.stderr)
    return 1


# --------------------------------------------------------------------------- run
def cmd_run(args: argparse.Namespace, s: Settings) -> int:
    """Launch the live scout — behind the mandatory Capcom ID sign-in.

    The gate comes first and owns the browser startup, so a Playwright or login problem
    is a message in a themed window rather than a traceback, and nothing else (database
    session, capture threads, tray) is built until there is an authed session to feed
    them. Use ``sf6-scout gui`` for the offline, no-login layout preview.
    """
    from PySide6.QtWidgets import QApplication

    from .app import ScoutApp
    from .db import Database
    from .login import require_login
    from .session import BrowserSession
    from .theme import apply_theme

    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(True)
    apply_theme(app)

    session = BrowserSession(s, _make_ratelimiter(s))
    if not require_login(s, session):
        session.stop()
        print("Sign-in is required to run the scout — nothing was started.", file=sys.stderr)
        return 1
    log.info("session authenticated")

    db = Database(s.db_path)
    db.start_session(s.play_mode)
    db.clear_other_sessions()

    scout = ScoutApp(s, db, session)
    scout.show()
    try:
        code = app.exec()
    finally:
        scout.shutdown()
    return int(code)


# --------------------------------------------------------------------------- gui
class _OfflineSession:
    """A no-network stand-in for :class:`BrowserSession`, used by ``gui``.

    The full control window / overlay / compact bar run with all their real wiring,
    but nothing here touches Playwright or Buckler's — so the GUI comes up instantly
    with no browser, no login and no game. Use it to test layout, the theme, settings
    persistence (Apply still writes ``.env``), stat selection, overlay opacity/corner
    and the in-game compact / auto-collapse behaviour. The network-backed buttons
    (Auth, Detect CFN, and a live Start) degrade to their graceful "unavailable"
    messages instead of doing anything.
    """

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def ensure_authed(self, interactive: bool = False) -> bool:
        return False

    def whoami(self) -> str | None:
        return None

    def own_id_candidates(self) -> list[str]:
        return []

    def sign_out(self) -> None:
        pass

    def _offline(self):
        from .session import LoginResult

        return LoginResult(False, "offline preview — no browser to sign in with")

    def login_with_credentials(self, email: str, password: str, **_kw):
        return self._offline()

    def login_interactive(self, *_a, **_kw):
        return self._offline()


def cmd_gui(args: argparse.Namespace, s: Settings) -> int:
    from PySide6.QtWidgets import QApplication

    from .app import ScoutApp
    from .db import Database
    from .theme import apply_theme

    db = Database(s.db_path)
    db.start_session(s.play_mode)
    db.clear_other_sessions()

    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(True)
    apply_theme(app)
    scout = ScoutApp(s, db, _OfflineSession())  # type: ignore[arg-type]
    scout.show()
    print("GUI preview — offline (no browser/auth). Close the window to exit.")
    print("Tip: point SF6_GAME_WINDOW_TITLE at any open window's title to rehearse")
    print("     the in-game auto-collapse without SF6 running.")
    try:
        code = app.exec()
    finally:
        scout.shutdown()
    return int(code)


# --------------------------------------------------------------------------- ocr-test
def cmd_ocr_test(args: argparse.Namespace, s: Settings) -> int:
    from . import ocr as ocrmod
    from .capture import Regions, crop, imread_unicode, resolve_regions

    img = imread_unicode(args.image)
    if img is None:
        print(f"could not read image: {args.image}", file=sys.stderr)
        return 2
    height, width = img.shape[:2]
    try:
        engine = ocrmod.build_engine(
            s.ocr_engine, s.ocr_lang, s.ocr_fallback_lang_list, s.ocr_min_confidence
        )
    except Exception as e:  # noqa: BLE001
        print(f"OCR engine '{s.ocr_engine}' not available: {e}", file=sys.stderr)
        print(f"Install it, e.g.:  pip install -e .[{s.ocr_engine}]", file=sys.stderr)
        return 2

    if args.whole:
        print(f"=== whole-image OCR ({width}x{height}) ===")
        pre = ocrmod.preprocess(img, upscale=s.ocr_upscale)
        for text, conf, *extent in engine.recognize(pre):
            # The x-extent is what tells a name apart from artwork sharing its box, so
            # show it here too — this is the tool you reach for when sizing a region.
            where = f"   x {extent[0]:.0f}..{extent[1]:.0f}" if extent else ""
            print(f"  {conf:5.2f}  {text!r}{where}")
        rating, kind, rconf = ocrmod.parse_rating(engine.recognize(pre))
        print(f"  -> parsed rating: {rating} {kind or ''} (conf {rconf:.2f})")
        return 0

    # Region mode: --profile forces a named profile, else regions are resolved from the
    # image's actual resolution (exact calibration if present, otherwise scaled from the
    # normalized reference — so any 16:9 resolution works with no calibration).
    if args.profile:
        cal = s.find_calibration(args.profile)
        if cal is None:
            print(f"no calibration profile {args.profile!r} found", file=sys.stderr)
            return 2
        regions, source = Regions.load(cal), f"profile {args.profile}"
    else:
        regions, source = resolve_regions(s, width, height)
        if regions is None:
            print(f"image {width}x{height}: {source}", file=sys.stderr)
            print("(use --whole to dump all text, or `sf6-scout calibrate`)", file=sys.stderr)
            return 2

    print(f"=== region OCR ({width}x{height}, {source}) ===")
    reads: dict = {}
    for label, side in regions.sides:
        result = ocrmod.recognize_regions(
            name_crop=crop(img, side.name),
            rating_crop=crop(img, side.rating),
            character_crop=crop(img, side.character) if side.character else None,
            engine=engine,
            upscale=s.ocr_upscale,
            rating_kind_hint=regions.rating_kind_hint,
        )
        reads[label] = result
        print(f"  [{label:>5}] name {result.name!r} (conf {result.name_confidence:.2f})  "
              f"rating {result.rating} {result.rating_kind or ''} "
              f"(conf {result.rating_confidence:.2f})  char {result.character!r}  "
              f"weak={result.is_weak(s.ocr_min_confidence)}")
    picked = ocrmod.pick_opponent(reads, your_name=s.your_fighter_name, your_side=s.your_side)
    if picked:
        lbl, opp = picked
        print(f"  -> opponent: [{lbl}] {opp.name!r}  {opp.rating} {opp.rating_kind or ''}")
    else:
        print("  -> no readable side")
    return 0


# --------------------------------------------------------------------------- purge
def cmd_purge(args: argparse.Namespace, s: Settings) -> int:
    import shutil

    targets = []
    if s.db_path.exists():
        targets.append(s.db_path)
    if s.storage_state_path.exists():
        targets.append(s.storage_state_path)
    if args.all:
        if s.calibration_dir.exists():
            targets.append(s.calibration_dir)
        if s.resolved_browser_profile_dir.exists():
            targets.append(s.resolved_browser_profile_dir)

    if not targets:
        print("nothing to purge.")
        return 0
    print("Will delete:")
    for t in targets:
        print(f"  {t}")
    if not args.yes:
        reply = input("Proceed? [y/N] ").strip().lower()
        if reply != "y":
            print("aborted.")
            return 1
    for t in targets:
        if t.is_dir():
            shutil.rmtree(t, ignore_errors=True)
        else:
            t.unlink(missing_ok=True)
    print("purged.")
    return 0


# --------------------------------------------------------------------------- dispatch
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="sf6-scout", description="SF6 Live Opponent Scout")
    p.add_argument("--version", action="version", version=f"sf6-scout {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("auth", help="log in once and persist the session "
                                "(optional — `run` gates on sign-in)")
    pc = sub.add_parser("calibrate", help="set region boxes via a screenshot")
    pc.add_argument("--image", help="calibrate against a saved screenshot file "
                                    "instead of a live screen grab")
    sub.add_parser("run", help="launch the live scout (Capcom ID sign-in, then the "
                               "overlay + control window)")
    sub.add_parser("gui", help="launch the GUI only, offline (no browser/auth) — layout & settings test")
    sub.add_parser("doctor", help="check that a login verification step (CAPTCHA / "
                                  "emailed code) could actually be shown on this PC")

    po = sub.add_parser("ocr-test", help="run OCR on a still image (M1 feasibility tool)")
    po.add_argument("image", help="path to a loading-screen capture (PNG/JPG)")
    po.add_argument("--profile", help="force a named calibration profile "
                                      "(default: auto-resolve regions from the image resolution)")
    po.add_argument("--whole", action="store_true",
                    help="dump all text on the whole image instead of the region boxes")

    pp = sub.add_parser("purge", help="delete local cache / session")
    pp.add_argument("--all", action="store_true",
                    help="also remove calibration and the browser session (logs you out)")
    pp.add_argument("-y", "--yes", action="store_true", help="skip the confirmation prompt")
    return p


_DISPATCH = {
    "auth": cmd_auth,
    "calibrate": cmd_calibrate,
    "run": cmd_run,
    "gui": cmd_gui,
    "doctor": cmd_doctor,
    "ocr-test": cmd_ocr_test,
    "purge": cmd_purge,
}


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    s = get_settings()
    configure(level=s.log_level, log_dir=s.log_dir)
    return _DISPATCH[args.command](args, s)


if __name__ == "__main__":
    raise SystemExit(main())
