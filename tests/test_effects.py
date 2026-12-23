"""Milestone D hardening: effect lifecycle journal and the safe-repeat gate (maki.effects + Executor)."""
from __future__ import annotations

import json
from typing import Any

import pytest

from maki import effects
from maki.authz import DEFAULT_AUTO_ALLOW_APPS, AuthDecision, Authorizer, Verdict
from maki.tools.server import TURN_SESSION, Executor

ARGS = {"hwnd": 7, "element_id": "e2", "element_name": "Send"}


class Approver:
    def __init__(self, answer: bool = True) -> None:
        self.answer, self.asked = answer, []

    def ask(self, req: Any) -> bool:
        self.asked.append(req)
        return self.answer


def _ex(maki_cfg: Any, answer: bool = True) -> tuple[Executor, Approver]:
    maki_cfg.effectful_enabled = True
    ap = Approver(answer)
    return Executor(maki_cfg, Authorizer(ap, DEFAULT_AUTO_ALLOW_APPS, [], owned_pids=set)), ap


ALLOW = lambda: AuthDecision(Verdict.ALLOW, "test allow")  # noqa: E731


def _act(ex: Executor, fn: Any, args: dict[str, Any] | None = None) -> dict[str, Any]:
    return ex.run("act_on_element", args or ARGS, fn, lambda _r: "changed", authorize=ALLOW)["receipt"]


def _timeout(**_k: Any) -> dict[str, Any]:
    raise TimeoutError("UI did not answer in time")  # the click may have landed before this


def _observe(ex: Executor, hwnd: int = 7) -> dict[str, Any]:
    return ex.run("ui_elements", {"hwnd": hwnd}, lambda **_k: {"elements": []})


def test_timeout_after_an_effect_blocks_an_automatic_repeat(maki_cfg: Any) -> None:
    ex, ap = _ex(maki_cfg)
    calls: list[int] = []
    _act(ex, _timeout)
    out = _act(ex, lambda **_k: calls.append(1) or {})  # the model "retries" with a fresh element id
    assert not calls and out["status"] == "denied" and effects.UNSAFE_REPEAT in out["reason"]
    assert not ap.asked  # refused outright: no dialog the user could approve blindly


def test_after_observing_the_target_a_repeat_needs_explicit_approval(maki_cfg: Any) -> None:
    ex, ap = _ex(maki_cfg, answer=False)
    _act(ex, _timeout)
    _observe(ex, hwnd=99)  # another window does not reconcile it
    assert _act(ex, lambda **_k: {})["status"] == "denied" and not ap.asked
    _observe(ex)
    calls: list[int] = []
    out = _act(ex, lambda **_k: calls.append(1) or {})
    assert len(ap.asked) == 1 and "REPEAT" in ap.asked[0].summary and not calls and out["status"] == "denied"
    ap.answer = True  # re-observed: the same control under a new element id is still the same effect
    assert _act(ex, lambda **_k: calls.append(1) or {}, {**ARGS, "element_id": "e9"})["executed"] and calls == [1]


def test_confirmed_send_twice_is_a_second_effect_and_needs_approval(maki_cfg: Any) -> None:
    ex, ap = _ex(maki_cfg, answer=False)
    assert _act(ex, lambda **_k: {})["executed"]  # duplicate submit: the first one went through
    assert _act(ex, lambda **_k: {})["status"] == "denied" and len(ap.asked) == 1
    other = {**ARGS, "element_name": "Digit 4"}  # not a commit: a second press is a normal action
    assert _act(ex, lambda **_k: {}, other)["executed"] and _act(ex, lambda **_k: {}, other)["executed"]


def test_cancelled_or_denied_attempt_never_clears_an_unresolved_one(maki_cfg: Any) -> None:
    ex, _ = _ex(maki_cfg)
    _act(ex, _timeout)
    key = effects.effect_key("act_on_element", ARGS)
    ex.effects.record(key, "act_on_element", "hwnd:7", effects.CANCELLED)
    ex.effects.record(key, "act_on_element", "hwnd:7", effects.BLOCKED)
    assert ex.effects.last[key]["state"] == effects.UNCERTAIN
    assert _act(ex, lambda **_k: {})["status"] == "denied"


