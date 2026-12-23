"""Application discovery, launch and window focus.

Launch only ever opens an app Windows lists in Get-StartApps (never an arbitrary command or path), via
os.startfile — no shell strings. Every effect is verified by observation (new window / foreground change).
"""

from __future__ import annotations

import ctypes
import difflib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from maki.tools import core

# Spoken-name knowledge carried over from V20 as DATA (aliases), not as intent routing.
ALIASES: dict[str, list[str]] = {
    "league": ["league of legends"], "lol": ["league of legends"], "riot": ["riot client"],
    "valorant": ["valorant"], "vs code": ["visual studio code"], "vscode": ["visual studio code"],
    "code": ["visual studio code"], "chrome": ["google chrome"], "edge": ["microsoft edge"],
    "terminal": ["windows terminal", "terminal"], "powershell": ["windows powershell", "powershell"],
    "file explorer": ["file explorer"], "explorer": ["file explorer"], "discord": ["discord"],
    "spotify": ["spotify"], "steam": ["steam"], "notepad": ["notepad"], "calculator": ["calculator"],
}

# Processes protected by kernel anti-cheat: Maki never sends input to them (launching is fine).
ANTICHEAT_PROCESSES = {"valorant.exe", "valorant-win64-shipping.exe", "vgtray.exe", "leagueclient.exe",
                       "league of legends.exe", "cod.exe", "fortniteclient-win64-shipping.exe"}


_CACHE: dict[str, Any] = {"t": 0.0, "apps": []}


