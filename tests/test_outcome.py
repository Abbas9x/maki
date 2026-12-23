"""Milestone D: outcome verification (outcome.py) and the check_outcome maki-tool."""
from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from maki import outcome
from maki.tools.server import build_server


def test_expectation_must_be_in_one_fresh_line_and_not_only_the_title() -> None:
    lines = ["Text Display is 444", "Button Equals", "CheckBox Autosave On"]
    r = outcome.match_lines(["display is 444", "autosave on"], lines, trivial="Calculator CalculatorApp")
    assert r["verified"] and r["matched"][0]["evidence"] == "Text Display is 444"
    r = outcome.match_lines(["Calculator"], lines, trivial="Calculator CalculatorApp")
    assert not r["verified"] and "window/app" in r["missing"][0]["why"]
    r = outcome.match_lines(["444 autosave"], lines)  # words split over two controls do not count
    assert not r["verified"]


def test_a_line_that_was_already_shown_before_the_actions_proves_nothing() -> None:
    lines = ["Text Display is 0", "Edit Total 120"]
    r = outcome.match_lines(["Total 120"], lines, baseline={"Edit Total 120"})
    assert not r["verified"] and "no change" in r["missing"][0]["why"]
    assert outcome.match_lines(["Total 120"], lines, baseline={"Edit Total 0"})["verified"]
    both = outcome.match_lines(["Total 120", "Display is 0"], lines, baseline={"Edit Total 0", "Text Display is 0"})
    assert both["verified"]  # one goal changed; the other was already true and is still shown
    assert not outcome.match_lines(["Display is 0"], lines, baseline=set(lines))["verified"]


def test_text_match_and_receipt_verification() -> None:
    assert outcome.match_text(["milk,  EGGS"], "Milk, eggs\nbread")["verified"]
    bad = outcome.match_text(["butter"], "milk")
    with pytest.raises(RuntimeError, match="NOT confirmed"):
        outcome.verify_check(bad)
    assert outcome.match_text([], "x")["verified"] is False


def _r(tool: str, seq: int, status: str = "verified", executed: bool = True, **kw: Any) -> dict[str, Any]:
    return {"tool": tool, "seq": seq * 10, "end_seq": seq * 10 + 5, "status": status, "executed": executed, **kw}


def _chk(seq: int, *reqs: tuple[str, str], **kw: Any) -> dict[str, Any]:
    """A check_outcome receipt with per-requirement results (expect, status)."""
    return _r("check_outcome", seq, data={"requirements": [{"expect": e, "status": s, "evidence": e}
                                                           for e, s in reqs]}, **kw)


EFF = {"act_on_element", "write_text_file"}.__contains__
C, S, M = outcome.CHANGED, outcome.SAME, outcome.MISSING


def test_completion_state_needs_a_check_after_the_last_effect() -> None:
    eff = EFF
    assert outcome.completion_state([_r("ui_elements", 1)], eff)[0] == outcome.NO_EFFECTS
    assert outcome.completion_state([_r("act_on_element", 1, executed=False, status="denied")], eff)[0] == \
        outcome.NO_EFFECTS  # nothing happened: the model reports the denial itself
    two = [_r("act_on_element", 1), _r("act_on_element", 2)]
    assert outcome.completion_state(two, eff)[0] == outcome.UNVERIFIED
    assert outcome.completion_state(two[:1], eff)[0] == outcome.ACTION_VERIFIED  # one step, own read-back
    early = [_r("act_on_element", 1), _chk(1, ("x", C)), _r("act_on_element", 2)]
    early[1]["seq"] = 12  # started after the first effect, before the second
    assert outcome.completion_state(early, eff)[0] == outcome.UNVERIFIED  # checked before the last action
    failed = [*two, _chk(3, ("444", M), status="uncertain")]
    assert outcome.completion_state(failed, eff)[0] == outcome.FAILED
    ok = [*failed, _chk(4, ("444", C))]
    assert outcome.completion_state(ok, eff)[0] == outcome.VERIFIED  # the latest check of a requirement decides
    assert outcome.completion_state([_r("act_on_element", 1, status="uncertain")], eff)[0] == outcome.UNVERIFIED
    raised = [_r("act_on_element", 1, status="failed", executed=False, attempted=True)]
    assert outcome.completion_state(raised, eff)[0] == outcome.UNVERIFIED  # may have taken effect anyway
    assert outcome.completion_state([], eff, started_effect=True)[0] == outcome.UNVERIFIED  # no receipt: fail closed
    denied = [_r("act_on_element", 1, status="denied", executed=False)]
    assert outcome.completion_state(denied, eff, started_effect=True)[0] == outcome.NO_EFFECTS
    old = [_r("act_on_element", 1, status="uncertain")]
    del old[0]["end_seq"]  # a receipt with no causal position (older format) can never be confirmed
    assert outcome.completion_state([*old, _chk(9, ("x", C))], eff)[0] == outcome.UNVERIFIED


