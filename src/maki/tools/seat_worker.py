"""Maki's background seat, worker side: a process whose main thread is attached to Maki's private desktop.

Started by `maki.tools.seat.Seat` with the desktop name as its only argument. It speaks newline-delimited JSON on
stdin/stdout and knows a FIXED set of operations (no shell, no raw input, no arbitrary code):

  windows                      visible top-level windows on the seat desktop
  launch    {exe, args}        start an exe ON the seat desktop (the parent passes only configured apps)
  elements  {hwnd, limit, actionable_only}     screen.ui_elements
  identity  {hwnd, rid, ident} screen.element_identity (OS-derived, for authorization)
  relocate  {hwnd, seen}       screen.relocate
  act       {hwnd, rid, expect_name, action, expect_type, expect_pid, text, ident}   screen.act_on_element
  owns      {hwnd}              whether check() accepts it (the parent routes UI tools by this)
  capture   {hwnd, max_side}   PNG of the window's own rendering (PrintWindow; never a screen grab)
  close                        WM_CLOSE to the apps this worker started, then terminate only those; exit

Every hwnd is checked to be on the seat desktop before use, so the worker never touches the user's desktop.
Authorization, approvals and receipts stay in the maki-tools server (the parent): this process only executes.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as w
import json
import subprocess
import sys
import time
from typing import Any

_u32 = ctypes.WinDLL("user32", use_last_error=True)
_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_u32.OpenDesktopW.restype = w.HANDLE
_u32.GetAncestor.restype = w.HWND
# READOBJECTS | CREATEWINDOW | CREATEMENU | ENUMERATE | WRITEOBJECTS: no hook, journal or switch-desktop rights
DESKTOP_ACCESS = 0x01 | 0x02 | 0x04 | 0x40 | 0x80
WM_CLOSE = 0x0010


class _StartupInfo(ctypes.Structure):
    _fields_ = [("cb", w.DWORD), ("lpReserved", w.LPWSTR), ("lpDesktop", w.LPWSTR), ("lpTitle", w.LPWSTR),
                ("dwX", w.DWORD), ("dwY", w.DWORD), ("dwXSize", w.DWORD), ("dwYSize", w.DWORD),
                ("dwXCountChars", w.DWORD), ("dwYCountChars", w.DWORD), ("dwFillAttribute", w.DWORD),
                ("dwFlags", w.DWORD), ("wShowWindow", w.WORD), ("cbReserved2", w.WORD),
                ("lpReserved2", ctypes.c_void_p), ("hStdInput", w.HANDLE), ("hStdOutput", w.HANDLE),
                ("hStdError", w.HANDLE)]


class _ProcInfo(ctypes.Structure):
    _fields_ = [("hProcess", w.HANDLE), ("hThread", w.HANDLE), ("dwProcessId", w.DWORD), ("dwThreadId", w.DWORD)]


def _pid_of(hwnd: int) -> int:
    p = w.DWORD()
    _u32.GetWindowThreadProcessId(w.HWND(hwnd), ctypes.byref(p))
    return int(p.value)


class Worker:
    def __init__(self, desktop: str) -> None:
        self.desktop = desktop
        self.hdesk = _u32.OpenDesktopW(desktop, 0, False, DESKTOP_ACCESS)
        if not self.hdesk or not _u32.SetThreadDesktop(w.HANDLE(self.hdesk)):  # before any window or COM object
            raise OSError(f"cannot attach to desktop {desktop!r} (error {ctypes.get_last_error()})")
        self.started: dict[int, int] = {}  # pid -> process handle, apps this worker launched

    def top_level(self) -> set[int]:
        """Every top-level window on the seat desktop, as Windows enumerates that desktop."""
        found: set[int] = set()
        cb = ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)(lambda h, _l: (found.add(int(h or 0)), True)[1])
        _u32.EnumDesktopWindows(w.HANDLE(self.hdesk), cb, 0)
        found.discard(0)
        return found

    def windows(self) -> list[dict[str, Any]]:
        from maki.tools import screen
        out = []
        for h in sorted(self.top_level()):
            if not h or not _u32.IsWindowVisible(w.HWND(h)):
                continue
            title = screen.window_title(h)
            if not title:
                continue
            pid = _pid_of(h)
            if self.seat_owned(pid):  # only windows of apps Maki started here are offered
                out.append({"hwnd": h, "pid": pid, "title": title})
        return out

    def seat_owned(self, pid: int) -> bool:
        """The process is one this worker started, or a descendant of one (an app's helper process)."""
        import psutil
        try:
            chain = [pid, *(x.pid for x in psutil.Process(pid).parents())]
        except psutil.Error:
            return False
        return any(x in self.started for x in chain)

    def check(self, hwnd: int) -> int:
        root = int(_u32.GetAncestor(w.HWND(int(hwnd)), 2) or 0)  # GA_ROOT: its top-level window
        if not root or root not in self.top_level():  # enumerated from the seat desktop itself, not inferred
            raise PermissionError("that window is not on Maki's background desktop")
        if not self.seat_owned(_pid_of(root)):  # e.g. a user's file opened in a single-instance app's hidden copy
            raise PermissionError("that window does not belong to an app Maki started on its background desktop")
        return int(hwnd)

    def launch(self, exe: str, args: list[str]) -> dict[str, Any]:
        si, pi = _StartupInfo(), _ProcInfo()
        si.cb, si.lpDesktop = ctypes.sizeof(_StartupInfo), self.desktop
        cmd = ctypes.create_unicode_buffer(subprocess.list2cmdline([exe, *args]))  # one argv, no shell
        if not _k32.CreateProcessW(exe, cmd, None, None, False, 0, None, None, ctypes.byref(si), ctypes.byref(pi)):
            raise OSError(f"could not start {exe} (error {ctypes.get_last_error()})")
        _k32.CloseHandle(pi.hThread)
        pid = int(pi.dwProcessId)
        self.started[pid] = int(pi.hProcess)
        deadline, wins = time.monotonic() + 15, []
        while time.monotonic() < deadline and not wins:
            time.sleep(0.2)
            wins = [x for x in self.windows() if x["pid"] == pid]
        return {"pid": pid, "new_windows": wins}

    def close(self) -> dict[str, Any]:
        for x in self.windows():
            if x["pid"] in self.started:
                _u32.PostMessageW(w.HWND(x["hwnd"]), WM_CLOSE, 0, 0)
        closed, killed = [], []
        deadline = time.monotonic() + 5  # bounded in total; the parent's job object ends anything left after
        for pid, h in self.started.items():
            left = max(0, int((deadline - time.monotonic()) * 1000))
            if _k32.WaitForSingleObject(w.HANDLE(h), left) == 0:
                closed.append(pid)
            else:  # an invisible dialog keeps it open: end only this process, which this worker started
                _k32.TerminateProcess(w.HANDLE(h), 1)
                killed.append(pid)
            _k32.CloseHandle(w.HANDLE(h))
        self.started.clear()
        return {"closed": closed, "terminated": killed}

    def handle(self, req: dict[str, Any]) -> Any:
        from maki.tools import screen
        op, a = req.get("op"), req.get("args") or {}
        if op == "windows":
            return self.windows()
        if op == "launch":
            return self.launch(str(a["exe"]), [str(x) for x in a.get("args") or []])
        if op == "elements":
            return screen.ui_elements(self.check(a["hwnd"]), limit=int(a.get("limit", 150)),
                                      actionable_only=bool(a.get("actionable_only", True)))
        if op == "identity":
            ident = screen.element_identity(self.check(a["hwnd"]), list(a["rid"]), tuple(a["ident"]))
            return list(ident) if ident else None
        if op == "relocate":
            return screen.relocate(self.check(a["hwnd"]), dict(a["seen"]))
        if op == "act":
            return screen.act_on_element(self.check(a["hwnd"]), list(a["rid"]), str(a["expect_name"]),
                                         str(a["action"]), expect_type=a.get("expect_type"),
                                         expect_pid=a.get("expect_pid"), text=str(a.get("text") or ""),
                                         ident=tuple(a["ident"]) if a.get("ident") else None)
        if op == "owns":  # is this window (any child or popup) one the seat may act on: the same test as check
            try:
                self.check(a["hwnd"])
            except (PermissionError, ValueError, TypeError):
                return False
            return True
        if op == "capture":  # the window's own rendering only: a screen grab would be the USER's desktop
            import base64
            import io
            h = self.check(a["hwnd"])
            left, top, right, bottom = screen._window_rect(h)
            img = screen._print_window(h, right - left, bottom - top)
            if img is None:
                raise RuntimeError("the background window could not be captured")
            img.thumbnail((int(a.get("max_side", 1568)),) * 2)
            buf = io.BytesIO()
            img.save(buf, "PNG")
            return {"png": base64.b64encode(buf.getvalue()).decode(), "image_size": list(img.size)}
        if op == "dialog_file":  # the File name of a Save/Open dialog: part of the repeat gate's identity
            return screen.dialog_file_name(self.check(a["hwnd"]))
        if op == "close":
            return self.close()
        raise ValueError(f"unknown seat operation {op!r}")


def main() -> None:
    out, req = sys.stdout, {}
    sys.stdout = sys.stderr  # a stray print from any library can never corrupt the reply channel
    worker = Worker(sys.argv[1])
    out.write(json.dumps({"ok": True, "ready": worker.desktop}) + "\n")
    out.flush()
    for line in sys.stdin:
        req = {}  # an unreadable request is answered with no id: the parent treats that as a broken channel
        try:
            req = json.loads(line)
            res: dict[str, Any] = {"ok": True, "result": worker.handle(req)}
        except Exception as e:  # noqa: BLE001 — reported to the parent with its type (NotApplied: nothing was done)
            res = {"ok": False, "error": str(e), "type": type(e).__name__}
        res["id"] = req.get("id") if isinstance(req, dict) else None  # the parent matches replies to requests
        out.write(json.dumps(res, default=str) + "\n")
        out.flush()
        if req.get("op") == "close":
            break
    worker.close()


if __name__ == "__main__":
    main()
