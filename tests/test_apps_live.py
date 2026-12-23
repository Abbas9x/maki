"""Live Windows app tests (opt-in: MAKI_LIVE=1). Launch Calculator through policy+executor, verify, close it."""

import ctypes
import os
import time

import pytest

from maki.tools import apps, core
from maki.authz import AuthDecision, Verdict
from maki.tools.server import Executor

ALLOW = lambda: AuthDecision(Verdict.ALLOW, "test")  # noqa: E731 — authorization itself is covered in test_authz*

pytestmark = pytest.mark.skipif(os.environ.get("MAKI_LIVE") != "1", reason="live desktop test; set MAKI_LIVE=1")


def test_launch_focus_and_close_calculator(maki_cfg):
    maki_cfg.effectful_enabled = True
    ex = Executor(maki_cfg)
    out = ex.run("launch_app", {"name": "calculator"}, apps.launch_app, apps.verify_launch,
                 authorize=ALLOW)
    r = out["receipt"]
    assert r["status"] == "verified", r
    win = next(w for w in out["result"]["new_windows"] if "calc" in w["title"].lower())
    try:
        foc = ex.run("focus_window", {"hwnd": win["hwnd"]}, apps.focus_window, apps.verify_focus, authorize=ALLOW)
        assert foc["receipt"]["status"] in {"verified", "uncertain"}  # Windows may refuse focus stealing
    finally:
        ctypes.windll.user32.PostMessageW(win["hwnd"], 0x0010, 0, 0)  # WM_CLOSE on the exact window we opened
        time.sleep(1.5)
    assert win["hwnd"] not in {w["hwnd"] for w in core.list_windows()["windows"]}


def test_ambiguous_name_fails_with_candidates(maki_cfg):
    maki_cfg.effectful_enabled = True
    out = Executor(maki_cfg).run("launch_app", {"name": "note"}, apps.launch_app, apps.verify_launch, authorize=ALLOW)
    assert out["receipt"]["status"] == "failed"
    assert "candidates" in out["receipt"]["error"]


def test_effectful_denied_when_gate_closed(maki_cfg):
    out = Executor(maki_cfg).run("launch_app", {"name": "calculator"}, apps.launch_app, apps.verify_launch,
                                 authorize=ALLOW)
    assert out["receipt"]["status"] == "denied"


def test_uia_invoke_on_calculator(maki_cfg):
    from maki.tools import screen

    maki_cfg.effectful_enabled = True
    out = Executor(maki_cfg).run("launch_app", {"name": "calculator"}, apps.launch_app, apps.verify_launch,
                                 authorize=ALLOW)
    hwnd = next(w for w in out["result"]["new_windows"] if "calc" in w["title"].lower())["hwnd"]
    try:
        els = screen.ui_elements(hwnd)["elements"]
        seven = next(e for e in els if e["name"] == "Seven")
        res = screen.act_on_element(hwnd, seven["rid"], "Seven")
        assert res["ui_changed"]
        all_els = screen.ui_elements(hwnd, actionable_only=False)["elements"]
        disp = [e["name"] for e in all_els if "Display is" in e["name"]]
        assert disp == ["Display is 7"]
        with pytest.raises(LookupError):  # stale/mismatched element is refused, never acted on
            screen.act_on_element(hwnd, seven["rid"], "Eight")
    finally:
        ctypes.windll.user32.PostMessageW(hwnd, 0x0010, 0, 0)
