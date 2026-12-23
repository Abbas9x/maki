"""Direct input to ONE desktop window, for what UI Automation cannot reach (live voice session 8 Dec: Maki could
not scroll a page, press Enter after typing a search, click an icon it could see but UIA did not list, or close a
window whose three controls were all named "Close", so it told the user to do each of these by hand).

Actions: click / double_click / right_click at a point of the latest observe_screen image, scroll, keys (Enter,
Page Down, shortcuts), type (text into the focused control) and close (a polite WM_CLOSE, so the app itself asks
about unsaved work). The server authorizes each call against the window's process (maki.authz.classify_ui) and
receipts it; this module only parses, maps and executes, and every precondition failure raises before any input
(NotApplied: nothing was done).
"""

from __future__ import annotations

import ctypes
import hashlib
import re
import sys
import time
from ctypes import wintypes
from typing import Any

ACTIONS = ("click", "double_click", "right_click", "scroll", "keys", "type", "close")
MAX_SIDE = 1568  # observe_screen's image size cap (screen.capture): image pixels map back through it
MAX_NOTCHES = 15
MAX_TYPE = 500

_VK = {"enter": 0x0D, "return": 0x0D, "tab": 0x09, "esc": 0x1B, "escape": 0x1B, "space": 0x20,
       "backspace": 0x08, "delete": 0x2E, "del": 0x2E, "insert": 0x2D, "home": 0x24, "end": 0x23,
       "pageup": 0x21, "pgup": 0x21, "pagedown": 0x22, "pgdn": 0x22, "up": 0x26, "down": 0x28, "left": 0x25,
       "right": 0x27, "ctrl": 0x11, "control": 0x11, "shift": 0x10, "alt": 0x12,
       "f5": 0x74, "f11": 0x7A, "f3": 0x72, "f6": 0x75}
_VK |= {c: ord(c.upper()) for c in "abcdefghijklmnopqrstuvwxyz0123456789"}
_MODS = {0x11, 0x10, 0x12}
_EXTENDED = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E}
_ALIASES = {"page down": "pagedown", "page up": "pageup", "arrow down": "down", "arrow up": "up",
            "arrow left": "left", "arrow right": "right", "escape key": "esc"}
# Enter in a compose box sends a message: the focused control decides whether Enter is a send
SEND_FIELD = re.compile(r"\b(message|reply|comment|chat|compose|post|tweet|email|e-mail|mail|dm)\b", re.I)


def parse_keys(keys: str) -> list[list[int]]:
    """'enter', 'ctrl+t', 'pagedown pagedown', 'alt+left' -> chords of virtual keys. The Windows key is never
    pressed (it reaches the shell: Run, Settings, lock), nor Ctrl+Alt chords; unknown names raise."""
    s = " ".join(str(keys or "").lower().split())
    for a, b in _ALIASES.items():
        s = s.replace(a, b)
    chords: list[list[int]] = []
    for chord in s.replace(",", " ").split():
        names = [n for n in chord.split("+") if n]
        if not names or len(names) > 3:
            raise ValueError(f"bad key chord {chord!r}")
        if any(n in ("win", "windows", "meta", "super", "cmd", "lwin", "rwin") for n in names):
            raise PermissionError("the Windows key is never pressed by Maki (it opens shell surfaces)")
        try:
            vks = [_VK[n] for n in names]
        except KeyError as e:
            raise ValueError(f"unknown key {e.args[0]!r}; use names like enter, tab, esc, pagedown, ctrl+t") from e
        if {0x11, 0x12} <= set(vks):
            raise PermissionError("Ctrl+Alt chords are not sent (system shortcuts)")
        if vks[-1] in _MODS:
            raise ValueError(f"chord {chord!r} has no key after its modifiers")
        chords.append(vks)
    if not chords or len(chords) > 10:
        raise ValueError("give 1-10 keys or chords, e.g. 'enter' or 'ctrl+l'")
    return chords


def norm_to_image(x: float, y: float, rect: tuple[int, int, int, int]) -> tuple[float, float]:
    """A 0-1000 normalized point (a model whose native grounding is normalized) -> observe_screen image pixels of
    the window. Out-of-range points stay out of range, so image_to_screen refuses them."""
    w, h = rect[2] - rect[0], rect[3] - rect[1]
    scale = MAX_SIDE / max(w, h) if max(w, h) > MAX_SIDE else 1.0
    iw, ih = round(w * scale), round(h * scale)
    return (999.999 if x == 1000 else x) * iw / 1000, (999.999 if y == 1000 else y) * ih / 1000


def image_to_screen(x: float, y: float, rect: tuple[int, int, int, int]) -> tuple[int, int]:
    """A point of the observe_screen image of a window -> screen pixels, with the same scale capture() used.
    Raises when the point is outside the image."""
    left, top, right, bottom = rect
    w, h = right - left, bottom - top
    scale = MAX_SIDE / max(w, h) if max(w, h) > MAX_SIDE else 1.0
    iw, ih = round(w * scale), round(h * scale)
    if not (0 <= x < iw and 0 <= y < ih):
        raise ValueError(f"point ({x:g}, {y:g}) is outside the window image ({iw}x{ih}); use observe_screen's "
                         "image pixels")
    return left + round(x / scale), top + round(y / scale)


