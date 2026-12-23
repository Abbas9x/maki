"""Turn-epoch binding (Hermes patch 0005): a request from a cancelled turn never executes, however late it arrives.

Deterministic: the "delay" is simply that the request is delivered after the interruption was raised AND cleared
(longer than any settle timer: 0.02 s voice, 0.5 s CLI), so it does not depend on a race happening naturally.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from maki.authz import Authorizer
from maki.barrier import bump_epoch, clear_barrier, ensure_epoch, epoch_path, raise_barrier, read_epoch

HERMES = Path(__file__).resolve().parents[1] / "vendor" / "hermes-agent"


class Approve:
    def __init__(self) -> None:
        self.asked: list[Any] = []

    def ask(self, req: Any) -> bool:
        self.asked.append(req)
        return True


def ctx(epoch: int | None) -> Any:
    return SimpleNamespace(request_context=SimpleNamespace(meta=None if epoch is None else {"maki_turn_epoch": epoch}))


def server(maki_cfg: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    from maki.tools.server import build_server
    monkeypatch.setenv("MAKI_REQUIRE_TURN_EPOCH", "1")
    maki_cfg.effectful_enabled = True
    maki_cfg.browser.enabled = False
    maki_cfg.workspace.mkdir(parents=True, exist_ok=True)
    ensure_epoch(maki_cfg.interrupt_barrier)  # as hermes_bridge does before the gateway starts
    return build_server(maki_cfg, Authorizer(Approve(), owned_pids=set))[0]


def write(mcp: Any, name: str, epoch: int | None) -> dict[str, Any]:
    out = asyncio.run(mcp.call_tool("write_text_file", {"path": str(name), "content": "x"}, ctx(epoch)))
    return json.loads(out.content[0].text)


def test_delayed_request_from_cancelled_turn_is_refused(maki_cfg: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    mcp = server(maki_cfg, monkeypatch)
    barrier = maki_cfg.interrupt_barrier
    turn_a = read_epoch(barrier)                      # turn A starts; Hermes records its epoch
    raise_barrier(barrier, 1)                  # user interrupts turn A
    clear_barrier(barrier)                            # recovery lifts the barrier
    time.sleep(0.6)                                   # longer than both settle timers
    stale = maki_cfg.workspace / "stale.txt"
    r = write(mcp, str(stale), turn_a)                # turn A's delayed request finally arrives
    assert r["receipt"]["status"] == "denied" and "interrupted or superseded" in r["receipt"]["reason"]
    assert not stale.exists()
    fresh = maki_cfg.workspace / "fresh.txt"
    r = write(mcp, str(fresh), read_epoch(barrier))   # turn B (started after the interruption) works
    assert r["receipt"]["status"] == "verified" and fresh.exists()


def test_effect_without_turn_identity_is_refused(maki_cfg: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    mcp = server(maki_cfg, monkeypatch)
    for bad in (None, read_epoch(maki_cfg.interrupt_barrier) + 5):
        r = write(mcp, str(maki_cfg.workspace / "x.txt"), bad)
        assert r["receipt"]["status"] == "denied"


def test_stale_turn_denials_do_not_block_the_next_turn(maki_cfg: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    mcp = server(maki_cfg, monkeypatch)
    path = str(maki_cfg.workspace / "again.txt")
    stale = read_epoch(maki_cfg.interrupt_barrier) - 1
    for _ in range(3):
        assert write(mcp, path, stale)["receipt"]["status"] == "denied"
    assert write(mcp, path, read_epoch(maki_cfg.interrupt_barrier))["receipt"]["status"] == "verified"


def test_reads_do_not_need_turn_identity(maki_cfg: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    mcp = server(maki_cfg, monkeypatch)
    out = asyncio.run(mcp.call_tool("current_time", {}, ctx(None)))
    assert json.loads(out.content[0].text)["receipt"]["status"] == "verified"


def test_only_one_conversation_client(maki_cfg: Any) -> None:
    import subprocess

    from maki.barrier import single_client
    code = ("import sys; from pathlib import Path; from maki.barrier import single_client, ClientBusyError\n"
            "try:\n    with single_client(Path(sys.argv[1])): print('got')\n"
            "except ClientBusyError: print('busy')")
    probe = [sys.executable, "-c", code, str(maki_cfg.interrupt_barrier)]
    with single_client(maki_cfg.interrupt_barrier):
        assert subprocess.run(probe, capture_output=True, text=True, check=True).stdout.strip() == "busy"
    assert subprocess.run(probe, capture_output=True, text=True, check=True).stdout.strip() == "got"


# ---- Hermes side of patch 0005 ----------------------------------------------------------------------------------
@pytest.fixture
def hermes_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(HERMES))
    sys.modules.pop("tools.maki_turn", None)


def test_hermes_turn_records_epoch_and_sends_it(hermes_path: None, maki_cfg: Any,
                                                monkeypatch: pytest.MonkeyPatch) -> None:
    import contextvars

    from tools import maki_turn
    from tools.mcp_tool_handlers import _call_tool_racing_stdio_death

    barrier = maki_cfg.interrupt_barrier
    raise_barrier(barrier, 1)
    clear_barrier(barrier)
    monkeypatch.setenv("MAKI_EPOCH_FILE", str(epoch_path(barrier)))

    def turn() -> dict[str, Any] | None:
        maki_turn.begin_turn()
        return maki_turn.call_meta()

    assert contextvars.copy_context().run(turn) == {"maki_turn_epoch": read_epoch(barrier)}
    monkeypatch.setenv("MAKI_EPOCH_FILE", str(maki_cfg.home / "missing" / "epoch"))
    assert contextvars.copy_context().run(turn) is None  # patch 0008: missing -> unbound (denied), never 0

    def session_turn() -> dict[str, Any] | None:  # patch 0010: the conversation travels with every call
        maki_turn.begin_turn(None, "hi", "sess-1")
        return maki_turn.call_meta()

    assert contextvars.copy_context().run(session_turn) == {"maki_session": "sess-1"}
    monkeypatch.setenv("MAKI_EPOCH_FILE", str(epoch_path(barrier)))
    assert contextvars.copy_context().run(session_turn) == {"maki_turn_epoch": read_epoch(barrier),
                                                            "maki_session": "sess-1"}

    seen: dict[str, Any] = {}

    class Session:
        async def call_tool(self, name: str, arguments: Any = None, **kw: Any) -> str:
            seen.update(kw)
            return "ok"

    srv = SimpleNamespace(session=Session())
    assert asyncio.run(_call_tool_racing_stdio_death(srv, "maki", "t", {}, None,
                                                     meta={"maki_turn_epoch": 7})) == "ok"
    assert seen["meta"] == {"maki_turn_epoch": 7}


# ---- patch 0007 / epoch high-water: findings from the D1 review ------------------------------------------------
def test_queued_turn_keeps_its_admission_epoch(hermes_path: None, maki_cfg: Any,
                                               monkeypatch: pytest.MonkeyPatch) -> None:
    """A turn submitted before an interruption but started after it is bound to the SUBMIT-time epoch."""
    import contextvars

    from tools import maki_turn

    barrier = maki_cfg.interrupt_barrier
    monkeypatch.setenv("MAKI_EPOCH_FILE", str(epoch_path(barrier)))
    ensure_epoch(barrier)
    admitted = read_epoch(barrier)          # client submits turn A (queued behind something)
    raise_barrier(barrier, 1)               # user interrupts
    clear_barrier(barrier)

    def turn() -> dict[str, Any] | None:   # turn A only starts now
        maki_turn.begin_turn(admitted)
        return maki_turn.call_meta()

    meta = contextvars.copy_context().run(turn)
    assert meta is not None and meta == {"maki_turn_epoch": admitted} and admitted != read_epoch(barrier)
    mcp = server(maki_cfg, monkeypatch)
    r = write(mcp, str(maki_cfg.workspace / "queued.txt"), meta["maki_turn_epoch"])
    assert r["receipt"]["status"] == "denied" and not (maki_cfg.workspace / "queued.txt").exists()


def test_admission_epoch_is_validated_and_survives_the_worker_boundary(hermes_path: None) -> None:
    from gateway.session_surface import admit_surface, arm_surface_turn, restore_surface, surface_turn_scope
    from hermes_state_runtime import RuntimeStoreError

    committed = admit_surface({"maki_epoch": 42})["surface_v1"]
    assert committed == {"maki_epoch": 42} and restore_surface(committed) == committed
    for bad in (True, -1, "42", 1.5):
        with pytest.raises(RuntimeStoreError):
            admit_surface({"maki_epoch": bad})
    agent = SimpleNamespace(valid_tool_names=set())
    with surface_turn_scope(committed):
        arm_surface_turn(agent)
    assert agent._maki_admission_epoch == 42
    with surface_turn_scope({}):
        arm_surface_turn(agent)             # a reused agent never inherits the previous turn's epoch
    assert agent._maki_admission_epoch is None


def test_deleted_epoch_never_revives_an_old_turn(maki_cfg: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    barrier = maki_cfg.interrupt_barrier
    mcp = server(maki_cfg, monkeypatch)
    old = read_epoch(barrier)
    assert write(mcp, str(maki_cfg.workspace / "a.txt"), old)["receipt"]["status"] == "verified"
    epoch_path(barrier).unlink()            # token deleted: unreadable, so every effect is denied
    with pytest.raises(OSError):
        read_epoch(barrier)
    for e in (0, old):
        assert write(mcp, str(maki_cfg.workspace / "b.txt"), e)["receipt"]["status"] == "denied"
    ensure_epoch(barrier)                   # recreated (bridge start / next interrupt): a fresh token
    assert read_epoch(barrier) != old
    assert write(mcp, str(maki_cfg.workspace / "c.txt"), old)["receipt"]["status"] == "denied"
    assert bump_epoch(barrier) != old and write(
        mcp, str(maki_cfg.workspace / "d.txt"), read_epoch(barrier))["receipt"]["status"] == "verified"


def test_restart_deletion_and_clock_rollback_cannot_revive_an_old_turn(
        maki_cfg: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The D1 design derived epochs from the wall clock and kept a per-process high-water mark: a deleted file
    plus a restarted tool server (mark lost) let a turn bound to "missing = 0" match again, and a rolled-back
    clock could re-reach an old value. Tokens are now random and compared only for equality."""
    import maki.barrier as mb

    barrier = maki_cfg.interrupt_barrier
    monkeypatch.setattr(time, "time_ns", lambda: 1_000_000_000)  # a frozen / rolled-back clock is irrelevant
    server(maki_cfg, monkeypatch)
    seen = {read_epoch(barrier)}
    for _ in range(200):                    # rapid interrupts and restarts: never a repeated value
        epoch_path(barrier).unlink(missing_ok=True) if len(seen) % 7 == 0 else None
        seen.add(mb.bump_epoch(barrier))
    assert len(seen) == 201 and all(0 < e < 2**63 for e in seen)
    stale = sorted(seen - {read_epoch(barrier)})
    epoch_path(barrier).unlink()
    fresh = server(maki_cfg, monkeypatch)   # a NEW tool server process (no memory of earlier values)
    for e in (0, *stale[:5]):
        assert write(fresh, str(maki_cfg.workspace / "s.txt"), e)["receipt"]["status"] == "denied"
    assert not (maki_cfg.workspace / "s.txt").exists()


def test_parallel_tool_workers_carry_the_turn_epoch(hermes_path: None, maki_cfg: Any,
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    """Hermes runs concurrent tool calls in a pool; each worker must still send ITS turn's epoch."""
    import contextvars
    from concurrent.futures import ThreadPoolExecutor

    from tools import maki_turn
    from tools.thread_context import propagate_context_to_thread

    barrier = maki_cfg.interrupt_barrier
    ensure_epoch(barrier)
    monkeypatch.setenv("MAKI_EPOCH_FILE", str(epoch_path(barrier)))

    def turn() -> list[Any]:
        maki_turn.begin_turn()
        with ThreadPoolExecutor(max_workers=4) as pool:  # as agent/tool_executor.py submits workers
            futs = [pool.submit(propagate_context_to_thread(maki_turn.call_meta)) for _ in range(8)]
            return [f.result() for f in futs]

    metas = contextvars.copy_context().run(turn)
    assert metas == [{"maki_turn_epoch": read_epoch(barrier)}] * 8
    with ThreadPoolExecutor(max_workers=1) as pool:    # a worker WITHOUT propagation has no epoch -> denied
        assert pool.submit(maki_turn.call_meta).result() is None
