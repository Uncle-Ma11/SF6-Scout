"""The launch gate: a Capcom ID sign-in the app cannot start without (PySide6).

Every stat the scout shows — the opponent search, the profile fetch, your own
battle-log poll — is read *through the user's own logged-in Buckler's session*. An
account is therefore not a setting, it is the data path, so this gate runs before the
main window exists: no session, no launch.

Three ways in, tried in this order:

1. **A still-valid persisted session.** The Chromium profile under ``data/`` keeps the
   ``buckler_id`` cookie across restarts, so the usual launch is a two-second splash
   and no typing.
2. **Saved credentials.** ``SF6_CAPCOM_EMAIL`` / ``SF6_CAPCOM_PASSWORD`` are submitted
   unattended; the form only surfaces (pre-filled) if they are rejected.
3. **Typed credentials.** Email *and* password, both required to enable ``LOG IN``.

Plus one escape hatch — *Use the browser window* — that hands the user Capcom's own
sign-in page. A hard gate with no fallback would make the app unlaunchable the day
Capcom renames a form field, and the outcome is identical: the same account, the same
session cookie.

Threading: the session work here blocks for seconds (Playwright startup) to minutes (a
CAPTCHA the user has to solve by hand). All of it runs on a throwaway worker thread and
reports back through this dialog's own signals — whose receivers are bound methods of
the dialog, i.e. main-thread affinity, so Qt queues them onto the GUI thread. Nothing
below touches a widget off-thread, which is what keeps the window repainting while a
three-minute login wait is in flight.
"""

from __future__ import annotations

import threading

from pydantic import SecretStr
from PySide6.QtCore import QTimer, Signal, Slot
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from . import settings_store
from .config import Settings
from .log import get_logger
from .session import BrowserSession
from .theme import AngledHeader

log = get_logger("login")

_HUMAN_STEP_HINT = (
    "If Capcom shows a CAPTCHA or asks for a verification code, it appears in a real "
    "browser window — finish it there and this dialog picks up the session by itself."
)