def test_repeated_file_overwrite_is_idempotent(maki_cfg: Any) -> None:
    ex, ap = _ex(maki_cfg)
    path = str(maki_cfg.workspace / "a.txt")
    for _ in range(3):
        out = ex.run("write_text_file", {"path": path, "text": "x"}, _timeout, authorize=ALLOW)["receipt"]
        assert out["status"] != "denied" or effects.UNSAFE_REPEAT not in out["reason"]
    assert not ap.asked


def test_crash_mid_effect_and_restart_keep_it_unresolved(maki_cfg: Any) -> None:
    ex, _ = _ex(maki_cfg)
    key = effects.effect_key("act_on_element", ARGS)
    ex.effects.record(key, "act_on_element", "hwnd:7", effects.STARTED)  # the process died here: no final record
    ex2, _ = _ex(maki_cfg)  # restart (or a brain switch restarting maki-tools): same journal
    assert ex2.effects.last[key]["state"] == effects.UNCERTAIN
    assert ex2.effects.proc != ex.effects.proc
    out = _act(ex2, lambda **_k: {})
    assert out["status"] == "denied" and "stopped before its result" in out["reason"]
    assert ex2.effects.next_seq() > ex.effects.next_seq() - 1  # the causal counter continues


def test_unpersistable_start_refuses_the_effect(maki_cfg: Any, monkeypatch: Any) -> None:
    ex, _ = _ex(maki_cfg)
    monkeypatch.setattr(ex.effects, "path", maki_cfg.workspace)  # a directory: every append fails
    calls: list[int] = []
    out = _act(ex, lambda **_k: calls.append(1) or {})  # a restart could not know it ran: never run it
    assert out["status"] == "denied" and not out["executed"] and not calls and "journal" in out["reason"]


def test_identity_error_fails_closed(maki_cfg: Any) -> None:
    ex, _ = _ex(maki_cfg)
    def boom() -> Any:
        raise RuntimeError("element vanished")
    out = ex.run("act_on_element", ARGS, lambda **_k: {}, authorize=ALLOW, identity=boom)["receipt"]
    assert out["status"] == "denied" and not out["executed"]


def test_receipts_carry_causal_seq_proc_session(maki_cfg: Any) -> None:
    ex, _ = _ex(maki_cfg)
    tok = TURN_SESSION.set("sess-A")
    try:
        _act(ex, lambda **_k: {})
        _observe(ex)
    finally:
        TURN_SESSION.reset(tok)
    recs = [json.loads(x) for x in ex.audit.path.read_text(encoding="utf-8").splitlines()]
    assert recs[0]["seq"] < recs[0]["end_seq"] < recs[1]["seq"] < recs[1]["end_seq"]
    assert {r["session"] for r in recs} == {"sess-A"} and recs[0]["proc"] == ex.effects.proc
    assert recs[0]["effect_state"] in (effects.CONFIRMED, effects.UNCERTAIN) and not recs[1]["effect_state"]
    assert effects.last_seq(ex.audit.path) == recs[1]["end_seq"]


@pytest.mark.parametrize(("status", "attempted", "error", "state"), [
    ("verified", True, "", effects.CONFIRMED), ("denied", False, "", effects.BLOCKED),
    ("failed", True, "NotApplied: nothing changed", effects.DISPROVED),
    ("failed", True, "TimeoutError", effects.UNCERTAIN), ("uncertain", True, "", effects.UNCERTAIN)])
def test_final_state(status: str, attempted: bool, error: str, state: str) -> None:
    assert effects.final_state(status, attempted, error) == state


def test_unresolved_effect_never_expires(maki_cfg: Any) -> None:
    ex, _ = _ex(maki_cfg)
    _act(ex, _timeout)
    key = effects.effect_key("act_on_element", ARGS)
    ex.effects.last[key]["ts"] -= 10 * effects.RELEVANT_S  # retried much later, or the clock moved
    assert _act(ex, lambda **_k: {})["status"] == "denied"