# ------------------------------------------------------------------------------------------ Win32 execution
class _MI(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class _KI(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class _IU(ctypes.Union):
    _fields_ = [("mi", _MI), ("ki", _KI)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _IU)]


_TARGET: dict[str, int] = {}  # the window input is meant for, while perform() runs


def _send(items: list[_INPUT]) -> None:
    want = _TARGET.get("hwnd", 0)
    if want and _root(ctypes.windll.user32.GetForegroundWindow()) != want:  # focus moved: never type elsewhere
        raise RuntimeError("another window took the focus; the rest of the input was not sent")
    arr = (_INPUT * len(items))(*items)
    if ctypes.windll.user32.SendInput(len(items), arr, ctypes.sizeof(_INPUT)) != len(items):
        raise RuntimeError("Windows blocked the input (a higher-privilege window has focus?)")


def _key(vk: int, up: bool = False, scan: int = 0, unicode: bool = False) -> _INPUT:
    flags = (0x0002 if up else 0) | (0x0004 if unicode else 0) | (0x0001 if vk in _EXTENDED else 0)
    return _INPUT(1, _IU(ki=_KI(0 if unicode else vk, scan, flags, 0, 0)))


def _mouse(flags: int, data: int = 0) -> _INPUT:
    return _INPUT(0, _IU(mi=_MI(0, 0, ctypes.c_uint32(data).value, flags, 0, 0)))


def _root(hwnd: int) -> int:
    return int(ctypes.windll.user32.GetAncestor(int(hwnd), 2) or 0)  # GA_ROOT


def window_at(pt: tuple[int, int]) -> int:
    return _root(int(ctypes.windll.user32.WindowFromPoint(wintypes.POINT(*pt)) or 0))


def _bring_forward(hwnd: int) -> None:
    u = ctypes.windll.user32
    if u.IsIconic(hwnd):
        u.ShowWindow(hwnd, 9)  # SW_RESTORE
    if _root(u.GetForegroundWindow()) != hwnd:
        u.SetForegroundWindow(hwnd)
        time.sleep(0.25)
    if _root(u.GetForegroundWindow()) != hwnd:
        from maki.effects import NotApplied

        raise NotApplied("nothing was done: Windows did not let Maki bring that window to the front")


def _look(hwnd: int) -> str:
    """A cheap fingerprint of what the window shows (title + a small grayscale thumbnail of its own pixels)."""
    from maki.tools import screen

    try:
        left, top, right, bottom = screen._window_rect(hwnd)
        img = screen._print_window(hwnd, right - left, bottom - top)
        px = img.convert("L").resize((48, 32)).tobytes() if img is not None else b""
    except Exception:  # noqa: BLE001 — gone
        return "gone"
    return hashlib.sha256(screen.window_title(hwnd).encode("utf-8", "replace") + px).hexdigest()[:16]


def element_at(pt: tuple[int, int]) -> dict[str, Any]:
    """Name, type and password flag of the UIA element under a screen point (what a click there would hit)."""
    from maki.tools import screen

    with ctypes_suppress():
        uia, _mod = screen._uia_client()
        el = uia.ElementFromPoint(wintypes.POINT(*pt))
        return {"name": screen.redact(str(el.CurrentName or ""))[:120],
                "type": screen._TYPE_NAMES.get(int(el.CurrentControlType), "Other"),
                "secret": bool(el.CurrentIsPassword)}
    return {"name": "", "type": "", "secret": False}


def focused_element() -> dict[str, Any]:
    from maki.tools import screen

    with ctypes_suppress():
        uia, _mod = screen._uia_client()
        el = uia.GetFocusedElement()
        return {"name": screen.redact(str(el.CurrentName or ""))[:120],
                "type": screen._TYPE_NAMES.get(int(el.CurrentControlType), "Other"),
                "secret": bool(el.CurrentIsPassword), "pid": int(el.CurrentProcessId)}
    return {"name": "", "type": "", "secret": False, "pid": 0}


class ctypes_suppress:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc: object) -> bool:
        return True


