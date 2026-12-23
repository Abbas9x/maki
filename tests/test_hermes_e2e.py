"""End-to-end plumbing test of the REAL Hermes agent loop -> maki MCP server -> policy -> receipt.

The model is a scripted OpenAI-compatible stub (no intelligence is being tested here): it asks for one
tool call, then answers using whatever the tool returned. What is verified:
  * Hermes (pinned, vendored) starts with Maki's isolated HERMES_HOME and allowlist,
  * the only tools offered to the model are Maki's MCP tools,
  * a structured tool_call is executed through maki-tools and its receipt flows back to the model,
  * Hermes prints the model's final answer.
"""

import json
import os
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from maki import hermes_bridge
from maki.inference import get_backend


class _Stub:
    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace
        self.requests: list[dict] = []


def _make_handler(stub: _Stub):
    class H(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def _send(self, obj: dict) -> None:
            body = json.dumps(obj).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path.endswith("/models"):
                self._send({"object": "list", "data": [{"id": "qwen3.5-9b", "object": "model"}]})
            elif self.path.endswith("/props"):
                self._send({"default_generation_settings": {"n_ctx": 65536}, "model_path": "stub.gguf"})
            else:
                self.send_error(404)

        def do_POST(self):
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            stub.requests.append(req)
            tool_msgs = [m for m in req.get("messages", []) if m.get("role") == "tool"]
            names = [t["function"]["name"] for t in req.get("tools") or []]
            target = next((n for n in names if n.endswith("list_directory")), None)
            if target is None:
                msg = {"role": "assistant", "content": f"NO_MAKI_TOOL offered={names}"}
                self._send({"id": "x", "object": "chat.completion", "created": 0, "model": "qwen3.5-9b",
                            "choices": [{"index": 0, "message": msg, "finish_reason": "stop"}],
                            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})
                return
            if not tool_msgs:
                name = target
                msg = {"role": "assistant", "content": None, "tool_calls": [{
                    "id": "call_1", "type": "function",
                    "function": {"name": name, "arguments": json.dumps({"path": str(stub.workspace)})}}]}
                finish = "tool_calls"
            else:
                seen = "maki_marker.txt" in tool_msgs[-1].get("content", "")
                msg = {"role": "assistant", "content": f"FINAL: marker {'found' if seen else 'missing'}"}
                finish = "stop"
            self._send({"id": "x", "object": "chat.completion", "created": 0, "model": "qwen3.5-9b",
                        "choices": [{"index": 0, "message": msg, "finish_reason": finish}],
                        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}})
    return H


def _gateways_for_home(home: Path) -> list:
    import psutil

    found = []
    for p in psutil.process_iter(["cmdline"]):
        try:
            if "gateway" in " ".join(p.info["cmdline"] or []) and p.environ().get("HERMES_HOME") == str(home):
                found.append(p)
        except psutil.Error:
            continue
    return found


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.mark.timeout(240)
def test_hermes_loop_calls_maki_tool(maki_cfg):
    (maki_cfg.workspace / "maki_marker.txt").write_text("x", encoding="utf-8")
    stub = _Stub(maki_cfg.workspace)
    port = _free_port()
    srv = ThreadingHTTPServer(("127.0.0.1", port), _make_handler(stub))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        backend = get_backend("llama-cpp-qwen3.5-9b")
        conf = hermes_bridge.render_config(maki_cfg, backend, disabled_toolsets=None)
        conf["model"]["base_url"] = f"http://127.0.0.1:{port}/v1"
        conf["model"]["streaming"] = False
        conf["mcp_servers"]["maki"]["command"] = sys.executable
        conf["mcp_servers"]["maki"]["args"] = ["-m", "maki.tools.server"]
        maki_cfg.home.mkdir(parents=True, exist_ok=True)
        # builtin toolset names must be computed with HERMES_HOME set; reuse the real project's list
        env = hermes_bridge.hermes_env(maki_cfg) | {"PYTHONUTF8": "1", "NO_COLOR": "1"}
        (maki_cfg.home / "config.yaml").write_text(json.dumps(conf, indent=2), encoding="utf-8")
        hermes = Path(sys.executable).with_name("hermes.exe")
        r = subprocess.run([str(hermes), "chat", "-q", "What files are in my Maki workspace?", "--oneshot",
                            "--max-turns", "4"], env=env, capture_output=True, text=True, timeout=200,
                           encoding="utf-8", errors="replace", check=False)
        stop = subprocess.run([str(hermes), "gateway", "stop"], env=env, capture_output=True, text=True,
                              timeout=60, encoding="utf-8", errors="replace", check=False)
    finally:
        srv.shutdown()
    leftovers = _gateways_for_home(maki_cfg.home)
    for p in leftovers:  # never leave test-owned daemons behind, even if the assertion below fails
        p.kill()
    assert not leftovers, f"`hermes gateway stop` left the gateway running ({stop.stdout} {stop.stderr})"

    out = r.stdout + r.stderr
    summary = [{"n_msgs": len(q.get("messages", [])), "tools": [t["function"]["name"] for t in q.get("tools") or []]}
               for q in stub.requests]
    (maki_cfg.root / "e2e_requests.json").write_text(json.dumps(summary, indent=1) + "\n\n" + out, encoding="utf-8")
    assert stub.requests, f"Hermes never called the model:\n{out[-2000:]}"
    turns = [q for q in stub.requests if q.get("messages")]  # earlier requests are Hermes' context probes
    assert turns, f"no agent turn reached the model:\n{out[-2000:]}"
    offered = {t["function"]["name"] for t in turns[0].get("tools") or []}
    assert offered, "no tools were offered to the model"
    assert all("maki" in n or n in hermes_bridge.MAKI_BUILTINS for n in offered), f"unexpected: {sorted(offered)}"
    tool_results = [m for req in turns for m in req["messages"] if m.get("role") == "tool"]
    assert tool_results, f"tool was never executed:\n{out[-2000:]}"
    assert '"status": "verified"' in tool_results[-1]["content"] or "verified" in tool_results[-1]["content"]
    assert "FINAL: marker found" in out, out[-2000:]
    assert os.path.isfile(maki_cfg.audit_log)
