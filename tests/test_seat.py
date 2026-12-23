"""Maki's hidden background desktop (maki.tools.seat): launch policy, config, and a real run of the native fixture
app on a private desktop. Nothing appears on the user's screen and the foreground window never changes, so the
real-desktop test runs by default on Windows (it needs the built-in C# compiler for the fixture)."""

from __future__ import annotations

import asyncio
import ctypes
import importlib.util
import json
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from maki.authz import Authorizer, DenyApprover, Verdict

ROOT = Path(__file__).resolve().parents[1]


def az() -> Authorizer:
    return Authorizer(DenyApprover(), owned_pids=set)


def test_only_configured_plain_programs_start_on_the_background_desktop(tmp_path: Path) -> None:
    exe = tmp_path / "viewer.exe"
    exe.write_bytes(b"MZ")
    assert az().classify_seat_launch("viewer", None).verdict is Verdict.DENY  # not in [seat].apps
    assert az().classify_seat_launch("viewer", [str(exe)]).verdict is Verdict.CONFIRM  # shown to the user
    for host in (r"C:\Windows\System32\cmd.exe", r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
                 r"C:\Windows\System32\wscript.exe", r"C:\Python\python.exe", r"C:\Tools\setup.exe"):
        d = az().classify_seat_launch("x", [host])
        assert d.verdict is Verdict.DENY and "never run" in d.reason, host  # whatever the config says
    assert az().classify_seat_launch("x", ["viewer.exe"]).verdict is Verdict.DENY  # relative
    assert az().classify_seat_launch("x", [str(tmp_path / "gone.exe")]).verdict is Verdict.DENY
    assert az().classify_seat_launch("x", [str(exe), "a\nb"]).verdict is Verdict.DENY