def perform(hwnd: int, action: str, *, x: float | None = None, y: float | None = None, direction: str = "down",
            amount: int = 5, keys: str = "", text: str = "",
            expect: tuple[int, str] | None = None) -> dict[str, Any]:
    """Execute one authorized input on `hwnd`. The cursor is put back where the user left it."""
    from maki.effects import NotApplied
    from maki.tools import screen

    if sys.platform != "win32":
        raise NotApplied("nothing was done: Windows only")
    u = ctypes.windll.user32
    hwnd = int(hwnd)
    if not u.IsWindow(hwnd):
        raise NotApplied(f"nothing was done: window {hwnd} is gone; list_windows again")
    title = screen.window_title(hwnd)
    before = _look(hwnd)
    if action == "close":
        u.PostMessageW(ctypes.c_void_p(hwnd), 0x0010, 0, 0)  # WM_CLOSE: the app closes itself (asks about unsaved work)
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline and u.IsWindow(hwnd) and u.IsWindowVisible(hwnd):
            time.sleep(0.2)
        gone = not (u.IsWindow(hwnd) and u.IsWindowVisible(hwnd))
        prompt = "" if gone else screen.window_title(_root(u.GetForegroundWindow()) or hwnd)
        return {"action": action, "window": title, "closed": gone, "still_open_prompt": prompt, "changed": gone}
    screen._ensure_dpi_awareness()
    _bring_forward(hwnd)
    if expect is not None and action in ("keys", "type"):  # the focus authorized is the focus that gets the input
        f = focused_element()
        if f["pid"] != expect[0] or f["name"] != expect[1]:
            raise NotApplied("nothing was done: the focused control changed since it was checked; try again")
    _TARGET["hwnd"] = hwnd
    saved = wintypes.POINT()
    u.GetCursorPos(ctypes.byref(saved))
    detail: dict[str, Any] = {}
    try:
        if action in ("click", "double_click", "right_click", "scroll"):
            rect = screen._window_rect(hwnd)
            if x is None or y is None:
                if action != "scroll":
                    raise NotApplied("nothing was done: give x and y from the observe_screen image")
                pt = ((rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2)
            else:
                try:
                    pt = image_to_screen(float(x), float(y), rect)
                except ValueError as e:
                    raise NotApplied(f"nothing was done: {e}") from e
            if window_at(pt) != hwnd:
                raise NotApplied("nothing was done: another window covers that point; observe_screen again")
            if expect is not None and action != "scroll" and element_at(pt)["name"] != expect[1]:
                raise NotApplied("nothing was done: what is at that point changed since it was checked")
            u.SetCursorPos(*pt)
            time.sleep(0.05)
            if action == "scroll":
                notch = max(1, min(MAX_NOTCHES, int(amount or 5)))
                horiz = direction in ("left", "right")
                sign = 1 if direction in ("up", "right") else -1  # wheel: + is up / right
                for _ in range(notch):
                    _send([_mouse(0x01000 if horiz else 0x0800, sign * 120)])  # (H)WHEEL
                    time.sleep(0.02)
                detail = {"direction": direction, "notches": notch}
            else:
                down, up = (0x0008, 0x0010) if action == "right_click" else (0x0002, 0x0004)
                for _ in range(2 if action == "double_click" else 1):
                    _send([_mouse(down), _mouse(up)])
                    time.sleep(0.05)
                detail = {"point": [pt[0], pt[1]]}
        elif action == "keys":
            for chord in parse_keys(keys):
                _send([_key(vk) for vk in chord] + [_key(vk, up=True) for vk in reversed(chord)])
                time.sleep(0.05)
            detail = {"keys": keys}
        elif action == "type":
            f = focused_element()
            if f["secret"]:
                raise NotApplied("nothing was done: the focused field is a password field; the user types it")
            for ch in str(text)[:MAX_TYPE]:
                code = ord(ch)
                if ch == "\n":
                    _send([_key(0x0D), _key(0x0D, up=True)])
                    continue
                for unit in ([code] if code < 0x10000 else
                             [0xD800 + ((code - 0x10000) >> 10), 0xDC00 + ((code - 0x10000) & 0x3FF)]):
                    _send([_key(0, scan=unit, unicode=True), _key(0, scan=unit, unicode=True, up=True)])
            detail = {"typed_chars": min(len(text), MAX_TYPE)}
        else:
            raise NotApplied(f"nothing was done: unknown action {action!r}; one of {', '.join(ACTIONS)}")
    finally:
        _TARGET.clear()
        u.SetCursorPos(saved.x, saved.y)
    deadline = time.monotonic() + 2.0
    after = _look(hwnd)
    while after == before and time.monotonic() < deadline:
        time.sleep(0.2)
        after = _look(hwnd)
    return {"action": action, "window": screen.window_title(hwnd) or title, "changed": after != before,
            "title_changed": screen.window_title(hwnd) != title} | detail


def verify(res: dict[str, Any]) -> str:
    if res["action"] == "close":
        if res["closed"]:
            return f"window {res['window']!r} closed"
        if res.get("still_open_prompt"):
            raise RuntimeError(f"the app did not close yet; it shows {res['still_open_prompt']!r} (likely asking "
                               "about unsaved work): ui_elements on it and tell the user what it asks")
        raise RuntimeError("the window is still open; the app ignored the close request")
    if not res["changed"]:
        raise RuntimeError("no visible change in the window after the input; observe_screen to see why")
    return f"{res['action']} in {res['window']!r}: the window changed" + (
        " (its title changed)" if res.get("title_changed") else "")
