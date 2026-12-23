"""Persistent Hermes session against the real local model (opt-in: MAKI_LIVE=1 and `maki model start`)."""

import asyncio
import os
import urllib.request

import pytest

from maki.config import load_config
from maki.session import MakiSession


def _model_up() -> bool:
    try:
        with urllib.request.urlopen("http://127.0.0.1:8080/health", timeout=2) as r:
            return r.status == 200
    except OSError:
        return False


pytestmark = pytest.mark.skipif(os.environ.get("MAKI_LIVE") != "1" or not _model_up(),
                                reason="needs MAKI_LIVE=1 and the local model server")


def test_multi_turn_context_and_interrupt():
    async def go():
        async with MakiSession(load_config()) as s:
            first = await s.ask("Remember the code word 'heliotrope'. Reply with just OK.")
            assert first.status == "complete"
            follow = await s.ask("What was the code word? One word.")
            assert "heliotrope" in follow.text.lower()

            started = asyncio.Event()

            def on_event(kind, _payload):
                if kind == "message.delta":
                    started.set()

            long_turn = asyncio.create_task(s.ask("Count from 1 to 400, one number per line.", on_event))
            await asyncio.wait_for(started.wait(), 60)
            await s.interrupt()
            res = await asyncio.wait_for(long_turn, 60)
            assert res.status == "interrupted", res.status
            assert "400" not in res.text
            after = await s.ask("Reply with just the word ready.")  # session still usable after barge-in
            assert "ready" in after.text.lower()
            return first, follow, res, after
    asyncio.run(go())
