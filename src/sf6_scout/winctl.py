"""Windows window control for the headed browser — keep it out of the user's sight.

Buckler's WAF hard-blocks *headless* Chromium (README), so the scout must run a headed
browser. End users shouldn't have a mystery browser window around: the window is
launched off-screen (``--window-position``, see session.py), then stripped of its
taskbar button and Alt-Tab entry (``WS_EX_TOOLWINDOW``) and parked minimized — the
same minimized-window state that was live-validated against the WAF, just automated.
``reveal_window`` undoes all of it for the moments a human must see the page
(manual login / CAPTCHA / 2FA).

Pure ctypes (no pywin32), matching the overlay-hotkey code in app.py. Every call is
best-effort: failures return ``False``/``[]``, and the worst outcome is a visible
browser window — never a broken session. All functions no-op off Windows.
"""

from __future__ import annotations

import ctypes
import sys

from .log import get_logger

log = get_logger("winctl")

IS_WINDOWS = sys.platform == "win32"

#: Top-level window class used by every Chromium-based browser window.
CHROMIUM_WINDOW_CLASS = "Chrome_WidgetWin_1"

_GWL_EXSTYLE = -20
_WS_EX_TOOLWINDOW = 0x0000_0080  # no taskbar button, excluded from Alt-Tab
_WS_EX_APPWINDOW = 0x0004_0000  # forces a taskbar button — must be off while hidden
_SW_HIDE = 0
_SW_SHOWMINNOACTIVE = 7
_SW_RESTORE = 9
_SWP_NOSIZE = 0x0001
_SWP_NOZORDER = 0x0004
# Virtual-screen metrics: the bounding box of every monitor, which is what "on screen"
# has to mean on a multi-monitor desk.
_SM_XVIRTUALSCREEN, _SM_YVIRTUALSCREEN = 76, 77
_SM_CXVIRTUALSCREEN, _SM_CYVIRTUALSCREEN = 78, 79


class _RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

if IS_WINDOWS:
    _u = ctypes.windll.user32  # type: ignore[attr-defined]
    try:  # 64-bit; 32-bit Windows only exports the plain Long variants
        _GetWindowLongPtr = _u.GetWindowLongPtrW
        _SetWindowLongPtr = _u.SetWindowLongPtrW
    except AttributeError:  # pragma: no cover - 32-bit only
        _GetWindowLongPtr = _u.GetWindowLongW
        _SetWindowLongPtr = _u.SetWindowLongW
    _GetWindowLongPtr.restype = ctypes.c_ssize_t
    _GetWindowLongPtr.argtypes = [ctypes.c_void_p, ctypes.c_int]
    _SetWindowLongPtr.restype = ctypes.c_ssize_t
    _SetWindowLongPtr.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
    _u.GetClassNameW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
    _u.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
    _u.IsWindow.argtypes = [ctypes.c_void_p]
    _u.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
    _u.SetForegroundWindow.argtypes = [ctypes.c_void_p]
    _u.SetWindowPos.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint,
    ]
    _u.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(_RECT)]
    _u.IsWindowVisible.argtypes = [ctypes.c_void_p]
    _u.IsIconic.argtypes = [ctypes.c_void_p]


def find_windows(title_substr: str, class_name: str = CHROMIUM_WINDOW_CLASS) -> list[int]:
    """Top-level windows of ``class_name`` whose title contains ``title_substr``.

    Includes hidden/minimized windows, so an already-parked browser can be re-found.
    The title filter is what separates *our* Chromium from the user's own Chrome —
    session.py stamps a sentinel into ``document.title`` before calling this.
    """
    if not IS_WINDOWS or not title_substr:
        return []
    found: list[int] = []

    @ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)
    def _on_window(hwnd, _lparam):
        buf = ctypes.create_unicode_buffer(512)
        _u.GetClassNameW(hwnd, buf, 512)
        if buf.value == class_name:
            _u.GetWindowTextW(hwnd, buf, 512)
            if title_substr in buf.value:
                found.append(int(hwnd))
        return 1  # continue enumeration

    try:
        _u.EnumWindows(_on_window, 0)
    except OSError as e:  # pragma: no cover - defensive
        log.warning("EnumWindows failed (%s)", e)
    return found


