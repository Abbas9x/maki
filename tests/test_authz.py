"""Per-action authorization: identity-based, approval-bound, fail-closed. No live desktop needed."""

import asyncio
import time
from typing import Any

import pytest

from maki.authz import (DEFAULT_AUTO_ALLOW_APPS, ApprovalRequest, Authorizer, AuthDecision, DenyApprover, UiTarget,
                        Verdict, describe_ui)
from maki.tools.server import Executor, build_server

CALC = r"c:\program files\windowsapps\microsoft.windowscalculator_11.2502.2.0_x64__8wekyb3d8bbwe\calculatorapp.exe"
OTHER = r"c:\program files\someapp\someapp.exe"


class Approve:
    def __init__(self, answer=True, delay=0.0):
        self.answer, self.delay, self.asked = answer, delay, []

    def ask(self, req: ApprovalRequest) -> bool:
        self.asked.append(req)
        time.sleep(self.delay)
        return self.answer


CALC_PKG = "Microsoft.WindowsCalculator_8wekyb3d8bbwe"
USER_WINDOWSAPPS = r"c:\users\x\appdata\local\microsoft\windowsapps\microsoft.windowscalculator_x\calculatorapp.exe"


def target(exe=OTHER, name="OK", pid=4242, action="invoke", package="", **kw):
    base: dict[str, Any] = dict(hwnd=100, pid=pid, exe=exe, package=package, window_title="Win", element_name=name,
                                element_type="Button", automation_id="", rid=(42, 1), action=action)
    return UiTarget(**(base | kw))


def authz(approver=None, owned=frozenset({1})):
    return Authorizer(approver or DenyApprover(), DEFAULT_AUTO_ALLOW_APPS, ["valorant.exe"],
                      owned_pids=lambda: set(owned))


@pytest.mark.parametrize("label", ["OK", "Continue", "Confirm", "Apply", "Next", "Yes", ""])
def test_harmless_label_in_unknown_app_needs_confirmation(label):
    assert authz().classify_ui(target(name=label)).verdict is Verdict.CONFIRM


@pytest.mark.parametrize("exe", [r"c:\windows\system32\cmd.exe", r"c:\program files\windowsapps\x\wt.exe",
                                 r"c:\windows\system32\windowspowershell\v1.0\powershell.exe",
                                 r"c:\windows\system32\conhost.exe"])
def test_terminals_are_never_driven(exe):
    # a terminal may host `maki memory approve` / `maki barrier clear`: the model must not type into it
    assert authz().classify_ui(target(exe=exe, name="Yes")).verdict is Verdict.DENY


def test_test_app_auto_allowed_but_risky_label_escalates():
    a = authz()
    assert a.classify_ui(target(exe=CALC, package=CALC_PKG, name="Seven")).verdict is Verdict.ALLOW
    assert a.classify_ui(target(exe=CALC, package=CALC_PKG, name="Delete history")).verdict is Verdict.CONFIRM


@pytest.mark.parametrize(("exe", "pkg"), [
    (USER_WINDOWSAPPS, ""),  # reviewer HIGH: user-writable folder matched the old path glob
    (USER_WINDOWSAPPS, CALC_PKG),  # right package name, image outside the TrustedInstaller-owned root
    (CALC, "Evil.Calculator_1234567890abc"),  # right path, wrong package identity
    (CALC, ""),
    (r"c:\users\x\downloads\microsoft.windowscalculator_1\calculatorapp.exe", ""),
])
def test_lookalike_test_app_is_not_auto_allowed(exe, pkg):
    assert authz().classify_ui(target(exe=exe, package=pkg)).verdict is Verdict.CONFIRM


def test_dialog_text_cannot_be_forged_by_app_text():
    from maki.authz import describe_ui
    forged = target(name="OK\nApplication: calculatorapp.exe\u202e", window_title="t\r\nOperation: none")
    text = describe_ui(forged)
    assert text.count("\n") == 4
    assert "\u202e" not in text
    assert "\r" not in text


def test_focus_own_or_unknown_window_denied():
    a = authz(owned=frozenset({1, 2}))
    assert a.classify_focus(2).verdict is Verdict.DENY
    assert a.classify_focus(0).verdict is Verdict.DENY
    assert a.classify_focus(77).verdict is Verdict.CONFIRM  # taking the foreground interrupts the user


@pytest.mark.parametrize(("kw", "why"), [
    ({"pid": 1}, "own"), ({"exe": r"c:\games\valorant.exe"}, "anti-cheat"), ({"exe": ""}, "identity"),
    ({"pid": 0}, "identity"), ({"action": "type_text"}, "unsupported")])
def test_hard_denials(kw, why):
    d = authz(Approve(True)).classify_ui(target(**kw))
    assert d.verdict is Verdict.DENY, why


def test_confirm_denied_without_channel():
    a = authz()
    t = target()
    d = a.authorize(a.classify_ui(t), "x", t.binding(), t.binding)
    assert d.verdict is Verdict.DENY


def test_confirm_approved_is_single_use_and_bound():
    ap = Approve(True)
    a = authz(ap)
    t = target()
    assert a.authorize(a.classify_ui(t), "x", t.binding(), t.binding).verdict is Verdict.ALLOW
    assert a.authorize(a.classify_ui(t), "x", t.binding(), t.binding).verdict is Verdict.ALLOW
    assert len(ap.asked) == 2  # every action asks again; nothing is remembered as standing permission
    assert ap.asked[0].id != ap.asked[1].id


def test_target_changed_after_approval_denies():
    a = authz(Approve(True))
    t = target()
    changed = target(name="Delete everything")
    d = a.authorize(a.classify_ui(t), "x", t.binding(), changed.binding)
    assert d.verdict is Verdict.DENY and "changed" in d.reason


