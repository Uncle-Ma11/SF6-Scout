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
import threading
import time
from concurrent.futures import Future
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
# The session cookie Buckler's sets on a successful login (the reliable "am I logged in"
# signal — the home page loads fine when logged out, so a URL check is a false positive).
_AUTH_COOKIE = "buckler_id"

# Stamped into the page title at startup so winctl can find OUR native window — the
# Chromium window class alone would also match the user's own Chrome/Edge windows.
_WINDOW_TITLE_SENTINEL = "sf6-scout-browser"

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


class SessionExpiredError(RuntimeError):
    """Raised when a navigation lands on the login flow (re-auth needed)."""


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
    def _hide_browser_window(self) -> None:
        """Park the headed window out of the user's sight (see winctl).

        The window is already off-screen from ``--window-position``; this pass removes
        the taskbar button / Alt-Tab entry and minimizes it. Never raises — the worst
        outcome is a visible window.
        """
        if self.headless or not self.settings.hide_browser or not winctl.IS_WINDOWS:
            return
        try:
            self._page.evaluate(f"document.title = {_WINDOW_TITLE_SENTINEL!r}")
            hwnds: list[int] = []
            for _ in range(10):  # the native title updates a beat after evaluate
                hwnds = winctl.find_windows(_WINDOW_TITLE_SENTINEL)
                if hwnds:
                    break
                time.sleep(0.2)
            self._hidden_hwnds = [h for h in hwnds if winctl.hide_window(h)]
            if self._hidden_hwnds:
                log.info("browser window hidden (off-screen, no taskbar entry)")
            else:
                log.warning("could not find the browser window to hide — it may be visible")
        except Exception as e:  # noqa: BLE001 - cosmetic feature, never fatal
            log.warning("browser window hiding failed (%s)", e)

    def _reveal_browser_window(self) -> None:
        """Bring the parked window on-screen for a human step (login / CAPTCHA / 2FA)."""
        if any(winctl.reveal_window(h) for h in self._hidden_hwnds):
            log.info("browser window revealed for login")

    def _rehide_browser_window(self) -> None:
        if any(winctl.hide_window(h) for h in self._hidden_hwnds):
            log.info("browser window re-hidden")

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
                self._page.wait_for_selector("#__NEXT_DATA__", timeout=_DEFAULT_TIMEOUT_MS)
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
            log.warning("no __NEXT_DATA__ at %s", url)
        return data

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

    def ensure_authed(self, interactive: bool = False, login_timeout_s: float = 300.0) -> bool:
        """Reuse the persistent session if valid; else log in.

        ``interactive=True`` (used by ``sf6-scout auth``) opens the login page and waits
        for the operator to finish (manual login — the lowest CAPTCHA/ban risk). Without
        it, a logged-out state raises so the caller can prompt the user to run ``auth``.
        """
        if self.is_authed():
            log.info("session OK (reused persistent login)")
            return True
        if interactive:
            return bool(self._submit(lambda: self._interactive_login(login_timeout_s),
                                     timeout=login_timeout_s + 30))
        if self.settings.capcom_email and self.settings.capcom_password:
            return bool(self._submit(lambda: self._credential_login(180.0), timeout=210))
        raise SessionExpiredError(
            "not logged in. Run `sf6-scout auth` to log in once (session persists)."
        )

    def whoami(self) -> str | None:
        """Best-effort: read the logged-in user's own short_id (for the poller).

        DISCOVERY (plan §13): the exact pageProps path for the current user is not
        confirmed. We scan a few likely shapes and return None if not found — the
        operator can set SF6_YOUR_CFN_ID manually.
        """
        props = self.get_page_props(BUCKLER_HOME)
        return _scan_for_own_short_id(props)

    # ---- login internals (browser thread) ---------------------------------
    @staticmethod
    def _is_login_url(url: str) -> bool:
        u = (url or "").lower()
        return (
            "cid.capcom.com" in u
            or "auth.cid.capcom.com" in u
            or "/auth/login" in u
            or "/login" in u and "buckler" not in u
        )

    def _await_auth_cookie(self, timeout_s: float) -> bool:
        """Poll until the Buckler's session cookie appears (shared by both login paths).

        Every couple of seconds: if the cookie is set we're done; once the browser has
        left the Capcom login domain, finalise on Buckler's so the cookie is written.
        This is what lets the user finish anything extra (CAPTCHA / 2FA) by hand in the
        headed window even when we pre-filled the form.
        """
        import time

        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            self._page.wait_for_timeout(2000)
            if self._has_auth_cookie():
                log.info("login detected — session persisted to %s",
                         self.settings.resolved_browser_profile_dir)
                return True
            if not self._is_login_url(self._page.url):
                try:
                    self._page.goto(LOGIN_FINALIZE, wait_until="domcontentloaded")
                    self._page.goto(BUCKLER_HOME, wait_until="domcontentloaded")
                except Exception:  # noqa: BLE001
                    pass
                if self._has_auth_cookie():
                    return True
        return False

    def _interactive_login(self, timeout_s: float) -> bool:
        log.info("opening login page — complete the Capcom ID login in the browser window…")
        self._reveal_browser_window()
        try:
            self._page.goto(LOGIN_START, wait_until="domcontentloaded")
            if self._await_auth_cookie(timeout_s):
                return True
            log.error("interactive login timed out")
            return False
        finally:
            self._rehide_browser_window()

    def _credential_login(self, wait_s: float = 180.0) -> bool:
        """Capcom ID login pre-filled from the saved email/password (plan §8).

        We type the credentials and submit, but then wait for the session cookie exactly
        like the manual flow — so if Capcom throws a CAPTCHA/2FA the (headed) window is
        right there for the user to finish it. The password is never logged.
        """
        email = self.settings.capcom_email
        password = (
            self.settings.capcom_password.get_secret_value()
            if self.settings.capcom_password else None
        )
        if not (email and password):
            raise SessionExpiredError("credential login requires SF6_CAPCOM_EMAIL/PASSWORD")
        page = self._page
        # Revealed for the whole attempt: a CAPTCHA/2FA can appear at any point after
        # submit with no detectable event, and the user just clicked "Log in" anyway.
        self._reveal_browser_window()
        try:
            page.goto(LOGIN_START, wait_until="domcontentloaded")
            try:
                page.fill('input[name="email"]', email)
                page.fill('input[name="password"]', password)
                page.click('button[type="submit"], input[type="submit"]')
            except Exception as e:  # noqa: BLE001 - form markup varies; user can finish by hand
                log.warning("could not auto-fill the login form (%s) — finish it in the window", e)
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
            ok = self._await_auth_cookie(wait_s)
        finally:
            self._rehide_browser_window()
        log.info("credential login %s", "succeeded" if ok else "FAILED")
        return ok


def _scan_for_own_short_id(props: dict) -> str | None:
    """Heuristic walk of pageProps for the logged-in user's short_id. Tolerant by design."""
    if not isinstance(props, dict):
        return None
    stack: list[Any] = [props]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            # Common shapes: {"common": {"user": {"short_id": ...}}}, {"user": {...}}, etc.
            for key in ("short_id", "shortId"):
                if key in node and isinstance(node.get("short_id", node.get("shortId")), (str, int)):
                    # Only trust it if this node looks like a "me"/user node.
                    if any(k in node for k in ("own", "is_me", "fighter_id", "personal_info")):
                        return str(node.get(key))
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return None
