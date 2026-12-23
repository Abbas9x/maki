"""MolmoWeb visual specialist: proposals are parsed against the fixed action space, never executed."""

from __future__ import annotations

from pathlib import Path

from maki import vision_specialist as vs


def test_parse_valid_click_and_clamps() -> None:
    reply = ('Search box first.\n<tool_call>\n{"name": "computer_use", "arguments": {"action": "left_click", '
             '"coordinate": [367.2, 1079.2]}}\n</tool_call>')
    p = vs.parse(reply)
    assert p["action"] == "left_click" and p["coordinate"] == [367.2, 1000.0] and p["thought"] == "Search box first."


def test_parse_rejects_unknown_actions_and_garbage() -> None:
    assert vs.parse('<tool_call>{"name": "x", "arguments": {"action": "run_shell", "cmd": "del"}}</tool_call>'
                    )["action"] == "none"
    assert vs.parse("no tool call here")["action"] == "none"
    assert vs.parse("<tool_call>{not json}</tool_call>")["action"] == "none"
    t = vs.parse('<tool_call>{"name": "computer_use", "arguments": {"action": "type", "text": "' + "a" * 900
                 + '"}}</tool_call>')
    assert t["action"] == "type" and len(t["text"]) == 500 and "coordinate" not in t


def test_server_command_is_loopback_and_cpu_by_default(tmp_path: Path) -> None:
    cmd = vs.command(tmp_path)
    assert cmd[cmd.index("--host") + 1] == "127.0.0.1" and cmd[cmd.index("-ngl") + 1] == "0"
    assert "--no-mmproj-offload" in cmd and str(vs.PORT) in cmd
    assert "--no-mmproj-offload" not in vs.command(tmp_path, gpu_layers=99)
    assert not vs.available(tmp_path)


def test_only_our_own_keyed_server_counts() -> None:
    """Security review 5 Dec: another process answering on the port is never treated as the specialist."""
    from pathlib import Path

    from maki import vision_specialist as vs
    cmd = vs.command(Path("D:/x"), api_key="k1")
    assert cmd[cmd.index("--api-key") + 1] == "k1" and "--host" in cmd and cmd[cmd.index("--host") + 1] == "127.0.0.1"
    assert vs._state["proc"] is None and not vs._healthy()  # nothing of ours started: not healthy, whatever answers
