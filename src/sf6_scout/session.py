"""Authenticated Playwright session, on its own thread.

Why a dedicated thread: Playwright's *sync* API must be created and used from one
thread, and it must not block the Qt event loop. So this owns a background thread that
runs ``sync_playwright()`` and a persistent Chromium context; every network op is a
closure marshalled onto that thread through a job queue and awaited via a Future. One
thread + one queue == concurrency 1, which is exactly the responsible-use posture we
want (it also serialises resolver / fetcher / poller automatically).

Login flow & URLs are the ones confirmed from the ``cfn-tracker`` reference (plan §8).
Raw HTTP to these endpoints returns 403 — everything must go through this logged-in
context.
"""

from __future__ import annotations

import json
import queue
import re
import threading
import time
from collections import Counter
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FuturesTimeoutError
from dataclasses import dataclass
from typing import Any, Callable

from . import winctl
from .config import Settings
from .log import get_logger
from .ratelimit import RateLimiter

log = get_logger("session")

# ---- confirmed URLs (plan §8 / §13) ---------------------------------------
BUCKLER_BASE = "https://www.streetfighter.com/6/buckler"
BUCKLER_HOME = f"{BUCKLER_BASE}/"
LOGIN_START = "https://cid.capcom.com/ja/login/?guidedBy=web"
LOGIN_FINALIZE = f"{BUCKLER_BASE}/auth/loginep?redirect_url=/"

_BLOCK_STATUSES = {403, 429}
_DEFAULT_TIMEOUT_MS = 20_000
# Login-form fields specifically: shorter than the page default so a form that isn't
# there (markup change, or Capcom skipping straight past it) fails fast instead of
# stacking three 20s waits before we fall back to the human.
_FORM_TIMEOUT_MS = 8_000
# How long a sign-out waits for its turn on the browser thread before reporting that the
# browser is busy. Generous, because it may be queued behind a legitimate slow fetch.
_SIGN_OUT_TIMEOUT_S = 60.0
# The session cookie Buckler's sets on a successful login (the reliable "am I logged in"
# signal — the home page loads fine when logged out, so a URL check is a false positive).
_AUTH_COOKIE = "buckler_id"

# Stamped into the page title at startup so winctl can find OUR native window — the
# Chromium window class alone would also match the user's own Chrome/Edge windows.
_WINDOW_TITLE_SENTINEL = "sf6-scout-browser"

# Capcom ID path fragments that mean the login is DONE. Same host as the login form, so
# without this the host check below misreads success as "still on the login page".
_CID_SIGNED_IN_PATHS = ("/mypage",)
# How many times to try the Buckler's finalize hop before calling the login lost.
_MAX_FINALIZE_ATTEMPTS = 4

# Where a rejected login shows up. Capcom's markup is not ours to rely on, so this is a
# net of generic candidates, read best-effort and only ever used to *explain* a failure.
_LOGIN_ERROR_SELECTORS = (
    "[role='alert']",
    ".error-message",
    ".errorMessage",
    ".p-form__error",
    "[class*='error-text']",
    "[class*='errorText']",
)
# Login-page text that means "a human step is in progress", NOT "credentials rejected" —
# these must keep the wait alive so the user can finish it in the revealed window.
_SOFT_ERROR_HINTS = (
    "captcha", "recaptcha", "robot",
    "verification code", "authentication code", "one-time", "security code",
    "two-step", "two-factor",
    # Phrasings that name a code without ever using the word "verification" - the gap
    # that got a 2FA page failed as bad credentials. Kept to phrases: a bare "code" or
    # "認証" would swallow real rejections like "authentication failed".
    "otp", "sms", "6-digit", "six-digit", "one time",
    "code we sent", "code sent to", "enter the code",
    "認証コード", "確認コード", "確認番号", "2段階",
    "ワンタイムパスワード", "認証アプリ", "sms認証",
)
# Widgets that only a human can clear. Their presence is what reveals the parked window
# mid-login, so the user never sees a browser during an ordinary automated sign-in.
_HUMAN_STEP_SELECTORS = (
    "iframe[src*='recaptcha']",
    "iframe[src*='hcaptcha']",
    "iframe[src*='turnstile']",
    "iframe[src*='challenges.cloudflare.com']",
    ".g-recaptcha",
    "[class*='captcha']",
    "input[autocomplete='one-time-code']",
    "input[name*='otp']",
    "input[id*='otp']",
    "input[name*='verification']",
)

# A human step is not our latency budget. Once one of the widgets above is on screen the
# wait rolls forward this far from the last time we saw it: an emailed code routinely
# takes longer to arrive than a whole automated sign-in was allowed, and counting that
# against the user re-hid the window mid-typing and then blamed their password.
_HUMAN_STEP_GRACE_S = 180.0
# ...but not forever. The absolute ceiling on one login attempt, human step or not; the
# job-queue timeouts in login_with_credentials / login_interactive are sized from it, so
# the UI never gives up while the browser thread is still working.
_HUMAN_STEP_MAX_S = 900.0
# Said when a verification step is waiting in a window we cannot put on screen. Failing
# fast beats the old silence - waiting on a human who cannot see the page is the one
# thing the login loop must never do - and this names the setting that fixes it.
_CANNOT_REVEAL_MSG = ("Capcom is asking for a verification step, but the browser window "
                      "could not be brought on screen. Set SF6_HIDE_BROWSER=false and "
                      "sign in again to finish it in a normal window.")

_HIDDEN_WINDOW_ARGS = [
    # Born far off-screen so there is no on-screen flash before winctl parks it
    # (minimized windows classically live at -32000; the virtual desktop caps at ±32767).
    "--window-position=-32000,-32000",
    # A parked window is "occluded"/"backgrounded"; stock Chromium then throttles its
    # timers and rendering, which would slow the very page loads we depend on.
    "--disable-backgrounding-occluded-windows",
    "--disable-background-timer-throttling",
    "--disable-renderer-backgrounding",
]


