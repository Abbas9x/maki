"""Native Windows test app for evals and desktop tests (evals/winapp/MakiFixture.cs, Windows Forms).

Built with the .NET Framework C# compiler that ships with Windows (no install), cached by source hash. Each start
gets a seed: labels, values, row order and window position vary. The app writes {"facts", "state"} JSON, so checks
read what the app really did. Only the process this helper started is ever closed.
"""

from __future__ import annotations

import contextlib
import ctypes
import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

SRC = Path(__file__).resolve().parent / "winapp" / "MakiFixture.cs"
CSC = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "Microsoft.NET" / "Framework64" / "v4.0.30319" / "csc.exe"
EXE_NAME = "makifixture.exe"


def build(bin_dir: Path) -> Path:
    digest = hashlib.sha256(SRC.read_bytes()).hexdigest()[:16]
    exe, stamp = bin_dir / EXE_NAME, bin_dir / (EXE_NAME + ".sha")
    if exe.is_file() and stamp.is_file() and stamp.read_text(encoding="utf-8") == digest:
        return exe
    bin_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run([str(CSC), "-nologo", "-target:winexe", f"-out:{exe}", "-r:System.Windows.Forms.dll",  # noqa: S603 — built-in csc, fixed args
                    "-r:System.Drawing.dll", str(SRC)], check=True, capture_output=True, timeout=120)
    stamp.write_text(digest, encoding="utf-8")
    return exe


def _windows_of(pid: int) -> list[int]:
    found: list[int] = []
    user32 = ctypes.windll.user32
    proto = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def cb(hwnd: int, _l: int) -> bool:
        owner = ctypes.c_ulong()
        user32.GetWindowThreadProcessId(ctypes.c_void_p(hwnd), ctypes.byref(owner))
        if owner.value == pid and user32.IsWindowVisible(ctypes.c_void_p(hwnd)):
            found.append(int(hwnd))
        return True

    user32.EnumWindows(proto(cb), 0)
    return found


class WinApp:
    def __init__(self, bin_dir: Path, state_dir: Path, variant: str, seed: int) -> None:
        exe = build(bin_dir)
        state_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = state_dir / f"winapp-{variant}-{seed}-{os.getpid()}.json"
        self.state_path.unlink(missing_ok=True)
        self.proc = subprocess.Popen([str(exe), str(self.state_path), variant, str(seed)])  # noqa: S603 — our build
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and not (self.state_path.is_file() and _windows_of(self.proc.pid)):
            time.sleep(0.1)
        wins = _windows_of(self.proc.pid)
        if not wins:
            self.close()
            raise RuntimeError("fixture window did not appear")
        self.hwnd = wins[0]
        self.facts: dict[str, str] = self.read()["facts"]

    @property
    def pid(self) -> int:
        return self.proc.pid

    def read(self) -> dict[str, Any]:
        for _ in range(20):
            with contextlib.suppress(OSError, ValueError):
                return json.loads(self.state_path.read_text(encoding="utf-8"))
            time.sleep(0.05)
        return {"facts": {}, "state": {}}

    @property
    def state(self) -> dict[str, str]:
        return self.read()["state"]

    def close(self) -> None:
        """WM_CLOSE to this process's own windows first, then terminate only this process."""
        if self.proc.poll() is None:
            for h in _windows_of(self.proc.pid):
                ctypes.windll.user32.PostMessageW(ctypes.c_void_p(h), 0x0010, 0, 0)
            try:
                self.proc.wait(3)
            except subprocess.TimeoutExpired:  # a modal dialog is open: terminate our own child
                self.proc.terminate()
                self.proc.wait(5)


class SeatApp:
    """`maki_e2e.py --seat`: the same fixture, but MAKI starts it on its background desktop (launch_app with
    [seat].prefer), so nothing appears on the user's screen. The scenario's facts (seeded, deterministic) come from a
    throwaway start on the harness's own hidden desktop; checks read the state file the real (seat) instance writes."""

    def __init__(self, bin_dir: Path, state_dir: Path, variant: str, seed: int) -> None:
        from maki.tools.seat import Seat
        exe = build(bin_dir)
        state_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = state_dir / f"winapp-{variant}-{seed}-{os.getpid()}.json"
        self.state_path.unlink(missing_ok=True)
        self.argv = [str(exe), str(self.state_path), variant, str(seed)]
        probe = Seat()
        try:
            probe.call("launch", exe=self.argv[0], args=self.argv[1:])
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and not self.state_path.is_file():
                time.sleep(0.1)
            self.facts: dict[str, str] = self.read()["facts"]
        finally:
            probe.close()
        self.state_path.unlink(missing_ok=True)
        if not self.facts:
            raise RuntimeError("fixture facts could not be read on a hidden desktop")
        self.key = (self.facts.get("app") or self.facts.get("title") or variant).lower()

    read = WinApp.read

    @property
    def state(self) -> dict[str, str]:
        return self.read()["state"]

    def close(self) -> None:
        """End the instance Maki started for this scenario: exactly our exe with exactly this state file."""
        import psutil
        for p in psutil.process_iter(["exe", "cmdline"]):
            with contextlib.suppress(psutil.Error):
                cmd = p.info["cmdline"] or []
                if len(cmd) > 1 and cmd[1] == str(self.state_path) and \
                        Path(p.info["exe"] or "").name.lower() == EXE_NAME:
                    p.terminate()
