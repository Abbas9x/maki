"""Egress proxy for Maki's isolated browser: the network policy is enforced where the connection is MADE.

The browser's own checks (browser.url_problem) resolve a name and decide; the browser engine would then resolve it
AGAIN to connect. A rebinding DNS server answers "public" to the first lookup and "127.0.0.1" / "192.168.x" to the
second (TTL 0). Every connection of Maki's browser (documents, XHR/fetch, WebSocket, beacons, prefetch, the redirect
guard's own fetches) therefore goes through this proxy, which resolves ONCE, checks EVERY address, and connects to
exactly the address it checked. A name with any non-allowed address is refused outright.

- Listens on 127.0.0.1 only; requires random per-process proxy credentials, so other local programs cannot use it.
- CONNECT (https / wss) is tunnelled after the check. Plain http is forwarded one request per connection
  (`Connection: close` both ways), so a second request on a kept-alive socket can never reach the first host.
- Ports: 80/443 only, plus exact (ip, port) pairs the caller allows (local eval fixtures).
"""

from __future__ import annotations

import base64
import contextlib
import hmac
import ipaddress
import secrets
import selectors
import socket
import socketserver
import threading
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

MAX_HEAD = 64 * 1024
IDLE_S = 120.0
CONNECT_TIMEOUT_S = 15.0
_HOP = {"proxy-authorization", "proxy-connection", "connection", "keep-alive", "te", "trailer", "upgrade"}

Resolver = Callable[[str, int], list[str]]


class Refused(Exception):
    """The connection is not made (policy or network); the message says why."""


def resolve(host: str, port: int) -> list[str]:
    return sorted({str(i[4][0]).split("%")[0] for i in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)})


def public_ip(ip: str) -> bool:
    a = ipaddress.ip_address(ip)
    return a.is_global and not a.is_multicast