def chromium_launch_args(headless: bool, hide_browser: bool) -> list[str]:
    args = [
        "--disable-blink-features=AutomationControlled",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    if hide_browser and not headless:
        args += _HIDDEN_WINDOW_ARGS
    return args


def login_page_signal(text: str | None) -> tuple[str | None, str]:
    """Classify visible login-page text into what the waiter should do about it.

    Returns ``("reject", message)`` to fail the login with a reason, ``("human", "")``
    when the page is asking for something only the user can supply (so the parked window
    must be revealed, not treated as a failure), or ``(None, "")`` for text that is empty
    or implausibly long — a whole page scraped by a too-greedy selector.
    """
    collapsed = " ".join((text or "").split())
    if not 4 <= len(collapsed) <= 300:
        return None, ""
    if any(hint in collapsed.lower() for hint in _SOFT_ERROR_HINTS):
        return "human", ""
    return "reject", collapsed


@dataclass(frozen=True)
class LoginResult:
    """Outcome of one login attempt — truthy on success, with a reason either way.

    The message is what the login gate shows the user, so it has to say *why*: "the
    email or password is incorrect" is actionable, a bare False is not.
    """

    ok: bool
    message: str = ""

    def __bool__(self) -> bool:
        return self.ok


class SessionExpiredError(RuntimeError):
    """Raised when a navigation lands on the login flow (re-auth needed)."""


class BrowserBusyError(RuntimeError):
    """Raised when a user action can't be served because an earlier job still holds the
    browser thread. Transient by nature — the fix is to retry, not to reconfigure."""


class HardBlockError(RuntimeError):
    """Raised on a 403/429 response (the rate limiter records it)."""


class BrowserSession:
    def __init__(
        self,
        settings: Settings,
        ratelimiter: RateLimiter,
        headless: bool | None = None,
    ):
        self.settings = settings
        self.rate = ratelimiter
        self.headless = settings.headless if headless is None else headless
        self._jobs: "queue.Queue[tuple[Callable[[], Any], Future] | None]" = queue.Queue()
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._startup_error: BaseException | None = None
        self._context = None  # playwright BrowserContext (set on the browser thread)
        self._page = None
        self._hidden_hwnds: list[int] = []  # native windows parked by _hide_browser_window
        self.last_build_id: str | None = None

    # ---- lifecycle --------------------------------------------------------
    def start(self, timeout: float = 60.0) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, name="browser", daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout):
            raise TimeoutError("browser session failed to start in time")
        if self._startup_error:
            raise self._startup_error

    def stop(self) -> None:
        if self._thread and self._thread.is_alive():
            self._jobs.put(None)  # sentinel
            self._thread.join(timeout=15)

    def _run(self) -> None:
        try:
            from playwright.sync_api import sync_playwright
        except Exception as e:  # noqa: BLE001 - surface a clear message to start()
            self._startup_error = e
            self._ready.set()
            return

        with sync_playwright() as p:
            try:
                self.settings.ensure_dirs()
                self._context = p.chromium.launch_persistent_context(
                    user_data_dir=str(self.settings.resolved_browser_profile_dir),
                    headless=self.headless,
                    viewport={"width": 1280, "height": 900},
                    locale="en-US",
                    args=chromium_launch_args(self.headless, self.settings.hide_browser),
                )
                self._context.set_default_timeout(_DEFAULT_TIMEOUT_MS)
                self._maybe_apply_stealth(self._context)  # context-level: covers all pages
                self._page = self._context.pages[0] if self._context.pages else self._context.new_page()
                self._hide_browser_window()
            except BaseException as e:  # noqa: BLE001
                self._startup_error = e
                self._ready.set()
                return

            self._ready.set()
            log.info("browser session ready (headless=%s)", self.headless)

            while True:
                job = self._jobs.get()
                if job is None:
                    break
                fn, fut = job
                if fut.set_running_or_notify_cancel():
                    try:
                        fut.set_result(fn())
                    except BaseException as e:  # noqa: BLE001 - relay to caller
                        fut.set_exception(e)

            try:
                self._context.close()
            except Exception:  # noqa: BLE001
                pass
            log.info("browser session stopped")

    def _maybe_apply_stealth(self, page_or_context) -> None:
        if not self.settings.use_stealth:
            return
        try:
            # playwright-stealth ≥1.1 exposes a Stealth class (the old stealth_sync helper
            # was removed); apply_stealth_sync() takes a Page or BrowserContext.
            from playwright_stealth import Stealth

            Stealth().apply_stealth_sync(page_or_context)
            log.info("applied playwright-stealth")
        except Exception as e:  # noqa: BLE001 - stealth is best-effort/optional
            log.warning("playwright-stealth not applied (%s)", e)

    # ---- window hiding (browser thread; Windows-only, best-effort) --------
    def _find_own_windows(self) -> list[int]:
        """Our native browser window(s), located by the sentinel stamped into the title.

        Re-stamped on every call: Capcom's pages overwrite ``document.title``, and that
        title is the only thing separating our Chromium from the user's own Chrome —
        matching on the window class alone would park or reveal *their* browser.
        """
        try:
            self._page.evaluate(f"document.title = {_WINDOW_TITLE_SENTINEL!r}")
        except Exception:  # noqa: BLE001 - navigating/detached page; try the find anyway
            pass
        for _ in range(10):  # the native title updates a beat after evaluate
            hwnds = winctl.find_windows(_WINDOW_TITLE_SENTINEL)
            if hwnds:
                return hwnds
            time.sleep(0.2)
        return []

    def _hide_browser_window(self) -> None:
        """Park the headed window out of the user's sight (see winctl).

        The window is already off-screen from ``--window-position``; this pass removes
        the taskbar button / Alt-Tab entry and minimizes it. Never raises — the worst
        outcome is a visible window.
        """
        if self.headless or not self.settings.hide_browser or not winctl.IS_WINDOWS:
            return
        try:
            self._hidden_hwnds = [h for h in self._find_own_windows()
                                  if winctl.hide_window(h)]
            if self._hidden_hwnds:
                log.info("browser window hidden (off-screen, no taskbar entry)")
            else:
                # NOT "it may be visible": --window-position already parked it at
                # -32000,-32000, so a miss here means off-screen and unreachable until a
                # reveal re-finds it. Saying otherwise sent debugging the wrong way.
                log.warning("could not find the browser window to park — it is off-screen; "
                            "a human step will have to re-find it")
        except Exception as e:  # noqa: BLE001 - cosmetic feature, never fatal
            log.warning("browser window hiding failed (%s)", e)

    def _reveal_browser_window(self) -> bool:
        """Bring the parked window on-screen for a human step. True if one is now showing.

        The startup capture in :meth:`_hide_browser_window` is a race — the native title
        lags the ``document.title`` write — and losing it used to be permanent: this
        walked ``_hidden_hwnds``, found it empty, and silently did nothing while the
        window sat at ``--window-position=-32000,-32000``. The user was told to finish a
        CAPTCHA in a window that could not be shown, and waited out the entire timeout.
        So the window is re-found here whenever the startup list is empty, and the caller
        is told whether a reveal actually happened.
        """
        if self.headless:
            return False  # there is no window at all
        if not self.settings.hide_browser:
            return True   # never parked: on screen where Chromium put it
        hwnds = self._hidden_hwnds or self._find_own_windows()
        if any(winctl.reveal_window(h) for h in hwnds):
            self._hidden_hwnds = hwnds  # so the matching re-hide can find them again
            log.info("browser window revealed for login")
            return True
        log.warning("could not bring the browser window on screen (%d candidate(s))",
                    len(hwnds))
        return False

    def _rehide_browser_window(self) -> None:
        if any(winctl.hide_window(h) for h in self._hidden_hwnds):
            log.info("browser window re-hidden")

    def _rehide_if_idle(self) -> None:
        """Re-park the window unless the user is still working in it.

        Re-hiding unconditionally is what used to yank a half-typed verification code
        off screen the moment the login gave up. Leaving it visible costs nothing and
        may cost the user nothing either: finishing the step afterwards still writes the
        cookie into the persistent profile, so the next attempt simply finds a session.
        """
        if self._human_step_visible():
            log.info("leaving the browser window up — a verification step is still open")
            return
        self._rehide_browser_window()

    def _human_step_visible(self) -> bool:
        """Is a widget only the user can clear (CAPTCHA / one-time code) on screen now?"""
        return any(self._visible(s) for s in _HUMAN_STEP_SELECTORS)

    # ---- self-test (the half only a real machine can answer) --------------
    def selftest_window(self) -> list[tuple[str, bool, str]]:
        """Prove, on this PC, that a human step can be put in front of the user.

        The login stalls this guards were never logic the unit tests could see: the
        window a CAPTCHA is supposed to appear in simply never reached a monitor. Whether
        it does depends on this machine — its Windows build, its display layout, whatever
        else stamps window titles — so it has to be checked here, for real, and it is
        checked in the worst case: the saved handle deliberately thrown away, exactly as
        a lost startup race leaves it. Returns ``(name, ok, detail)`` rows.
        """
        return self._submit(self._window_selftest, timeout=120.0)

    def _window_selftest(self) -> list[tuple[str, bool, str]]:  # browser thread
        rows: list[tuple[str, bool, str]] = []

        def check(name: str, ok: object, detail: object = "") -> bool:
            rows.append((name, bool(ok), str(detail)))
            return bool(ok)

        if self.headless:
            check("headed browser (headless can never show a human step)", False,
                  "SF6_HEADLESS=true — and Buckler's WAF blocks headless anyway")
            return rows
        hwnds = self._find_own_windows()
        if not check("browser window found by its title sentinel", hwnds,
                     f"{len(hwnds)} window(s)"):
            return rows
        hwnd = hwnds[0]
        parked = bool(self.settings.hide_browser)
        if parked:
            # Reproduce the exact state the bug left users in, then ask reveal to recover
            # from it: no saved handle, window off-screen at --window-position.
            self._hidden_hwnds = []
            for h in hwnds:
                winctl.hide_window(h)
            check("parked out of sight", not winctl.is_usable(hwnd),
                  winctl.window_state(hwnd))
        check("reveal reports success with no saved handle",
              self._reveal_browser_window())
        check("THE REVEALED WINDOW IS ON SCREEN AND USABLE", winctl.is_usable(hwnd),
              winctl.window_state(hwnd))
        if parked:
            self._rehide_browser_window()
            check("re-parked afterwards", not winctl.is_usable(hwnd),
                  winctl.window_state(hwnd))
        return rows

    # ---- job submission ---------------------------------------------------
    def _submit(self, fn: Callable[[], Any], timeout: float = 90.0) -> Any:
        if not (self._thread and self._thread.is_alive()):
            raise RuntimeError("browser session is not running; call start() first")
        fut: Future = Future()
        self._jobs.put((fn, fut))
        return fut.result(timeout=timeout)

    # ---- low-level page op (runs on browser thread) -----------------------
    def _goto_next_data(self, url: str) -> dict:
        """Navigate to ``url`` and return the parsed ``__NEXT_DATA__`` dict.

        Applies pacing + circuit-breaker; detects 403/429 (hard-block) and login
        redirects (session expiry). Runs on the browser thread only.
        """
        self.rate.check()
        self.rate.pace()
        resp = self._page.goto(url, wait_until="domcontentloaded")
        status = resp.status if resp else None
        if status in _BLOCK_STATUSES:
            self.rate.record_block()
            raise HardBlockError(f"{status} for {url}")
        if self._is_login_url(self._page.url):
            raise SessionExpiredError(f"redirected to login from {url}")
        data = self._read_next_data(url)
        self.rate.record_success()
        bid = data.get("buildId")
        if bid:
            self.last_build_id = str(bid)
        return data

    # pageProps keys present even on a not-yet-loaded shell render.
    _SHELL_KEYS = frozenset({"__lang", "__namespaces", "common", "sid"})

    def _read_next_data(self, url: str, attempts: int = 3) -> dict:
        """Read ``__NEXT_DATA__``, retrying until pageProps carries real (non-shell) data.

        A direct deep-link occasionally returns only the shell pageProps before the
        client-side data settles; poll (with a networkidle settle between tries) until the
        real keys appear or we run out of attempts. Tolerant: returns {} over throwing.
        """
        data: dict = {}
        for i in range(attempts):
            try:
                # state="attached", NOT the default "visible": #__NEXT_DATA__ is a <script>
                # tag, which is never visible, so the default waits out the full timeout on
                # a page that is carrying the data all along. That is why this fallback had
                # never once succeeded — every miss logged below was really 3x20s spent
                # waiting for a hidden element to become visible (proven 2026-08-02 against
                # a live battle-log page whose HTML did contain the tag and the replays).
                self._page.wait_for_selector(
                    "#__NEXT_DATA__", timeout=_DEFAULT_TIMEOUT_MS, state="attached")
                content = self._page.locator("#__NEXT_DATA__").text_content()
                data = json.loads(content) if content else {}
            except Exception as e:  # noqa: BLE001 - schema/timing tolerant
                log.debug("__NEXT_DATA__ read attempt %d at %s failed: %s", i, url, e)
                data = {}
            pageprops = (data.get("props") or {}).get("pageProps") or {}
            if any(k not in self._SHELL_KEYS for k in pageprops):
                return data
            if i < attempts - 1:
                try:
                    self._page.wait_for_load_state("networkidle", timeout=6000)
                except Exception:  # noqa: BLE001
                    self._page.wait_for_timeout(1500)
        if not data:
            log.warning("no __NEXT_DATA__ at %s (cost %.0fs of the browser thread)",
                        url, attempts * _DEFAULT_TIMEOUT_MS / 1000)
            self._dump_page_shape(url)
        return data

    def _dump_page_shape(self, url: str) -> None:
        """Record what a page that carries no ``__NEXT_DATA__`` *does* carry.

        Two routes stopped serving it — the home page and ``…/battlelog/…`` — and the
        battle-log one is why the poller has never worked. Which fix applies depends
        entirely on where the data went, and these markers tell those apart without a
        live session:

        * ``has_app_router_flight`` — ``self.__next_f`` means the route moved to Next's
          App Router, which has no ``__NEXT_DATA__`` and no ``/_next/data`` route at all;
          the payload is then in the flight chunks and can be parsed out of the HTML.
        * ``has_replay_fields`` — if ``player1_info`` is in the HTML the data is still
          server-rendered and only the envelope changed; if it isn't, the page fetches it
          client-side and we should read that response instead.

        Best-effort, capped, and never fatal.
        """
        try:
            try:
                html = self._page.content() or ""
            except Exception:  # noqa: BLE001 - page may be mid-navigation
                html = ""
            payload = {
                "url": url,
                "landed_url": self._page.url,
                "has_next_data_tag": "__NEXT_DATA__" in html,
                "has_app_router_flight": "__next_f" in html,
                "has_replay_fields": {
                    field: field in html
                    for field in ("player1_info", "player2_info", "short_id",
                                  "replay_id", "fighter_id")
                },
                "html_len": len(html),
                "page_text": self._page_text()[:4000],
                "html_head": html[:6000],
            }
            out = self.settings.data_dir / "debug"
            out.mkdir(parents=True, exist_ok=True)
            path = out / f"pageshape-{time.strftime('%Y%m%d-%H%M%S')}.json"
            path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            log.warning("wrote %s — it says where this page's data went", path)
        except Exception as e:  # noqa: BLE001 - diagnostics must never break the app
            log.debug("page-shape dump failed: %s", e)

    # ---- public ops (thread-safe; marshalled to the browser thread) -------
    def get_next_data(self, url: str) -> dict:
        return self._submit(lambda: self._goto_next_data(url))

    def get_page_props(self, url: str) -> dict:
        return self._submit(lambda: self._fetch_props(url))

    # ---- data-route fetch (browser thread) --------------------------------
    def _data_route_url(self, page_url: str, build_id: str) -> str:
        """Map a Buckler's page URL to its Next.js data-route JSON URL.

        ``…/6/buckler/profile/123/play`` -> ``…/6/buckler/_next/data/{bid}/en/profile/123/play.json``
        A query string is preserved *after* the ``.json`` (``…/result?page=1`` ->
        ``…/result.json?page=1``) — e.g. the fighters-list search.
        """
        after = page_url.split("/6/buckler", 1)[-1]
        path, _, query = after.partition("?")
        path = path.strip("/")
        suffix = f"en/{path}" if path else "en"
        url = f"{BUCKLER_BASE}/_next/data/{build_id}/{suffix}.json"
        return f"{url}?{query}" if query else url

    def _ensure_build_id(self, force: bool = False) -> str | None:
        if self.last_build_id and not force:
            return self.last_build_id
        self._page.goto(BUCKLER_HOME, wait_until="domcontentloaded")
        try:
            nd = self._page.locator("#__NEXT_DATA__").text_content()
            bid = json.loads(nd).get("buildId") if nd else None
        except Exception:  # noqa: BLE001
            bid = None
        if bid:
            self.last_build_id = str(bid)
        return self.last_build_id

    def _fetch_props(self, page_url: str) -> dict:
        """Fetch pageProps via the Next.js data route (reliable JSON; the HTML
        ``__NEXT_DATA__`` is flaky on deep-links). Refreshes the rotating buildId on a 404
        and falls back to HTML navigation if the data route is unavailable."""
        self.rate.check()
        self.rate.pace()
        bid = self._ensure_build_id()
        for attempt in range(2):
            if not bid:
                break
            resp = self._context.request.get(
                self._data_route_url(page_url, bid), headers={"x-nextjs-data": "1"})
            if resp.status in _BLOCK_STATUSES:
                self.rate.record_block()
                raise HardBlockError(f"{resp.status} for {page_url}")
            if resp.status == 404 and attempt == 0:
                bid = self._ensure_build_id(force=True)  # buildId rotated — refresh once
                continue
            if resp.status >= 400:
                break  # fall back to HTML
            try:
                body = resp.json()
            except Exception:  # noqa: BLE001
                break
            props = (body.get("pageProps") if isinstance(body, dict) else None) or {}
            common = props.get("common") if isinstance(props.get("common"), dict) else {}
            if common.get("statusCode") in (401, 403):
                raise SessionExpiredError(f"not authed for {page_url}")
            self.rate.record_success()
            if isinstance(body, dict) and body.get("buildId"):
                self.last_build_id = str(body["buildId"])
            return props
        # fallback: full HTML navigation + __NEXT_DATA__
        data = self._goto_next_data(page_url)
        return (data.get("props") or {}).get("pageProps") or {}

    def _has_auth_cookie(self) -> bool:
        """Browser-thread only: is the Buckler's session cookie present?"""
        try:
            return any(c.get("name") == _AUTH_COOKIE and c.get("value")
                       for c in self._context.cookies())
        except Exception:  # noqa: BLE001
            return False

    def is_authed(self) -> bool:
        try:
            return bool(self._submit(self._has_auth_cookie))
        except Exception as e:  # noqa: BLE001
            log.warning("is_authed check failed: %s", e)
            return False

    def _clear_cookies(self) -> None:
        """Browser-thread: drop every cookie in the context."""
        self._context.clear_cookies()

    def sign_out(self) -> None:
        """Forget the signed-in account, keeping the profile (and calibration) intact.

        Clearing cookies is what makes a *different* account reachable at all:
        :meth:`is_authed` only asks whether a ``buckler_id`` cookie exists, never whose,
        and Capcom's login page bounces a live session straight past the form — so
        without this, "switch account" would just re-finalise the old one. The
        alternative, deleting the user-data dir, throws away far more than the session.

        Raises :class:`BrowserBusyError` when the browser thread is still working through an
        earlier request. One job runs at a time, so a user action can genuinely queue behind
        a slow fetch — and saying *that* is far more useful than a generic timeout, because
        the answer is just to try again in a moment.
        """
        try:
            self._submit(self._clear_cookies, timeout=_SIGN_OUT_TIMEOUT_S)
        except FuturesTimeoutError as e:
            raise BrowserBusyError(
                "the browser is still busy with an earlier request") from e
        log.info("signed out — session cookies cleared")

    def login_with_credentials(
        self, email: str, password: str, wait_s: float = 180.0
    ) -> LoginResult:
        """Sign in with the credentials the caller supplies (the login gate's path).

        Distinct from :meth:`ensure_authed` in that nothing has to be saved to ``.env``
        first — the gate can validate what the user just typed before deciding whether
        to store it.
        """
        # Sized from the hard ceiling, not from wait_s: a human step rolls the internal
        # deadline forward, and a UI that gave up first would report a failure while the
        # browser thread was still signing in — and leave the thread busy for the retry.
        return self._submit(lambda: self._credential_login(email, password, wait_s),
                            timeout=_HUMAN_STEP_MAX_S + 60)

    def login_interactive(self, timeout_s: float = 300.0) -> LoginResult:
        """Open Capcom's own login page and wait for the user to finish it by hand."""
        return self._submit(lambda: self._interactive_login(timeout_s),
                            timeout=_HUMAN_STEP_MAX_S + 60)

    def ensure_authed(self, interactive: bool = False, login_timeout_s: float = 300.0) -> bool:
        """Reuse the persistent session if valid; else log in.

        ``interactive=True`` opens the login page and waits for the operator to finish
        (manual login — the lowest CAPTCHA/ban risk). Without it, saved credentials are
        submitted; with neither, a logged-out state raises so the caller can prompt.
        """
        if self.is_authed():
            log.info("session OK (reused persistent login)")
            return True
        if interactive:
            return bool(self.login_interactive(login_timeout_s))
        if self.settings.capcom_email and self.settings.capcom_password:
            return bool(self.login_with_credentials(
                self.settings.capcom_email,
                self.settings.capcom_password.get_secret_value(),
            ))
        raise SessionExpiredError(
            "not logged in. Run `sf6-scout auth` to log in once (session persists)."
        )

    def own_id_candidates(self) -> list[str]:
        """Ordered short_id candidates for the logged-in user — *validate before trusting*.

        DISCOVERY (plan §13): Buckler's documents nothing about where it puts the current
        user, so this returns every plausible answer for the caller to confirm by fetching
        the profile (see ``app.ScoutApp._detect_identity``).

        Runs on the browser thread against a **real navigation**, not the data route:
        Buckler's home data route is a cached static payload that reports
        ``common.loginUser.flg == False`` for everybody (verified 2026-07-26 from a
        whoami dump taken while genuinely signed in), so it cannot carry an identity no
        matter how it is searched. Profile routes are per-user, which is why *those*
        fetches work.
        """
        return self._submit(self._collect_own_ids)

    def _collect_own_ids(self) -> list[str]:  # browser thread
        # A plain navigation with a SHORT, single-attempt __NEXT_DATA__ read — not
        # _goto_next_data. That helper retries 3x20s waiting for non-shell pageProps, which
        # cost 62s of a blocked browser thread here (verified 2026-07-26) while every user
        # action queued behind it. The identity usually comes from the header anyway, so a
        # missing __NEXT_DATA__ is an expected outcome, not something to wait out.
        self.rate.check()
        self.rate.pace()
        self._page.goto(BUCKLER_HOME, wait_until="domcontentloaded")
        if self._is_login_url(self._page.url):
            raise SessionExpiredError("redirected to login while reading your identity")
        props = self._read_page_props_once()
        found = own_id_candidates(props)
        # The site's own header links to YOUR profile when signed in ("Profile" in the
        # account menu) — a second, independent source in case the render withholds it.
        for sid in self._own_ids_from_header():
            if sid not in found:
                found.append(sid)
        if not found:
            # The home page has stopped carrying an id at all, so go where a human would
            # go to read it: the account's own profile page. Only on failure here, so a
            # render that *does* publish an id still costs a single navigation.
            log.info("no id on the home page — reading it off your profile page instead")
            for sid in self._own_ids_from_profile_page():
                if sid not in found:
                    found.append(sid)
        if found:
            log.info("own short_id candidates: %s", found)
        else:
            log.warning("could not find your short_id on Buckler's home page or your "
                        "profile page (home pageProps keys: %s, loginUser: %s)",
                        sorted(props) if isinstance(props, dict) else props,
                        (props.get("common") or {}).get("loginUser")
                        if isinstance(props, dict) else None)
            self._dump_whoami(props)
        return found

    def whoami(self) -> str | None:
        """The single best guess at the logged-in user's own short_id (unvalidated)."""
        found = self.own_id_candidates()
        return found[0] if found else None

    _LIGHT_READ_MS = 5_000

    def _read_page_props_once(self) -> dict:
        """pageProps from the current page, one attempt, short timeout, {} on any miss."""
        try:
            self._page.wait_for_selector(
                "#__NEXT_DATA__", timeout=self._LIGHT_READ_MS, state="attached")
            content = self._page.locator("#__NEXT_DATA__").text_content()
            data = json.loads(content) if content else {}
        except Exception as e:  # noqa: BLE001 - absence is an expected outcome here
            log.debug("light __NEXT_DATA__ read failed: %s", e)
            return {}
        return (data.get("props") or {}).get("pageProps") or {}

    def _own_ids_from_header(self, wait_s: float = 6.0) -> list[str]:  # browser thread
        """short_ids linked from the site's own header/nav — i.e. *your* profile link.

        Scoped to the header on purpose: an unscoped sweep would also collect rankings and
        featured players from the page body and hand back a stranger.

        Polled rather than read once: if the page is statically generated (which its
        user-independent pageProps suggests), the account menu is filled in by client-side
        hydration *after* domcontentloaded, so a single immediate scan would find nothing.
        Returns as soon as a link appears, so a server-rendered header costs no wait.
        """
        deadline = time.monotonic() + wait_s
        while True:
            out: list[str] = []
            for selector in _HEADER_PROFILE_SELECTORS:
                try:
                    hrefs = self._page.eval_on_selector_all(
                        selector, "els => els.map(e => e.getAttribute('href') || '')")
                except Exception:  # noqa: BLE001 - a probe over markup we don't control
                    continue
                for href in hrefs or []:
                    match = _PROFILE_HREF_RE.search(href or "")
                    if match and match.group(1) not in out:
                        out.append(match.group(1))
            if out or time.monotonic() >= deadline:
                return out
            self._page.wait_for_timeout(500)

    def _page_profile_hrefs(self) -> list[str]:  # browser thread
        """Every /profile/ link on the page."""
        try:
            return self._page.eval_on_selector_all(
                "a[href*='/profile/']", "els => els.map(e => e.getAttribute('href') || '')") or []
        except Exception:  # noqa: BLE001
            return []

    def _page_text(self) -> str:  # browser thread
        try:
            return self._page.eval_on_selector("body", "el => el.innerText") or ""
        except Exception:  # noqa: BLE001 - a probe over markup we don't control
            return ""

    def _own_ids_from_profile_page(self, wait_s: float = 8.0) -> list[str]:  # browser thread
        """Read the signed-in account's own short_id off its own profile page.

        The home page stopped carrying an id at all (2026-07-31: pageProps ``{}`` and a
        placeholder ``/profile/0/`` in the account menu), which left a fresh install with
        no way to learn its own id but to copy it out of a URL by hand. The profile page
        behind the menu's "Profile" link still shows it — see
        :func:`own_id_from_profile_page` for the three ways it is read.

        Polled, because the page hydrates client-side: a single scan straight after
        ``domcontentloaded`` would usually find an empty shell.
        """
        try:
            self.rate.check()
            self.rate.pace()
            self._page.goto(BUCKLER_OWN_PROFILE, wait_until="domcontentloaded")
        except SessionExpiredError:
            raise
        except Exception as e:  # noqa: BLE001 - one more source, not the only one
            log.warning("could not open your profile page (%s): %s", BUCKLER_OWN_PROFILE, e)
            return []
        if self._is_login_url(self._page.url):
            raise SessionExpiredError("redirected to login while reading your profile page")

        deadline = time.monotonic() + wait_s
        while True:
            sid = own_id_from_profile_page(
                self._page.url, self._page_text(), self._page_profile_hrefs())
            if sid:
                log.info("own short_id from your profile page: %s (at %s)", sid, self._page.url)
                return [sid]
            if time.monotonic() >= deadline:
                return []
            self._page.wait_for_timeout(500)

    def _dump_whoami(self, props: dict) -> None:
        """Save what the page actually returned, so the own-id path can be found offline.

        Includes the rendered header, every profile link and the page's visible text: if
        the identity isn't in pageProps it is probably in the markup or printed on the
        face of the page, and this is the only way to see any of it without a live
        signed-in session. ``url`` says which page this describes — by the time the
        lookup gives up, that is the profile page, not the home page. Never fatal.
        """
        try:
            header_html = ""
            try:
                header_html = self._page.eval_on_selector(
                    "header", "el => el.outerHTML") or ""
            except Exception:  # noqa: BLE001 - no <header>, or selector unsupported
                pass
            payload = {
                "url": self._page.url,
                "home_page_props": props,
                "profile_hrefs": self._page_profile_hrefs(),
                "page_text": self._page_text()[:8000],
                "header_html": header_html[:20000],
            }
            out = self.settings.data_dir / "debug"
            out.mkdir(parents=True, exist_ok=True)
            path = out / f"whoami-{time.strftime('%Y%m%d-%H%M%S')}.json"
            path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            log.warning("wrote %s — send this file to find where your own id lives", path)
        except Exception as e:  # noqa: BLE001 - diagnostics must never break the app
            log.debug("whoami dump failed: %s", e)

    # ---- login internals (browser thread) ---------------------------------
    @staticmethod
    def _is_login_url(url: str) -> bool:
        """Are we sitting in the Capcom ID login flow (as opposed to signed in)?

        The signed-in check has to come first: Capcom ID serves its post-login landing
        page from the *same host* as the form (``cid.capcom.com/ja/mypage/``), so a host
        match alone reads a completed login as "still logging in" — and then the
        finalize hop that mints ``buckler_id`` never fires and the wait runs to timeout.
        """
        u = (url or "").lower()
        if any(path in u for path in _CID_SIGNED_IN_PATHS):
            return False
        return (
            "cid.capcom.com" in u
            or "auth.cid.capcom.com" in u
            or "/auth/login" in u
            or "/login" in u and "buckler" not in u
        )

    def _visible(self, selector: str) -> bool:
        """Is anything matching ``selector`` on screen right now? Never raises."""
        try:
            return self._page.locator(selector).first.is_visible()
        except Exception:  # noqa: BLE001 - a probe, not a contract
            return False

    def _login_page_signal(self) -> tuple[str | None, str]:
        """Read the login page: ``("reject", why)``, ``("human", "")`` or ``(None, "")``.

        A visible human-step widget wins outright, and a "human" verdict from any error
        node beats a "reject" from any other. The old loop returned on the *first*
        rejection it could classify and only consulted the widgets afterwards, so a 2FA
        page whose prompt is not in ``_SOFT_ERROR_HINTS`` ("Please enter the 6-digit
        code") was failed as bad credentials eight seconds in, with the code field right
        there on screen. Erring toward "human" is the safe direction: its cost is waiting
        out a grace period before an honest timeout, where a wrong "reject" tells someone
        their password is wrong in the middle of a verification step.

        Best-effort throughout — every failure mode here (missing element, detached node,
        selector hiccup) just means "nothing to report, keep waiting".
        """
        if self._human_step_visible():
            return "human", ""
        rejection = ""
        for selector in _LOGIN_ERROR_SELECTORS:
            if not self._visible(selector):
                continue
            try:
                text = self._page.locator(selector).first.text_content(timeout=500)
            except Exception:  # noqa: BLE001
                continue
            kind, message = login_page_signal(text)
            if kind == "human":
                return "human", ""
            if kind == "reject" and not rejection:
                rejection = message
        return ("reject", rejection) if rejection else (None, "")

    def _await_auth_cookie(
        self,
        timeout_s: float,
        detect_errors_after_s: float | None = None,
        reveal_after_s: float | None = None,
    ) -> LoginResult:
        """Poll until the Buckler's session cookie appears (shared by both login paths).

        Every couple of seconds: if the cookie is set we're done; once the browser has
        left the Capcom login flow — *including* landing on Capcom ID's signed-in page —
        finalise on Buckler's so the cookie is written.

        ``detect_errors_after_s`` arms rejection detection once that many seconds have
        passed with us still on the login page: without it a mistyped password is
        indistinguishable from a slow human and burns the whole timeout. The grace period
        is what keeps a CAPTCHA/2FA page — which can also render error-ish nodes — from
        being mistaken for a rejection.

        ``reveal_after_s`` means the window is currently parked out of sight: reveal it
        as soon as the page wants something only the user can give, and unconditionally
        after that many seconds as a backstop, so an undetected human step can never
        strand the login behind an invisible window.

        ``timeout_s`` is the budget for *us*, not for the user. While a human step is on
        screen the deadline rolls forward (``_HUMAN_STEP_GRACE_S`` from the last sighting,
        capped at ``_HUMAN_STEP_MAX_S`` overall) and the finalize hop is held off, because
        that hop navigates the page and used to wipe a half-entered code whenever the
        verification URL didn't look like a login URL. A step we cannot *show* fails
        immediately instead: waiting on a human who cannot see the page is the one thing
        this loop must never do.
        """
        start = time.monotonic()
        deadline = start + timeout_s
        hard_deadline = start + _HUMAN_STEP_MAX_S
        revealed = reveal_after_s is None  # None => caller already revealed it
        finalizes = 0
        while time.monotonic() < min(deadline, hard_deadline):
            self._page.wait_for_timeout(2000)
            if self._has_auth_cookie():
                log.info("login detected — session persisted to %s",
                         self.settings.resolved_browser_profile_dir)
                return LoginResult(True, "signed in")
            elapsed = time.monotonic() - start
            # A widget only the user can clear outranks everything below: don't navigate
            # it away, don't let the clock run out under someone reading their email.
            if self._human_step_visible():
                deadline = max(deadline, time.monotonic() + _HUMAN_STEP_GRACE_S)
                if not revealed:
                    log.info("login needs you (verification step) — showing the window")
                    if not self._reveal_browser_window():
                        return LoginResult(False, _CANNOT_REVEAL_MSG)
                    revealed = True
                continue
            if not self._is_login_url(self._page.url):
                finalizes += 1
                try:
                    self._page.goto(LOGIN_FINALIZE, wait_until="domcontentloaded")
                    self._page.goto(BUCKLER_HOME, wait_until="domcontentloaded")
                except Exception:  # noqa: BLE001
                    pass
                if self._has_auth_cookie():
                    return LoginResult(True, "signed in")
                # Past the Capcom side but Buckler's won't mint the cookie: retrying
                # forever would just stall silently until the timeout, and each hop
                # navigates the page away, so give up with something diagnosable.
                if finalizes >= _MAX_FINALIZE_ATTEMPTS:
                    return LoginResult(False, "signed in to Capcom ID, but Buckler's did "
                                              "not return a session — try again shortly")
                continue
            # Still on Capcom's login flow: read the page only if an answer would change
            # what we do next (fail it, or bring the window into view).
            errors_armed = (detect_errors_after_s is not None
                            and elapsed >= detect_errors_after_s)
            kind, message = (self._login_page_signal() if errors_armed or not revealed
                             else (None, ""))
            if kind == "reject" and errors_armed:
                log.warning("Capcom login rejected: %s", message)
                return LoginResult(False, f"Capcom says: {message}")
            if kind == "human":  # named in text but no widget matched — same grace
                deadline = max(deadline, time.monotonic() + _HUMAN_STEP_GRACE_S)
            if not revealed and (kind == "human" or elapsed >= reveal_after_s):
                log.info("login needs you%s — showing the browser window",
                         " (verification step)" if kind == "human" else "")
                if not self._reveal_browser_window():
                    return LoginResult(False, _CANNOT_REVEAL_MSG)
                revealed = True
        return LoginResult(False, "timed out waiting for the login to complete")

    def _interactive_login(self, timeout_s: float) -> LoginResult:
        log.info("opening login page — complete the Capcom ID login in the browser window…")
        if not self._reveal_browser_window():
            # This path IS the escape hatch, and it is nothing but a visible window: with
            # no window to show there is no point waiting minutes for a sign-in nobody
            # can perform.
            log.error("interactive login impossible: no browser window could be shown")
            return LoginResult(False, _CANNOT_REVEAL_MSG)
        try:
            self._page.goto(LOGIN_START, wait_until="domcontentloaded")
            res = self._await_auth_cookie(timeout_s)
            if not res:
                log.error("interactive login did not complete: %s", res.message)
            return res
        finally:
            self._rehide_if_idle()

    # Seconds to let the post-submit dance settle before a visible error on the login
    # page counts as a rejection (see _await_auth_cookie).
    _ERROR_GRACE_S = 8.0
    # Backstop for showing the parked window when a login stalls: comfortably longer than
    # a healthy sign-in (~10s), short enough that a missed CAPTCHA isn't a dead end.
    _REVEAL_AFTER_S = 20.0

    def _credential_login(
        self, email: str, password: str, wait_s: float = 180.0
    ) -> LoginResult:
        """Capcom ID login driven from an email/password pair (plan §8).

        We type the credentials and submit, then wait for the session cookie exactly like
        the manual flow. The window stays parked out of sight for an ordinary sign-in —
        the whole point of hidden-browser mode — and is revealed only if the page turns
        out to need the user (CAPTCHA/2FA, a form we couldn't fill, or a stall). The
        password is never logged.
        """
        if not (email and password):
            return LoginResult(False, "email and password are both required")
        page = self._page
        filled = True
        try:
            page.goto(LOGIN_START, wait_until="domcontentloaded")
            if not self._is_login_url(page.url):
                # Capcom bounced us straight past the form: the Capcom ID session is
                # already live and only Buckler's cookie is missing. Nothing to type —
                # hunting for a form that isn't there would just burn the fill timeouts.
                log.info("Capcom ID session already active — finalising on Buckler's")
            else:
                try:
                    page.fill('input[name="email"]', email, timeout=_FORM_TIMEOUT_MS)
                    page.fill('input[name="password"]', password, timeout=_FORM_TIMEOUT_MS)
                    page.click('button[type="submit"], input[type="submit"]',
                               timeout=_FORM_TIMEOUT_MS)
                except Exception as e:  # noqa: BLE001 - markup varies; user can finish by hand
                    filled = False
                    log.warning("could not auto-fill the login form (%s) — showing the "
                                "window so you can finish it", e)
                    if not self._reveal_browser_window():
                        return LoginResult(False, _CANNOT_REVEAL_MSG)
            # Age-gate, only if shown.
            try:
                page.wait_for_selector("#country", timeout=4000)
                page.select_option("#country", index=1)
                page.select_option("#birthYear", "1990")
                page.select_option("#birthMonth", "1")
                page.select_option("#birthDay", "1")
                page.click('button[type="submit"], input[type="submit"]')
            except Exception:  # noqa: BLE001 - no age gate this time
                pass
            # If the auto-fill missed, the user is already driving the visible window —
            # errors on screen are theirs to read, so don't call those a rejection.
            res = self._await_auth_cookie(
                wait_s,
                detect_errors_after_s=self._ERROR_GRACE_S if filled else None,
                reveal_after_s=self._REVEAL_AFTER_S if filled else None,
            )
        finally:
            self._rehide_if_idle()
        if not res and filled and "timed out" in res.message:
            res = LoginResult(False, "the sign-in did not complete — check the email and "
                                     "password, or finish it in the browser window")
        log.info("credential login %s", "succeeded" if res else f"FAILED ({res.message})")
        return res