def test_reopened_window_is_still_the_same_effect(maki_cfg: Any) -> None:
    ex, ap = _ex(maki_cfg, answer=False)
    ident = ("app", "outlook.exe", "Button", "Send", "")
    run = lambda args: ex.run("act_on_element", args, _timeout, lambda _r: "changed", authorize=ALLOW,  # noqa: E731
                              identity=lambda: ident)["receipt"]
    run(ARGS)
    calls: list[int] = []
    out = ex.run("act_on_element", {**ARGS, "hwnd": 8, "element_id": "e5"}, lambda **_k: calls.append(1) or {},
                 lambda _r: "changed", authorize=ALLOW, identity=lambda: ident)["receipt"]
    assert out["status"] == "denied" and not calls  # new hwnd + new element id: same app control, still gated
    ex.effects.observed("app:outlook.exe")
    assert run({**ARGS, "hwnd": 8})["status"] == "denied" and len(ap.asked) == 1  # now asks; declined


def test_malformed_journal_line_is_skipped(maki_cfg: Any) -> None:
    ex, _ = _ex(maki_cfg)
    _act(ex, _timeout)
    with ex.effects.path.open("a", encoding="utf-8") as f:
        f.write('{"state": "confirmed"}\n[1, 2]\nnot json\n')
    ex2, _ = _ex(maki_cfg)  # starts, and still knows the unresolved effect
    assert _act(ex2, lambda **_k: {})["status"] == "denied"


def test_a_confirmed_send_in_a_new_window_is_a_new_task(maki_cfg: Any) -> None:
    ex, ap = _ex(maki_cfg, answer=False)
    ident = ("app", "mail.exe", "Button", "Send", "")
    run = lambda hwnd, fn: ex.run("act_on_element", {**ARGS, "hwnd": hwnd}, fn, lambda _r: "changed",  # noqa: E731
                                  authorize=ALLOW, identity=lambda: ident)["receipt"]
    assert run(7, lambda **_k: {})["executed"]
    assert run(7, lambda **_k: {})["status"] == "denied" and len(ap.asked) == 1  # same window: a second send
    assert run(9, lambda **_k: {})["executed"]  # a new compose window: the next message, not a repeat
    run(11, _timeout)
    assert run(12, lambda **_k: {})["status"] == "denied"  # but an unresolved send is gated in every window


def test_a_recreated_confirmation_dialog_is_the_same_window_task(maki_cfg: Any, monkeypatch: Any) -> None:
    from maki.tools import screen
    monkeypatch.setattr(screen, "root_owner", lambda h: 7 if h in (7, 21, 22) else h)  # 21, 22: dialogs owned by 7
    ex, ap = _ex(maki_cfg, answer=False)
    ident = ("app", "shop.exe", "Button", "Pay", "")
    run = lambda hwnd: ex.run("act_on_element", {**ARGS, "hwnd": hwnd}, lambda **_k: {}, lambda _r: "changed",  # noqa: E731
                              authorize=ALLOW, identity=lambda: ident)["receipt"]
    assert run(21)["executed"]
    assert run(22)["status"] == "denied" and len(ap.asked) == 1 and "REPEAT" in ap.asked[0].summary


def test_two_processes_cannot_both_claim_an_unresolved_effect(tmp_path: Any) -> None:
    """Separate maki-tools processes share one journal: the second STARTED claim on the same key is refused."""
    path = tmp_path / "maki-effects.jsonl"
    a, b = effects.EffectJournal(path), effects.EffectJournal(path)  # two processes (distinct proc ids)
    a.record("k", "act_on_element", "app:x", effects.STARTED, strict=True)
    with pytest.raises(effects.DuplicateEffect):
        b.record("k", "act_on_element", "app:x", effects.STARTED, strict=True)
    b.sync()
    assert b.last["k"]["state"] == effects.STARTED
    a.record("k", "act_on_element", "app:x", effects.UNCERTAIN, why="timed out")
    b.sync()
    assert b.last["k"]["state"] == effects.UNCERTAIN  # unresolved stays visible to the other process
    a.record("k", "act_on_element", "app:x", effects.CANCELLED)
    b.sync()
    assert b.last["k"]["state"] == effects.UNCERTAIN  # cleanup never overwrites an unresolved state
    c = effects.EffectJournal(path)  # a restart still finds it
    assert c.last["k"]["state"] == effects.UNCERTAIN


