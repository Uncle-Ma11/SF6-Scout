"""Real Chromium, controlled documents, no Capcom requests or credentials.

Run through tools/verify_release.py --browser after playwright install chromium.
These check DOM/browser integration; native window visibility is validated on Windows.
"""

import pytest
from playwright.sync_api import sync_playwright

from sf6_scout.config import Settings
from sf6_scout.session import BrowserSession


@pytest.fixture
def page():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        context = browser.new_context(service_workers="block")
        # Reject every network request unless explicitly fulfilled by the local fixture.
        context.route("**/*", lambda route: route.abort())
        page = context.new_page()
        yield page
        browser.close()


def session_for(page):
    session = BrowserSession.__new__(BrowserSession)
    session._page = page
    session.settings = Settings(_env_file=None)
    return session


def test_real_code_field_outranks_error_and_hidden_widget_does_not(page):
    page.set_content(
        '<div role="alert">The email or password is incorrect.</div>'
        '<input autocomplete="one-time-code">'
    )
    session = session_for(page)
    assert session._login_page_signal() == ("human", "")
    page.locator("input").evaluate('(el) => el.style.display = "none"')
    assert session._login_page_signal()[0] == "reject"


def test_verification_document_preserves_typed_code_until_success(page, monkeypatch):
    url = "https://cid.capcom.com/ja/mypage/auth/device"
    page.route(
        url,
        lambda route: route.fulfill(
            content_type="text/html", body='<input autocomplete="one-time-code">'
        ),
    )
    page.goto(url)
    page.locator("input").fill("123")  # synthetic code, never submitted to any provider
    session = session_for(page)
    attempts = iter([False, False, True])
    monkeypatch.setattr(session, "_has_auth_cookie", lambda: next(attempts))
    revealed = []
    monkeypatch.setattr(session, "_reveal_browser_window", lambda: revealed.append(True) or True)
    result = session._await_auth_cookie(20, detect_errors_after_s=0, reveal_after_s=0)
    assert result.ok
    assert revealed == [True]
    assert page.url == url
    assert page.locator("input").input_value() == "123"


def test_finalize_without_buckler_cookie_is_bounded(page, monkeypatch):
    from sf6_scout.session import _MAX_FINALIZE_ATTEMPTS, BUCKLER_HOME, LOGIN_FINALIZE

    navigations = []

    def serve(route):
        navigations.append(route.request.url)
        route.fulfill(content_type="text/html", body="Signed in, no Buckler cookie")

    page.route("https://www.streetfighter.com/**", serve)
    page.set_content("Signed in")
    session = session_for(page)
    monkeypatch.setattr(session, "_has_auth_cookie", lambda: False)
    result = session._await_auth_cookie(30)
    assert not result.ok and "did not return a session" in result.message
    assert navigations.count(LOGIN_FINALIZE) == _MAX_FINALIZE_ATTEMPTS
    assert navigations.count(BUCKLER_HOME) == _MAX_FINALIZE_ATTEMPTS
