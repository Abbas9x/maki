"""open_in_user_browser: the user's logged-in browser only gets URLs the user approved, never private/odd ones."""

import asyncio
import json
from typing import Any

import pytest

from maki.authz import ApprovalRequest, Authorizer, DenyApprover
from maki.tools import apps
from maki.tools.apps import resolve_app
from maki.tools.server import build_server


class Approve:
    def __init__(self) -> None:
        self.asked: list[ApprovalRequest] = []

    def ask(self, req: ApprovalRequest) -> bool:
        self.asked.append(req)
        return True


def call(maki_cfg: Any, monkeypatch: pytest.MonkeyPatch, approver: Any, url: str) -> tuple[dict[str, Any], list[str]]:
    opened: list[str] = []
    monkeypatch.delenv("MAKI_REQUIRE_TURN_EPOCH", raising=False)
    monkeypatch.setattr(apps, "open_url_in_user_browser",
                        lambda url: opened.append(url) or {"opened": url, "changed_windows": [{"title": "YouTube"}],
                                                           "observed_after_s": 0.5})
    maki_cfg.effectful_enabled = True
    maki_cfg.browser.enabled = False
    mcp = build_server(maki_cfg, Authorizer(approver, owned_pids=set))[0]
    out: Any = asyncio.run(mcp.call_tool("open_in_user_browser", {"url": url}))
    return json.loads(out.content[0].text), opened


def test_opens_only_after_approval(maki_cfg: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    r, opened = call(maki_cfg, monkeypatch, DenyApprover(), "https://www.youtube.com/")
    assert r["receipt"]["status"] == "denied" and opened == []
    a = Approve()
    r, opened = call(maki_cfg, monkeypatch, a, "https://www.youtube.com/")
    assert r["receipt"]["status"] == "verified" and opened == ["https://www.youtube.com/"]
    assert "YOUR browser" in a.asked[0].summary


@pytest.mark.parametrize("url", ["file:///C:/Windows/System32/cmd.exe", "javascript:alert(1)", "ms-settings:",
                                 "http://127.0.0.1:8080/", "http://192.168.1.1/", "https://exa\u202emple.com/"])
def test_bad_urls_never_reach_the_shell(maki_cfg: Any, monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    a = Approve()
    r, opened = call(maki_cfg, monkeypatch, a, url)
    assert r["receipt"]["status"] == "denied" and opened == [] and a.asked == []


def test_unknown_app_name_is_not_a_crash() -> None:
    r = resolve_app("YouTube", [{"name": "Calculator", "appid": "calc"}])
    assert r["candidates"] == [] and not r["unambiguous"]