def test_a_web_submit_is_one_effect_whichever_tool_does_it() -> None:
    page = "http://site/contact"
    fill = effects.submit_class("browser_fill", {"submit_ref": "e3"}, (page, "ident"))
    enter = effects.submit_class("browser_type", {"submit": True}, (page, "Message"))
    click = effects.submit_class("browser_click", {}, (page, "Send", "", True))
    assert fill == enter == click == f"web_submit:{page}"
    assert effects.submit_class("browser_click", {}, (page, "Close", "", False)) is None  # not a form submit
    assert effects.submit_class("browser_click", {}, (page, "Docs", "http://site/docs", False)) is None
    assert effects.submit_class("browser_type", {"submit": False}, (page, "Message")) is None


def test_a_confirmed_launch_in_a_new_request_is_not_a_repeat(maki_cfg: Any) -> None:
    """Milestone D: "open Calculator" asked again in a NEW request is a new task; inside one request it is a repeat.
    An unresolved launch still gates across requests."""
    from maki.barrier import begin_task
    ex, ap = _ex(maki_cfg, answer=False)
    launch = lambda fn: ex.run("launch_app", {"name": "calc"}, fn, lambda _r: "launched",  # noqa: E731
                               authorize=ALLOW)["receipt"]
    begin_task(maki_cfg.interrupt_barrier)
    assert launch(lambda **_k: {})["executed"]
    assert launch(lambda **_k: {})["status"] == "denied" and len(ap.asked) == 1  # same request: a second launch
    begin_task(maki_cfg.interrupt_barrier)
    assert launch(lambda **_k: {})["executed"] and len(ap.asked) == 1  # the user asked again: no repeat prompt
    begin_task(maki_cfg.interrupt_barrier)
    assert launch(_timeout)["status"] != "denied"
    begin_task(maki_cfg.interrupt_barrier)
    assert launch(lambda **_k: {})["status"] == "denied"  # unresolved: gated whatever the request


def test_save_dialog_button_identity_includes_the_file_name(maki_cfg: Any) -> None:
    """Milestone D: an unresolved Save of report.txt must not block Save As notes.txt; the same file stays gated."""
    ex, _ap = _ex(maki_cfg, answer=False)
    base = ("app", "notepad.exe", "Button", "Save", "1")
    run = lambda name, fn: ex.run("act_on_element", ARGS, fn, lambda _r: "changed", authorize=ALLOW,  # noqa: E731
                                  identity=lambda: (*base, name))["receipt"]
    run("report.txt", _timeout)
    assert run("notes.txt", lambda **_k: {})["executed"]
    assert run("report.txt", lambda **_k: {})["status"] == "denied"


def test_a_pre_dispatch_browser_failure_is_disproved_not_uncertain(maki_cfg: Any) -> None:
    """Milestone D: Playwright refusing before any input reached the page (wrong element kind) proves nothing was
    sent: the effect is DISPROVED and the page's submit class is not poisoned."""
    from maki.tools.browser import _pre_dispatch

    def bad(**_k: Any) -> dict[str, Any]:
        return _pre_dispatch(lambda: (_ for _ in ()).throw(
            RuntimeError("Error: Element is not an <input>, <textarea> or [contenteditable] element")))

    ex, _ap = _ex(maki_cfg)
    out = ex.run("browser_fill", {"fields": [["e3", "x"]], "submit_ref": "e4"}, bad, lambda _r: "ok",
                 authorize=ALLOW, identity=lambda: ("https://example.test/form", "button", "Update"))["receipt"]
    assert out["error"].startswith("NotApplied")
    assert {r["state"] for r in ex.effects.last.values()} == {effects.DISPROVED}
    assert ex.effects.gate_key("web_submit:https://example.test/form", "browser_click", {}, commit=True) is None


