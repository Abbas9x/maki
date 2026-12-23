"""Persistent Maki conversation over Hermes' own gateway client (one agent loop, many turns).

Uses the pinned Hermes `hermes_cli.gateway_client.connect_gateway()`, which ensures the local gateway, mints a
single-use ticket over the same-user control socket and dials ws://127.0.0.1:<port>/api/ws with the
`hermes-gateway-v1` subprotocol. Maki never sees, logs or stores the ticket. Text, voice and the HUD attach to
the same session id, so there is one conversation history and one agent loop.

Per-turn stage timings use time.monotonic() and are written locally (no prompt text) to
<home>/logs/maki-timings.jsonl.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from maki.barrier import bump_epoch, read_epoch
from maki.config import MakiConfig
from maki.freshness import ReadingTracker
from maki.hermes_bridge import hermes_env

TURN_TIMEOUT_S = 600.0
SPOKEN_PREFIX = "[spoken] "  # persona.md: voice turns are marked so the reply is shaped for speech


@dataclass
class TurnResult:
    text: str = ""
    status: str = ""
    tools: list[dict[str, Any]] = field(default_factory=list)
    marks: dict[str, float] = field(default_factory=dict)  # stage -> ms since submit
    admission_id: str | None = None
    route: dict[str, Any] = field(default_factory=dict)  # delegation decision
    streamed: str = ""  # every model delta of the turn: message.complete holds only the text after the last tool


@dataclass
class TimingLog:
    path: Path

    def write(self, rec: dict[str, Any]) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec) + "\n")
        except OSError:
            pass  # timing is diagnostic only; never break a conversation over it


def _prepare_process_env(cfg: MakiConfig) -> None:
    """Hermes reads HERMES_HOME at import/call time; point this process at Maki's isolated home."""
    keep = ("HERMES_HOME", "MAKI_ROOT", "MAKI_HOME", "MAKI_SKIP_CONTEXT_FILES", "MAKI_EPOCH_FILE",
            "MAKI_MEMORY_EXPLICIT_ONLY", "MAKI_TOOL_ALLOWLIST", "HF_HOME", "HF_HUB_DISABLE_XET", "PATH", "TEMP", "TMP")
    os.environ.update({k: v for k, v in hermes_env(cfg).items() if k in keep})
    vendor = str(cfg.root / "vendor" / "hermes-agent")
    if vendor not in sys.path:
        sys.path.append(vendor)