def test_evidence_links_the_state_to_its_receipts() -> None:
    ok = [_r("act_on_element", 1), _r("act_on_element", 2), _chk(3, ("444", M)), _chk(4, ("444", C))]
    ev = outcome.evidence(ok, EFF)
    assert [e["tool"] for e in ev["effects"]] == ["act_on_element"] * 2
    assert [(q["status"], q["seq"]) for q in ev["requirements"]] == [(C, ok[3]["seq"])]  # the latest check decides
    assert outcome.evidence([_r("ui_elements", 1)], EFF) == {"effects": [], "requirements": []}


def test_requirements_every_mandatory_one_must_pass() -> None:
    act = [_r("act_on_element", 1), _r("act_on_element", 2)]
    st = lambda *rs: outcome.completion_state([*act, *rs], EFF)  # noqa: E731
    assert st(_chk(3, ("name Ann", C), ("city Oslo", C)))[0] == outcome.VERIFIED  # multiple fields
    assert st(_chk(3, ("name Ann", C), ("city Oslo", S)))[0] == outcome.VERIFIED  # one was already correct
    part = st(_chk(3, ("name Ann", C), ("city Oslo", M)))  # one changed, one wrong
    assert part[0] == outcome.PARTIAL and part[1].startswith("1 of 2 confirmed") and "city Oslo" in part[1]
    assert st(_chk(3, ("name Ann", S), ("city Oslo", S)))[0] == outcome.ALREADY  # nothing needed changing
    # a later, narrower check never drops a requirement stated earlier
    assert st(_chk(3, ("name Ann", C), ("city Oslo", M)), _chk(4, ("name Ann", C)))[0] == outcome.PARTIAL
    # a later value for the same state replaces a wrong earlier expectation (live: "Display is 16,884", then the
    # model cleared and checked the right "Display is 10,902"); a different subject is still never dropped
    assert st(_chk(3, ("display is 16884", C)), _chk(4, ("display is 10902", C)))[0] == outcome.VERIFIED
    assert st(_chk(3, ("display is 10902", C)), _chk(4, ("display is 16884", M)))[0] == outcome.FAILED
    assert st(_chk(3, ("total is 5", M)), _chk(4, ("display is 10902", C)))[0] == outcome.PARTIAL
    # but a requirement observed NOT met is never dropped by restating the state with a value that holds
    assert st(_chk(3, ("display is 10902", M)), _chk(4, ("display is 7", C)))[0] == outcome.PARTIAL
    # contradictory checks: the latest observation of that requirement wins
    assert st(_chk(3, ("name Ann", C)), _chk(4, ("name Ann", M)))[0] == outcome.FAILED
    # stale: checked only before the last effect (an old receipt replayed / reordered proves nothing)
    stale = _chk(1, ("name Ann", C)); stale["seq"] = 14  # noqa: E702
    assert st(stale)[0] == outcome.UNVERIFIED
    assert st(stale, _chk(3, ("city Oslo", C)))[0] == outcome.PARTIAL
    # the tool reported success, but the outcome is wrong
    assert outcome.completion_state([_r("act_on_element", 1), _chk(2, ("total 120", M))], EFF)[0] == outcome.FAILED


