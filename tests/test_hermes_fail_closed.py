"""Regression tests for the three Hermes OUTER pre_tool_call dispatch handlers (release blocker).

If the dispatcher itself raises or cannot be imported, the tool call must be BLOCKED, not allowed.
Individual-callback behavior (timeouts fail closed in hermes_cli/plugins.py) is a separate layer
and is exercised by the "dispatcher returns a block" cases, which must keep working.
"""

import sys
import types

import pytest

import hermes_cli.plugins as plugins
from agent import agent_runtime_helpers, tool_executor
import model_tools


def _agent():
    return types.SimpleNamespace(session_id="s", _current_turn_id="t", _current_api_request_id="r")


def _raise(*_a, **_k):
    raise RuntimeError("dispatcher exploded")


@pytest.fixture(params=["raises", "import_error", "malformed"])
def broken_dispatch(request, monkeypatch):
    if request.param == "raises":
        monkeypatch.setattr(plugins, "_dispatch_pre_tool_call_hooks", _raise)
    elif request.param == "import_error":
        # `from hermes_cli.plugins import ...` -> ImportError
        monkeypatch.setitem(sys.modules, "hermes_cli.plugins", None)
    else:  # returns something that is not a (block, args) pair
        monkeypatch.setattr(plugins, "_dispatch_pre_tool_call_hooks", lambda *a, **k: "garbage")
    return request.param


def _ref():
    return tool_executor._ToolCallRef(name="terminal", args={"command": "x"}, task_id="t", call_id="c", trace=[])


def test_tool_executor_blocks_on_dispatch_failure(broken_dispatch):
    block, _args = tool_executor._pre_tool_block(_agent(), _ref())
    assert block, f"tool_executor allowed the call when dispatch was {broken_dispatch}"


def test_runtime_helpers_blocks_on_dispatch_failure(broken_dispatch):
    block, _args = agent_runtime_helpers._pre_tool_block_message(_agent(), "terminal", {"command": "x"}, "t", "c", [])
    assert block, f"agent_runtime_helpers allowed the call when dispatch was {broken_dispatch}"


def test_model_tools_blocks_on_dispatch_failure(broken_dispatch):
    _args, blocked = model_tools._pre_dispatch_guards("terminal", {"command": "x"}, False, model_tools._CallIds(), [])
    assert blocked is not None, f"model_tools allowed the call when dispatch was {broken_dispatch}"


# ---- existing behavior that must be preserved -------------------------------------------------
def test_explicit_block_still_blocks(monkeypatch):
    monkeypatch.setattr(plugins, "_dispatch_pre_tool_call_hooks", lambda *a, **k: ("denied by policy", None))
    assert tool_executor._pre_tool_block(_agent(), _ref())[0] == "denied by policy"
    assert agent_runtime_helpers._pre_tool_block_message(_agent(), "x", {}, "t", "c", [])[0] == "denied by policy"
    assert model_tools._pre_dispatch_guards("x", {}, False, model_tools._CallIds(), [])[1] is not None


def test_allow_and_arg_rewrite_still_work(monkeypatch):
    monkeypatch.setattr(plugins, "_dispatch_pre_tool_call_hooks", lambda *a, **k: (None, {"safe": True}))
    block, args = tool_executor._pre_tool_block(_agent(), _ref())
    assert block is None and args == {"safe": True}
    block, args = agent_runtime_helpers._pre_tool_block_message(_agent(), "x", {}, "t", "c", [])
    assert block is None and args == {"safe": True}
    args, blocked = model_tools._pre_dispatch_guards("x", {}, False, model_tools._CallIds(), [])
    assert blocked is None and args == {"safe": True}


def test_no_hooks_registered_allows():
    """With the real dispatcher and no plugins, ordinary tools must still run (no global lock-out)."""
    assert tool_executor._pre_tool_block(_agent(), _ref())[0] is None