def hide_window(hwnd: int) -> bool:
    """Park a window: no taskbar button, no Alt-Tab entry, minimized, not activated."""
    if not IS_WINDOWS or not hwnd or not _u.IsWindow(hwnd):
        return False
    try:
        # Extended-style changes only take effect across a hide/show cycle.
        _u.ShowWindow(hwnd, _SW_HIDE)
        ex = _GetWindowLongPtr(hwnd, _GWL_EXSTYLE)
        _SetWindowLongPtr(hwnd, _GWL_EXSTYLE, (ex | _WS_EX_TOOLWINDOW) & ~_WS_EX_APPWINDOW)
        _u.ShowWindow(hwnd, _SW_SHOWMINNOACTIVE)
        return True
    except OSError as e:  # pragma: no cover - defensive
        log.warning("hide_window(%s) failed (%s)", hwnd, e)
        return False


def window_state(hwnd: int) -> dict | None:
    """Where a window actually is: rect, visible, minimized, and whether it is on a monitor.

    Nothing else in the app needs this — ``sf6-scout doctor`` does. A test can fake every
    function in this module, but only Windows can answer the question that actually
    stranded users: is the window we just told someone to type into on a screen? ``None``
    when there is no such window (or we are not on Windows).
    """
    if not IS_WINDOWS or not hwnd or not _u.IsWindow(hwnd):
        return None
    rect = _RECT()
    try:
        if not _u.GetWindowRect(hwnd, ctypes.byref(rect)):
            return None
        vx = _u.GetSystemMetrics(_SM_XVIRTUALSCREEN)
        vy = _u.GetSystemMetrics(_SM_YVIRTUALSCREEN)
        vw = _u.GetSystemMetrics(_SM_CXVIRTUALSCREEN)
        vh = _u.GetSystemMetrics(_SM_CYVIRTUALSCREEN)
        return {
            "rect": (rect.left, rect.top, rect.right, rect.bottom),
            "visible": bool(_u.IsWindowVisible(hwnd)),
            "minimized": bool(_u.IsIconic(hwnd)),
            # Any overlap with the desktop bounding box. A window parked at -32000,-32000
            # overlaps nothing, which is exactly the state that made a CAPTCHA unsolvable.
            "on_screen": bool(rect.left < vx + vw and rect.right > vx
                              and rect.top < vy + vh and rect.bottom > vy),
        }
    except OSError as e:  # pragma: no cover - defensive
        log.warning("window_state(%s) failed (%s)", hwnd, e)
        return None


def is_usable(hwnd: int) -> bool:
    """Could the user see and type into this window right now? The reveal invariant."""
    st = window_state(hwnd)
    return bool(st and st["visible"] and not st["minimized"] and st["on_screen"])


def reveal_window(hwnd: int, x: int = 80, y: int = 80) -> bool:
    """Bring a parked window back on-screen (manual login / CAPTCHA) and focus it.

    The window was born off-screen, so restoring is not enough — it is also moved to
    ``(x, y)``. Focus is best-effort: Windows only grants ``SetForegroundWindow`` to
    the foreground process, which we are when the user just clicked "Log in".
    """
    if not IS_WINDOWS or not hwnd or not _u.IsWindow(hwnd):
        return False
    try:
        _u.ShowWindow(hwnd, _SW_HIDE)
        ex = _GetWindowLongPtr(hwnd, _GWL_EXSTYLE)
        _SetWindowLongPtr(hwnd, _GWL_EXSTYLE, (ex & ~_WS_EX_TOOLWINDOW) | _WS_EX_APPWINDOW)
        _u.ShowWindow(hwnd, _SW_RESTORE)
        _u.SetWindowPos(hwnd, None, x, y, 0, 0, _SWP_NOSIZE | _SWP_NOZORDER)
        _u.SetForegroundWindow(hwnd)
        return True
    except OSError as e:  # pragma: no cover - defensive
        log.warning("reveal_window(%s) failed (%s)", hwnd, e)
        return False