class MakiSession:
    """One persistent Hermes conversation. Use `async with MakiSession(cfg) as s: await s.ask("...")`."""

    def __init__(self, cfg: MakiConfig, session_id: str | None = None) -> None:
        self.cfg = cfg
        self.resume_id = session_id
        self.session_id: str | None = None
        self.client: Any = None
        self.connect_marks: dict[str, float] = {}
        self.generation: Any = None
        # sticky stop (live 9 Dec deleg_voice_hard_then_recall): a barge-in 150 ms after prompt.submit carried the
        # PREVIOUS turn's generation (no event of the new turn yet), the gateway dropped it (stale_generation, or a
        # queued turn: no agent to stop) and the turn ran 30 fenced calls. A stop asked during a turn is re-sent
        # with that turn's own generation when its first event shows it running.
        self._stop_asked = False
        self._stopped_gen: Any = None
        self._resends: set[asyncio.Future[None]] = set()
        self.timings = TimingLog(cfg.home / "logs" / "maki-timings.jsonl")
        self.readings = ReadingTracker()  # live readings already in context -> per-turn staleness note
        self._stack: AsyncExitStack | None = None
        self._lock = asyncio.Lock()  # one turn at a time per client; the gateway also serialises the session
        self._subscribers: set[asyncio.Queue[Any]] = set()
        self._pump: asyncio.Task[None] | None = None
        self._turn_queue: asyncio.Queue[Any] = asyncio.Queue()

    async def __aenter__(self) -> MakiSession:
        t0 = time.monotonic()
        _prepare_process_env(self.cfg)
        self.cfg.workspace.mkdir(parents=True, exist_ok=True)
        from hermes_cli.gateway_client import connect_gateway
        self.connect_marks["import_ms"] = (time.monotonic() - t0) * 1000
        self._stack = AsyncExitStack()
        self.client = await self._stack.enter_async_context(connect_gateway())
        self.connect_marks["attach_ms"] = (time.monotonic() - t0) * 1000
        description = await self.client.rpc("runtime.describe")
        if self.resume_id:
            snap = await self.client.rpc("session.resume", session_id=self.resume_id)
        else:
            params = description.get("session_create", {}).get("parameters", [])
            if "cwd" not in params:  # without it Hermes would load context files from wherever we run
                raise RuntimeError("this Hermes gateway cannot set the session working directory")
            extra = {"cwd": str(self.cfg.workspace)}
            snap = await self.client.rpc("session.create", request_id=uuid.uuid4().hex, source="cli", **extra)
        self.session_id = snap["stored_session_id"] if "stored_session_id" in snap else snap.get("session_id")
        self.generation = (snap.get("info") or {}).get("execution_generation")
        self.connect_marks["session_ms"] = (time.monotonic() - t0) * 1000
        self.timings.write({"event": "connect", "session": self.session_id, **self._round(self.connect_marks)})
        self._pump = asyncio.create_task(self._run_pump())
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._pump is not None:
            self._pump.cancel()
        if self._stack is not None:
            await self._stack.aclose()

    async def _run_pump(self) -> None:
        """The client's single event reader: fan out this session's events (or a disconnect) to subscribers."""
        while True:
            ev = await self.client.events.get()
            if isinstance(ev, Exception):
                for q in list(self._subscribers):
                    q.put_nowait(ev)
                return
            p = ev.get("params", {})
            if p.get("session_id") not in (self.session_id, "", None):
                continue
            self.generation = p.get("execution_generation", self.generation)
            for q in list(self._subscribers):
                q.put_nowait(p)

    def subscribe(self) -> asyncio.Queue[Any]:
        """Queue receiving every event of this session (voice, HUD); call unsubscribe() when done."""
        q: asyncio.Queue[Any] = asyncio.Queue()
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[Any]) -> None:
        self._subscribers.discard(q)

    async def rpc(self, method: str, **params: Any) -> Any:
        return await self.client.rpc(method, **params)

    @staticmethod
    def _round(d: dict[str, float]) -> dict[str, float]:
        return {k: round(v, 1) for k, v in d.items()}

    async def events(self, res: TurnResult) -> AsyncIterator[dict[str, Any]]:
        """Yield this turn's admission-scoped events until its message.complete (or raise on disconnect)."""
        held: list[dict[str, Any]] = []

        def owner(p: dict[str, Any]) -> Any:
            return p.get("admission_id") or (p.get("payload") or {}).get("admission_id")

        queue = self._turn_queue
        while True:
            p = await queue.get()
            if isinstance(p, Exception):
                raise p
            if p.get("session_id") != self.session_id:
                continue
            if owner(p) and res.admission_id is None:
                held.append(p)  # the owner can publish before prompt.submit's answer arrives
                continue
            batch = [q for q in [*held, p] if not owner(q) or owner(q) == res.admission_id]
            held.clear()
            for q in batch:
                gen = q.get("execution_generation")
                if self._stop_asked and gen is not None and gen != self._stopped_gen and owner(q) == res.admission_id:
                    self._stopped_gen = gen  # once per generation
                    t = asyncio.ensure_future(self._send_interrupt(gen))
                    self._resends.add(t)
                    t.add_done_callback(lambda d: (self._resends.discard(d), d.cancelled() or d.exception()))
                yield q
                if q.get("type") == "message.complete" and owner(q) == res.admission_id:
                    return

    async def ask(self, text: str, on_event: Any = None, *, voice_turn: bool = False,
                  interrupted: bool = False) -> TurnResult:
        """Submit one user turn and wait for the reply. on_event(kind, payload) streams deltas/tool events.

        voice_turn marks a spoken request: Hermes routes it as a voice turn, and the model sees it as
        "[spoken] ..." (persona: reply in short plain speech; the transcript may contain mishearings).
        interrupted: the previous spoken reply was cut off by the user (barge-in); Hermes prepends its
        trusted note to this turn's model input so the model does not assume the rest was heard.
        """
        if voice_turn:
            text = f"{SPOKEN_PREFIX}{text}"
        text = self.readings.note() + text
        async with self._lock:
            self._stop_asked, self._stopped_gen = False, None  # a new turn: an earlier stop is not this turn's
            self._turn_queue = self.subscribe()
            res = TurnResult()
            t0 = time.monotonic()

            def mark(stage: str) -> None:
                res.marks.setdefault(stage, (time.monotonic() - t0) * 1000)

            async def consume() -> None:
                async for p in self.events(res):
                    kind, payload = p.get("type"), p.get("payload") or {}
                    if kind == "message.delta":
                        mark("first_token")
                        if not payload.get("maki_controller"):
                            res.streamed += str(payload.get("text") or "")
                    elif kind == "tool.start":
                        mark("first_tool_start")
                        res.tools.append({"name": payload.get("tool_name") or payload.get("name"), "t_start":
                                          round((time.monotonic() - t0) * 1000, 1)})
                    elif kind == "tool.complete":
                        if res.tools:
                            res.tools[-1]["t_end"] = round((time.monotonic() - t0) * 1000, 1)
                            res.tools[-1]["is_error"] = bool(payload.get("is_error"))
                    elif kind == "message.complete":
                        mark("complete")
                        res.text = str(payload.get("text") or payload.get("content") or "")
                        res.status = str(payload.get("status") or "complete")
                    if on_event is not None:
                        on_event(kind, payload)

            consumer = asyncio.create_task(consume())
            try:  # patch 0007: bind the turn to the epoch NOW (admission), not when a queued turn starts
                admitted_epoch: dict[str, int] = {"maki_epoch": read_epoch(self.cfg.interrupt_barrier)}
            except (OSError, ValueError):
                admitted_epoch = {}  # unreadable: Hermes reads it at turn start and fails closed the same way
            receipt = await self.client.rpc("prompt.submit", session_id=self.session_id,
                                            input_id=uuid.uuid4().hex, text=text, **admitted_epoch,
                                            **({"voice_turn": True} if voice_turn else {}),
                                            **({"interrupted": True} if interrupted else {}))
            mark("admitted")
            res.admission_id = (receipt or {}).get("admission_id")
            try:
                await asyncio.wait_for(consumer, TURN_TIMEOUT_S)
            finally:
                consumer.cancel()
                self.unsubscribe(self._turn_queue)
            self.readings.record([t["name"] for t in res.tools])
            self.timings.write({"event": "turn", "session": self.session_id, "chars_in": len(text),
                                "chars_out": len(res.text), "status": res.status, "tools": res.tools,
                                **self._round(res.marks)})
            return res

    async def turn_running(self, session_id: str | None = None) -> bool | None:
        """Gateway's view of whether a turn is running in the session: True/False, None when it cannot tell."""
        try:
            info = await asyncio.wait_for(
                self.client.rpc("session.info", session_id=session_id or self.session_id), 10)
        except Exception:  # noqa: BLE001 — unknown; callers keep the barrier up
            return None
        running = (info or {}).get("running") if isinstance(info, dict) else None
        return running if isinstance(running, bool) else None

    async def interrupt(self) -> None:
        """Stop the current turn (barge-in). Already-executed tool actions are NOT rolled back."""
        self._stop_asked = True  # sticky until the next ask(): re-sent if this turn shows a newer generation
        await self._send_interrupt(self.generation)

    async def _send_interrupt(self, gen: Any) -> None:
        self._stopped_gen = gen
        try:
            await self.client.rpc("session.interrupt", session_id=self.session_id, execution_generation=gen)
        except ValueError as e:  # GatewayClientError: the turn's own event re-sends it with its generation
            if "stale_generation" not in str(e):
                raise


