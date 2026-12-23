"""Patch 0012: per-turn total tool-call and page-load ceilings, enforced before the call (Hermes' own controller)."""

from __future__ import annotations

from typing import Any

from agent.tool_guardrails import LoopCapConfig, ToolCallGuardrailConfig, ToolCallGuardrailController

from maki.config import load_config
from maki.hermes_bridge import render_config
from maki.inference import get_backend


def _ctl(**caps: int) -> ToolCallGuardrailController:
    return ToolCallGuardrailController(ToolCallGuardrailConfig(loop_caps=LoopCapConfig(**caps)))


def test_navigation_cap_blocks_the_next_page_load_but_not_reading() -> None:
    c = _ctl(max_navigations=3)
    for i in range(3):
        assert c.before_call("mcp__maki__browser_open", {"url": f"https://e.x/{i}"}).action != "block"
    d = c.before_call("mcp__maki__browser_back", {})
    assert d.action == "block" and d.code == "loop_navigation_cap" and "tell the user" in d.message
    assert c.before_call("mcp__maki__browser_read", {}).action != "block"  # reading what is loaded still works
    c.reset_for_turn()
    assert c.before_call("mcp__maki__browser_open", {"url": "https://e.x/new"}).action != "block"  # next turn


def test_total_cap_counts_every_tool() -> None:
    c = _ctl(max_tool_calls=4)
    names: list[Any] = ["mcp__maki__ui_elements", "mcp__maki__act_on_element", "mcp__maki__act_on_element",
                        "mcp__maki__observe_screen"]
    for i, n in enumerate(names):
        assert c.before_call(n, {"i": i}).action != "block"
    d = c.before_call("mcp__maki__ui_elements", {"i": 9})
    assert d.action == "block" and d.code == "loop_tool_call_cap"


def test_caps_are_off_by_default_and_on_in_makis_config(tmp_path: Any, monkeypatch: Any) -> None:
    c = _ctl()
    assert all(c.before_call("mcp__maki__browser_open", {"u": i}).action != "block" for i in range(60))
    monkeypatch.setenv("MAKI_HOME", str(tmp_path))
    cfg = load_config()
    caps = render_config(cfg, get_backend(cfg.backend))["tool_loop_guardrails"]["loop_caps"]
    assert caps["max_tool_calls"] == 32 and caps["max_navigations"] == 8
