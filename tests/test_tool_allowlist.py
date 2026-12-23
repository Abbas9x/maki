"""Patch 0011: Hermes runs and advertises only Maki's tools, whatever state config.yaml is in.

Measured before the patch: a missing, empty, truncated or garbage config.yaml made Hermes expose 18 default
built-ins on Maki's platform (terminal, execute_code, patch, read_file, ...), none of them gated by maki-tools.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from maki import hermes_bridge
from maki.config import load_config

ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT / "vendor" / "hermes-agent"


def test_launcher_writes_the_policy_and_marks_the_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAKI_HOME", str(tmp_path))
    env = hermes_bridge.hermes_env(load_config())
    assert env["MAKI_TOOL_ALLOWLIST"] == "mcp__maki__*"
    pol = json.loads((tmp_path / "maki-policy.json").read_text(encoding="utf-8"))
    assert pol["allow"] == ["mcp__maki__*"] and pol["loop_caps"]["max_tool_calls"] == 32


def _policy(home: Path, text: str | None, monkeypatch: pytest.MonkeyPatch, env: str | None = None) -> None:
    monkeypatch.setenv("HERMES_HOME", str(home))
    (home / "maki-policy.json").unlink(missing_ok=True)
    if text is not None:
        (home / "maki-policy.json").write_text(text, encoding="utf-8")
    if env is None:
        monkeypatch.delenv("MAKI_TOOL_ALLOWLIST", raising=False)
    else:
        monkeypatch.setenv("MAKI_TOOL_ALLOWLIST", env)


def test_refusal_is_deny_by_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tools.hosted_tool_policy import hosted_tool_refusal
    good = json.dumps({"allow": ["memory", "mcp__maki__*"]})
    _policy(tmp_path, good, monkeypatch)  # no variable: a gateway started some other way still obeys the file
    assert hosted_tool_refusal("mcp__maki__ui_elements") is None and hosted_tool_refusal("memory") is None
    for name in ("terminal", "execute_code", "patch", "read_file", "delegate_task", "mcp__other__x", "mcp__maki",
                 "mcp__maki__", "mcp__maki___x", "mcp__maki__a__b"):  # last three: other MCP servers' names
        assert hosted_tool_refusal(name), name
    _policy(tmp_path, good, monkeypatch, env="*")  # a planted .env cannot widen the file
    assert hosted_tool_refusal("terminal")
    for bad in ("", "{", "[]", '{"allow": "memory"}', '{"allow": [1]}'):  # corrupt: nothing runs
        _policy(tmp_path, bad, monkeypatch)
        assert hosted_tool_refusal("memory"), bad
    _policy(tmp_path, None, monkeypatch, env="memory")  # a Maki process whose policy file is gone: nothing runs
    assert hosted_tool_refusal("memory")
    _policy(tmp_path, None, monkeypatch)
    assert hosted_tool_refusal("terminal") is None  # plain Hermes (not under Maki) is unchanged


def test_policy_caps_hold_when_config_turns_them_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent.tool_guardrails import LoopCapConfig, ToolCallGuardrailConfig, ToolCallGuardrailController
    _policy(tmp_path, json.dumps({"allow": ["mcp__maki__*"], "loop_caps": {"max_navigations": 2}}), monkeypatch)
    c = ToolCallGuardrailController(ToolCallGuardrailConfig(loop_caps=LoopCapConfig()))  # config.yaml: caps 0
    blocked = [c.before_call("mcp__maki__browser_open", {"u": i}).action == "block" for i in range(3)]
    assert blocked == [False, False, True]


CASE = r'''
import json, sys
sys.path.insert(0, sys.argv[1])
from maki import hermes_bridge
import model_tools
print(json.dumps({"tools": hermes_bridge.effective_tools("cli"),
                  "dispatch": str(model_tools.handle_function_call("terminal", {"command": "echo x"}))}))
'''


@pytest.mark.parametrize("text", [None, "", "{\"model\": {\"default\": ", "\x00 not: [yaml"])
@pytest.mark.parametrize("marked", [True, False])  # False: a gateway started outside Maki's launcher
def test_corrupt_or_missing_config_cannot_enable_default_tools(tmp_path: Path, text: str | None,
                                                                marked: bool) -> None:
    if text is not None:
        (tmp_path / "config.yaml").write_text(text, encoding="utf-8")
    (tmp_path / "maki-policy.json").write_text(json.dumps(hermes_bridge.tool_policy()), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k != "MAKI_TOOL_ALLOWLIST"} | {"HERMES_HOME": str(tmp_path)}
    if marked:
        env["MAKI_TOOL_ALLOWLIST"] = "mcp__maki__*"
    out = subprocess.run([sys.executable, "-c", CASE, str(ROOT / "src")], env=env, cwd=VENDOR,
                         capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180,
                         check=True)
    d = json.loads(out.stdout.strip().splitlines()[-1])
    assert d["tools"] == []
    assert "not available in Maki" in d["dispatch"]