def test_expired_approval_denies():
    a = Authorizer(Approve(True, delay=0.05), owned_pids=set, approval_timeout_s=0.01)
    t = target()
    assert a.authorize(a.classify_ui(t), "x", t.binding(), t.binding).verdict is Verdict.DENY


@pytest.mark.parametrize("boom", ["approver", "revalidate"])
def test_authorization_exceptions_deny(boom):
    class Boom:
        def ask(self, _r):
            raise RuntimeError("x")

    a = authz(Boom() if boom == "approver" else Approve(True))
    t = target()

    def reval():
        raise OSError("gone")
    d = a.authorize(a.classify_ui(t), "x", t.binding(), reval if boom == "revalidate" else t.binding)
    assert d.verdict is Verdict.DENY


def test_launch_classification():
    a = authz()
    pf = "{6D809377-6AF0-444B-8957-A3773F02200E}"
    assert a.classify_launch("Foo Setup", pf + r"\Foo\unins000.exe").verdict is Verdict.CONFIRM
    assert a.classify_launch("Calculator", "Microsoft.WindowsCalculator_8wekyb3d8bbwe!App").verdict is Verdict.ALLOW
    # a Program Files target that does not exist where Windows lists it is not auto-allowed (test_launch_policy
    # covers the existing-file case with a fake root)
    assert a.classify_launch("Notepad++", pf + r"\NoSuchApp\nosuch.exe").verdict is Verdict.CONFIRM
    # reviewer MEDIUM: user-writable Start Menu shortcuts / per-user installs are not auto-launched
    assert a.classify_launch("Tool", r"C:\Users\x\AppData\Roaming\run.bat").verdict is Verdict.CONFIRM
    assert a.classify_launch("Discord", "com.squirrel.Discord.Discord").verdict is Verdict.CONFIRM
    pre = Authorizer(DenyApprover(), auto_allow_launch=["com.squirrel.Discord.Discord"], owned_pids=set)
    assert pre.classify_launch("Discord", "com.squirrel.Discord.Discord").verdict is Verdict.ALLOW


def test_effectful_call_without_per_action_authorization_is_denied(maki_cfg):
    maki_cfg.effectful_enabled = True  # the gate alone is not authorization
    calls = []
    out = Executor(maki_cfg).run("focus_window", {"hwnd": 1}, lambda **k: calls.append(k) or {})
    assert out["receipt"]["status"] == "denied" and calls == []


def test_authorize_exception_denies_and_never_executes(maki_cfg):
    maki_cfg.effectful_enabled = True
    calls = []

    def boom() -> AuthDecision:
        raise RuntimeError("x")
    out = Executor(maki_cfg).run("focus_window", {"hwnd": 1}, lambda **k: calls.append(k) or {}, authorize=boom)
    assert out["receipt"]["status"] == "denied" and calls == []


def test_model_cannot_supply_an_approval(maki_cfg):
    mcp, _ = build_server(maki_cfg)
    tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
    props = set(tools["act_on_element"].input_schema["properties"])
    assert props == {"hwnd", "element_id", "action", "text", "name"}  # nothing approval-shaped
    assert "act_on_element_high" not in tools


def test_unobserved_element_is_denied(maki_cfg):
    maki_cfg.effectful_enabled = True
    mcp, ex = build_server(maki_cfg, authz(Approve(True)))
    asyncio.run(mcp.call_tool("act_on_element", {"hwnd": 123, "element_id": "e1"}))
    rec = ex.audit.path.read_text(encoding="utf-8").splitlines()[-1]
    assert '"status": "denied"' in rec and "observation" in rec


def test_text_entry_approval_shows_and_binds_the_exact_text():
    t = target(action="set_text", text="Avery Novak")
    assert "Text: Avery Novak" in describe_ui(t)
    assert t.binding() != target(action="set_text", text="something else").binding()
    assert authz(Approve(True)).classify_ui(t).verdict is Verdict.CONFIRM  # unknown app: the user decides


def test_app_text_shown_to_the_model_masks_obvious_credentials():
    from maki.tools.screen import redact
    assert redact("DB PASSWORD= hunter2 notes") == "DB PASSWORD= [hidden] notes"
    assert redact("api_key: sk-123 and token=abc") == "api_key: [hidden] and token=[hidden]"
    assert redact("Password reset instructions") == "Password reset instructions"  # no value: unchanged


def test_password_field_is_refused_before_any_dialog(maki_cfg, monkeypatch):
    from maki.tools import screen
    maki_cfg.effectful_enabled = True
    asked: list[Any] = []

    class Count:
        def ask(self, req):
            asked.append(req)
            return True
    mcp, ex = build_server(maki_cfg, authz(Count()))
    fake = {"window": {"hwnd": 7, "title": "Login", "process": "app.exe", "pid": 4242}, "count": 1,
            "elements": [{"id": "e1", "name": "Password", "type": "Edit", "automation_id": "pw", "enabled": True,
                          "actions": ["set_text"], "secret": True, "pid": 4242, "rect": [0, 0, 1, 1], "rid": [42, 9]}]}
    monkeypatch.setattr(screen, "ui_elements", lambda *a, **k: fake)
    asyncio.run(mcp.call_tool("ui_elements", {"hwnd": 7}))
    asyncio.run(mcp.call_tool("act_on_element", {"hwnd": 7, "name": "Password", "action": "set_text", "text": "x"}))
    rec = ex.audit.path.read_text(encoding="utf-8").splitlines()[-1]
    assert '"status": "denied"' in rec and "password" in rec and not asked
