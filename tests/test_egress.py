"""Egress proxy: the address policy is enforced at CONNECT time (DNS rebinding), for every request type."""

from __future__ import annotations

import base64
import socket
import threading
from collections.abc import Iterator
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from maki.tools.egress import EgressProxy

EDGE = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        body = f"<title>fixture</title><p>path={self.path}</p>".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        del format, args


@pytest.fixture
def site() -> Iterator[int]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()


def ask(proxy: EgressProxy, raw: str, auth: bool = True) -> str:
    host, port = proxy.server.removeprefix("http://").split(":")
    cred = base64.b64encode(f"{proxy.username}:{proxy.password}".encode()).decode()
    head, _, rest = raw.partition("\r\n")
    msg = head + "\r\n" + (f"Proxy-Authorization: Basic {cred}\r\n" if auth else "") + rest
    with socket.create_connection((host, int(port)), timeout=10) as s:
        s.sendall(msg.encode())
        out = b""
        while chunk := s.recv(65536):
            out += chunk
            if raw.startswith("CONNECT") and b"\r\n\r\n" in out:
                break
    return out.decode("latin-1")


def test_credentials_required(site: int) -> None:
    p = EgressProxy(lambda ip, port: True).start()
    try:
        assert ask(p, f"GET http://127.0.0.1:{site}/ HTTP/1.1\r\nHost: x\r\n\r\n", auth=False).startswith(
            "HTTP/1.1 407")
    finally:
        p.close()


def test_rebinding_name_is_refused_at_connect_time() -> None:
    """The browser's own check may have seen a public address; what counts is the address connected to."""
    p = EgressProxy(resolver=lambda host, port: ["127.0.0.1"]).start()  # default policy: public 80/443 only
    try:
        # no response at all on either path (any proxy reply, even 403, is taken for the site's own page)
        assert ask(p, "CONNECT rebind.example:443 HTTP/1.1\r\nHost: rebind.example:443\r\n\r\n") == ""
        assert ask(p, "GET http://rebind.example/ HTTP/1.1\r\nHost: rebind.example\r\n\r\n") == ""
        assert p.connected == [] and all("127.0.0.1" in r for r in p.refused)
    finally:
        p.close()


@pytest.mark.parametrize("answers", [["93.184.215.14", "10.0.0.5"], ["::1"], ["169.254.169.254"], []])
def test_any_non_public_answer_refuses_the_name(answers: list[str]) -> None:
    p = EgressProxy(resolver=lambda host, port: answers).start()
    try:
        assert ask(p, "CONNECT mixed.example:443 HTTP/1.1\r\n\r\n") == ""
        assert p.connected == []
    finally:
        p.close()


def test_non_web_port_refused() -> None:
    p = EgressProxy(resolver=lambda host, port: ["93.184.215.14"]).start()
    try:
        assert ask(p, "CONNECT smtp.example:25 HTTP/1.1\r\n\r\n") == ""
    finally:
        p.close()


def test_plain_http_forwarded_once_with_connection_close(site: int) -> None:
    p = EgressProxy(lambda ip, port: ip == "127.0.0.1" and port == site).start()
    try:
        out = ask(p, f"GET http://127.0.0.1:{site}/a?b=1 HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: keep-alive"
                     "\r\n\r\n")
        assert out.startswith("HTTP/1.0 200") or out.startswith("HTTP/1.1 200")
        assert "Connection: close" in out and "path=/a?b=1" in out
        assert p.connected == [f"127.0.0.1:{site}"]
    finally:
        p.close()


# ---- end to end through Maki's isolated Edge ---------------------------------------------------------------------
def test_browser_rebinding_blocked_end_to_end(monkeypatch: pytest.MonkeyPatch) -> None:
    if not EDGE.is_file():
        pytest.skip("needs Microsoft Edge")
    import maki.tools.browser as b
    # The name passes the browser-side check (as if DNS said "public" then) ...
    monkeypatch.setattr(b, "url_problem", lambda u, allow_private=False: None)
    br = b.Browser(headless=True)
    br.resolver = lambda host, port: ["127.0.0.1"]  # ... and rebinds to loopback at connect time
    try:
        with pytest.raises(Exception, match=r"ERR_|blocked|failed"):
            br.open("http://rebind.example/")
        assert br._egress is not None and br._egress.connected == []
        assert any(r.startswith("rebind.example:80") for r in br._egress.refused)
    finally:
        br.close()


def test_websockets_never_connect(site: int) -> None:
    if not EDGE.is_file():
        pytest.skip("needs Microsoft Edge")
    import maki.tools.browser as b
    b_origin = f"http://127.0.0.1:{site}"
    old = b.EXEMPT_ORIGINS
    b.EXEMPT_ORIGINS = frozenset({b_origin})
    br = b.Browser(headless=True)
    try:
        br.open(b_origin + "/")
        state = br.call(lambda: br.page.evaluate("""() => new Promise(r => {
            const ws = new WebSocket('ws://127.0.0.1:%d/ws');
            ws.onopen = () => r('open'); ws.onerror = () => r('error'); ws.onclose = () => r('closed');
            setTimeout(() => r('timeout'), 4000); })""" % site))
        assert state in ("error", "closed")
    finally:
        b.EXEMPT_ORIGINS = old
        br.close()