# A CFN short_id is a long digit string; anything else came from the wrong field.
_SHORT_ID_RE = re.compile(r"^\d{4,}$")
_PROFILE_HREF_RE = re.compile(r"/profile/(\d{4,})")
# The account menu's own "Profile" link — present even in the 2026-07-31 render, where it
# is the *only* profile link that isn't a placeholder. It leads to the signed-in user's
# own page, which prints the id on its face as "User Code: NNNNNNNNNN".
BUCKLER_OWN_PROFILE = f"{BUCKLER_BASE}/profile/auth"
# That line, in the languages Buckler's serves it in. The colon may be full-width.
_USER_CODE_RE = re.compile(
    r"(?:user\s*code|ユーザーコード|用户编码|使用者編碼|사용자\s*코드"
    r"|c[óo]digo\s*de\s*usuario|code\s*utilisateur|benutzercode)"
    r"\s*[:：]?\s*(\d{4,})",
    re.IGNORECASE,
)
# Where the site's account menu links to your own profile. Header/nav scoped only — the
# page body is full of other players' profile links.
_HEADER_PROFILE_SELECTORS = (
    "header a[href*='/profile/']",
    "nav a[href*='/profile/']",
    "[class*='header'] a[href*='/profile/']",
    "[class*='nav'] a[href*='/profile/']",
)
# Keys that carry the current user's id directly. ``sid`` is on Buckler's pageProps for
# every render (it survives even the shell — see _SHELL_KEYS), which makes it the most
# likely home of "who am I" and the first thing to try.
_OWN_ID_KEYS = ("sid", "short_id", "shortId")
# A dict holding one of the keys above is only "me" if it also carries one of these.
_ME_MARKERS = ("own", "is_me", "isMe", "is_own", "me", "mine")