def test_a_failure_after_dispatch_stays_uncertain() -> None:
    from maki.tools.browser import _pre_dispatch
    with pytest.raises(TimeoutError):
        _pre_dispatch(lambda: (_ for _ in ()).throw(TimeoutError(
            "Timeout 8000ms exceeded.\n  - waiting for locator\n  - performing click action\n  - "
            "waiting for scheduled navigations to finish")))


def test_an_unknown_form_part_matches_any_form_on_the_page(tmp_path: Any) -> None:
    """Security review 24 Nov: a page-level submit (no form / a script send) and a form-keyed one on the same page
    may be the same submission, so each one's unresolved attempt is found from the other; two known forms never."""
    j = effects.EffectJournal(tmp_path / "maki-effects.jsonl")
    page = "web_submit:http://site/post"
    save, publish = f"{page}|POST http://site/save", f"{page}|POST http://site/publish"
    j.record(page, "browser_type", "t", effects.UNCERTAIN, why="enter in a chat box")
    assert [k for k, _ in j.unresolved_submits(save)] == [page]  # a form submit after an unresolved Enter
    j2 = effects.EffectJournal(tmp_path / "other.jsonl")
    j2.record(save, "browser_fill", "t", effects.UNCERTAIN)
    assert [k for k, _ in j2.unresolved_submits(page)] == [save]  # a formless submit after an unresolved form one
    assert j2.unresolved_submits(publish) == []  # Save and Publish stay apart (memT)
    assert [k for k, _ in j2.unresolved_submits(save, True)] == [save]
    j2.record(save, "browser_fill", "t", effects.CONFIRMED)
    assert j2.unresolved_submits(page) == []


def _unverified(_r: dict[str, Any]) -> str:
    raise RuntimeError("field read-back did not match")


def test_setting_the_same_field_value_again_is_a_safe_retry_when_unresolved(maki_cfg: Any) -> None:
    ex, ap = _ex(maki_cfg)
    field = {"hwnd": 7, "element_id": "e3", "element_name": "Name", "action": "set_text", "text": "Avery"}
    # the set returned and showed no other effect, but its value was not verified: unresolved, same end state
    ex.run("act_on_element", field, lambda **_k: {"now": "Av"}, _unverified, authorize=ALLOW)
    calls: list[int] = []
    out = _act(ex, lambda **_k: calls.append(1) or {}, field | {"element_id": "e9"})
    assert calls == [1] and out["status"] == "verified" and not ap.asked  # same final state: no repeat gate
    assert "safe retry of unconfirmed receipt" in out["reason"]  # recorded as a retry, not as a fresh action


def test_a_field_set_that_timed_out_is_reconciled_not_retried(maki_cfg: Any) -> None:
    """A raise/timeout loses what the part that ran did (an autosave, a flip): not a safe retry."""
    ex, _ = _ex(maki_cfg)
    field = {"hwnd": 7, "element_id": "e3", "element_name": "Name", "action": "set_text", "text": "Avery"}
    _act(ex, _timeout, field)
    out = _act(ex, lambda **_k: {}, field)
    assert out["status"] == "denied" and effects.UNSAFE_REPEAT in out["reason"]


def test_a_crash_after_start_is_reconciled_even_for_a_field_set(tmp_path: Any) -> None:
    j = effects.EffectJournal(tmp_path / "e.jsonl")
    j.record("k", "act_on_element", "t", effects.STARTED, receipt="r1", strict=True, idempotent=True)
    gate = effects.EffectJournal(tmp_path / "e.jsonl").gate_key(  # restart: STARTED -> uncertain
        "k", "act_on_element", {"action": "set_text", "text": "x"}, "")
    assert gate is not None and gate[0] in ("deny", "confirm")
    with pytest.raises(effects.DuplicateEffect):  # and a second process cannot claim past an in-flight set
        effects.EffectJournal(tmp_path / "e.jsonl").record("k", "act_on_element", "t", effects.STARTED,
                                                          receipt="r2", strict=True, idempotent=True)


