"""Typed, read-only Windows capabilities. Each returns plain data plus the evidence used to verify it.

No shell strings anywhere: subprocesses use list arguments with timeouts.
"""

from __future__ import annotations

import ctypes
import fnmatch
import os
import re
import shutil
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any

import psutil

MAX_READ_BYTES = 200_000
MAX_LIST = 500


def system_status() -> dict[str, Any]:
    vm = psutil.virtual_memory()
    out: dict[str, Any] = {
        "cpu_percent": psutil.cpu_percent(interval=0.3),
        "cpu_logical": psutil.cpu_count(),
        "ram_total_gb": round(vm.total / 2**30, 1),
        "ram_available_gb": round(vm.available / 2**30, 1),
        "ram_percent": vm.percent,
        "disks": [],
        "gpu": None,
    }
    for part in psutil.disk_partitions(all=False):
        try:
            u = psutil.disk_usage(part.mountpoint)
        except OSError:
            continue
        out["disks"].append({"mount": part.mountpoint, "total_gb": round(u.total / 2**30),
                             "free_gb": round(u.free / 2**30)})
    out["gpu"] = gpu_status()
    return out


def gpu_status() -> dict[str, Any] | None:
    exe = shutil.which("nvidia-smi")
    if not exe:
        return None
    q = "name,memory.total,memory.used,utilization.gpu,temperature.gpu,memory.reserved"
    try:
        r = subprocess.run([exe, f"--query-gpu={q}", "--format=csv,noheader,nounits"],  # noqa: S603 — fixed exe/args
                           capture_output=True, text=True, timeout=5, check=True)
    except (subprocess.SubprocessError, OSError):
        return None
    lines = r.stdout.strip().splitlines()
    if not lines:
        return None
    parts = [x.strip() for x in lines[0].split(",")]

    def num(s: str) -> int | None:  # nvidia-smi reports "[N/A]" for unsupported fields
        try:
            return int(float(s))
        except ValueError:
            return None

    name, total, used, util, temp, reserved = (parts + [""] * 6)[:6]
    return {"name": name, "vram_total_mb": num(total), "vram_used_mb": num(used),
            "utilization_percent": num(util), "temperature_c": num(temp), "vram_reserved_mb": num(reserved)}


def list_directory(path: Path, limit: int = 200) -> dict[str, Any]:
    if not path.is_dir():
        raise FileNotFoundError(f"not a directory: {path}")
    entries = []
    with os.scandir(path) as it:
        for e in it:
            if len(entries) >= min(limit, MAX_LIST):
                break
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                continue
            kind = "dir" if e.is_dir(follow_symlinks=False) else "file"
            mtime = time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime))
            entries.append({"name": e.name, "type": kind, "size": st.st_size, "modified": mtime})
    entries.sort(key=lambda x: (x["type"] != "dir", x["name"].lower()))
    return {"path": str(path), "count": len(entries), "entries": entries}


def read_text_file(path: Path, max_bytes: int = 50_000) -> dict[str, Any]:
    if not path.is_file():
        raise FileNotFoundError(f"not a file: {path}")
    n = min(max_bytes, MAX_READ_BYTES)
    with path.open("rb") as f:
        data = f.read(n + 1)
    if b"\x00" in data[:4096]:
        raise ValueError("file looks binary; refusing to read as text")
    truncated = len(data) > n
    return {"path": str(path), "size": path.stat().st_size, "truncated": truncated,
            "text": data[:n].decode("utf-8", errors="replace")}


def find_files(root: Path, pattern: str, limit: int = 100, max_depth: int = 6) -> dict[str, Any]:
    if not root.is_dir():
        raise FileNotFoundError(f"not a directory: {root}")
    hits: list[dict[str, Any]] = []
    base_depth = len(root.parts)
    for dirpath, dirnames, filenames in os.walk(root):
        d = Path(dirpath)
        if len(d.parts) - base_depth >= max_depth:
            dirnames.clear()
        dirnames[:] = [x for x in dirnames if not x.startswith(".") and x not in {"node_modules", "__pycache__"}]
        for fn in filenames:
            if fnmatch.fnmatch(fn.lower(), pattern.lower()):
                p = d / fn
                try:
                    st = p.stat()
                except OSError:
                    continue
                hits.append({"path": str(p), "size": st.st_size, "modified": st.st_mtime})
                if len(hits) >= min(limit, MAX_LIST):
                    return {"root": str(root), "pattern": pattern, "count": len(hits), "truncated": True, "files": hits}
    hits.sort(key=lambda h: h["modified"], reverse=True)
    for h in hits:
        h["modified"] = time.strftime("%Y-%m-%d %H:%M", time.localtime(h["modified"]))
    return {"root": str(root), "pattern": pattern, "count": len(hits), "truncated": False, "files": hits}


def list_processes(name_contains: str | None = None, limit: int = 50) -> dict[str, Any]:
    procs = []
    for p in psutil.process_iter(["pid", "name", "memory_info", "cpu_percent"]):
        info = p.info
        name = info.get("name") or ""
        if name_contains and name_contains.lower() not in name.lower():
            continue
        mem = info.get("memory_info")
        procs.append({"pid": info["pid"], "name": name, "rss_mb": round(mem.rss / 2**20) if mem else None})
    procs.sort(key=lambda x: x["rss_mb"] or 0, reverse=True)
    return {"count": len(procs), "processes": procs[: min(limit, MAX_LIST)]}


# ------------------------------------------------------------------ windows
def list_windows(include_untitled: bool = False) -> dict[str, Any]:
    """Visible top-level windows via Win32 EnumWindows (read-only). Untitled ones (menus, popups) on request."""
    if sys.platform != "win32":
        return {"windows": [], "foreground": None}
    user32 = ctypes.windll.user32
    wins: list[dict[str, Any]] = []
    fg = user32.GetForegroundWindow()

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def cb(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        n = user32.GetWindowTextLengthW(hwnd)
        if n == 0 and not include_untitled:
            return True
        buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(hwnd, buf, n + 1)
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        try:
            pname = psutil.Process(pid.value).name()
        except psutil.Error:
            pname = None
        wins.append({"hwnd": int(hwnd), "title": buf.value, "pid": pid.value, "process": pname,
                     "minimized": bool(user32.IsIconic(hwnd)), "foreground": hwnd == fg})
        return True

    user32.EnumWindows(cb, 0)
    foreground = next((w for w in wins if w["foreground"]), None)
    return {"count": len(wins), "foreground": foreground, "windows": wins[:MAX_LIST]}


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) >= 3}


def open_windows_matching(name: str, windows: list[dict[str, Any]] | None = None,
                          limit: int = 5) -> list[dict[str, Any]]:
    """Open windows whose title names the same thing as `name` (every word of one appears in the other).

    A user who says "in Notebook Lite" or "in Device settings" usually means a window that is already open, not an
    app to find in the Start Menu; app tools report these so the model acts on the open window instead of launching
    another copy (or a different app). Observation only: nothing is launched, focused or refused here."""
    q = _words(name)
    if not q:
        return []
    wins = windows if windows is not None else list_windows()["windows"]
    hits = []
    for w in wins:
        t = _words(w.get("title") or "")
        if t and (q <= t or t <= q):
            hits.append({k: w.get(k) for k in ("hwnd", "title", "process")})
    return hits[:limit]