def test_seat_config_is_off_by_default_and_needs_absolute_exes(tmp_path: Path,
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAKI_CONFIG", str(tmp_path / "maki.toml"))
    from maki.config import load_config
    toml = tmp_path / "maki.toml"
    toml.write_text('[seat]\nenabled = true\n[seat.apps]\nJotter = ["C:/Apps/jotter.exe", "--new"]\n',
                    encoding="utf-8")
    cfg = load_config()
    assert cfg.seat.enabled and cfg.seat.apps == {"jotter": ["C:/Apps/jotter.exe", "--new"]}
    toml.write_text('[seat]\nenabled = true\n[seat.apps]\nbad = "jotter.exe"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="absolute path"):
        load_config()
    toml.write_text("", encoding="utf-8")
    assert load_config().seat.enabled is False


def test_seat_tools_exist_only_when_enabled(maki_cfg: Any) -> None:
    from maki.tools.server import build_server
    names = {t.name for t in asyncio.run(build_server(maki_cfg)[0].list_tools())}
    assert not any(n.startswith("seat_") for n in names)
    maki_cfg.seat.enabled = True
    names = {t.name for t in asyncio.run(build_server(maki_cfg)[0].list_tools())}
    assert {"seat_launch", "seat_windows", "seat_elements", "seat_act", "seat_close"} <= names


# ---- real hidden desktop ------------------------------------------------------------------------------------------
def _winapp() -> Any:
    spec = importlib.util.spec_from_file_location("maki_eval_winapp", ROOT / "evals" / "winapp.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Approve:
    def __init__(self) -> None:
        self.asked: list[Any] = []

    def ask(self, req: Any) -> bool:
        self.asked.append(req)
        return True


_SEATS: dict[int, Any] = {}


def launched_seat(mcp: Any) -> Any:
    return _SEATS[id(mcp)]


def call(mcp: Any, name: str, args: dict[str, Any]) -> dict[str, Any]:
    out = asyncio.run(mcp.call_tool(name, args))
    return json.loads(out.content[0].text)


@pytest.fixture
def seat_env(maki_cfg: Any, tmp_path: Path) -> Iterator[tuple[Any, Approve, Path]]:
    wa = _winapp()
    if sys.platform != "win32" or not wa.CSC.is_file():
        pytest.skip("needs Windows and its built-in C# compiler")
    from maki.tools.server import _seat_tools, build_server
    exe = wa.build(ROOT / ".maki-eval-home" / "bin")
    state = tmp_path / "seat-state.json"
    maki_cfg.effectful_enabled = True
    maki_cfg.seat.apps = {"fixture": [str(exe), str(state), "form", "5"]}
    approver = Approve()
    mcp, ex = build_server(maki_cfg, Authorizer(approver, owned_pids=set))
    seat = _seat_tools(mcp, ex, maki_cfg)
    _SEATS[id(mcp)] = seat
    try:
        yield mcp, approver, state
    finally:
        seat.close()


def test_fixture_app_runs_and_is_operated_on_the_hidden_desktop(seat_env: Any) -> None:
    mcp, approver, state = seat_env
    launched = call(mcp, "seat_launch", {"name": "fixture"})
    assert launched["receipt"]["status"] == "verified", launched
    hwnd = launched["result"]["new_windows"][0]["hwnd"]
    assert "background desktop" in str(approver.asked[0])
    facts = json.loads(state.read_text(encoding="utf-8"))["facts"]

    els = call(mcp, "seat_elements", {"hwnd": hwnd})
    assert "result" in els, els
    els = els["result"]
    assert els["window"]["desktop"] == "maki-background"
    names = {e["name"] for e in els["elements"]}
    assert {facts["name_label"], facts["button"]} <= names

    r = call(mcp, "seat_act", {"hwnd": hwnd, "name": facts["name_label"], "action": "set_text", "text": "Robin Lee"})
    assert r["receipt"]["status"] == "verified" and r["result"]["now"]["value"] == "Robin Lee", r
    assert "[background desktop]" in str(approver.asked[-1])
    r = call(mcp, "seat_act", {"hwnd": hwnd, "name": facts["button"]})  # opens the Confirm changes dialog
    dialog = next(w for w in call(mcp, "seat_windows", {})["result"]["windows"] if w["title"] == "Confirm changes")
    call(mcp, "seat_elements", {"hwnd": dialog["hwnd"]})
    ok = call(mcp, "seat_act", {"hwnd": dialog["hwnd"], "name": "OK"})
    assert ok["receipt"]["executed"] is True, ok
    saved = json.loads(state.read_text(encoding="utf-8"))["state"]
    assert saved["applied"] == "yes" and saved["name"] == "Robin Lee"  # the app's own record of what happened
    # outcome, screenshot and approval evidence for a window the user cannot see (5 Dec)
    chk = call(mcp, "check_outcome", {"expect": ["Robin Lee"], "hwnd": hwnd})
    assert chk["receipt"]["status"] == "verified" and chk["result"]["window"]["desktop"] == "maki-background", chk
    shot = asyncio.run(mcp.call_tool("seat_observe", {"hwnd": hwnd}))
    assert any(getattr(c, "type", "") == "image" for c in shot.content), shot.content[0]
    ev = next(str(a) for a in approver.asked if "Robin Lee" in str(a))
    assert "Screenshot of the background window: " in ev
    assert Path(ev.split("Screenshot of the background window: ")[1].split("\n")[0].split("'")[0]).is_file()
    seat_hwnds = {w["hwnd"] for w in call(mcp, "seat_windows", {})["result"]["windows"]} | {hwnd, dialog["hwnd"]}
    assert ctypes.windll.user32.GetForegroundWindow() not in seat_hwnds  # never took the user's foreground


def test_seat_refuses_unseen_names_unknown_apps_and_windows_outside_it(seat_env: Any) -> None:
    mcp, approver, _state = seat_env
    assert call(mcp, "seat_launch", {"name": "cmd"})["receipt"]["status"] == "denied"
    hwnd = call(mcp, "seat_launch", {"name": "fixture"})["result"]["new_windows"][0]["hwnd"]
    n = len(approver.asked)
    r = call(mcp, "seat_act", {"hwnd": hwnd, "name": "Apply"})  # no seat_elements yet: never a guess
    assert r["receipt"]["status"] == "denied" and len(approver.asked) == n
    user_window = ctypes.windll.user32.GetShellWindow()  # a window on the user's desktop
    out = call(mcp, "seat_elements", {"hwnd": user_window})
    assert out["receipt"]["status"] != "verified" and "background desktop" in out["receipt"]["error"]


def _alive(pid: int) -> bool:
    import psutil
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:  # it can end between any two calls: that is the kill this waits for
        return False


def test_a_reply_out_of_order_closes_the_seat_and_ends_its_apps(seat_env: Any) -> None:
    """Security review (5 Dec): after a timeout, a late reply must never answer the next call. Any reply whose id
    is not the request's ends the worker and, through the seat's job object, every app it started."""
    from maki.tools.seat import SeatError
    mcp, _approver, _state = seat_env
    launched = call(mcp, "seat_launch", {"name": "fixture"})["result"]
    pid = launched["pid"]
    seat = launched_seat(mcp)
    assert seat.running and _alive(pid)
    proc = seat._proc
    proc.stdin.write(json.dumps({"id": 10_000, "op": "windows"}) + "\n")
    proc.stdin.flush()
    with pytest.raises(SeatError, match="out of order"):
        seat.call("windows")
    assert not seat.running
    deadline = __import__("time").monotonic() + 5
    while _alive(pid) and __import__("time").monotonic() < deadline:
        __import__("time").sleep(0.1)
    assert not _alive(pid)  # the job object ended the hidden app too


def test_a_window_of_a_process_the_seat_did_not_start_is_refused(seat_env: Any) -> None:
    from maki.tools import seat_worker as sw
    mcp, _approver, _state = seat_env
    launched = call(mcp, "seat_launch", {"name": "fixture"})["result"]
    seat = launched_seat(mcp)
    wa = _winapp()
    exe = wa.build(ROOT / ".maki-eval-home" / "bin")
    si, pi = sw._StartupInfo(), sw._ProcInfo()
    si.cb, si.lpDesktop = ctypes.sizeof(sw._StartupInfo), seat.name
    cmd = ctypes.create_unicode_buffer(f'"{exe}" "{_state}.other" form 9')
    assert sw._k32.CreateProcessW(str(exe), cmd, None, None, False, 0, None, None, ctypes.byref(si),
                                  ctypes.byref(pi))
    try:
        import time
        stranger: list[int] = []
        deadline = time.monotonic() + 15
        while not stranger and time.monotonic() < deadline:
            time.sleep(0.2)
            found: list[int] = []
            cb = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)(
                lambda h, _l, f=found: (f.append(int(h or 0)), True)[1])
            hd = ctypes.windll.user32.OpenDesktopW(seat.name, 0, False, 0x41)
            ctypes.windll.user32.EnumDesktopWindows(ctypes.c_void_p(hd), cb, 0)
            ctypes.windll.user32.CloseDesktop(ctypes.c_void_p(hd))
            for h in found:
                p = ctypes.c_ulong()
                ctypes.windll.user32.GetWindowThreadProcessId(ctypes.c_void_p(h), ctypes.byref(p))
                if p.value == pi.dwProcessId and ctypes.windll.user32.IsWindowVisible(ctypes.c_void_p(h)):
                    stranger.append(h)
        assert stranger
        listed = {x["hwnd"] for x in call(mcp, "seat_windows", {})["result"]["windows"]}
        assert stranger[0] not in listed and launched["new_windows"][0]["hwnd"] in listed
        out = call(mcp, "seat_elements", {"hwnd": stranger[0]})
        assert out["receipt"]["status"] != "verified"
        assert "belong to an app Maki started" in out["receipt"]["error"]
    finally:
        sw._k32.TerminateProcess(ctypes.c_void_p(pi.hProcess), 1)


def test_prefer_routes_the_normal_ui_tools_to_the_background_desktop(maki_cfg: Any, tmp_path: Path) -> None:
    """[seat].prefer (5 Dec): launch_app starts a configured app on the seat and ui_elements / act_on_element /
    check_outcome / observe_screen work on its windows there, with the same checks, approvals and receipts."""
    wa = _winapp()
    if sys.platform != "win32" or not wa.CSC.is_file():
        pytest.skip("needs Windows and its built-in C# compiler")
    from maki.tools.server import build_server
    exe = wa.build(ROOT / ".maki-eval-home" / "bin")
    state = tmp_path / "seat-state.json"
    maki_cfg.effectful_enabled = True
    maki_cfg.seat.enabled = maki_cfg.seat.prefer = True
    maki_cfg.seat.apps = {"fixture": [str(exe), str(state), "form", "5"]}
    approver = Approve()
    mcp, ex = build_server(maki_cfg, Authorizer(approver, owned_pids=set))
    try:
        launched = call(mcp, "launch_app", {"name": "Fixture"})
        assert launched["receipt"]["status"] == "verified", launched["receipt"].get("error")
        win = launched["result"]["new_windows"][0]
        assert win["desktop"] == "maki-background" and win["task_owned"]
        facts = json.loads(state.read_text(encoding="utf-8"))["facts"]
        els = call(mcp, "ui_elements", {"hwnd": win["hwnd"]})["result"]
        assert els["window"]["desktop"] == "maki-background"
        r = call(mcp, "act_on_element", {"hwnd": win["hwnd"], "name": facts["name_label"], "action": "set_text",
                                         "text": "Robin Lee"})
        assert r["receipt"]["status"] == "verified", (r["receipt"].get("error"), r["receipt"].get("reason"))
        ask = str(approver.asked[-1])
        assert "[background desktop]" in ask and "Screenshot of the background window: " in ask
        chk = call(mcp, "check_outcome", {"expect": ["Robin Lee"], "hwnd": win["hwnd"]})
        assert chk["receipt"]["status"] == "verified", chk["receipt"].get("error")
        shot = asyncio.run(mcp.call_tool("observe_screen", {"hwnd": win["hwnd"]}))
        assert any(getattr(c, "type", "") == "image" for c in shot.content), shot.content[0]
        assert ctypes.windll.user32.GetForegroundWindow() != win["hwnd"]  # never on the user's screen
        asked = len(approver.asked)  # a second launch of a running app is a lookup: same window, no new approval
        again = call(mcp, "launch_app", {"name": "fixture"})
        assert again["receipt"]["status"] == "verified" and again["result"]["already_open"]
        assert [w["hwnd"] for w in again["result"]["windows"]] == [win["hwnd"]] and len(approver.asked) == asked
    finally:
        ex.seat.close()