@pytest.mark.parametrize("sent", [{"sent_requests": [{"method": "POST", "url": "https://x/save"}]},
                                  {"page": {"sent_requests": [{"method": "POST", "url": "https://x/save"}]}}])
def test_a_field_set_that_also_sent_data_is_reconciled_not_retried(maki_cfg: Any, sent: dict[str, Any]) -> None:
    """Idempotent by its args, but the page sent data when the value changed (auto-save): a repeat could send it
    again, so it gets the uncertain-effect reconciliation (deny until observed), never a silent retry. Review
    4 Dec: data sent while the page it led to was read counts too."""
    ex, ap = _ex(maki_cfg)
    field = {"hwnd": 7, "element_id": "e3", "element_name": "Name", "action": "set_text", "text": "Avery"}
    _act(ex, lambda **_k: sent, field)
    calls: list[int] = []
    out = _act(ex, lambda **_k: calls.append(1) or {}, field)
    assert calls == [] and out["status"] == "denied" and effects.UNSAFE_REPEAT in out["reason"] and not ap.asked


@pytest.mark.parametrize("res", [{"new_windows": [{"hwnd": 9}]}, {"closed_windows": [{"hwnd": 9}]},
                                 {"foreground_changed": True}, {"flip": True}, {"fields": [{"flip": True}]},
                                 {"sent_requests": [{}]}, {"page": {"sent_requests": [{}]}}])
def test_consequential_results(res: dict[str, Any]) -> None:
    assert effects.consequential(res)
    assert not effects.consequential({"now": "x", "fields": [{"flip": False}]}) and not effects.consequential(None)


def test_old_unresolved_records_without_same_end_fail_closed(tmp_path: Any) -> None:
    j = effects.EffectJournal(tmp_path / "e.jsonl")
    j.record("k", "act_on_element", "t", effects.UNCERTAIN, receipt="r1")
    raw = (tmp_path / "e.jsonl").read_text(encoding="utf-8").replace(', "same_end": false', "")
    (tmp_path / "e.jsonl").write_text(raw, encoding="utf-8")
    gate = effects.EffectJournal(tmp_path / "e.jsonl").gate_key(
        "k", "act_on_element", {"action": "set_text", "text": "x"}, "")
    assert gate is not None and gate[0] in ("deny", "confirm")


@pytest.mark.parametrize(("tool", "args", "same_end"), [
    ("act_on_element", {"action": "set_text", "text": "x"}, True),
    ("act_on_element", {"action": "select"}, True),
    ("act_on_element", {"action": "select", "element_name": "Send"}, False),  # a select that may commit
    ("act_on_element", {"action": "toggle", "text": "on"}, False),  # reads then flips: a late press + retry flips back
    ("act_on_element", {"action": "toggle"}, False),
    ("act_on_element", {"action": "invoke"}, False),
    ("browser_type", {"text": "a"}, True),
    ("browser_type", {"text": "a", "submit": True}, False),
    ("browser_fill", {"fields": []}, True),
    ("browser_fill", {"fields": [], "submit_ref": "e4"}, False),
    ("browser_click", {"ref": "e1"}, False),
    ("edit_text_file", {"path": "a"}, False),
])
def test_idempotence_follows_the_action_not_just_the_tool(tool: str, args: dict[str, Any], same_end: bool) -> None:
    assert effects.is_idempotent(tool, args) is same_end


def test_a_press_that_timed_out_still_blocks_a_repeat_press(maki_cfg: Any) -> None:
    ex, _ = _ex(maki_cfg)
    press = ARGS | {"action": "invoke"}
    _act(ex, _timeout, press)
    out = _act(ex, lambda **_k: {}, press)
    assert out["status"] == "denied" and effects.UNSAFE_REPEAT in out["reason"]