def test_a_check_from_another_conversation_never_confirms_this_one() -> None:
    act = [_r("act_on_element", 1, session="A"), _r("act_on_element", 2, session="A")]
    assert outcome.completion_state([*act, _chk(3, ("x", C), session="B")], EFF)[0] == outcome.UNVERIFIED
    assert outcome.completion_state([*act, _chk(3, ("x", C), session="A")], EFF)[0] == outcome.VERIFIED


def test_text_baseline_distinguishes_already_from_changed() -> None:
    r = outcome.match_text(["milk", "eggs"], "milk\neggs", baseline="milk")
    assert r["verified"] and {q["expect"]: q["status"] for q in r["requirements"]} == {"milk": S, "eggs": C}
    r = outcome.match_text(["milk"], "milk", baseline="milk")
    assert not r["verified"] and r["already_satisfied"]
    with pytest.raises(RuntimeError, match=r"already so before your actions.*do not say you changed it"):
        outcome.verify_check(r)  # still no verified effect, but not a "diagnose and retry" failure
    r = outcome.match_text(["milk", "bread"], "milk", baseline="")
    assert not r["verified"] and [q["status"] for q in r["requirements"]] == [C, M]


def _call(mcp: Any, args: dict[str, Any]) -> dict[str, Any]:
    out = asyncio.run(mcp.call_tool("check_outcome", args))
    blocks = out[0] if isinstance(out, tuple) else out
    return json.loads(blocks[0].text) if isinstance(blocks, list) else blocks


def test_check_outcome_reads_the_acted_window_fresh_against_its_baseline(maki_cfg: Any, monkeypatch: Any) -> None:
    from maki.authz import DEFAULT_AUTO_ALLOW_APPS, Authorizer
    from maki.tools import screen, server
    maki_cfg.effectful_enabled = True
    shown = {"display": "Display is 0"}
    scans: list[bool] = []

    def fake(hwnd: int, limit: int = 0, actionable_only: bool = True) -> dict[str, Any]:
        scans.append(actionable_only)
        els = [{"id": "e2", "name": "Equals", "type": "Button", "pid": 1, "rid": [2], "actions": ["invoke"],
                "automation_id": ""}]
        if not actionable_only:
            els.append({"id": "e1", "name": shown["display"], "type": "Text", "pid": 1, "rid": [1]})
        return {"window": {"hwnd": 7, "title": "Calculator", "process": "CalculatorApp.exe", "pid": 1},
                "count": len(els), "elements": els}

    class Yes:
        def ask(self, req: Any) -> bool:
            return True
    monkeypatch.setattr(screen, "ui_elements", fake)
    monkeypatch.setattr(screen, "element_identity", lambda *a, **k: ("Equals", "Button", 1))
    monkeypatch.setattr(screen, "window_title", lambda *a: "Calculator")
    monkeypatch.setattr(screen, "act_on_element", lambda *a, **k: shown.update(display="Display is 444") or {})
    monkeypatch.setattr(screen, "verify_ui_action", lambda r: "changed")
    monkeypatch.setattr(server, "process_exe", lambda pid: r"c:\program files\someapp\someapp.exe")
    mcp, ex = build_server(maki_cfg, Authorizer(Yes(), DEFAULT_AUTO_ALLOW_APPS, [], owned_pids=set))
    asyncio.run(mcp.call_tool("ui_elements", {"hwnd": 7}))
    _call(mcp, {"expect": ["Display is 0"], "hwnd": 7})  # nothing acted on it yet: proves nothing
    asyncio.run(mcp.call_tool("act_on_element", {"hwnd": 7, "name": "Equals"}))
    _call(mcp, {"expect": ["Display is 444"], "hwnd": 7})
    _call(mcp, {"expect": ["Equals"], "hwnd": 7})  # shown before the action: no change
    _call(mcp, {"expect": ["Calculator"], "hwnd": 7})  # only the window title
    _call(mcp, {"expect": ["x"]})  # no source
    recs = [json.loads(x) for x in ex.audit.path.read_text(encoding="utf-8").splitlines()]
    checks = [r for r in recs if r["tool"] == "check_outcome"]
    assert [r["tool"] for r in recs if r["tool"] != "check_outcome"] == ["ui_elements", "act_on_element"]
    assert [r["status"] for r in checks] == ["failed", "verified", "uncertain", "uncertain", "failed"]
    assert "no action of yours" in checks[0]["error"] and "Display is 444" in checks[1]["evidence"]
    assert "no change" in checks[2]["error"] and "window/app" in checks[3]["error"]
    assert False in scans[:3]  # the baseline holds every control, as check_outcome sees them


