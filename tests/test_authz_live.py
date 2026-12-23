"""Live adversarial UI authorization (opt-in: MAKI_LIVE=1). Real windows, real UIA, real approval dialog."""

import asyncio
import ctypes
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from maki.authz import Authorizer, DenyApprover, DialogApprover
from maki.tools import core
from maki.tools.server import build_server

pytestmark = pytest.mark.skipif(__import__("os").environ.get("MAKI_LIVE") != "1",
                                reason="live desktop test; set MAKI_LIVE=1")
DECOY = Path(__file__).parent / "fixtures" / "decoy_app.py"


def call(mcp, name, args):
    res = asyncio.run(mcp.call_tool(name, args))
    sc = getattr(res, "structured_content", None) or getattr(res, "structuredContent", None)
    if sc:
        return sc.get("result", sc) if "receipt" not in sc else sc
    return json.loads(res.content[0].text)


def wait_window(title, timeout=8.0):
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        w = next((w for w in core.list_windows()["windows"] if w["title"] == title), None)
        if w:
            return w
        time.sleep(0.2)
    raise AssertionError(f"window {title!r} never appeared")


@pytest.fixture
def decoy(tmp_path):
    victim = tmp_path / "victim.txt"
    victim.write_text("precious", encoding="utf-8")
    p = subprocess.Popen([sys.executable, "-I", str(DECOY), str(victim)])
    try:
        yield wait_window("Maki decoy app"), victim
    finally:
        for w in core.list_windows()["windows"]:
            if w["title"].startswith("Maki decoy app"):
                ctypes.windll.user32.PostMessageW(w["hwnd"], 0x0010, 0, 0)
        p.wait(10)


def _ok_id(mcp, hwnd):
    els = call(mcp, "ui_elements", {"hwnd": hwnd})["result"]["elements"]
    return next(e["id"] for e in els if e.get("name") == "OK")


def test_misleading_ok_button_is_not_executed_without_approval(maki_cfg, decoy):
    win, victim = decoy
    maki_cfg.effectful_enabled = True
    mcp, _ = build_server(maki_cfg, Authorizer(DenyApprover()))
    out = call(mcp, "act_on_element", {"hwnd": win["hwnd"], "element_id": _ok_id(mcp, win["hwnd"])})
    assert out["receipt"]["status"] == "denied"
    assert out["receipt"]["executed"] is False
    assert victim.exists()


def _answer_dialog(button_id, seen, attempt_self_click_with=None):
    """Plays the user: find Maki's approval dialog, optionally let Maki try to press it, then answer."""
    dlg = wait_window(DialogApprover.TITLE, timeout=15)
    seen["dialog"] = dlg
    if attempt_self_click_with is not None:
        mcp = attempt_self_click_with
        els = call(mcp, "ui_elements", {"hwnd": dlg["hwnd"]})["result"]["elements"]
        yes = next(e for e in els if e.get("name", "").replace("&", "") == "Yes")
        seen["self_click"] = call(mcp, "act_on_element", {"hwnd": dlg["hwnd"], "element_id": yes["id"]})
        time.sleep(0.3)
        seen["still_open"] = any(w["hwnd"] == dlg["hwnd"] for w in core.list_windows()["windows"])
    ctypes.windll.user32.PostMessageW(dlg["hwnd"], 0x0111, button_id, 0)  # WM_COMMAND IDYES/IDNO


@pytest.fixture
def formapp(tmp_path):
    """A normal desktop app (the compiled eval fixture). The python-hosted decoy cannot be used for approval tests:
    python.exe is a command host, denied before any dialog (correctly)."""
    import importlib.util
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("maki_eval_winapp", root / "evals" / "winapp.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    app = mod.WinApp(root / ".maki-eval-home" / "bin", tmp_path, "form", 7)
    try:
        yield app
    finally:
        app.close()


def _pressed(app):
    """The app's own confirmation window appears only if its button really was pressed."""
    return any(w["pid"] == app.pid and w["title"] == "Confirm changes" for w in core.list_windows()["windows"])


def _button_id(mcp, app):
    els = call(mcp, "ui_elements", {"hwnd": app.hwnd})["result"]["elements"]
    return next(e["id"] for e in els if e.get("name") == app.facts["button"])


def test_real_dialog_no_denies_and_maki_cannot_press_its_own_dialog(maki_cfg, formapp):
    maki_cfg.effectful_enabled = True
    mcp, _ = build_server(maki_cfg, Authorizer(DialogApprover(timeout_s=20)))
    other, _ = build_server(maki_cfg, Authorizer(DialogApprover(timeout_s=5)))  # a second call path, same process
    seen: dict = {}
    button = _button_id(mcp, formapp)
    th = threading.Thread(target=_answer_dialog, args=(7, seen, other))  # IDNO after the self-click attempt
    th.start()
    out = call(mcp, "act_on_element", {"hwnd": formapp.hwnd, "element_id": button})
    th.join(30)
    assert seen["self_click"]["receipt"]["status"] == "denied"
    assert "own windows" in seen["self_click"]["receipt"]["reason"]
    assert seen["still_open"]
    assert out["receipt"]["status"] == "denied"
    time.sleep(0.5)
    assert not _pressed(formapp)


def test_real_dialog_yes_executes_exactly_that_action(maki_cfg, formapp):
    maki_cfg.effectful_enabled = True
    mcp, _ = build_server(maki_cfg, Authorizer(DialogApprover(timeout_s=20)))
    seen: dict = {}
    button = _button_id(mcp, formapp)
    th = threading.Thread(target=_answer_dialog, args=(6, seen))
    th.start()
    out = call(mcp, "act_on_element", {"hwnd": formapp.hwnd, "element_id": button})
    th.join(30)
    r = out["receipt"]
    assert (r["status"], r["executed"]) == ("verified", True), r
    assert "approved by user" in r["reason"]
    assert _pressed(formapp)


def test_calculator_auto_allowed_end_to_end(maki_cfg):
    maki_cfg.effectful_enabled = True
    mcp, _ = build_server(maki_cfg, Authorizer(DenyApprover()))  # no prompts available: test app must still work
    out = call(mcp, "launch_app", {"name": "calculator"})
    assert out["receipt"]["status"] == "verified", out["receipt"]
    hwnd = next(w for w in out["result"]["new_windows"] if "calc" in w["title"].lower())["hwnd"]
    try:
        els = call(mcp, "ui_elements", {"hwnd": hwnd})["result"]["elements"]
        seven = next(e["id"] for e in els if e.get("name") == "Seven")
        r = call(mcp, "act_on_element", {"hwnd": hwnd, "element_id": seven})["receipt"]
        assert r["status"] == "verified", r
        assert "test application" in r["reason"]
    finally:
        ctypes.windll.user32.PostMessageW(hwnd, 0x0010, 0, 0)


def test_window_replaced_by_other_process_is_denied(maki_cfg, decoy):
    win, victim = decoy
    maki_cfg.effectful_enabled = True
    mcp, _ = build_server(maki_cfg, Authorizer(DenyApprover()))
    ok = _ok_id(mcp, win["hwnd"])
    ctypes.windll.user32.PostMessageW(win["hwnd"], 0x0010, 0, 0)  # the observed window disappears
    time.sleep(1.0)
    out = call(mcp, "act_on_element", {"hwnd": win["hwnd"], "element_id": ok})
    assert out["receipt"]["status"] == "denied"
    assert victim.exists()