class EgressProxy:
    """`ip_allowed(ip, port)` is the policy; the default allows public addresses on ports 80/443."""

    def __init__(self, ip_allowed: Callable[[str, int], bool] | None = None, resolver: Resolver = resolve) -> None:
        self.ip_allowed = ip_allowed or (lambda ip, port: port in (80, 443) and public_ip(ip))
        self.resolver = resolver
        self.username, self.password = "maki", secrets.token_urlsafe(24)
        self._auth = "Basic " + base64.b64encode(f"{self.username}:{self.password}".encode()).decode()
        self.refused: list[str] = []  # "host:port reason" (bounded), for tests and diagnostics
        self.connected: list[str] = []  # "host:port" actually connected (bounded), for tests and diagnostics
        self._server: socketserver.ThreadingTCPServer | None = None

    @property
    def server(self) -> str:
        if self._server is None:
            raise RuntimeError("egress proxy not started")
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def start(self) -> EgressProxy:
        proxy = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                proxy._handle(self.request)

        socketserver.ThreadingTCPServer.allow_reuse_address = False
        srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        srv.daemon_threads = True
        self._server = srv
        threading.Thread(target=srv.serve_forever, name="maki-egress", daemon=True).start()
        return self

    def close(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    # ---- one client connection ------------------------------------------------------------------------------
    def _refuse(self, client: socket.socket, code: int, why: str, target: str = "") -> None:
        if target:
            self.refused = [*self.refused[-49:], f"{target} {why}"]
        extra = 'Proxy-Authenticate: Basic realm="maki"\r\n' if code == 407 else ""
        msg = f"HTTP/1.1 {code} Refused\r\n{extra}Content-Type: text/plain\r\nContent-Length: {len(why)}\r\n" \
              f"Connection: close\r\n\r\n{why}"
        with contextlib.suppress(OSError):  # the client went away: nothing to report to
            client.sendall(msg.encode("latin-1", "replace"))

    def _connect(self, host: str, port: int) -> socket.socket:
        """Resolve once, require EVERY address to be allowed, connect to one of exactly those addresses."""
        try:
            ips = self.resolver(host.strip("[]"), port)
        except (OSError, ValueError, UnicodeError) as e:
            raise Refused("name does not resolve") from e
        if not ips:
            raise Refused("name does not resolve")
        for ip in ips:
            try:
                ok = self.ip_allowed(ip, port)
            except ValueError:
                ok = False
            if not ok:
                raise Refused(f"address {ip}:{port} is not allowed (local, private or non-web port)")
        for ip in ips:
            try:
                conn = socket.create_connection((ip, port), timeout=CONNECT_TIMEOUT_S)
            except OSError:
                continue
            self.connected = [*self.connected[-49:], f"{host}:{port}"]
            return conn
        raise Refused("connection failed")

    def _open(self, host: str, port: int) -> socket.socket:
        """A refused connection gets NO response: clients take any proxy reply (even 403) for the site's page."""
        try:
            return self._connect(host, port)
        except Refused as why:
            self.refused = [*self.refused[-49:], f"{host}:{port} {why}"]
            raise

    def _handle(self, client: socket.socket) -> None:
        client.settimeout(IDLE_S)
        try:
            head, rest = _read_head(client)
        except (OSError, ValueError):
            return
        lines = head.decode("latin-1").split("\r\n")
        try:
            method, target, version = lines[0].split(" ", 2)
        except ValueError:
            return self._refuse(client, 400, "bad request line")
        headers = [(k.strip(), v.strip()) for k, _, v in (ln.partition(":") for ln in lines[1:] if ln)]
        auth = next((v for k, v in headers if k.lower() == "proxy-authorization"), "")
        if not hmac.compare_digest(auth.encode(), self._auth.encode()):
            return self._refuse(client, 407, "proxy authentication required")
        if method.upper() == "CONNECT":
            host, port = _split_hostport(target, 443)
            if host is None:
                return self._refuse(client, 400, "bad CONNECT target")
            try:
                upstream = self._open(host, port)
            except Refused:
                return
            with upstream:
                client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                if rest:
                    upstream.sendall(rest)
                _pipe(client, upstream)
            return
        u = urlsplit(target)
        if u.scheme != "http" or not u.hostname:
            return self._refuse(client, 400, "only absolute http:// URLs (https goes through CONNECT)")
        if any(k.lower() == "transfer-encoding" for k, _ in headers):
            return self._refuse(client, 501, "chunked request bodies are not supported")
        port = u.port or 80
        try:
            upstream = self._open(u.hostname, port)
        except Refused:
            return
        with upstream:
            path = (u.path or "/") + (f"?{u.query}" if u.query else "")
            kept = [(k, v) for k, v in headers if k.lower() not in _HOP]
            req = f"{method} {path} {version}\r\n" + "".join(f"{k}: {v}\r\n" for k, v in kept) + \
                  "Connection: close\r\n\r\n"
            length = int(next((v for k, v in headers if k.lower() == "content-length"), "0") or 0)
            body = rest
            while len(body) < length:
                chunk = client.recv(min(65536, length - len(body)))
                if not chunk:
                    break
                body += chunk
            upstream.sendall(req.encode("latin-1") + body[:length])
            upstream.settimeout(IDLE_S)
            try:
                rhead, rrest = _read_head(upstream)
            except (OSError, ValueError):
                return self._refuse(client, 502, "bad upstream response")
            rlines = rhead.decode("latin-1").split("\r\n")
            out = [rlines[0], *(ln for ln in rlines[1:] if ln and ln.partition(":")[0].strip().lower()
                                not in ("connection", "keep-alive", "proxy-connection"))]
            client.sendall(("\r\n".join(out) + "\r\nConnection: close\r\n\r\n").encode("latin-1") + rrest)
            _copy(upstream, client)


def _read_head(sock: socket.socket) -> tuple[bytes, bytes]:
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(8192)
        if not chunk:
            raise ValueError("connection closed before headers")
        buf += chunk
        if len(buf) > MAX_HEAD:
            raise ValueError("headers too large")
    head, _, rest = buf.partition(b"\r\n\r\n")
    return head, rest


def _split_hostport(target: str, default: int) -> tuple[str | None, int]:
    host, sep, port = target.rpartition(":")
    if not sep or "]" in port:
        host, port = target, str(default)
    host = host.strip("[]")
    return (host or None, int(port)) if port.isdigit() else (None, 0)


def _copy(src: socket.socket, dst: socket.socket) -> None:
    with contextlib.suppress(OSError):  # either side closing ends the copy
        while chunk := src.recv(65536):
            dst.sendall(chunk)


def _pipe(a: socket.socket, b: socket.socket) -> None:
    sel = selectors.DefaultSelector()
    peers: dict[Any, socket.socket] = {a: b, b: a}
    for s in (a, b):
        s.setblocking(False)
        sel.register(s, selectors.EVENT_READ)
    try:
        while True:
            events = sel.select(IDLE_S)
            if not events:
                return
            for key, _ in events:
                src: socket.socket = key.fileobj  # type: ignore[assignment]
                try:
                    data = src.recv(65536)
                except BlockingIOError:
                    continue
                except OSError:
                    return
                if not data:
                    return
                dst = peers[src]
                dst.setblocking(True)
                try:
                    dst.sendall(data)
                except OSError:
                    return
                finally:
                    dst.setblocking(False)
    finally:
        sel.close()