def delete_stored(cfg: MakiConfig, session_id: str) -> bool:
    """Permanently delete a stored Hermes session (row, messages, search index, transcript files) the way Hermes'
    own ``session.delete`` does. False when no such session exists. Raises if it is still live in a gateway."""
    _prepare_process_env(cfg)
    from agent.onboarding_record import delete_chat
    from hermes_constants import get_hermes_home
    from hermes_state import SessionDB
    db = SessionDB()
    try:
        return bool(delete_chat(db, session_id, lambda: db.delete_session(
            session_id, sessions_dir=get_hermes_home() / "sessions", exclude_active_write_guards=True,
            include_compression_chain=True)))  # a long chat lives on in its compression continuations
    finally:
        db.close()


async def query_running(cfg: MakiConfig, session_id: str | None) -> bool | None:
    """Ask an ALREADY RUNNING gateway whether a session has a turn running (no session is created)."""
    if not session_id:
        return None
    _prepare_process_env(cfg)
    from hermes_cli.gateway_client import connect_gateway
    try:
        async with connect_gateway() as client:
            info = await asyncio.wait_for(client.rpc("session.info", session_id=session_id), 10)
    except Exception:  # noqa: BLE001 — unknown
        return None
    running = info.get("running") if isinstance(info, dict) else None
    return running if isinstance(running, bool) else None


