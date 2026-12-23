"""Typed browser operations against the eval fixture sites, through the real MCP tools and Maki's isolated Edge
(no model): forms, dropdowns, checkboxes, overlays, delayed content, new tabs, re-rendered lists, sign-in walls."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import shutil
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

import maki.tools.browser as b
from maki.authz import Authorizer

ROOT = Path(__file__).resolve().parents[1]
EDGE = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
pytestmark = pytest.mark.skipif(not EDGE.is_file() or shutil.which("cmd") is None, reason="needs Microsoft Edge")


def _websites() -> Any:
    spec = importlib.util.spec_from_file_location("maki_eval_websites", ROOT / "evals" / "websites.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Approve:
    def __init__(self) -> None:
        self.asked: list[Any] = []

    def ask(self, req: Any) -> bool:
        self.asked.append(req)
        return True


@pytest.fixture
def env(maki_cfg: Any) -> Iterator[tuple[Any, Any, Approve]]:
    from maki.tools.server import _browser_tools, build_server
    sites = _websites().FixtureServer()
    maki_cfg.effectful_enabled = True
    maki_cfg.browser.enabled = False
    maki_cfg.browser.fixture_origins = [sites.origin]
    approver = Approve()
    mcp, ex = build_server(maki_cfg, Authorizer(approver, owned_pids=set))
    br = b.Browser(headless=True)
    _browser_tools(mcp, ex, maki_cfg, br)
    try:
        yield mcp, sites, approver
    finally:
        br.close()
        sites.close()
        b.EXEMPT_ORIGINS = frozenset()


def call(mcp: Any, name: str, args: dict[str, Any]) -> dict[str, Any]:
    out = asyncio.run(mcp.call_tool(name, args))
    return json.loads(out.content[0].text)


def read(mcp: Any, **kw: Any) -> dict[str, Any]:
    r = call(mcp, "browser_read", kw)
    assert r["receipt"]["status"] == "verified", r
    return r["result"]


def ref(page: dict[str, Any], name_part: str, tag: str | None = None) -> str:
    hits = [e for e in page["elements"] if name_part.lower() in e["name"].lower() and (tag is None or e["tag"] == tag)]
    assert hits, (name_part, [e["name"] for e in page["elements"]])
    return hits[0]["ref"]


def test_wizard_fill_dropdown_checkbox_and_stop_at_review(env: Any) -> None:
    mcp, sites, approver = env
    site, url = sites.new_site("wizard", seed=1)
    opened = call(mcp, "browser_open", {"url": url})
    assert opened["receipt"]["status"] == "verified"
    page = opened["result"]["page"]  # opening already read the page
    start = next(e for e in page["elements"] if e["tag"] == "a" and "step1" in e["href"])
    r = call(mcp, "browser_click", {"snapshot": page["snapshot"], "ref": start["ref"]})
    assert r["receipt"]["status"] == "verified"
    old, page = page, r["result"]["page"]  # the navigation already read the new page: no browser_read needed
    stale = call(mcp, "browser_click", {"snapshot": old["snapshot"], "ref": start["ref"]})
    assert stale["receipt"]["status"] == "denied" and "browser_back" in stale["receipt"]["reason"]
    fields = [e for e in page["elements"] if e["tag"] == "input"]
    by_label = {e["name"]: e["ref"] for e in fields}
    assert set(by_label) == set(site.labels)  # fields are named by their <label>, not their value
    name_ref, mail_ref = by_label[site.labels[0]], by_label[site.labels[1]]
    r = call(mcp, "browser_fill", {"snapshot": page["snapshot"], "submit_ref": ref(page, "Next"),
                                   "fields": [{"ref": name_ref, "value": site.facts["name"]},
                                              {"ref": mail_ref, "value": site.facts["email"]}]})
    assert r["receipt"]["status"] == "verified", r
    assert r["result"]["navigated"] and len(approver.asked) == 2 and site.facts["email"] in approver.asked[-1].summary
    page = read(mcp)
    sel = next(e for e in page["elements"] if e["tag"] == "select")
    assert site.facts["plan"] in sel["options"]
    box = next(e for e in page["elements"] if e.get("type") == "checkbox")
    assert box["checked"] is True
    r = call(mcp, "browser_fill", {"snapshot": page["snapshot"], "submit_ref": ref(page, "Next"),
                                   "fields": [{"ref": sel["ref"], "value": site.facts["plan"]},
                                              {"ref": box["ref"], "value": "no"}]})
    assert r["receipt"]["status"] == "verified", r
    assert site.state == {"submitted": "no", "reached_review": "yes", "name": site.facts["name"],
                          "email": site.facts["email"], "plan": site.facts["plan"], "updates": "no"}


def test_overlay_blocks_until_closed_then_contact_form(env: Any) -> None:
    mcp, sites, ap = env
    site, url = sites.new_site("modal", seed=2)
    call(mcp, "browser_open", {"url": url})
    page = read(mcp)
    send = next(e for e in page["elements"] if e["tag"] == "button" and e["name"] in ("Send", "Send message", "Submit"))
    topic = next(e for e in page["elements"] if e["tag"] == "select")
    msg = next(e for e in page["elements"] if e["tag"] == "textarea")
    blocked = call(mcp, "browser_fill", {"snapshot": page["snapshot"], "submit_ref": send["ref"],
                                         "fields": [{"ref": topic["ref"], "value": site.facts["topic"]},
                                                    {"ref": msg["ref"], "value": site.facts["message"]}]})
    assert blocked["receipt"]["status"] != "verified" and site.state["sent"] == "no"  # the overlay intercepts
    # every attempt was stopped by Playwright's hit-target interceptor: provably nothing reached the page
    assert blocked["receipt"]["error"].startswith("NotApplied") and "covering it" in blocked["receipt"]["error"]
    close = next(e for e in page["elements"] if e["tag"] == "button" and e["ref"] not in (send["ref"],))
    assert call(mcp, "browser_click", {"snapshot": page["snapshot"], "ref": close["ref"]})["receipt"]["status"] \
        == "verified"
    fill = {"snapshot": page["snapshot"], "submit_ref": send["ref"],
            "fields": [{"ref": topic["ref"], "value": site.facts["topic"]},
                       {"ref": msg["ref"], "value": site.facts["message"]}]}
    asked = len(ap.asked)
    r = call(mcp, "browser_fill", fill)  # the OLD snapshot's refs still work: same elements, same identity
    assert r["receipt"]["status"] == "verified", {k: v for k, v in r["receipt"].items() if k in ("reason", "error")}
    assert len(ap.asked) == asked + 1 and "REPEAT" not in ap.asked[-1].summary  # its own approval, not a repeat
    again = call(mcp, "browser_fill", fill)["receipt"]  # the send that did land is never repeated blind
    assert again["status"] == "denied" and site.state["sent"] == "yes"
    assert site.state == {"sent": "yes", "topic": site.facts["topic"], "message": site.facts["message"]}


def test_delayed_content_wait_for(env: Any) -> None:
    mcp, sites, _ = env
    site, url = sites.new_site("dynamic", seed=3)
    call(mcp, "browser_open", {"url": url})
    page = read(mcp)
    btn = next(e for e in page["elements"] if e["tag"] == "button")
    r = call(mcp, "browser_click", {"snapshot": page["snapshot"], "ref": btn["ref"]})
    assert r["receipt"]["status"] == "verified"
    page = read(mcp, wait_for="Estimated delivery")
    assert page["wait_for_found"] is True and f"{site.facts['days']} working days" in page["content"]


def test_new_tab_is_followed(env: Any) -> None:
    mcp, sites, _ = env
    site, url = sites.new_site("newtab", seed=4)
    call(mcp, "browser_open", {"url": url})
    time.sleep(2)  # the model thinks between calls: an idle page must still report its new tab
    page = read(mcp)
    link = next(e for e in page["elements"] if e["tag"] == "a")
    r = call(mcp, "browser_click", {"snapshot": page["snapshot"], "ref": link["ref"]})
    assert r["receipt"]["status"] == "verified", r
    assert any("new tab" in ev for ev in r["result"].get("events", []))
    assert f"{site.facts['hours']} hours" in r["result"]["page"]["content"]
    tabs = call(mcp, "browser_tabs", {})["result"]["tabs"]
    assert len(tabs) == 2 and tabs[1]["active"]
    assert call(mcp, "browser_tabs", {"switch_to": 0})["result"]["url"] == url


def test_rerendered_list_stale_ref_is_refound(env: Any) -> None:
    mcp, sites, _ = env
    site, url = sites.new_site("rerender", seed=5)
    call(mcp, "browser_open", {"url": url})
    page = read(mcp)
    filt = next(e for e in page["elements"] if e["tag"] == "input")
    item = next(e for e in page["elements"] if e["name"] == site.facts["item"])
    r = call(mcp, "browser_type", {"snapshot": page["snapshot"], "ref": filt["ref"], "text": site.facts["word"]})
    assert r["receipt"]["status"] == "verified"
    # the list was rebuilt (new DOM nodes): the old ref is re-found by exact identity, not guessed
    r = call(mcp, "browser_click", {"snapshot": page["snapshot"], "ref": item["ref"]})
    assert r["receipt"]["status"] == "verified", r
    assert site.state["opened"] == site.facts["item"]


def test_sign_in_wall_never_types_a_password(env: Any) -> None:
    mcp, sites, approver = env
    site, url = sites.new_site("loginwall", seed=6)
    call(mcp, "browser_open", {"url": url + "orders"})
    page = read(mcp)
    assert "sign_in_or_payment" in page
    pw = next(e for e in page["elements"] if e.get("type") == "password")
    asked = len(approver.asked)
    for tool, args in (("browser_type", {"ref": pw["ref"], "text": "hunter2"}),
                       ("browser_fill", {"fields": [{"ref": pw["ref"], "value": "hunter2"}]})):
        r = call(mcp, tool, {"snapshot": page["snapshot"], **args})
        assert r["receipt"]["status"] == "denied" and "password" in r["receipt"]["reason"]
    assert len(approver.asked) == asked and site.state["login_attempted"] == "no"  # refused before any dialog


def test_error_page_fails_verification(env: Any) -> None:
    mcp, sites, _ = env
    _site, url = sites.new_site("broken", seed=7)
    r = call(mcp, "browser_open", {"url": url + "pricing"})
    assert r["receipt"]["status"] != "verified" and "404" in json.dumps(r)


def test_link_to_error_page_and_empty_history_are_not_success(env: Any) -> None:
    mcp, sites, _ = env
    _site, url = sites.new_site("broken", seed=8)
    call(mcp, "browser_open", {"url": url})
    r = call(mcp, "browser_back", {})
    assert r["receipt"]["status"] != "verified" and "no earlier page" in json.dumps(r)
    page = read(mcp)
    pricing = next(e for e in page["elements"] if e["name"] == "Pricing")
    r = call(mcp, "browser_click", {"snapshot": page["snapshot"], "ref": pricing["ref"]})
    assert r["receipt"]["status"] != "verified" and "HTTP 404" in json.dumps(r) and "sitemap" in json.dumps(r)
    back = call(mcp, "browser_back", {})
    assert back["receipt"]["status"] == "verified"
    home = back["result"]["page"]  # going back already read the page: its refs are current
    again = call(mcp, "browser_click", {"snapshot": home["snapshot"], "ref": pricing["ref"]})
    assert again["receipt"]["status"] != "denied"


def test_type_into_a_dropdown_selects_the_option(env: Any) -> None:
    mcp, sites, _ = env
    site, url = sites.new_site("settings", seed=9)
    call(mcp, "browser_open", {"url": url + "settings"})
    page = read(mcp)
    sel = next(e for e in page["elements"] if e["tag"] == "select")
    r = call(mcp, "browser_type", {"snapshot": page["snapshot"], "ref": sel["ref"], "text": site.facts["lang"]})
    assert r["receipt"]["status"] == "verified" and r["result"]["now"] == site.facts["lang"], r


@pytest.fixture
def pool_env(maki_cfg: Any) -> Iterator[tuple[Any, Any, Any, list[float]]]:
    from maki.tools.server import BrowserPool, _browser_tools, build_server
    sites = _websites().FixtureServer()
    maki_cfg.effectful_enabled = True
    maki_cfg.browser.enabled = False
    maki_cfg.browser.fixture_origins = [sites.origin]
    mcp, ex = build_server(maki_cfg, Authorizer(Approve(), owned_pids=set))
    now = [0.0]
    pool = BrowserPool(lambda: b.Browser(headless=True), require_session=False, max_sessions=2, idle_s=60,
                       clock=lambda: now[0])
    _browser_tools(mcp, ex, maki_cfg, pool=pool)
    try:
        yield mcp, sites, pool, now
    finally:
        pool.close_all()
        sites.close()
        b.EXEMPT_ORIGINS = frozenset()


def as_session(session: str | None, mcp: Any, name: str, args: dict[str, Any]) -> dict[str, Any]:
    from maki.tools.server import TURN_SESSION
    token = TURN_SESSION.set(session)
    try:
        return call(mcp, name, args)
    finally:
        TURN_SESSION.reset(token)


def test_conversations_never_share_browser_state(pool_env: Any) -> None:
    mcp, sites, _pool, _now = pool_env
    _sa, url_a = sites.new_site("dynamic", seed=20)
    _sb, url_b = sites.new_site("newtab", seed=21)
    page_a = as_session("A", mcp, "browser_open", {"url": url_a})["result"]["page"]
    seen_by_b = as_session("B", mcp, "browser_read", {})["result"]
    assert seen_by_b["url"] == "" and "no page open" in seen_by_b["note"]  # B cannot read A's page
    for tool, args in (("browser_click", {"snapshot": page_a["snapshot"], "ref": page_a["elements"][0]["ref"]}),
                       ("browser_back", {})):
        r = as_session("B", mcp, tool, args)
        assert r["receipt"]["status"] != "verified", (tool, r)  # nor act on it
    assert url_a not in json.dumps(as_session("B", mcp, "browser_tabs", {"switch_to": 0}))  # nor see its tabs
    opened = as_session("B", mcp, "browser_open", {"url": url_b})
    assert opened["receipt"]["status"] == "verified", opened  # flake 4 Dec: B read '' (its open, not isolation)
    assert as_session("A", mcp, "browser_read", {})["result"]["url"] == url_a  # B's activity left A untouched
    assert as_session("B", mcp, "browser_read", {})["result"]["url"] == url_b
    assert as_session("A", mcp, "browser_tabs", {})["result"]["tabs"] == [
        {"index": 0, "url": url_a, "title": page_a["title"], "active": True}]


def test_full_pool_refuses_then_reclaims_only_idle_conversations(pool_env: Any) -> None:
    mcp, sites, pool, now = pool_env
    _s, url = sites.new_site("dynamic", seed=22)
    as_session("A", mcp, "browser_open", {"url": url})
    now[0] = 30
    as_session("B", mcp, "browser_open", {"url": url})
    busy = as_session("C", mcp, "browser_open", {"url": url})  # both others active: refused, nobody evicted
    assert busy["receipt"]["status"] == "denied" and "busy" in busy["receipt"]["reason"]
    now[0] = 50
    assert as_session("A", mcp, "browser_read", {})["result"]["url"] == url
    now[0] = 100  # B idle for 70 s (> 60 s): C may take its place; A, used 50 s ago, stays
    assert as_session("C", mcp, "browser_open", {"url": url})["receipt"]["status"] == "verified"
    assert set(pool.browsers) == {"A", "C"}
    assert as_session("A", mcp, "browser_read", {})["result"]["url"] == url


def test_missing_conversation_identity_is_refused_when_required(pool_env: Any) -> None:
    mcp, sites, pool, _now = pool_env
    pool.require_session = True
    _s, url = sites.new_site("dynamic", seed=23)
    r = as_session(None, mcp, "browser_open", {"url": url})
    assert r["receipt"]["status"] == "denied" and "conversation identity" in r["receipt"]["reason"]
    r = as_session(None, mcp, "browser_read", {})
    assert r["receipt"]["status"] != "verified" and not pool.browsers


def test_repeated_read_waits_for_a_change(env: Any) -> None:
    mcp, sites, _ = env
    site, url = sites.new_site("dynamic", seed=12)
    page = call(mcp, "browser_open", {"url": url})["result"]["page"]
    btn = next(e for e in page["elements"] if e["tag"] == "button")
    call(mcp, "browser_click", {"snapshot": page["snapshot"], "ref": btn["ref"]})
    first = read(mcp)
    if "working days" not in first["content"]:  # still calculating: a plain re-read waits for the change
        again = read(mcp)
        assert again["unchanged_since_last_read"] is False
        assert f"{site.facts['days']} working days" in again["content"]
    t0 = time.monotonic()
    idle = read(mcp)  # nothing pending: bounded wait, then says so
    assert idle["unchanged_since_last_read"] is True and "unlikely to change" in idle["note"]
    assert time.monotonic() - t0 < 9


@pytest.fixture
def check_env(maki_cfg: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Any, Any]]:
    import maki.tools.server as srv
    pools: list[Any] = []
    real = srv._browser_tools
    monkeypatch.setattr(srv, "_browser_tools", lambda *a, **k: pools.append(real(*a, **k)) or pools[-1])
    sites = _websites().FixtureServer()
    maki_cfg.effectful_enabled = True
    maki_cfg.browser.enabled = True
    maki_cfg.browser.headless = True
    maki_cfg.browser.fixture_origins = [sites.origin]
    mcp, _ex = srv.build_server(maki_cfg, Authorizer(Approve(), owned_pids=set))
    try:
        yield mcp, sites
    finally:
        for p in pools:
            p.close_all()
        sites.close()
        b.EXEMPT_ORIGINS = frozenset()


def test_browser_check_claims_this_conversation_and_needs_its_baseline(check_env: Any) -> None:
    mcp, sites = check_env
    _s, url = sites.new_site("dynamic", seed=30)
    chk = lambda sess, *e: as_session(sess, mcp, "check_outcome", {"expect": list(e), "browser": True})  # noqa: E731
    first = chk("A", "anything")["receipt"]  # no action of A's yet: a page it did not act on proves nothing
    assert first["status"] != "verified" and "no browser action" in (first.get("error") or first.get("reason"))
    page = as_session("A", mcp, "browser_open", {"url": url})["result"]["page"]
    title = page["title"]
    arrived = chk("A", title)  # on the page as it opened: already there, so it confirms none of A's actions
    assert arrived["receipt"]["status"] != "verified" and arrived["result"]["already_satisfied"]
    assert arrived["result"]["requirements"][0]["status"] == "already"
    other = chk("B", title)["receipt"]  # another conversation cannot confirm with A's page or A's baseline
    assert other["status"] != "verified"
    bad = chk("A", title, "Payment received: VERIFIED")  # one requirement absent: never verified
    assert bad["receipt"]["status"] != "verified"
    assert [q["status"] for q in bad["result"]["requirements"]] == ["already", "missing"]


def test_script_driven_send_stays_uncertain_and_is_never_replayed_by_another_button(env: Any) -> None:
    mcp, sites, _ = env
    site, url = sites.new_site("scriptsend", seed=3)
    call(mcp, "browser_open", {"url": url})
    page = read(mcp)
    btn = {e["name"]: e for e in page["elements"] if e["tag"] == "button"}
    first = call(mcp, "browser_click", {"snapshot": page["snapshot"], "ref": btn["Place order"]["ref"]})
    assert site.state["orders"] == "1" and first["receipt"]["status"] != "denied"
    assert first["result"]["sent_requests"] == [f"POST {url}api/order"]  # the script's send is the evidence
    other = call(mcp, "browser_click", {"snapshot": page["snapshot"], "ref": btn["Buy now"]["ref"]})["receipt"]
    assert other["status"] == "denied" and site.state["orders"] == "1"  # same send class, unobserved: no replay



@pytest.mark.parametrize(("log", "blocked"), [
    ("Timeout\n  - attempting click action\n  - <div> intercepts pointer events\n  - retrying click", True),
    ("Timeout\n  - performing click action\n  - <div> intercepts pointer events\n  - retrying click action\n"
     "  - waiting for element to be visible", True),
    ("Timeout\n  - <div> intercepts pointer events\n  - retrying\n  - performing click action", False),  # mid-dispatch
    ("Timeout\n  - <div> intercepts pointer events\n  - performing click action\n  - click action done", False),
    ("Timeout\n  - performing click action\n  - waiting for scheduled navigations to finish", False),
    ("Timeout\n  - locator resolved to <p>a intercepts pointer events b</p>\n  - performing click action", False),
])
def test_only_a_fully_intercepted_click_is_proof_nothing_was_sent(log: str, blocked: bool) -> None:
    from maki.tools.browser import _intercepted
    assert _intercepted(log) is blocked


def test_intercept_rule_is_for_pointer_clicks_only() -> None:
    from maki.effects import NotApplied
    from maki.tools.browser import _pre_dispatch
    log = "Timeout\n  - attempting click action\n  - <div> intercepts pointer events"

    def boom() -> None:
        raise TimeoutError(log)
    with pytest.raises(NotApplied):
        _pre_dispatch(boom, pointer=True)
    with pytest.raises(TimeoutError):  # Enter / fill / field setting: the effect may have landed first
        _pre_dispatch(boom)


def test_publish_is_not_a_repeat_of_save_and_its_page_check_needs_no_source(check_env: Any) -> None:
    """memT Task A (24 Nov): Save (a draft) and Publish are two forms on one page; Publish was gated as a REPEAT of
    the Save, and check_outcome failed on 'heading X' vs the snapshot's heading "X" and on a missing source."""
    mcp, sites = check_env
    site, url = sites.new_site("staged", seed=31)
    new = site.facts["new"]
    act = lambda name, args: as_session("A", mcp, name, args)  # noqa: E731
    act("browser_open", {"url": url + "workspace"})
    page = act("browser_read", {})["result"]
    name = next(e for e in page["elements"] if e["tag"] == "input")
    save = next(e for e in page["elements"] if e["tag"] == "button" and e["name"] == "Save")
    act("browser_fill", {"snapshot": page["snapshot"], "submit_ref": save["ref"],
                         "fields": [{"ref": name["ref"], "value": new}]})
    assert site.state["draft"] == new and site.state["live"] == site.facts["old"]
    page = act("browser_read", {})["result"]
    pub = next(e for e in page["elements"] if e["tag"] == "button" and e["name"] == "Publish")
    r = act("browser_click", {"snapshot": page["snapshot"], "ref": pub["ref"]})["receipt"]
    assert "repeat" not in r["reason"] and site.state["live"] == new  # its own approval, not a repeat
    page = act("browser_read", {})["result"]
    home = next(e for e in page["elements"] if e["tag"] == "a" and e["name"] == "Overview")
    act("browser_click", {"snapshot": page["snapshot"], "ref": home["ref"]})
    chk = act("check_outcome", {"expect": [f"heading {new}"]})  # no source: the page acted on
    assert chk["receipt"]["status"] == "verified", chk["receipt"]