class LoginDialog(QDialog):
    """Modal Capcom ID sign-in. ``Accepted`` means the session is live and authed."""

    # Emitted from the worker thread — see the module docstring on why every receiver
    # is a bound @Slot of this dialog and not a lambda.
    _startupFailed = Signal(str)
    _signOutFailed = Signal(str)      # switch mode only
    _sessionReady = Signal(bool)      # already authed?
    _attemptDone = Signal(bool, str)  # ok, message

    def __init__(self, settings: Settings, session: BrowserSession, parent=None,
                 *, switch_account: bool = False):
        super().__init__(parent)
        self._settings = settings
        self._session = session
        # Switch mode: sign the current account out first, and neither prefill nor
        # auto-submit the saved credentials — they belong to the account being left.
        self._switch_account = switch_account
        self._busy = False
        # Set when signing in has become pointless or impossible (no browser, or a failed
        # sign-out that left the old session live). Sticky: _sync_enabled runs on every
        # keystroke and would otherwise re-enable LOG IN the moment the user types.
        self._blocked = False
        # The credential pair the in-flight attempt is testing, so only a pair Capcom
        # actually accepted can be stored. None = the browser-window path, where we
        # never see the credentials and the session cookie is the whole outcome.
        self._pending: tuple[str, str] | None = None

        self.setWindowTitle("SF6 Live Scout — "
                            + ("Switch account" if switch_account else "Sign in"))
        self.setModal(True)
        self.setMinimumWidth(470)

        self._email = QLineEdit()
        self._email.setPlaceholderText("Capcom ID email")
        self._pwd = QLineEdit()
        self._pwd.setPlaceholderText("Capcom ID password")
        self._pwd.setEchoMode(QLineEdit.Password)
        self._pwd_show = QPushButton("Show")
        self._pwd_show.setCheckable(True)
        self._pwd_show.setToolTip("Show/hide the password")
        self._pwd_show.toggled.connect(
            lambda on: self._pwd.setEchoMode(QLineEdit.Normal if on else QLineEdit.Password))
        for field in (self._email, self._pwd):
            field.textChanged.connect(self._sync_enabled)
            field.returnPressed.connect(self._on_login_clicked)

        self._remember = QCheckBox("Remember this account on this device")
        self._remember.setChecked(True)
        self._remember.setToolTip(
            "Saves the email and password to your local .env so future launches sign in "
            "by themselves. Unchecked, they are used for this run only and any stored "
            "copy is cleared.")

        # Activity bar and the two message lines are permanent fixtures: a widget that
        # comes and goes here would re-flow the form under the user's cursor mid-typing,
        # so "idle" is an empty trough (range 0..1, value 0) rather than a hidden bar,
        # and the status label reserves the second line a longer error will need.
        self._progress = QProgressBar()
        self._progress.setRange(0, 1)
        self._progress.setValue(0)
        self._progress.setTextVisible(False)

        self._status = QLabel()
        self._status.setWordWrap(True)
        self._status.setProperty("muted", True)
        self._status.setMinimumHeight(self.fontMetrics().height() * 2)
        self._hint = QLabel(_HUMAN_STEP_HINT)
        self._hint.setWordWrap(True)
        self._hint.setProperty("muted", True)

        self._btn_manual = QPushButton("Use the browser window")
        self._btn_manual.setToolTip(
            "Opens Capcom's own sign-in page in a visible window. Use this if the "
            "sign-in above can't get through (Capcom changed the form, or your account "
            "needs a step we can't drive).")
        self._btn_manual.clicked.connect(self._on_manual_clicked)
        self._btn_login = QPushButton("LOG IN")
        self._btn_login.setProperty("primary", True)
        self._btn_login.setDefault(True)
        self._btn_login.clicked.connect(self._on_login_clicked)
        # In switch mode the app is already up, so bailing cancels the switch (and leaves
        # you signed out) rather than preventing a launch.
        self._btn_quit = QPushButton("Cancel" if switch_account else "Quit")
        self._btn_quit.setToolTip(
            "Leave the app signed out — nothing will be scouted until you sign in."
            if switch_account else
            "Close without signing in — the scout will not start.")
        self._btn_quit.clicked.connect(self.reject)

        self._build_layout()
        self._sync_enabled()

        self._startupFailed.connect(self._on_startup_failed)
        self._signOutFailed.connect(self._on_sign_out_failed)
        self._sessionReady.connect(self._on_session_ready)
        self._attemptDone.connect(self._on_attempt_done)

        self._begin()

    # ------------------------------------------------------------------ layout
    def _build_layout(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(8)

        root.addWidget(AngledHeader("Capcom ID"))
        intro = QLabel(
            "The previous account has been signed out. Enter the Capcom ID to scout with "
            "from now on — your CFN id and Fighter name are re-read from it, since they "
            "belong to the account."
            if self._switch_account else
            "The scout reads opponent stats from Buckler's Boot Camp through <b>your</b> "
            "logged-in account, so it needs one to start. Credentials go to Capcom and "
            "nowhere else; if saved, they stay in the local <code>.env</code> file.")
        intro.setWordWrap(True)
        intro.setProperty("muted", True)
        root.addWidget(intro)

        pwd_row = QHBoxLayout()
        pwd_row.setContentsMargins(0, 0, 0, 0)
        pwd_row.addWidget(self._pwd, 1)
        pwd_row.addWidget(self._pwd_show)
        pwd_wrap = QWidget()
        pwd_wrap.setLayout(pwd_row)

        grid = QGridLayout()
        grid.setColumnStretch(1, 1)
        grid.addWidget(QLabel("Email"), 0, 0)
        grid.addWidget(self._email, 0, 1)
        grid.addWidget(QLabel("Password"), 1, 0)
        grid.addWidget(pwd_wrap, 1, 1)
        root.addLayout(grid)
        root.addWidget(self._remember)

        root.addWidget(self._progress)
        root.addWidget(self._status)
        root.addWidget(self._hint)
        root.addStretch(1)  # any slack goes here, never into the form rows

        buttons = QHBoxLayout()
        buttons.addWidget(self._btn_manual)
        buttons.addStretch(1)
        buttons.addWidget(self._btn_login)
        buttons.addWidget(self._btn_quit)
        root.addLayout(buttons)

    # ------------------------------------------------------------------ phases
    def _begin(self) -> None:
        """Bring the browser session up, then decide which of the three ways in applies."""
        self._set_busy(True, "signing out…" if self._switch_account
                       else "starting the secure browser…")
        self._run(self._work_start)

    def _work_start(self) -> None:  # worker thread
        try:
            self._session.start()  # idempotent: a no-op for an already-running session
        except BaseException as e:  # noqa: BLE001 - relay any startup failure to the dialog
            self._startupFailed.emit(str(e) or e.__class__.__name__)
            return
        if self._switch_account:
            # Reported separately from a startup failure, and never fallen through: signing
            # in while the old cookies survive would silently restore the same account.
            try:
                self._session.sign_out()
            except BaseException as e:  # noqa: BLE001
                self._signOutFailed.emit(str(e) or e.__class__.__name__)
                return
        try:
            authed = bool(self._session.is_authed())
        except BaseException as e:  # noqa: BLE001
            self._startupFailed.emit(str(e) or e.__class__.__name__)
            return
        self._sessionReady.emit(authed)

    def _work_login(self, email: str, password: str, manual: bool) -> None:  # worker thread
        try:
            res = (self._session.login_interactive() if manual
                   else self._session.login_with_credentials(email, password))
            self._attemptDone.emit(bool(res), res.message)
        except BaseException as e:  # noqa: BLE001 - a failed login must never kill the gate
            log.warning("login attempt failed: %s", e)
            self._attemptDone.emit(False, str(e) or e.__class__.__name__)

    def _run(self, fn, *args) -> None:
        threading.Thread(target=fn, args=args, name="login", daemon=True).start()

    # ------------------------------------------------------------------ slots
    @Slot(str)
    def _on_startup_failed(self, error: str) -> None:
        self._blocked = True
        self._set_busy(False, f"could not start the browser: {error}", error=True)
        self._hint.setText(
            "The scout needs Playwright's Chromium. Install it once with "
            "<code>playwright install chromium</code>, then reopen the app.")

    @Slot(str)
    def _on_sign_out_failed(self, error: str) -> None:
        # Both sign-in paths are refused on purpose: with the old session still live, either
        # one would put you straight back into the account you're trying to leave.
        self._blocked = True
        self._set_busy(False, f"could not sign out — {error}", error=True)
        self._hint.setText(
            "Nothing changed — you're still signed in to the previous account. Close this, "
            "give any in-flight request a moment to finish, then try Switch account again.")

    @Slot(bool)
    def _on_session_ready(self, authed: bool) -> None:
        if authed:
            # The saved Chromium profile is still signed in — the quiet, common path.
            self._finish_ok("signed-in session restored ✓")
            return
        if self._switch_account:
            self._set_busy(False, "Signed out. Enter the Capcom ID to switch to.")
            self._email.setFocus()
            return
        email = self._settings.capcom_email or ""
        password = (self._settings.capcom_password.get_secret_value()
                    if self._settings.capcom_password else "")
        self._email.setText(email)
        self._pwd.setText(password)
        if email and password:
            self._attempt(email, password, status=f"signing in as {email}…")
            return
        self._set_busy(False, "Enter the Capcom ID this scout should use.")
        (self._pwd if email else self._email).setFocus()

    @Slot(bool, str)
    def _on_attempt_done(self, ok: bool, message: str) -> None:
        if ok:
            self._persist_credentials()
            self._finish_ok("signed in ✓")
            return
        self._set_busy(False, message or "sign-in failed", error=True)
        self._pwd.selectAll()
        self._pwd.setFocus()

    # ------------------------------------------------------------------ actions
    def _on_login_clicked(self) -> None:
        # _blocked is checked here too, not just on the button: the fields stay editable, so
        # Enter (returnPressed) reaches this directly and would sail past a disabled button.
        if self._busy or self._blocked or not self._credentials_entered():
            return
        email, password = self._email.text().strip(), self._pwd.text()
        self._attempt(email, password, status=f"signing in as {email}…")

    def _on_manual_clicked(self) -> None:
        if self._busy or self._blocked:
            return
        self._attempt("", "", manual=True,
                      status="sign in to Capcom ID in the browser window…")

    def _attempt(self, email: str, password: str, *, manual: bool = False,
                 status: str = "signing in…") -> None:
        self._pending = None if manual else (email, password)
        self._set_busy(True, status)
        self._run(self._work_login, email, password, manual)

    def _finish_ok(self, message: str) -> None:
        self._set_busy(True, message)
        self._progress.setRange(0, 1)  # stop the sweep: this is done, not working
        self._progress.setValue(1)
        # A beat of "✓" before the window goes, so a successful sign-in registers as an
        # event rather than a flicker.
        QTimer.singleShot(450, self.accept)

    def _persist_credentials(self) -> None:
        """Adopt the just-accepted credentials for this run, and store them if asked.

        Unchecking *Remember* clears any previously stored pair — a launch-time opt-out
        of leaving a password in ``.env``, which is the only reason the box exists.
        Storage problems are logged, never fatal: the sign-in already worked.
        """
        if self._pending is None:
            return  # signed in on Capcom's own page; we never saw a pair to judge
        email, password = self._pending
        remember = self._remember.isChecked()
        changes = {"capcom_email": email if remember else None,
                   "capcom_password": password if remember else None}
        shadowed = settings_store.shadowed_by_environ(changes)
        fresh, err = settings_store.save_changes(changes)
        if err:
            log.warning("could not store the Capcom credentials: %s", err)
        else:
            settings_store.apply_live(self._settings, fresh, changes)
            log.info("Capcom credentials %s", "saved" if remember else "cleared from .env")
        if shadowed:
            log.warning("OS environment variables override the stored credentials: %s",
                        ", ".join(shadowed))
        if not remember:
            # In-memory only, so a mid-run re-login still has them.
            self._settings.capcom_email = email
            self._settings.capcom_password = SecretStr(password)

    # ------------------------------------------------------------------ state
    def _credentials_entered(self) -> bool:
        return bool(self._email.text().strip() and self._pwd.text())

    def _sync_enabled(self) -> None:
        self._btn_login.setEnabled(
            not self._busy and not self._blocked and self._credentials_entered())

    def _set_busy(self, busy: bool, status: str = "", *, error: bool = False) -> None:
        self._busy = busy
        for w in (self._email, self._pwd, self._pwd_show, self._remember):
            w.setEnabled(not busy)
        self._btn_manual.setEnabled(not busy and not self._blocked)
        # Indeterminate sweep while working, empty trough at rest (same footprint).
        self._progress.setRange(0, 0 if busy else 1)
        self._sync_enabled()
        if status:
            self._status.setText(status)
            self._status.setProperty("danger", error)
            self._status.setProperty("muted", not error)
            # Property-driven QSS only re-evaluates on an explicit style refresh.
            self._status.style().unpolish(self._status)
            self._status.style().polish(self._status)


def require_login(settings: Settings, session: BrowserSession, parent=None,
                  *, switch_account: bool = False) -> bool:
    """Block on the sign-in gate. ``False`` means the app must not launch.

    ``switch_account=True`` reuses the gate mid-run to move to a different Capcom ID:
    it signs the current one out first and waits for fresh credentials. A ``False`` there
    leaves the app signed out (the caller says so) rather than un-launched.
    """
    dialog = LoginDialog(settings, session, parent, switch_account=switch_account)
    accepted = dialog.exec() == QDialog.Accepted
    dialog.deleteLater()
    return accepted