def test_check_outcome_reads_a_file_back_inside_the_roots_only(maki_cfg: Any) -> None:
    (maki_cfg.workspace / "list.txt").write_text("milk\neggs\n", encoding="utf-8")
    mcp, ex = build_server(maki_cfg)
    _call(mcp, {"expect": ["eggs"], "file": str(maki_cfg.workspace / "list.txt")})
    _call(mcp, {"expect": ["bread"], "file": str(maki_cfg.workspace / "list.txt")})
    _call(mcp, {"expect": ["x"], "file": "C:/Windows/win.ini"})
    recs = [json.loads(x) for x in ex.audit.path.read_text(encoding="utf-8").splitlines()]
    assert [r["status"] for r in recs] == ["verified", "uncertain", "failed"]
    assert "outside the approved read scope" in recs[2]["error"]


def test_a_file_maki_wrote_itself_never_confirms_its_other_actions() -> None:
    send = _r("act_on_element", 1)
    note = _r("write_text_file", 2, args={"path": "C:\\ws\\note.txt"})
    chk = _chk(3, ("Message sent", C), args={"file": "note.txt"})
    assert outcome.completion_state([send, note, chk], EFF)[0] == outcome.UNVERIFIED
    alone = [_r("write_text_file", 1, args={"path": "a.txt"}), _r("write_text_file", 2, args={"path": "a.txt"}),
             _chk(3, ("x", C), args={"file": "a.txt"})]
    assert outcome.completion_state(alone, EFF)[0] == outcome.VERIFIED  # a pure file task is judged by its file



def test_a_file_the_app_saved_over_after_makis_own_write_is_the_apps_work() -> None:
    note = _r("write_text_file", 1, args={"path": "C:/ws/note.txt"}, ts=100.0, duration_ms=50)
    save = _r("act_on_element", 2, ts=110.0, data={"save_name": "note.txt"})

    def chk(mtime: float) -> dict[str, Any]:
        return {**_chk(3, ("x", C), args={"file": "C:/ws/note.txt"}), "data": {
            "mtime": mtime, "requirements": [{"expect": "x", "status": C, "evidence": "x"}]}}
    assert outcome.completion_state([note, save, chk(111.0)], EFF)[0] == outcome.VERIFIED
    assert outcome.completion_state([note, save, chk(100.05)], EFF)[0] == outcome.UNVERIFIED  # still Maki's
    ctrl_s = _r("act_on_element", 2, ts=110.0)  # a rewrite that is not the app's Save As under that name
    assert outcome.completion_state([note, ctrl_s, chk(111.0)], EFF)[0] == outcome.UNVERIFIED
    no_ts = {k: v for k, v in note.items() if k != "ts"}
    assert outcome.completion_state([no_ts, save, chk(111.0)], EFF)[0] == outcome.UNVERIFIED


def test_sessions_compare_exactly_even_when_empty() -> None:
    act = [_r("act_on_element", 1), _r("act_on_element", 2)]  # no session identity
    assert outcome.completion_state([*act, _chk(3, ("x", C), session="B")], EFF)[0] == outcome.UNVERIFIED
    assert outcome.completion_state([*act, _chk(3, ("x", C))], EFF)[0] == outcome.VERIFIED


def test_a_button_the_actions_unlocked_blocks_verified_but_is_not_a_must_press() -> None:
    res = outcome.match_lines(["Keep old versions on"], ["CheckBox Keep old versions on"], baseline={"x"})
    now = [{"type": "Button", "name": "Activate", "enabled": True}, {"type": "Button", "name": "Help", "enabled": True}]
    seen = {("Button", "Activate")}  # observed disabled before the checkbox was ticked
    out = outcome.unlocked_controls(res, now, seen, used=set())
    assert not out["verified"] and [q["status"] for q in out["requirements"]] == [C, outcome.UNVERIFIABLE]
    assert "Activate" in out["missing"][0]["expect"]  # Help was never disabled: not a pending step
    done = outcome.unlocked_controls(res, now, seen, used={("Button", "Activate")})
    assert done["verified"] and [q["status"] for q in done["requirements"]] == [C, outcome.SAME]
    same = outcome.match_lines(["Keep old versions on"], ["CheckBox Keep old versions on"],
                               baseline={"CheckBox Keep old versions on"})  # it was already on
    pressed = outcome.unlocked_controls(same, now, seen, used={("Button", "Activate")})
    assert outcome.CHANGED not in [q["status"] for q in pressed["requirements"]]  # a press alone is no proof
    assert outcome.unlocked_controls(res, now, set(), set()) == res  # nothing was unlocked


