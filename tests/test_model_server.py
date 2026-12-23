"""Model-server lifecycle safety: never adopt or kill a process we did not start."""

import json
import os
from typing import Any

from maki import model_server
from maki.inference import get_backend


def test_foreign_pid_is_never_owned(maki_cfg):
    pf = maki_cfg.home / "run" / "llama-server.json"
    pf.parent.mkdir(parents=True)
    pf.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")  # this python process, not llama-server
    assert model_server._owned_process(maki_cfg) is None
    assert model_server.status(maki_cfg, get_backend("llama-cpp-qwen3.5-9b")).running is False
    assert model_server.stop(maki_cfg) is False  # must not terminate the test runner
    assert not pf.exists()


def test_start_refuses_without_artifacts(maki_cfg):
    import pytest

    with pytest.raises(FileNotFoundError):
        model_server.start(maki_cfg, get_backend("llama-cpp-qwen3.5-9b"))


def test_server_command_is_loopback_and_bounded(maki_cfg):
    cmd = get_backend("llama-cpp-qwen3.5-9b").server_command(maki_cfg)
    assert cmd[cmd.index("--host") + 1] == "127.0.0.1"
    assert int(cmd[cmd.index("-c") + 1]) >= 64_000
    assert cmd[cmd.index("--cache-ram") + 1] == "6144"
    assert "--mmproj" in cmd
    assert "--no-mmproj" in get_backend("llama-cpp-qwen3.5-9b").server_command(maki_cfg, vision=False)


def test_loopback_calls_never_use_a_proxy(monkeypatch: Any) -> None:
    """Security review 5 Dec: urlopen honours HTTP_PROXY (and the registry proxy); 127.0.0.1 is not exempt.
    LOCAL must reach a loopback server even with a dead proxy configured."""
    import http.server
    import threading

    from maki.model_server import LOCAL

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *a: Any) -> None:
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")  # nothing listens there: a proxied call would fail
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    try:
        with LOCAL.open(f"http://127.0.0.1:{srv.server_address[1]}/", timeout=5) as r:
            assert r.read() == b"ok"
    finally:
        srv.shutdown()


def test_stop_also_ends_the_servers_children(maki_cfg, monkeypatch):
    """A server's own child processes: a stop that left them would keep the port,
    VRAM and RAM."""
    killed: list[str] = []

    class P:
        def __init__(self, n: str) -> None:
            self.n = n

        def children(self, recursive: bool = False) -> list["P"]:
            return [P("server"), P("engine")]

        def terminate(self) -> None:
            killed.append("parent")

        def wait(self, t: float) -> None:
            return None

        def kill(self) -> None:
            killed.append(self.n)

    monkeypatch.setattr(model_server, "_owned_process", lambda cfg: P("parent"))
    monkeypatch.setattr(model_server.psutil, "wait_procs", lambda procs, timeout: ([], []))
    assert model_server.stop(maki_cfg) is True
    assert killed == ["parent", "server", "engine"]


def test_a_port_squatter_is_not_our_model(maki_cfg, monkeypatch):
    """Security review 9 Dec: another program listening on the model port first must not pass identity checks."""
    from types import SimpleNamespace

    from maki import brain

    b = get_backend("llama-cpp-qwen3.5-9b")
    me = SimpleNamespace(pid=111, children=lambda recursive=False: [SimpleNamespace(pid=222)])
    monkeypatch.setattr(model_server, "_owned_process", lambda cfg: me)
    listen = model_server.psutil.CONN_LISTEN
    conn = lambda pid: SimpleNamespace(status=listen, laddr=SimpleNamespace(port=8080), pid=pid)  # noqa: E731
    monkeypatch.setattr(model_server.psutil, "net_connections", lambda kind: [conn(999)])
    assert model_server.listener_is_ours(maki_cfg, b) is False
    assert brain._served_identity(b, maki_cfg) == "port held by another program"
    monkeypatch.setattr(model_server.psutil, "net_connections", lambda kind: [conn(222)])  # a child of ours listens
    assert model_server.listener_is_ours(maki_cfg, b) is True


def test_model_stop_clears_a_stale_delegated_brain(maki_cfg, monkeypatch):
    """21 Dec: a live e2e delegated turn left the user's run/brain.json at active=advanced after `maki model stop`."""
    import argparse

    from maki import brain, cli
    brain.write_state(maki_cfg.home, active="advanced", target="advanced", phase="ready", delegated="abc")
    monkeypatch.setattr(cli, "load_config", lambda *a, **k: maki_cfg)
    monkeypatch.setattr(model_server, "stop", lambda cfg, *a, **k: True)
    cli.cmd_model(argparse.Namespace(action="stop", no_vision=False, reasoning="off", reasoning_budget=0))
    st = brain.read_state(maki_cfg.home)
    assert st["active"] == "fast" and st["phase"] == "ready" and not st.get("delegated")
