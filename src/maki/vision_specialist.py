"""MolmoWeb 2 (Ai2, 4B) as a governed visual web specialist: it looks at a screenshot of Maki's isolated browser
page and PROPOSES the next step toward a goal. It never acts: a click proposal is mapped to the page element under
that point (a ref of the current snapshot), and the brain then uses the normal browser_click / browser_fill path,
so every effect still goes through classify_click, approvals and receipts.

Runtime: its own llama-server on 127.0.0.1:8091, CPU only by default ("one LLM on the GPU at a time"; the brain
keeps the GPU). Started on first use, stopped with the maki-tools process. Model card: fixed system prompt
"molmoweb", one screenshot per turn, reply = short thought + <tool_call>{"name": "computer_use", "arguments":
{"action": ..., "coordinate": [x, y] on a 0-1000 grid}}</tool_call>.
"""

from __future__ import annotations

import atexit
import base64
import json
import re
import secrets
import subprocess
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

from maki.model_server import LOCAL

PORT = 8091
MODEL = "exp/molmoweb2/allenai_molmoweb2_4B-Q4_K_M.gguf"
MMPROJ = "exp/molmoweb2/mmproj-allenai_molmoweb2_4B-f16.gguf"
ACTIONS = frozenset({"left_click", "type", "key", "scroll", "visit_url", "history_back", "wait", "terminate"})
START_TIMEOUT_S = 120
_state: dict[str, Any] = {"proc": None, "key": ""}  # the specialist server we started and its per-start key
_LOCK = threading.Lock()


def available(root: Path) -> bool:
    return (root / "models" / MODEL).is_file() and (root / "models" / MMPROJ).is_file()


def command(root: Path, *, gpu_layers: int = 0, threads: int = 8, api_key: str = "") -> list[str]:
    """llama-server for the specialist (list form, loopback only). CPU by default, vision encoder on CPU too."""
    exe = root / ".runtime" / "llama.cpp" / "llama-server.exe"
    cmd = [str(exe), "-m", str(root / "models" / MODEL), "--mmproj", str(root / "models" / MMPROJ),
           "--jinja", "-c", "8192", "-np", "1", "--host", "127.0.0.1", "--port", str(PORT), "--alias", "molmoweb2-4b",
           "-ngl", str(gpu_layers), "-t", str(threads), "--temp", "0.7", "--top-p", "0.8",
           *(["--api-key", api_key] if api_key else [])]
    return cmd if gpu_layers else [*cmd, "--no-mmproj-offload"]


def _headers() -> dict[str, str]:
    return {"Content-Type": "application/json", "Authorization": f"Bearer {_state['key']}"}


def _healthy(timeout: float = 1.0) -> bool:
    """OUR server answers: it is alive and knows the per-start key (another process on the port never gets the
    screenshots or writes the proposal; security review 5 Dec)."""
    proc = _state["proc"]
    if proc is None or proc.poll() is not None:
        return False
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{PORT}/v1/models", headers=_headers())
        with LOCAL.open(req, timeout=timeout) as r:
            return "molmoweb2-4b" in r.read().decode(errors="replace")
    except (OSError, ValueError):
        return False


def ensure(root: Path, **kw: Any) -> None:
    """Start the specialist server unless ours already answers (idempotent, one start at a time)."""
    with _LOCK:
        _ensure(root, **kw)


def _ensure(root: Path, **kw: Any) -> None:
    if _healthy():
        return
    proc = _state["proc"]
    if proc is None or proc.poll() is not None:
        log = (root / ".maki-home" / "logs")
        log.mkdir(parents=True, exist_ok=True)
        _state["key"] = secrets.token_urlsafe(24)
        with open(log / "molmoweb.log", "ab") as f:
            proc = _state["proc"] = subprocess.Popen(  # noqa: S603 - list form, our own llama-server
                command(root, api_key=_state["key"], **kw), stdout=f, stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if not _state.get("atexit"):
            _state["atexit"] = atexit.register(stop)
    t0 = time.monotonic()
    while time.monotonic() - t0 < START_TIMEOUT_S:
        if _healthy():
            return
        if proc.poll() is not None:
            raise RuntimeError(f"visual specialist exited ({proc.returncode}, port {PORT} taken?); see molmoweb.log")
        time.sleep(0.5)
    raise RuntimeError("visual specialist did not start in time")


def stop() -> None:
    proc, _state["proc"] = _state["proc"], None
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()


def parse(reply: str) -> dict[str, Any]:
    """The proposal in a reply, validated against the fixed action space; {"action": "none"} otherwise."""
    m = re.search(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", reply or "", re.S)
    thought = (reply or "")[: m.start() if m else 300].strip()[:300]
    try:
        args = json.loads(m.group(1)).get("arguments") or {} if m else {}
    except (json.JSONDecodeError, AttributeError):
        args = {}
    act = str(args.get("action") or "none")
    if act not in ACTIONS:
        return {"action": "none", "thought": thought}
    out: dict[str, Any] = {"action": act, "thought": thought}
    c = args.get("coordinate")
    if isinstance(c, (list, tuple)) and len(c) == 2 and all(isinstance(v, (int, float)) for v in c):
        out["coordinate"] = [min(max(float(c[0]), 0.0), 1000.0), min(max(float(c[1]), 0.0), 1000.0)]
    for k in ("text", "key", "url", "answer", "direction"):
        if args.get(k) is not None:
            out[k] = str(args[k])[:500]
    return out


def propose(png: bytes, goal: str, url: str, *, timeout: float = 90.0) -> dict[str, Any]:
    """One MolmoWeb step: (screenshot, goal) -> proposal dict (parse). The goal is the user's request."""
    b64 = base64.b64encode(png).decode()
    body = {"model": "molmoweb2-4b", "temperature": 0.7, "top_p": 0.8, "max_tokens": 512, "messages": [
        {"role": "system", "content": "molmoweb"},
        {"role": "user", "content": [{"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                                     {"type": "text", "text": f"\nOn {url}: {goal}"}]}]}
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}/v1/chat/completions", data=json.dumps(body).encode(),
                                 headers=_headers())
    t0 = time.monotonic()
    with LOCAL.open(req, timeout=timeout) as r:
        reply = json.loads(r.read())["choices"][0]["message"]["content"]
    return {**parse(reply), "ms": int((time.monotonic() - t0) * 1000)}