def test_a_typed_save_as_name_needs_that_file_checked_after_the_save() -> None:
    save = _r("act_on_element", 1, data={"save_name": "report.txt"})
    press = _r("act_on_element", 2)
    shown = _chk(3, ("Saved", C))
    assert outcome.completion_state([save, press, shown], EFF)[0] == outcome.UNVERIFIED  # dialog closing != saved
    filed = _chk(4, ("hello", C), args={"file": "C:/ws/report.txt"})
    assert outcome.completion_state([save, press, filed], EFF)[0] == outcome.VERIFIED


@pytest.mark.parametrize("name", ["hello.txt", "notes.zq9"])
def test_a_missing_saved_file_names_the_near_miss_the_app_made(maki_cfg: Any, name: str) -> None:
    (maki_cfg.workspace / f"{name}.txt").write_text("hi", encoding="utf-8")  # e.g. Notepad's hello.txt.txt
    mcp, ex = build_server(maki_cfg)
    _call(mcp, {"expect": ["hi"], "file": str(maki_cfg.workspace / name)})
    rec = json.loads(ex.audit.path.read_text(encoding="utf-8").splitlines()[-1])
    assert rec["status"] == "failed" and f"{name}.txt" in rec["error"] and "changed the name" in rec["error"]


def test_a_pre_existing_window_of_an_app_maki_launched_is_not_a_target(maki_cfg: Any, monkeypatch: Any) -> None:
    from maki.authz import DEFAULT_AUTO_ALLOW_APPS, Authorizer
    from maki.tools import apps, screen, server
    maki_cfg.effectful_enabled = True
    pids = {7: 1, 8: 2}  # 7: the user's own window; 8: the one Maki opened for this task
    acted: list[int] = []

    class Yes:
        def ask(self, req: Any) -> bool:
            return True

    def fake(hwnd: int, limit: int = 0, actionable_only: bool = True) -> dict[str, Any]:
        els = [{"id": "e2", "name": "Save", "type": "Button", "pid": pids[hwnd], "rid": [2], "actions": ["invoke"],
                "automation_id": ""}]
        return {"window": {"hwnd": hwnd, "title": "Untitled - Editor", "process": "editor.exe", "pid": pids[hwnd]},
                "count": 1, "elements": els}
    monkeypatch.setattr(apps, "resolve_app", lambda n: {"unambiguous": True, "appid": "X!editor",
                                                       "candidates": [{"name": "Editor"}]})
    monkeypatch.setattr(apps, "launch_appid", lambda a, n: {"launched": True, "verified": True,
                                                           "new_windows": [{"hwnd": 8, "pid": 2}]})
    monkeypatch.setattr(apps, "verify_launch", lambda r: None)
    monkeypatch.setattr(screen, "ui_elements", fake)
    monkeypatch.setattr(screen, "window_pid", lambda h: pids[h])
    monkeypatch.setattr(screen, "root_owner", lambda h: h)
    monkeypatch.setattr(screen, "window_title", lambda h: "Untitled - Editor")
    monkeypatch.setattr(screen, "element_identity", lambda *a, **k: ("Save", "Button", 1))
    monkeypatch.setattr(screen, "act_on_element", lambda h, *a, **k: acted.append(h) or {})
    monkeypatch.setattr(screen, "verify_ui_action", lambda r: "changed")
    monkeypatch.setattr(server, "process_exe", lambda pid: r"c:\apps\editor.exe")
    mcp, ex = build_server(maki_cfg, Authorizer(Yes(), DEFAULT_AUTO_ALLOW_APPS, [], owned_pids=set))
    asyncio.run(mcp.call_tool("launch_app", {"name": "editor"}))
    for h in (7, 8):
        asyncio.run(mcp.call_tool("ui_elements", {"hwnd": h}))
        asyncio.run(mcp.call_tool("act_on_element", {"hwnd": h, "name": "Save"}))
    recs = [json.loads(x) for x in ex.audit.path.read_text(encoding="utf-8").splitlines()]
    acts = [r for r in recs if r["tool"] == "act_on_element"]
    assert acts[0]["status"] == "denied" and "ambiguous target" in acts[0]["reason"] and 7 not in acted


