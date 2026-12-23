"""Maki's background seat: a private, hidden Win32 desktop in the user's own session.

Apps Maki starts here have their own windows, focus and z-order, invisible to the user, so Maki can work in them
while the user keeps using their screen (no focus theft, no pointer movement). It needs NO system change: no
Remote Desktop, no firewall rule, no extra account (CreateDesktop is an ordinary per-session object, like
Sysinternals Desktops). It is desktop isolation, NOT a security boundary: the apps run as the user, with the user's
files and network (same as `launch_app`).

Limits (measured 5 Dec): only classic Win32 exes start here (packaged/UWP apps activate on
the user's desktop), and only apps listed in [seat].apps (trusted config) can be launched, with their configured
arguments. The worker (`seat_worker.py`) only executes a fixed set of operations; every action is authorized in the
maki-tools server (`classify_ui`, approvals, receipts) exactly like `act_on_element`.
"""

from __future__ import annotations

import contextlib
import ctypes
import ctypes.wintypes as w
import json
import os
import queue
import secrets
import subprocess
import sys
import threading
from typing import Any

from maki.effects import NotApplied

CALL_TIMEOUT_S = 60.0
_DESKTOP_RIGHTS = 0x01 | 0x02 | 0x04 | 0x40 | 0x80  # as the worker: no hook, journal or switch rights


class SeatError(RuntimeError):
    pass


class Seat:
    """One hidden desktop plus its worker process. Thread-safe; started on first use."""

    def __init__(self) -> None:
        self.name = ""
        self._hdesk = 0
        self._job = 0
        self._proc: subprocess.Popen[str] | None = None
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._lock = threading.Lock()
        self._seq = 0

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _start(self) -> None:
        self._abort()  # whatever was left of an earlier worker, desktop or job
        try:
            self._open()
        except BaseException:
            self._abort()
            raise

    def _open(self) -> None:
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        u32.CreateDesktopW.restype = w.HANDLE
        k32.CreateJobObjectW.restype = w.HANDLE
        k32.OpenProcess.restype = w.HANDLE
        name = f"Maki-Seat-{os.getpid()}-{secrets.token_hex(4)}"
        # default security: the creating user's token DACL (this user, SYSTEM); not inheritable
        h = u32.CreateDesktopW(name, None, None, 0, _DESKTOP_RIGHTS, None)
        if not h:
            raise SeatError(f"could not create the background desktop (error {ctypes.get_last_error()})")
        self.name, self._hdesk = name, int(h)
        # a kill-on-close job holds the worker and everything it starts (apps and THEIR children): closing the
        # seat, or this process dying, can never leave invisible processes behind
        job = k32.CreateJobObjectW(None, None)
        info = (ctypes.c_byte * 144)()  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION (x64)
        ctypes.c_uint32.from_buffer(info, 16).value = 0x2000  # LimitFlags: JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not job or not k32.SetInformationJobObject(w.HANDLE(job), 9, info, ctypes.sizeof(info)):
            raise SeatError(f"could not create the seat's job object (error {ctypes.get_last_error()})")
        self._job = int(job)
        self._lines = queue.Queue()  # never a line of an earlier worker
        self._proc = subprocess.Popen(  # noqa: S603 — this interpreter, a fixed module, the desktop name
            [sys.executable, "-P", "-m", "maki.tools.seat_worker", name], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
            creationflags=subprocess.CREATE_NO_WINDOW)
        hp = k32.OpenProcess(0x0101, False, self._proc.pid)  # PROCESS_SET_QUOTA | PROCESS_TERMINATE
        ok = bool(hp) and bool(k32.AssignProcessToJobObject(w.HANDLE(self._job), w.HANDLE(hp)))
        if hp:
            k32.CloseHandle(w.HANDLE(hp))
        if not ok:
            raise SeatError("could not put the seat worker in its job object")
        out, lines = self._proc.stdout, self._lines
        if out is None:
            raise SeatError("background desktop worker has no output pipe")

        def pump() -> None:
            for line in out:
                lines.put(line)
            lines.put(None)
        threading.Thread(target=pump, daemon=True, name="maki-seat-reader").start()
        ready = self._read(30.0)
        if not ready.get("ok"):
            raise SeatError(f"background desktop worker failed to start: {ready.get('error')}")

    def _abort(self) -> None:
        """End the worker and every process in the seat's job, close the desktop. Used on any protocol doubt."""
        k32 = ctypes.WinDLL("kernel32")
        if self._job:
            k32.TerminateJobObject(w.HANDLE(self._job), 1)
            k32.CloseHandle(w.HANDLE(self._job))
            self._job = 0
        if self._proc is not None:
            with contextlib.suppress(Exception):
                self._proc.kill()
                self._proc.wait(5)
            self._proc = None
        if self._hdesk:
            ctypes.WinDLL("user32").CloseDesktop(w.HANDLE(self._hdesk))
            self._hdesk = 0

    def _read(self, timeout: float) -> dict[str, Any]:
        try:
            line = self._lines.get(timeout=timeout)
        except queue.Empty as e:
            raise SeatError("the background desktop worker did not answer in time") from e
        if line is None:
            raise SeatError("the background desktop worker exited")
        try:
            res = json.loads(line)
        except ValueError as e:
            raise SeatError("the background desktop worker sent a malformed reply") from e
        if not isinstance(res, dict):
            raise SeatError("the background desktop worker sent a malformed reply")
        return res

    def _exchange(self, proc: subprocess.Popen[str], req: dict[str, Any], timeout: float) -> dict[str, Any]:
        if proc.stdin is None:
            raise SeatError("background desktop worker has no input pipe")
        proc.stdin.write(json.dumps(req) + "\n")
        proc.stdin.flush()
        res = self._read(timeout)
        if res.get("id") != req["id"]:  # a late reply to an earlier call must never answer this one
            raise SeatError("the background desktop worker answered out of order")
        return res

    def call(self, op: str, timeout: float = CALL_TIMEOUT_S, **args: Any) -> Any:
        with self._lock:
            if not self.running:
                self._start()
            proc = self._proc
            if proc is None or proc.stdin is None:
                raise SeatError("background desktop worker is not running")
            self._seq += 1
            try:
                res = self._exchange(proc, {"id": self._seq, "op": op, "args": args}, timeout)
            except (SeatError, OSError) as e:
                # timed out, out of order or broken: the worker's state is unknown, so it and its apps end here
                # (the receipt shows the failure; an action whose outcome is unknown is never reported as done)
                self._abort()
                raise SeatError(f"{e}; the background desktop was closed") from e
        if res.get("ok"):
            return res.get("result")
        if res.get("type") == "NotApplied":  # refused before acting: nothing was done (receipt: disproved)
            raise NotApplied(str(res.get("error")))
        if res.get("type") == "PermissionError":
            raise PermissionError(str(res.get("error")))
        raise SeatError(str(res.get("error")))

    def close(self) -> dict[str, Any]:
        """Close the apps the seat started (WM_CLOSE, then only those processes), the worker and the desktop."""
        out: dict[str, Any] = {}
        with self._lock:
            proc = self._proc
            if proc is not None and proc.poll() is None:
                with contextlib.suppress(Exception):
                    if proc.stdin is not None:  # polite first: WM_CLOSE to the seat's apps
                        self._seq += 1
                        proc.stdin.write(json.dumps({"id": self._seq, "op": "close"}) + "\n")
                        proc.stdin.flush()
                        out = self._read(20.0).get("result") or {}
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.wait(5)
            self._abort()  # then the job: anything still running in the seat (and the worker) ends
        return out
