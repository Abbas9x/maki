"""observe_screen must reach the model as text + image content (live regression: the structured-output
conversion could not serialize the Image, so every screenshot came back as "Error executing tool")."""

import asyncio
from typing import Any

import pytest

from maki.authz import Authorizer, DenyApprover
from maki.tools import screen
from maki.tools.server import build_server

PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
       b"\x00\x00\x00\rIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82")


def test_observe_screen_returns_text_and_image(maki_cfg: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MAKI_REQUIRE_TURN_EPOCH", raising=False)
    monkeypatch.setattr(screen, "capture", lambda hwnd: ({"window": {"hwnd": 1}, "image_size": [1, 1]}, PNG))
    maki_cfg.browser.enabled = False
    mcp = build_server(maki_cfg, Authorizer(DenyApprover(), owned_pids=set))[0]
    out: Any = asyncio.run(mcp.call_tool("observe_screen", {}))
    kinds = [c.type for c in out.content]
    assert kinds == ["text", "image"]
    assert '"status": "verified"' in out.content[0].text


def test_save_dialog_file_name_is_quoted_so_no_extension_is_appended() -> None:
    from maki.tools.screen import exact_file_name
    assert exact_file_name("hello.txt", "#32770", "1001") == '"hello.txt"'  # saved exactly; never hello.txt.txt
    assert exact_file_name("notes.md", "#32770", "1148") == '"notes.md"'
    assert exact_file_name("hello", "#32770", "1001") == "hello"  # no extension: the chosen file type applies
    assert exact_file_name('"a.txt"', "#32770", "1001") == '"a.txt"'  # already quoted
    assert exact_file_name("*.txt", "#32770", "1001") == "*.txt"  # a filter, not a name
    assert exact_file_name(r"C:\x\a.txt", "#32770", "1001") == r"C:\x\a.txt"  # paths left alone
    assert exact_file_name("hello.txt", "Notepad", "1001") == "hello.txt"  # not a common file dialog
    assert exact_file_name("hello.txt", "#32770", "15") == "hello.txt"  # another box in the dialog


def test_a_brain_without_vision_is_told_so_instead_of_getting_an_image(maki_cfg: Any,
                                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    """5 Dec: a text-only everyday brain (MiniCPM5) must not guess from a screenshot it cannot see."""
    import io
    import urllib.request
    monkeypatch.delenv("MAKI_REQUIRE_TURN_EPOCH", raising=False)
    monkeypatch.setattr(screen, "capture", lambda hwnd: ({"window": {"hwnd": 1}, "image_size": [1, 1]}, PNG))
    maki_cfg.browser.enabled = False
    props = b'{"modalities": {"vision": false, "audio": false}}'  # what llama-server reports without a projector
    monkeypatch.setattr(urllib.request, "urlopen", lambda url, timeout: io.BytesIO(props))
    mcp = build_server(maki_cfg, Authorizer(DenyApprover(), owned_pids=set))[0]
    out: Any = asyncio.run(mcp.call_tool("observe_screen", {}))
    assert [c.type for c in out.content] == ["text"] and "cannot see images" in out.content[0].text