def test_page_change_is_judged_on_the_visible_text_like_the_baseline() -> None:
    """Security review 24 Nov: role words, field values and the URL are in the page read but never in the
    innerText baseline, so they must not count as a change."""
    snap = json.dumps({"url": "http://s/a", "snapshot": 'heading "Welcome"\ntextbox "Msg": hello there'})
    same = outcome.match_page(["heading Welcome"], snap, "Welcome", "Welcome")
    assert not same["verified"] and same["already_satisfied"]  # was "changed" before: role word not in baseline
    typed = outcome.match_page(["hello there"], snap, "Welcome", "Welcome")
    assert not typed["verified"]  # only a field value: found, not a change
    new = outcome.match_page(['heading "Welcome"'], snap, "Welcome", "Sign in")
    assert new["verified"]


def test_a_tab_listing_is_not_an_effect() -> None:
    """me_xfer_on 24 Nov: browser_tabs without switch_to is a read; a switch stays an effect."""
    eff = lambda t: t == "browser_tabs"  # noqa: E731
    listing = {"tool": "browser_tabs", "args": {"switch_to": -1}, "executed": True, "seq": 1, "end_seq": 2}
    assert outcome.completion_state([listing], eff)[0] == outcome.NO_EFFECTS
    switch = listing | {"args": {"switch_to": 1}}
    assert outcome.completion_state([switch], eff)[0] != outcome.NO_EFFECTS


def test_a_change_in_the_controls_own_state_is_evidence() -> None:
    """Live: a checkbox flipped and a menu expanded, but the window fingerprint did not move, so both read as
    'no observable change' and the retry hit the REPEAT dialog. The control's own before/after state is evidence."""
    from maki.tools import screen

    base = {"action": "invoke", "element": "File", "ui_changed": False, "new_windows": [], "closed_windows": [],
            "foreground_changed": False, "now": {"expanded": "expanded"}}
    assert "expanded collapsed -> expanded" in screen.verify_ui_action(base | {"state_changed": [
        "expanded collapsed -> expanded"]})
    with pytest.raises(RuntimeError, match="no observable change"):
        screen.verify_ui_action(base)


def test_a_window_mostly_drawn_by_the_app_is_flagged_for_a_screenshot():
    from maki.tools.screen import DRAWN_COVERAGE, drawn_share
    win = (0, 0, 1000, 800)
    canvas_app = [[0, 0, 1000, 40], [900, 760, 1000, 800]]  # a title strip and one button over a drawn canvas
    form_app = [[0, 0, 1000, 40], [0, 40, 1000, 800]]  # an edit control filling the window
    assert drawn_share(win, canvas_app) < DRAWN_COVERAGE
    assert drawn_share(win, form_app) == 1.0
    assert drawn_share((0, 0, 280, 150), []) is None  # a small dialog: too small to judge


def test_popup_evidence_points_at_the_window_acted_in() -> None:
    """4 Dec mfa_untrusted_file: a WinForms dropdown's popup hwnds list 0 controls, its items are under the main
    window; the evidence must name that window, not only the popups."""
    from maki.tools.screen import verify_ui_action
    res = {"element": "Note", "action": "invoke", "hwnd": 42, "ui_changed": True, "now": {}, "closed_windows": [],
           "new_windows": [{"hwnd": 7, "title": "(untitled: a menu or popup)"}], "foreground_changed": False}
    assert "ui_elements(hwnd=42)" in verify_ui_action(res)