def test_a_refusal_before_acting_is_disproved_and_retry_is_free(maki_cfg: Any) -> None:
    ex, ap = _ex(maki_cfg)

    def refused(**_k: Any) -> dict[str, Any]:
        raise effects.NotApplied("nothing was done: element changed; observe again")
    first = _act(ex, refused)
    calls: list[int] = []
    out = _act(ex, lambda **_k: calls.append(1) or {})
    assert first["status"] == "failed" and calls == [1] and out["status"] == "verified" and not ap.asked


def test_edit_whose_old_text_is_missing_is_not_applied(tmp_path: Any) -> None:
    from maki.tools.workspace import edit_text_file
    f = tmp_path / "a.txt"
    f.write_text("hello", encoding="utf-8")
    with pytest.raises(effects.NotApplied):
        edit_text_file(f, "absent", "x", tmp_path)
    with pytest.raises(effects.NotApplied):
        edit_text_file(tmp_path / "missing.txt", "a", "b", tmp_path)
    assert f.read_text(encoding="utf-8") == "hello"


def test_an_archived_journal_resets_a_long_lived_server_too(maki_cfg: Any) -> None:
    """Live: the eval gateway keeps one maki-tools server for the whole run; archiving the journal between
    scenarios left that server's memory gating the next scenario's first press as a REPEAT."""
    ex, _ = _ex(maki_cfg)
    _act(ex, _timeout)
    assert _act(ex, lambda **_k: {})["status"] == "denied"
    ex.effects.path.unlink()  # the harness archives the journal away
    calls: list[int] = []
    assert _act(ex, lambda **_k: calls.append(1) or {})["executed"] and calls == [1]


def test_a_new_request_after_an_observed_uncertain_effect_is_not_a_repeat(tmp_path: Any) -> None:
    """Live 5 Dec (procedural transfer): task A's menu invoke / Apply ended uncertain, A observed the window and
    was verified; task B (a new user request) doing the same action was asked 'REPEAT?' and refused. As for a
    confirmed effect, a new request after an observation is new intent. Never observed: still gated."""
    j = effects.EffectJournal(tmp_path / "e.jsonl")
    args = {"element_name": "Apply", "action": "invoke"}
    key = effects.effect_key("act_on_element", args)
    j.record(key, "act_on_element", "app:x", effects.UNCERTAIN, why="timed out", task="A")
    assert j.gate_key(key, "act_on_element", args, task="B")[0] == "deny"  # nobody looked: may have happened
    j.observed("app:x", "list_windows", "A")
    assert j.gate_key(key, "act_on_element", args, task="B")[0] == "confirm"  # a vague look: still asked
    j.observed("app:x", "ui_elements", "B")
    assert j.gate_key(key, "act_on_element", args, task="B")[0] == "confirm"  # looked only in the new request
    j.observed("app:x", "ui_elements", "A")
    assert j.gate_key(key, "act_on_element", args, task="A")[0] == "confirm"  # same request: still a repeat
    assert j.gate_key(key, "act_on_element", args, task="B") is None  # new request, A looked at the app since
    assert j.gate_key(key, "act_on_element", args, task="")[0] == "confirm"  # no request identity: no exemption
    web = "web_submit:http://site/form"  # security review 5 Dec: a web submit nobody saw land is never exempt
    j.record(web, "browser_fill", "app:x", effects.UNCERTAIN, why="page sent data", task="A")
    j.observed("app:x", "ui_elements", "A")
    assert j.gate_key(web, "browser_fill", {"submit_ref": "e1"}, task="B")[0] == "confirm"


def test_a_background_desktop_lookup_is_not_an_observation_of_the_users_desktop() -> None:
    """Security review 5 Dec: launch_app's already-open seat lookup must not soften an unresolved desktop launch."""
    assert effects.target_of("list_windows", {"launch_app": "jotter"}, None) == "seat"
    assert effects.target_of("list_windows", {}, None) == "desktop"