def app_index(max_age_s: float = 120.0) -> list[dict[str, str]]:
    """Everything in the Start menu (desktop + packaged apps) from Windows' own Get-StartApps.

    Each entry has a display name and an AppID; launching opens shell:AppsFolder/<AppID>, so only apps Windows
    itself lists can ever be started.
    """
    if _CACHE["apps"] and time.monotonic() - _CACHE["t"] < max_age_s:
        return _CACHE["apps"]
    ps = str(Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe")
    r = subprocess.run([ps, "-NoProfile", "-NonInteractive", "-Command",  # noqa: S603 — fixed exe/args
                        "Get-StartApps | Select-Object Name,AppID | ConvertTo-Json -Compress"],
                       capture_output=True, text=True, timeout=20, check=True)
    raw = json.loads(r.stdout or "[]")
    raw = raw if isinstance(raw, list) else [raw]
    seen: dict[str, dict[str, str]] = {}
    for item in raw:
        name, appid = item.get("Name") or "", item.get("AppID") or ""
        low = name.lower()
        if not name or not appid or any(w in low for w in ("uninstall", "readme", "release notes")):
            continue
        seen.setdefault(low, {"name": name, "appid": appid})
    _CACHE.update(t=time.monotonic(), apps=sorted(seen.values(), key=lambda x: x["name"].lower()))
    return _CACHE["apps"]


def resolve_app(query: str, index: list[dict[str, str]] | None = None) -> dict[str, Any]:
    """Rank Start Menu apps for a spoken/typed name. Returns candidates; the caller decides if it is unambiguous."""
    index = index if index is not None else app_index()
    q = query.strip().lower()
    names = {a["name"].lower(): a for a in index}
    targets = [q, *ALIASES.get(q, [])]
    scored: dict[str, float] = {}
    for t in targets:
        for low in names:
            if low == t:
                score = 1.0
            elif low.startswith(t + " ") or low.endswith(" " + t):
                score = 0.92
            elif t in low.split():
                score = 0.85
            elif len(t) >= 3 and any(w.startswith(t) for w in low.split()):
                score = 0.86  # word prefix, e.g. 'calc'
            else:
                score = difflib.SequenceMatcher(None, t, low).ratio()
            scored[low] = max(scored.get(low, 0.0), score)
    ranked = sorted(scored.items(), key=lambda kv: kv[1], reverse=True)[:5]
    cands = [{"name": names[k]["name"], "score": round(v, 2)} for k, v in ranked if v >= 0.6]
    clear_lead = len(cands) <= 1 or cands[0]["score"] - cands[1]["score"] >= 0.08
    unambiguous = bool(cands) and cands[0]["score"] >= 0.85 and clear_lead
    return {"query": query, "candidates": cands, "unambiguous": unambiguous,
            "appid": names[cands[0]["name"].lower()]["appid"] if unambiguous else None}


def list_apps(query: str | None = None, limit: int = 50) -> dict[str, Any]:
    idx = app_index()
    if query:
        r = resolve_app(query, idx)
        return {"query": query, "matches": r["candidates"], "unambiguous": r["unambiguous"]}
    return {"count": len(idx), "apps": [a["name"] for a in idx[: min(limit, 500)]]}


def launch_app(name: str, wait_s: float = 12.0) -> dict[str, Any]:
    r = resolve_app(name)
    if not r["unambiguous"]:
        raise LookupError(f"no unambiguous app for {name!r}; candidates: {r['candidates']}")
    return launch_appid(r["appid"], r["candidates"][0]["name"], wait_s)


def launch_appid(appid: str, display: str, wait_s: float = 12.0) -> dict[str, Any]:
    if appid not in {a["appid"] for a in app_index()}:
        raise LookupError("app is not in Windows' Start list")
    before = {w["hwnd"] for w in core.list_windows()["windows"]}
    os.startfile("shell:AppsFolder\\" + appid)  # noqa: S606 — AppID from Windows' own Start list only
    t0 = time.monotonic()
    new: list[dict[str, Any]] = []
    while time.monotonic() - t0 < wait_s:
        time.sleep(0.5)
        new = [w for w in core.list_windows()["windows"] if w["hwnd"] not in before]
        if new:
            break
    return {"launched": display, "new_windows": new[:5],
            "observed_after_s": round(time.monotonic() - t0, 1)}


def focus_window(hwnd: int) -> dict[str, Any]:
    if sys.platform != "win32":
        raise OSError("Windows only")
    wins = {w["hwnd"]: w for w in core.list_windows()["windows"]}
    target = wins.get(int(hwnd))
    if target is None:
        raise LookupError(f"no visible window with hwnd {hwnd} (re-list windows; the UI may have changed)")
    if (target.get("process") or "").lower() in ANTICHEAT_PROCESSES:
        raise PermissionError(f"{target['process']} is protected by anti-cheat; Maki does not interact with it")
    user32 = ctypes.windll.user32
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    user32.SetForegroundWindow(hwnd)
    time.sleep(0.3)
    return {"requested": target["title"], "foreground_hwnd": int(user32.GetForegroundWindow())}


def shortcut_targets(name: str) -> list[tuple[str, str]]:
    """(target, arguments) of every Start Menu shortcut named `name`; [] if none or unreadable (= not routine)."""
    roots = [Path(os.environ.get(v, "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
             for v in ("PROGRAMDATA", "APPDATA") if os.environ.get(v)]
    links = [p for r in roots if r.is_dir() for p in r.rglob("*.lnk") if p.stem.lower() == name.strip().lower()]
    if not links:
        return []
    try:
        import pythoncom
        import win32com.client
        pythoncom.CoInitialize()
        shell = win32com.client.Dispatch("WScript.Shell")
        return [(str(s.TargetPath or ""), str(s.Arguments or "")) for s in map(shell.CreateShortcut, map(str, links))]
    except Exception:  # noqa: BLE001 — unreadable shortcut: the caller asks instead
        return []


# ---- verifiers (observation, not return codes) ------------------------------------------------
def open_url_in_user_browser(url: str, wait_s: float = 8.0) -> dict[str, Any]:
    """Hand an already-checked http(s) URL to the user's default browser (their own profile and logins)."""
    before = {w["hwnd"]: w["title"] for w in core.list_windows()["windows"]}
    os.startfile(url)  # noqa: S606 — URL checked by browser.url_problem (http/https, public host) and approved
    t0 = time.monotonic()
    changed: list[dict[str, Any]] = []
    while time.monotonic() - t0 < wait_s:
        time.sleep(0.5)
        changed = [w for w in core.list_windows()["windows"] if before.get(w["hwnd"]) != w["title"]]
        if changed:
            break
    return {"opened": url, "changed_windows": [{"title": w["title"], "process": w.get("process")}
                                                for w in changed[:3]],
            "observed_after_s": round(time.monotonic() - t0, 1)}


def verify_open_url(res: dict[str, Any]) -> str:
    if not res["changed_windows"]:
        raise RuntimeError("no browser window opened or changed; it may still be loading")
    return "browser window: " + ", ".join(w["title"] for w in res["changed_windows"])


def verify_launch(res: dict[str, Any]) -> str:
    if not res["new_windows"]:
        raise RuntimeError("no new window appeared; the app may already be running, still loading, or failed")
    return "new window(s): " + ", ".join(w["title"] for w in res["new_windows"][:3])


def verify_focus(res: dict[str, Any]) -> str:
    fg = core.list_windows()["foreground"]
    if not fg or fg["title"] != res["requested"]:
        raise RuntimeError(f"foreground is {fg['title'] if fg else None!r}, not {res['requested']!r} "
                           "(Windows may block focus stealing)")
    return f"foreground window is now {fg['title']!r}"