def own_id_candidates(props: dict) -> list[str]:
    """Ordered, de-duplicated short_id candidates for the logged-in user.

    Two sources, most-trustworthy first:

    1. ``pageProps.sid`` (and the same key one level into ``common``) — the top-level
       identity slot, which cannot belong to anybody but the viewer.
    2. a deep walk for a dict that pairs an id key with an explicit "this is me" marker.

    Deliberately *not* included: any id merely sitting next to a ``fighter_id`` or
    ``personal_info``, which the previous version accepted — on the home page those are
    rankings and featured players, so it could hand back a stranger's id with total
    confidence. Better to detect nothing and say so.
    """
    out: list[str] = []

    def add(value: object) -> None:
        text = "" if value is None else str(value).strip()
        if _SHORT_ID_RE.match(text) and text not in out:
            out.append(text)

    if not isinstance(props, dict):
        return out
    add(props.get("sid"))
    common = props.get("common")
    if isinstance(common, dict):
        for key in _OWN_ID_KEYS:
            add(common.get(key))
        # loginUser is Buckler's own name for the viewer — confirmed present in
        # common (as {"flg": False}) on the logged-out static render.
        for nested in ("loginUser", "login_user", "user", "userInfo", "user_info", "me"):
            node = common.get(nested)
            if isinstance(node, dict):
                for key in _OWN_ID_KEYS:
                    add(node.get(key))

    stack: list[Any] = [props]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if any(marker in node for marker in _ME_MARKERS):
                for key in _OWN_ID_KEYS:
                    add(node.get(key))
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return out


