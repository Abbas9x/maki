"""Interrupt-barrier recovery: decide whether a leftover barrier can be lifted WITHOUT letting a stale turn act.

What a barrier protects against: a Hermes turn the user interrupted still issuing effectful maki-tools calls.
Facts about the pinned Hermes gateway (fd8a6c41) this relies on:
- `session.info.running` is cleared by the gateway's worker after the agent loop returned (message.complete is
  emitted first). Once it is false that turn issues no further tool calls.
- A tool call Hermes already sent is executed by maki-tools independently; Hermes giving up on it does not stop
  it. maki-tools therefore publishes its in-flight effectful calls (`tools-<pid>.json`), and recovery waits for 0.
- A gateway that exited (crash, restart, idle exit) takes its turns with it; its maki-tools child exits on EOF.
  A gateway instance is identified by (pid, process create time), so a reused pid is not mistaken for it.

Safe to lift = no live maki-tools effect in flight AND (the barrier's gateway instance is gone, OR that same
instance reports the barrier's session as not running). Anything unknown keeps the barrier: never a timeout.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import psutil

from maki.barrier import barrier_info, clear_barrier, tools_activity

NO_GATEWAY: dict[str, Any] = {}  # sentinel: verified that no gateway process is registered/alive
SETTLE_S = 0.5  # in-flight must read 0 twice this far apart (a request already in the pipe shows up meanwhile)


def gateway_identity(home: Path) -> dict[str, Any] | None:
    """The gateway instance registered in HERMES_HOME: {pid, created}; NO_GATEWAY when verified absent (no state
    file, or its pid is gone); None when it cannot be told (unreadable file, access error). A "stopped" state
    field is ignored while the pid is alive."""
    try:
        state = json.loads((home / "gateway_state.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return NO_GATEWAY
    except (OSError, ValueError):
        return None
    try:
        pid = int(state["pid"])
        return {"pid": pid, "created": round(psutil.Process(pid).create_time(), 3)}
    except psutil.NoSuchProcess:
        return NO_GATEWAY
    except (KeyError, TypeError, ValueError, psutil.Error):
        return None


def instance_alive(ident: dict[str, Any]) -> bool | None:
    """Is that exact gateway instance still running? None when the record cannot be interpreted."""
    try:
        pid, created = int(ident["pid"]), float(ident["created"])
    except (KeyError, TypeError, ValueError):
        return None
    try:
        return abs(psutil.Process(pid).create_time() - created) < 0.01
    except psutil.NoSuchProcess:
        return False
    except psutil.Error:
        return None


@dataclass
class Assessment:
    barrier: dict[str, Any] | None
    safe: bool
    reasons: list[str] = field(default_factory=list)

    def explain(self) -> str:
        return "; ".join(self.reasons)


RunningQuery = Callable[[str | None], Awaitable[bool | None]]


def _inflight(a: dict[str, object]) -> int:
    n = a.get("inflight", 1)
    return n if isinstance(n, int) else 1  # unreadable count: busy


async def assess(barrier: Path, running: RunningQuery | None, *, settle_s: float = SETTLE_S,
                 current: dict[str, Any] | None = None) -> Assessment:
    """Can the barrier be lifted now? `running(session)` asks the CURRENT gateway (None: no connection).

    `current` is NO_GATEWAY when the caller verified that no gateway runs at all (then no turn can act).
    """
    info = barrier_info(barrier)
    if info is None:
        return Assessment(None, True, ["no barrier"])
    if not info:
        return Assessment(info, False, ["barrier record unreadable; cannot tell which turn it fences"])
    busy = [a for a in tools_activity(barrier) if _inflight(a) > 0]
    if busy:
        return Assessment(info, False, [f"maki-tools pid {a.get('pid')} is executing an effectful call" for a in busy])
    reasons: list[str] = []
    gw: dict[str, Any] = info["gateway"] if isinstance(info.get("gateway"), dict) else {}  # type: ignore[assignment]
    alive = instance_alive(gw) if gw else None
    if alive is not True and current is NO_GATEWAY:
        reasons.append("no Hermes gateway is running, so no turn can act")
    elif alive is False:
        reasons.append(f"the gateway that ran the turn (pid {gw.get('pid')}) has exited; its turn cannot act")
    else:
        raw_sid = info.get("session")
        sid = raw_sid if isinstance(raw_sid, str) else None
        if running is None:
            return Assessment(info, False, ["the gateway that ran the turn may still be up and Maki cannot ask it"])
        state = await running(sid)
        if state is not False:
            why = "still running" if state else "did not report its state"
            return Assessment(info, False, [f"session {sid or '(unknown)'} {why} on the gateway"])
        if alive is None:
            reasons.append("barrier predates gateway identity; current gateway reports the session idle")
        reasons.append(f"session {sid} reported idle by its gateway")
    await asyncio.sleep(settle_s)  # a request already written to maki-tools' pipe becomes visible as in-flight
    if any(_inflight(a) > 0 for a in tools_activity(barrier)):
        return Assessment(info, False, ["a maki-tools effectful call started while checking"])
    reasons.append("no maki-tools effect in flight")
    return Assessment(info, True, reasons)


def audit(barrier: Path, event: str, a: Assessment, **extra: Any) -> None:
    log = barrier.with_name("barrier-audit.jsonl")
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"t": time.strftime("%Y-%m-%dT%H:%M:%S"), "event": event, "safe": a.safe,
                            "reasons": a.reasons, "barrier": a.barrier, **extra}) + "\n")


async def lift_if_safe(barrier: Path, running: RunningQuery | None, by: str,
                       settle_s: float = SETTLE_S) -> Assessment:
    a = await assess(barrier, running, settle_s=settle_s)
    if a.safe and a.barrier is not None:
        clear_barrier(barrier)
        audit(barrier, "lifted", a, by=by)
    return a