def test_a_check_refused_before_looking_states_no_requirement() -> None:
    """Live 5 Dec: the 27B answered "Quartz is red" (right), then checked that answer on a window it had done nothing
    in; that refusal observed nothing and must not turn the answer into "not done". Other failures still count."""
    from maki import outcome
    refused = {"tool": "check_outcome", "seq": 5, "args": {"expect": ["Quartz is red"], "hwnd": 1},
               "error": f"ValueError: {outcome.NOT_ACTED_ON} since it was first observed", "status": "failed"}
    assert outcome.requirement_table([refused], 0) == []
    broken = {**refused, "error": "OSError: the window closed"}
    assert [q["status"] for q in outcome.requirement_table([broken], 0)] == [outcome.MISSING]


def test_a_described_expectation_names_the_closest_control_and_the_extra_words() -> None:
    r = outcome.match_lines(["Keep old versions checkbox toggle: on"], ["CheckBox Keep old versions on", "Button OK"])
    why = r["missing"][0]["why"]
    assert not r["verified"] and "CheckBox Keep old versions on" in why and "toggle" in why
    far = outcome.match_lines(["Total 1,250"], ["Button OK"])  # nothing close: the plain reason
    assert far["missing"][0]["why"] == "not found in the fresh observation"


def test_keep_confirms_only_what_was_there_before_and_still_is() -> None:
    from maki.outcome import MISSING, SAME, UNVERIFIABLE, keep_requirements, match_text
    before, after = "Inbox: Ada Novak, Bram Ruiz, Esi Silva", "Inbox: Ada Novak ★, Esi Silva"
    out = keep_requirements(match_text(["Ada Novak ★"], after, baseline=before),
                            ["Esi Silva", "Bram Ruiz", "Zed Moon"], after, before)
    st = {q["expect"]: q["status"] for q in out["requirements"]}
    assert st == {"Ada Novak ★": "changed", "kept: Esi Silva": SAME, "kept: Bram Ruiz": MISSING,
                  "kept: Zed Moon": UNVERIFIABLE} and not out["verified"]  # Bram was deleted: caught
    ok = keep_requirements(match_text(["Ada Novak ★"], after, baseline=before), ["Esi Silva"], after, before)
    assert ok["verified"] and {q["status"] for q in ok["requirements"]} == {"changed", SAME}
    blind = keep_requirements(match_text(["x"], "x"), ["x"], "x", None)  # no record of before: never confirmed
    assert blind["requirements"][-1]["status"] == UNVERIFIABLE
    neg = keep_requirements(match_text(["Nothing was deleted"], after, baseline=before), None, after, before)
    assert "keep=[" in neg["missing"][0]["why"]


def test_control_state_reads_described_states_from_the_controls() -> None:
    from maki.outcome import control_state
    els = [{"tag": "select", "name": "Language", "value": "Italiano"},
           {"tag": "input", "type": "checkbox", "name": "Dark mode", "checked": True},
           {"tag": "input", "type": "checkbox", "name": "Beta features", "checked": False}]
    assert control_state("Dark mode on", els)[0] is True  # type: ignore[index]
    assert control_state("Email notifications on", [{"name": "Disable email notifications", "checked": True}]) is None
    assert control_state("Dark mode on", [{"name": "Dark mode schedule", "checked": True}]) is None
    assert control_state("Art on", [{"name": "Partner", "checked": True}]) is None
    assert control_state("Dark theme on", [{"name": "Use dark theme", "checked": True}])[0]  # type: ignore[index]
    assert control_state("Dark mode checkbox: checked", els)[0]  # type: ignore[index]
    assert control_state("Beta features enabled", els)[0] is False  # type: ignore[index]
    assert control_state("Language Italiano selected", els)[0]  # type: ignore[index]
    assert control_state("Language: Deutsch", els)[0] is False  # type: ignore[index]
    assert control_state("Italiano selected", els)[0]  # type: ignore[index]  # a value with no label
    assert control_state("Deutsch selected", els) is None  # shown by no control: stays plain text (missing)
    assert control_state("Settings saved.", els) is None  # names no control: stays plain text
    assert control_state("e on", [*els, {"name": "Theme", "checked": True}]) is None  # label names 2+: ambiguous
