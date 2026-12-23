"""A barge-in that reaches the gateway before the new turn's first event must still stop that turn (live 9 Dec)."""
from __future__ import annotations

import asyncio
from typing import Any

from maki.session import MakiSession, TurnResult


class _Client:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    async def rpc(self, method: str, **p: Any) -> Any:
        self.calls.append((method, p.get("execution_generation")))
        if method == "session.interrupt" and p.get("execution_generation") == 1:
            raise ValueError("stale_generation")  # GatewayClientError: the previous turn's generation
        return {}


def _session() -> tuple[MakiSession, _Client]:
    s = object.__new__(MakiSession)
    s.session_id, s.generation, s.client = "S", 1, _Client()
    s._stop_asked, s._stopped_gen, s._resends = False, None, set()
    s._turn_queue = asyncio.Queue()
    return s, s.client


def test_a_stop_sent_with_a_stale_generation_is_resent_with_the_turns_own() -> None:
    async def go() -> list[tuple[str, Any]]:
        s, c = _session()
        res = TurnResult()
        res.admission_id = "A"
        await s.interrupt()  # before any event of the new turn: generation 1 (stale), swallowed
        for t in ("message.start", "tool.start", "message.complete"):
            s._turn_queue.put_nowait({"session_id": "S", "type": t, "execution_generation": 2, "admission_id": "A"})
        async for _ in s.events(res):
            pass
        await asyncio.sleep(0)
        return c.calls
    assert asyncio.run(go()) == [("session.interrupt", 1), ("session.interrupt", 2)]  # once per generation


def test_no_stop_asked_sends_nothing() -> None:
    async def go() -> list[tuple[str, Any]]:
        s, c = _session()
        res = TurnResult()
        res.admission_id = "A"
        s._turn_queue.put_nowait({"session_id": "S", "type": "message.complete", "execution_generation": 2,
                                  "admission_id": "A"})
        async for _ in s.events(res):
            pass
        return c.calls
    assert asyncio.run(go()) == []