def own_id_from_profile_page(url: str, text: str, hrefs) -> str | None:
    """The signed-in user's short_id from their *own* profile page, or None.

    Three readings of the same page, most trustworthy first:

    1. **the URL we landed on.** ``/profile/auth`` is the account menu's own "Profile"
       link; if it redirects to ``/profile/<id>`` the address answers the question
       outright, in any language and with nothing to parse.
    2. **the visible "User Code: NNNNNNNNNN" line.** The id is printed on the face of
       the page, which is where a human reads it from.
    3. **what the page's own links agree on.** Every tab (Battle Log, Play Data…) points
       at the profile being displayed, so the id they share is this page's. A strict
       plurality is required — at least two links and no tie — because a page that also
       lists opponents must not be allowed to hand back a passer-by.

    None of this is trusted by itself: the caller confirms a candidate by fetching its
    profile (``fetcher.detect_identity``), so a wrong guess costs a request, not an
    identity.
    """
    landed = _PROFILE_HREF_RE.search(url or "")
    if landed:
        return landed.group(1)
    code = _USER_CODE_RE.search(text or "")
    if code:
        return code.group(1)
    ids = [m.group(1) for h in (hrefs or ())
           if (m := _PROFILE_HREF_RE.search(h or ""))]
    if not ids:
        return None
    ranked = Counter(ids).most_common(2)
    top, count = ranked[0]
    if count < 2 or (len(ranked) > 1 and ranked[1][1] == count):
        return None  # one mention, or a tie — that is not agreement
    return top
