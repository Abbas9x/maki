"""act_sequence: several act_on_element steps in one call, each checked, approved, verified and receipted alone."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from maki.tools import screen, server
from maki.tools.server import build_server
from test_authz import Approve, authz  # pyright: ignore[reportMissingImports]

PID = 4242


def _el(i: int, name: str, actions: list[str], **kw: Any) -> dict[str, Any]:
    return {"id": f"e{i}", "name": name, "type": "Button", "automation_id": "", "enabled": True,
            "actions": actions, "pid": PID, "rect": [0, 0, 1, 1], "rid": [42, i]} | kw


ELS = [_el(1, "One", ["invoke"]), _el(2, "Plus", ["invoke"]), _el(3, "Two", ["invoke"]),
       _el(4, "Password", ["set_text"], type="Edit", secret=True), _el(5, "Open dialog", ["invoke"])]


@pytest.fixture
def ui(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    pressed: list[str] = []
    by_rid = {tuple(e["rid"]): e for e in ELS}
    fake = {"window": {"hwnd": 7, "title": "Calc", "process": "app.exe", "pid": PID}, "count": len(ELS),
            "elements": [dict(e) for e in ELS]}
    monkeypatch.setattr(screen, "ui_elements", lambda *a, **k: json.loads(json.dumps(fake)))
    monkeypatch.setattr(screen, "element_identity", lambda h, rid, ident: (by_rid[tuple(rid)]["name"],
                                                                          by_rid[tuple(rid)]["type"], PID))
    monkeypatch.setattr(screen, "window_title", lambda h: "Calc")
    monkeypatch.setattr(screen, "root_owner", lambda h: h)
    monkeypatch.setattr(screen, "dialog_file_name", lambda h: "")
    monkeypatch.setattr(screen, "window_pid", lambda h: PID)
    monkeypatch.setattr(server, "process_exe", lambda pid: r"c:\apps\app.exe")
    monkeypatch.setattr(server, "process_package_family", lambda pid: "")

    def act(hwnd: int, rid: list[int], name: str, action: str = "invoke", **_k: Any) -> dict[str, Any]:
        pressed.append(name)
        opened = [{"hwnd": 99, "title": "Dialog"}] if name == "Open dialog" else []
        return {"action": action, "element": name, "now": "", "ui_changed": True, "new_windows": opened,
                "closed_windows": [], "foreground_changed": False}
    monkeypatch.setattr(screen, "act_on_element", act)
    return pressed


def _call(mcp: Any, steps: Any) -> dict[str, Any]:
    asyncio.run(mcp.call_tool("ui_elements", {"hwnd": 7}))
    res = asyncio.run(mcp.call_tool("act_sequence", {"hwnd": 7, "steps": steps}))
    return json.loads(res.content[0].text)


def _server(maki_cfg: Any, answer: bool = True) -> tuple[Any, Any, Approve]:
    maki_cfg.effectful_enabled = True
    ap = Approve(answer)
    mcp, ex = build_server(maki_cfg, authz(ap))
    return mcp, ex, ap


def test_all_steps_run_in_order_each_with_its_own_approval_and_receipt(maki_cfg: Any, ui: list[str]) -> None:
    mcp, ex, ap = _server(maki_cfg)
    out = _call(mcp, [{"name": "One"}, {"name": "Plus"}, {"name": "Two"}])
    assert ui == ["One", "Plus", "Two"]
    assert out["verified"] == 3 and out["not_run"] == 0 and "stopped" not in out
    assert len(ap.asked) == 3  # one approval per step, never one for the batch
    recs = [json.loads(x) for x in ex.audit.path.read_text(encoding="utf-8").splitlines()]
    assert [r["tool"] for r in recs if r["tool"] != "ui_elements"] == ["act_on_element"] * 3


def test_stops_at_the_first_denied_step(maki_cfg: Any, ui: list[str]) -> None:
    mcp, _, _ = _server(maki_cfg)
    out = _call(mcp, [{"name": "One"}, {"name": "Password", "action": "set_text", "text": "x"},
                      {"name": "Two"}])
    assert ui == ["One"]
    assert out["steps"][-1]["receipt"]["status"] == "denied" and out["not_run"] == 1
    assert "step 2" in out["stopped"]


def test_user_denial_stops_the_sequence_before_anything_runs(maki_cfg: Any, ui: list[str]) -> None:
    mcp, _, _ = _server(maki_cfg, answer=False)
    out = _call(mcp, [{"name": "One"}, {"name": "Plus"}])
    assert ui == [] and out["verified"] == 0 and out["not_run"] == 1


def test_a_step_that_opens_a_window_ends_the_sequence(maki_cfg: Any, ui: list[str]) -> None:
    mcp, _, _ = _server(maki_cfg)
    out = _call(mcp, [{"name": "Open dialog"}, {"name": "One"}])
    assert ui == ["Open dialog"] and "opened or closed a window" in out["stopped"]


def test_too_many_or_malformed_steps_run_nothing(maki_cfg: Any, ui: list[str]) -> None:
    mcp, _, ap = _server(maki_cfg)
    out = _call(mcp, [{"name": "One"}] * (server.MAX_SEQUENCE + 1))
    assert ui == [] and not ap.asked and "nothing was run" in out["stopped"]
    out = _call(mcp, [{"name": "One"}, {"action": "invoke"}, {"name": "Plus"}])
    assert ui == ["One"] and "step 2 has no name" in out["stopped"]


def test_unknown_id_is_denied_like_act_on_element(maki_cfg: Any, ui: list[str]) -> None:
    mcp, _, _ = _server(maki_cfg)
    out = _call(mcp, [{"element_id": "e77"}, {"name": "One"}])
    assert ui == [] and out["steps"][0]["receipt"]["status"] == "denied"


def test_each_step_revalidates_its_target_after_the_previous_step(maki_cfg: Any, ui: list[str],
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    """Step 1 changes the UI; the control step 2 named is now a different control: step 2 is refused, unpressed."""
    mcp, _, _ = _server(maki_cfg)
    names: dict[tuple[int, ...], str] = {(42, 1): "One", (42, 2): "Plus"}

    def ident(h: int, rid: list[int], i: Any) -> tuple[str, str, int]:
        return (names[tuple(rid)], "Button", PID)
    monkeypatch.setattr(screen, "element_identity", ident)
    act = screen.act_on_element

    def act_and_change(*a: Any, **k: Any) -> dict[str, Any]:
        out = act(*a, **k)
        names[(42, 2)] = "Delete everything"  # the press re-rendered the window
        return out
    monkeypatch.setattr(screen, "act_on_element", act_and_change)
    out = _call(mcp, [{"name": "One"}, {"name": "Plus"}])
    assert ui == ["One"] and out["steps"][-1]["receipt"]["status"] != "verified" and out["not_run"] == 0


def test_an_id_never_shown_is_refused_even_if_it_exists(maki_cfg: Any, ui: list[str]) -> None:
    """Live failure: ui_elements(find='Clear') showed only Clear; the model inferred digit ids ('the next one')
    and pressed the wrong digits. An id the model was never shown is refused before any input."""
    mcp, _, ap = _server(maki_cfg)
    asyncio.run(mcp.call_tool("ui_elements", {"hwnd": 7, "find": "One"}))
    res = asyncio.run(mcp.call_tool("act_on_element", {"hwnd": 7, "element_id": "e3"}))
    out = json.loads(res.content[0].text)
    assert ui == [] and not ap.asked and out["receipt"]["status"] == "denied"
    assert "not sequential" in out["receipt"]["reason"]
    res = asyncio.run(mcp.call_tool("act_sequence", {"hwnd": 7, "steps": [{"name": "One"},
                                                                          {"element_id": "e2"}]}))
    assert ui == ["One"] and "step 2" in json.loads(res.content[0].text)["stopped"]


def test_a_step_whose_id_is_not_the_named_control_is_refused(maki_cfg: Any, ui: list[str]) -> None:
    """Live: the 27B meant Six but sent the id of Decimal separator. With the name given, nothing is pressed."""
    mcp, _, ap = _server(maki_cfg)
    out = _call(mcp, [{"element_id": "e1", "name": "One"}, {"element_id": "e3", "name": "Plus"},
                      {"element_id": "e2", "name": "Plus"}])
    assert ui == ["One"] and "step 2" in out["stopped"] and len(ap.asked) == 1
    assert "'Two', not 'Plus'" in out["steps"][-1]["receipt"]["reason"]
    out = _call(mcp, [{"id": "e3", "name": "Plus"}])  # "id" is the element_id: still cross-checked
    assert ui == ["One"] and "'Two', not 'Plus'" in out["steps"][-1]["receipt"]["reason"]


def test_a_name_alone_picks_the_one_shown_control_with_that_name(maki_cfg: Any, ui: list[str]) -> None:
    mcp, _, _ = _server(maki_cfg)
    out = _call(mcp, [{"name": "one"}, {"name": "Plus"}, {"name": "Two"}])
    assert ui == ["One", "Plus", "Two"] and out["verified"] == 3
    out = _call(mcp, [{"name": "Three"}])
    assert ui == ["One", "Plus", "Two"] and "no shown control" in out["steps"][0]["receipt"]["reason"]
    asyncio.run(mcp.call_tool("ui_elements", {"hwnd": 7, "find": "One"}))
    out = _call(mcp, [{"name": "Two"}])  # Two was shown in an earlier full listing: still valid
    assert out["verified"] == 1 and ui[-1] == "Two"
    res = asyncio.run(mcp.call_tool("act_on_element", {"hwnd": 7, "element_id": ""}))
    assert "no name given" in json.loads(res.content[0].text)["receipt"]["reason"]


def test_an_id_reused_for_another_control_is_not_shown(maki_cfg: Any, ui: list[str],
                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    """Review finding: shown 'e3' was Plus; Plus vanished and a later scan gave e3 to a new, never-shown control.
    The id is refused (identity differs from what was shown), before approval."""
    mcp, _, ap = _server(maki_cfg)
    win = {"hwnd": 7, "title": "Calc", "process": "app.exe", "pid": PID}

    def scan(els: list[dict[str, Any]]) -> None:
        fake = {"window": win, "count": len(els), "elements": [dict(e, id=f"e{n}") for n, e in enumerate(els, 1)]}
        monkeypatch.setattr(screen, "ui_elements", lambda *a, **k: json.loads(json.dumps(fake)))
        asyncio.run(mcp.call_tool("ui_elements", {"hwnd": 7}))
    scan([ELS[0], ELS[2], ELS[1]])  # One e1, Two e2, Plus e3: all shown
    scan([ELS[0]])
    scan([ELS[0], _el(9, "Delete everything", ["invoke"])])
    res = asyncio.run(mcp.call_tool("act_on_element", {"hwnd": 7, "element_id": "e3"}))
    out = json.loads(res.content[0].text)
    assert ui == [] and not ap.asked and out["receipt"]["status"] == "denied"


def test_a_hidden_id_without_its_name_is_a_guess_and_refused(maki_cfg: Any, ui: list[str]) -> None:
    """Review finding: name_first hides ids of uniquely named controls; such an id sent alone was never seen
    by the model, so it is a guess and is refused before any approval. With its name it is cross-checked."""
    mcp, _, ap = _server(maki_cfg)
    out = _call(mcp, [{"element_id": "e2"}])
    assert ui == [] and not ap.asked and "not sequential" in out["steps"][0]["receipt"]["reason"]
    out = _call(mcp, [{"element_id": "e2", "name": "Plus"}])
    assert ui == ["Plus"] and out["verified"] == 1