async def repl(cfg: MakiConfig, session_id: str | None = None) -> None:
    """Minimal text front-end over the persistent session (voice and HUD attach the same way)."""
    async with MakiSession(cfg, session_id) as raw:
        print(f"Session {raw.session_id}; attached in {raw.connect_marks['session_ms']:.0f} ms. Ctrl+C or /quit to "
              "exit.", file=sys.stderr)
        s = raw
        try:
            await _repl_loop(s)
        finally:
            # Ctrl+C / timeout / exit can leave a gateway turn running: its tools calls must not execute.
            bump_epoch(cfg.interrupt_barrier)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(s.interrupt(), 5)


def brain_command(cfg: MakiConfig, line: str, busy: Any = None) -> str:
    """`/brain [fast|advanced]` typed by the local user in a Maki console. The switch takes effect at the next
    turn of this same session (Hermes adopts the new model from its config; history is kept). One model is
    loaded at a time."""
    from maki import brain
    parts = line.split()
    if len(parts) == 1:
        st = brain.read_state(cfg.home)
        return f"brain: {st['active']} ({st['phase']})" + (f"; {st['detail']}" if st.get("detail") else "")
    if parts[1] not in brain.BRAINS:
        return "usage: /brain [fast|advanced]"
    r = brain.switch(cfg, parts[1], busy=busy)
    if r.get("ok"):
        brain.write_state(cfg.home, delegated=None)
    tail = f" in {r['switch_s']} s" if r.get("switch_s") is not None else ""
    return (f"brain: {r.get('active')} ({r.get('phase')}){tail}: {r.get('why')}" if r.get("ok") else
            f"brain switch to {parts[1]} failed: {r.get('why')}; active: {r.get('active')} ({r.get('phase')})")


async def _repl_loop(s: MakiSession) -> None:
    loop = asyncio.get_running_loop()
    while True:
        line = (await loop.run_in_executor(None, input, "you> ")).strip()
        if line in {"/quit", "/exit"}:
            return
        if not line:
            continue
        if line.split()[0] == "/brain":  # local keyboard command: never sent to the model
            # a timed-out ask may leave a turn running in the gateway: refuse then (unknown counts as running)
            running = await s.turn_running()
            msg = await asyncio.to_thread(brain_command, s.cfg, line, lambda r=running: r)
            print(msg, file=sys.stderr)
            continue

        def show(kind: str, payload: dict[str, Any]) -> None:
            if kind == "message.delta":
                print(payload.get("text") or payload.get("delta") or "", end="", flush=True)
            elif kind == "tool.start":
                print(f"\n  [tool] {payload.get('tool_name') or payload.get('name')}", flush=True)

        r = await s.ask(line, show)
        m = r.marks
        print(f"\n  ({r.status}; first token {m.get('first_token', 0):.0f} ms, done {m.get('complete', 0):.0f} ms)",
              file=sys.stderr)