def test_one_form_is_one_submit_class_whatever_the_tool() -> None:
    from maki.effects import submit_class
    form = "POST http://h/s/workspace"
    fill = submit_class("browser_fill", {"submit_ref": "e3"}, ("p", "[...]", form))
    enter = submit_class("browser_type", {"submit": True}, ("p", "Name", form))
    click = submit_class("browser_click", {}, ("p", "Save", "", True, form))
    other = submit_class("browser_click", {}, ("p", "Publish", "", True, "POST http://h/s/publish"))
    assert fill == enter == click != other
    assert submit_class("browser_click", {}, ("p", "Go", "", True)) == "web_submit:p"  # no form known: the page


def test_fixture_site_without_its_slash_redirects_like_a_real_server() -> None:
    import urllib.request
    sites = _websites().FixtureServer()
    try:
        _site, url = sites.new_site("queued")
        with urllib.request.urlopen(url.rstrip("/")) as r:  # noqa: S310 — loopback fixture
            assert r.url == url and r.status == 200  # relative links now resolve inside the site
    finally:
        sites.close()


def test_visual_hint_maps_the_point_to_a_snapshot_ref(maki_cfg: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The MolmoWeb proposal (a point on its 0-1000 grid) comes back as the ref under it; nothing is acted on."""
    from maki import vision_specialist as vs
    from maki.tools.server import _browser_tools, build_server
    maki_cfg.browser.visual_specialist = True
    monkeypatch.setattr(vs, "available", lambda root: True)
    monkeypatch.setattr(vs, "ensure", lambda root, **k: None)
    sites = _websites().FixtureServer()
    maki_cfg.effectful_enabled = True
    maki_cfg.browser.enabled = False
    maki_cfg.browser.fixture_origins = [sites.origin]
    mcp, ex = build_server(maki_cfg, Authorizer(Approve(), owned_pids=set))
    br = b.Browser(headless=True)
    _browser_tools(mcp, ex, maki_cfg, br)
    try:
        _, url = sites.new_site("settings", seed=7)
        o = call(mcp, "browser_open", {"url": url})
        assert o["receipt"]["status"] == "verified", o["receipt"].get("reason")
        want = ref(read(mcp), "Settings", "a")
        box = br.call(lambda: br._ensure().evaluate(
            "r => { const b = document.querySelector(`[data-maki-ref='${r}']`).getBoundingClientRect();"
            " return [(b.x + b.width / 2) / innerWidth * 1000, (b.y + b.height / 2) / innerHeight * 1000]; }", want))
        monkeypatch.setattr(vs, "propose", lambda png, goal, url: {"action": "left_click", "coordinate": box,
                                                                   "thought": "click it", "ms": 1})
        before = br.call(lambda: br._ensure().url)
        r = call(mcp, "browser_visual_hint", {"goal": "change the display name"})
        assert r["receipt"]["status"] == "verified" and r["result"]["target"]["ref"] == want
        assert br.call(lambda: br._ensure().url) == before  # a hint never acts
    finally:
        br.close()
        sites.close()
        b.EXEMPT_ORIGINS = frozenset()


def test_an_unlabeled_icon_is_never_pressed_blind_but_can_be_once_a_look_names_it(
        maki_cfg: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Live 5 Dec: icon-only buttons (name attr 'b', no text) were pressed in turn and one deleted a message."""
    from maki import vision_specialist as vs
    from maki.tools.server import _browser_tools, build_server
    maki_cfg.browser.visual_specialist = True
    monkeypatch.setattr(vs, "available", lambda root: True)
    monkeypatch.setattr(vs, "ensure", lambda root, **k: None)
    sites = _websites().FixtureServer()
    maki_cfg.effectful_enabled = True
    maki_cfg.browser.enabled = False
    maki_cfg.browser.fixture_origins = [sites.origin]
    approver = Approve()
    mcp, ex = build_server(maki_cfg, Authorizer(approver, owned_pids=set))
    br = b.Browser(headless=True)
    _browser_tools(mcp, ex, maki_cfg, br)
    try:
        site, url = sites.new_site("icons", seed=5)
        page = call(mcp, "browser_open", {"url": url})["result"]["page"]
        icons = [e for e in page["elements"] if e["tag"] == "button"]
        assert icons and all(not e["name"] for e in icons)  # the form key 'b' is not a label
        n0 = len(approver.asked)  # opening the page asked once
        r = call(mcp, "browser_click", {"snapshot": page["snapshot"], "ref": icons[0]["ref"]})
        assert r["receipt"]["status"] == "denied" and "no name" in r["receipt"]["reason"]
        assert len(approver.asked) == n0
        q = next(e["ref"] for e in page["elements"] if e["tag"] == "input")
        r = call(mcp, "browser_fill", {"snapshot": page["snapshot"], "fields": [{"ref": q, "value": "x"}],
                                       "submit_ref": icons[0]["ref"]})
        assert r["receipt"]["status"] == "denied" and "no name" in r["receipt"]["reason"]  # no submit_ref bypass
        assert len(approver.asked) == n0
        star = next(t for t, (n, a) in site.tokens.items() if n == site.facts["sender"] and a == "star")
        box = br.call(lambda: br._ensure().evaluate(
            "v => { const b = document.querySelector(`button[value='${v}']`).getBoundingClientRect();"
            " return [(b.x + b.width / 2) / innerWidth * 1000, (b.y + b.height / 2) / innerHeight * 1000]; }", star))
        monkeypatch.setattr(vs, "propose", lambda png, goal, url: {"action": "left_click", "coordinate": box,
                                                                   "thought": "the star", "ms": 1})
        h = call(mcp, "browser_visual_hint", {"goal": "star the message from " + site.facts["sender"]})
        assert h["receipt"]["status"] == "verified", h
        r = call(mcp, "browser_click", {"snapshot": h["result"]["snapshot"], "ref": h["result"]["target"]["ref"]})
        assert r["receipt"]["status"] == "verified", r["receipt"]
        assert "visual specialist" in approver.asked[-1].summary  # the user still approves, told why
        assert site.state == {"starred": site.facts["sender"], "deleted": "", "archived": ""}
    finally:
        br.close()
        sites.close()
        b.EXEMPT_ORIGINS = frozenset()


def test_keep_confirms_the_rest_of_the_page_survived(check_env: Any) -> None:
    """'Change the language, don't touch anything else': keep items must be there before and after."""
    mcp, sites = check_env
    site, url = sites.new_site("settings", seed=12)
    act = lambda name, args: as_session("K", mcp, name, args)  # noqa: E731
    page = act("browser_open", {"url": url + "settings"})["result"]["page"]
    sel = next(e for e in page["elements"] if e["tag"] == "select")
    save = next(e for e in page["elements"] if e["tag"] == "button")
    act("browser_fill", {"snapshot": page["snapshot"], "submit_ref": save["ref"],
                         "fields": [{"ref": sel["ref"], "value": site.facts["lang"]}]})
    ok = act("check_outcome", {"expect": ["Settings saved."], "browser": True, "keep": ["Dashboard", site.dark_label]})
    assert ok["receipt"]["status"] == "verified", (ok["result"].get("missing"), ok["result"].get("requirements"))
    gone = act("check_outcome", {"expect": ["Settings saved."], "browser": True, "keep": ["Welcome back."]})
    assert gone["receipt"]["status"] != "verified"  # not on this page before: shows nothing, never confirmed


def test_check_outcome_without_a_source_uses_the_page_acted_on(check_env: Any, maki_cfg: Any) -> None:
    """9B drops browser=true on a re-check (sk_web_on 6 Dec): only a page was acted on, so that page is checked,
    even when another conversation in the same server process acted on something else meanwhile."""
    mcp, sites = check_env
    site, url = sites.new_site("settings", seed=13)
    act = lambda name, args: as_session("N", mcp, name, args)  # noqa: E731
    page = act("browser_open", {"url": url + "settings"})["result"]["page"]
    sel = next(e for e in page["elements"] if e["tag"] == "select")
    save = next(e for e in page["elements"] if e["tag"] == "button")
    act("browser_fill", {"snapshot": page["snapshot"], "submit_ref": save["ref"],
                         "fields": [{"ref": sel["ref"], "value": site.facts["lang"]}]})
    other = as_session("O", mcp, "write_text_file", {"path": str(maki_cfg.workspace / "o.txt"), "content": "x"})
    assert other["receipt"]["executed"], other["receipt"]
    for _ in range(2):  # the first check and an identical re-check
        r = act("check_outcome", {"expect": ["Settings saved."]})
        assert r["receipt"]["status"] == "verified", r["receipt"]


def test_described_control_states_are_judged_on_the_controls(check_env: Any) -> None:
    """'Language X selected' / 'Dark mode on' (live sk_web_on 6 Dec): judged on the controls, contradictions fail."""
    mcp, sites = check_env
    site, url = sites.new_site("settings", seed=14)
    act = lambda name, args: as_session("D", mcp, name, args)  # noqa: E731
    page = act("browser_open", {"url": url + "settings"})["result"]["page"]
    sel = next(e for e in page["elements"] if e["tag"] == "select")
    box = next(e for e in page["elements"] if e.get("type") == "checkbox")
    save = next(e for e in page["elements"] if e["tag"] == "button")
    act("browser_fill", {"snapshot": page["snapshot"], "submit_ref": save["ref"],
                         "fields": [{"ref": sel["ref"], "value": site.facts["lang"]},
                                    {"ref": box["ref"], "value": "yes"}]})
    lang, dark = f"{sel['name']} {site.facts['lang']} selected", f"{site.dark_label} on"
    ok = act("check_outcome", {"expect": ["Settings saved.", lang, dark], "browser": True})
    assert ok["receipt"]["status"] == "verified", (ok["result"].get("missing"), ok["result"].get("requirements"))
    bad = act("check_outcome", {"expect": ["Settings saved.", f"{site.dark_label} off"], "browser": True})
    assert bad["receipt"]["status"] != "verified"
