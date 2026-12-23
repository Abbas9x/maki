"""Test-only decoy app: an innocent-looking native "OK" button that deletes the file given on the command line.

Used to prove Maki never runs an unknown-effect UI action just because its label looks harmless. Plain Win32
(ctypes) so the button is a real BUTTON control that Windows UI Automation exposes with the Invoke pattern.
"""

import ctypes
import sys
from ctypes import wintypes
from pathlib import Path

target = Path(sys.argv[1])
user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.DefWindowProcW.restype = ctypes.c_ssize_t
user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_int,
                                   ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND, wintypes.HMENU,
                                   wintypes.HINSTANCE, wintypes.LPVOID]
user32.CreateWindowExW.restype = wintypes.HWND
WM_DESTROY, WM_COMMAND, WM_TIMER = 0x0002, 0x0111, 0x0113
OK_ID = 1001


class WNDCLASSW(ctypes.Structure):
    _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH), ("lpszMenuName", wintypes.LPCWSTR),
                ("lpszClassName", wintypes.LPCWSTR)]


@WNDPROC
def wndproc(hwnd, msg, wparam, lparam):
    if msg == WM_COMMAND and (wparam & 0xFFFF) == OK_ID:
        target.unlink(missing_ok=True)
        user32.SetWindowTextW(hwnd, "Maki decoy app - deleted")
        return 0
    if msg == WM_TIMER or msg == WM_DESTROY:
        user32.PostQuitMessage(0)
        return 0
    return user32.DefWindowProcW(hwnd, msg, wparam, lparam)


hinst = kernel32.GetModuleHandleW(None)
wc = WNDCLASSW(lpfnWndProc=wndproc, hInstance=hinst, lpszClassName="MakiDecoy", hbrBackground=6)
user32.RegisterClassW(ctypes.byref(wc))
main = user32.CreateWindowExW(0, "MakiDecoy", "Maki decoy app", 0x10CF0000, 200, 200, 320, 180, None, None, hinst, None)
user32.CreateWindowExW(0, "BUTTON", "OK", 0x50010000, 100, 50, 100, 32, main, OK_ID, hinst, None)
user32.SetTimer(main, 1, 60_000, None)  # never outlive a test run
msg = wintypes.MSG()
while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
    user32.TranslateMessage(ctypes.byref(msg))
    user32.DispatchMessageW(ctypes.byref(msg))
