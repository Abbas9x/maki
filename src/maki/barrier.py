"""Interrupt barrier: stale tool calls from an interrupted voice turn must not execute.

Two pieces of state in <home>/run:
- `interrupt-barrier` (up/down): written by the voice client before it interrupts a Hermes turn. While it exists,
  maki-tools denies every effectful call.
- `interrupt-epoch` (opaque token): replaced by a fresh random 63-bit value on every interrupt, so a value is
  never reused (no clock, no counter: deletion, restarts and clock rollback cannot revive it). maki-tools reads it
  before authorization and denies if it changed by the time authorization (e.g. an approval dialog) returns,
  so an approval given to a request the user has since talked over is discarded even if the barrier is
  already down again.

Fail closed: an unreadable or missing epoch counts as "interrupted". A barrier is never released by a timer or by
its client exiting (the Hermes gateway, and the turn it runs, can outlive the client). It is removed only by a
voice client that has confirmation that the interrupted turn ended (its message.complete, or the gateway
reporting the recorded session as not running), or by the user (`maki barrier clear`).
"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import psutil


def epoch_path(barrier: Path) -> Path:
    return barrier.with_name("interrupt-epoch")


def task_path(barrier: Path) -> Path:
    return barrier.with_name("maki-task")


RESEARCH_TOOLS = frozenset({"web_research", "current_time", "system_status", "ask_advanced_brain"})


def read_scope(barrier: Path) -> str:
    """The current request's tool scope ("research" or ""), set by Delegator.ask from the user's own words."""
    try:
        scope = json.loads(task_path(barrier).read_text(encoding="utf-8")).get("scope", "")
    except (OSError, ValueError, AttributeError):
        return ""
    return scope if isinstance(scope, str) else ""


def widen_scope(barrier: Path) -> None:
    """An interrupted request continued with words that need more than research ('...and save it to a note'): the
    same task, the restriction lifted. Never narrows."""
    try:
        data = json.loads(task_path(barrier).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if isinstance(data, dict) and data.get("scope"):
        _write(task_path(barrier), {k: v for k, v in {**data, "scope": ""}.items() if k != "prefetch"})


def read_request(barrier: Path) -> str:
    """The user's own words for the current research request ('' otherwise): the research engine plans from them, not
    only from the question the model writes into each call (live 7 Dec: the 27B narrowed "strongest new models ...
    compare reasoning, tool use, speed, memory" to four models it already knew; the criteria were lost). Local only."""
    try:
        data = json.loads(task_path(barrier).read_text(encoding="utf-8"))
        req, ts = data.get("request", ""), float(data.get("ts") or 0)
    except (OSError, ValueError, TypeError, AttributeError):
        return ""
    # security review (v3.5): an old request must never steer a later, unrelated search
    return req if isinstance(req, str) and 0 <= time.time() - ts < REQUEST_MAX_AGE_S else ""


REQUEST_MAX_AGE_S = 900.0  # one research request's lifetime; a later web_research call plans from its own question


def begin_task(barrier: Path, scope: str = "", request: str = "") -> str:
    """A new user request: a fresh task id. maki-tools stamps it on journal records, so a CONFIRMED commit (a launch,
    a submit) repeated inside the same request is a repeat, while the same action asked for in a NEW request is not.
    Unresolved effects ignore it and gate across tasks."""
    task = secrets.token_hex(8)
    _write(task_path(barrier), {"task": task, "ts": time.time(), "scope": scope,
                                **({"request": request[:600]} if scope == "research" else {})})
    return task


def request_prefetch(barrier: Path, task: str) -> bool:
    """The delegator, after routing and privacy labelling: this research request may be researched now, while the
    advanced brain loads (v3.6). Only for the current task, only when it holds a research request."""
    try:
        data = json.loads(task_path(barrier).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if (not isinstance(data, dict) or data.get("task") != task or data.get("scope") != "research"
            or not data.get("request")):
        return False
    _write(task_path(barrier), {**data, "prefetch": True})
    return True


def cancel_prefetch(barrier: Path) -> None:
    """Stop / barge-in: a running prefetch of the current request stops at its next check (review: a Stop that
    raises no barrier, e.g. text mode, must still end it)."""
    try:
        data = json.loads(task_path(barrier).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if isinstance(data, dict) and data.get("prefetch"):
        _write(task_path(barrier), {k: v for k, v in data.items() if k != "prefetch"})


def read_prefetch(barrier: Path) -> tuple[str, str] | None:
    """(task, the user's request) when the current research request was released for prefetch and is fresh."""
    try:
        data = json.loads(task_path(barrier).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (not isinstance(data, dict) or not data.get("prefetch") or data.get("scope") != "research"
            or not isinstance(data.get("task"), str)):
        return None
    req = read_request(barrier)
    return (data["task"], req) if req else None


def read_task(barrier: Path) -> str:
    """The current request's task id; "" when unknown (callers then fall back to the time window)."""
    try:
        task = json.loads(task_path(barrier).read_text(encoding="utf-8"))["task"]
    except (OSError, ValueError, KeyError, TypeError):
        return ""
    return task if isinstance(task, str) else ""


class ClientBusyError(RuntimeError):
    pass


def client_attached(barrier: Path) -> bool:
    """Is a voice/talk client open right now? (probes its OS lock without keeping it)"""
    try:
        with single_client(barrier):
            return False
    except ClientBusyError:
        return True


@contextlib.contextmanager
def single_client(barrier: Path) -> Iterator[None]:
    """One conversation client (voice or talk) owns the interrupt barrier at a time. An OS byte-range lock:
    released by Windows even if the process is killed, so it never needs manual cleanup."""
    lock = barrier.with_name("client.lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock, "a+b")
    try:
        try:
            fh.seek(0)
            if sys.platform == "win32":
                import msvcrt
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            raise ClientBusyError("another Maki voice/talk session is already running; only one is supported") from e
        yield
    finally:
        fh.close()


def _write(path: Path, data: dict[str, object], attempts: int = 20) -> None:
    write_text_atomic(path, json.dumps(data), attempts)


def write_text_atomic(path: Path, text: str, attempts: int = 20) -> None:
    """Atomic replace: a reader sees the old or the new file, never an empty one. On Windows a reader holding the
    target open makes os.replace fail with a sharing violation for a moment: retry briefly."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    for i in range(attempts):
        try:
            os.replace(tmp, path)
            return  # noqa: TRY300 — retry loop
        except PermissionError:
            if i == attempts - 1:
                tmp.unlink(missing_ok=True)
                raise
            time.sleep(0.005)


def read_epoch(barrier: Path) -> int:
    """Current interrupt epoch; raises OSError (also when missing) or ValueError when unreadable (callers deny)."""
    try:
        epoch = json.loads(epoch_path(barrier).read_text(encoding="utf-8"))["epoch"]
    except (KeyError, TypeError) as e:
        raise ValueError(f"malformed interrupt epoch: {e}") from e
    if type(epoch) is not int or epoch <= 0:
        raise ValueError(f"malformed interrupt epoch: {epoch!r}")
    return epoch


def _new_token(previous: int | None) -> int:
    while True:  # 63 bits: fits a signed int64 (Hermes contracts); a reused value has odds 2**-63
        token = secrets.randbits(63)
        if token > 0 and token != previous:
            return token


def bump_epoch(path: Path) -> int:
    """Replace the epoch with a fresh random token. Turns are bound by equality, so every turn bound to any
    earlier value is stale for good: no ordering, so a deleted file, a restarted process or a clock rollback
    cannot make an old value current again."""
    try:
        previous: int | None = read_epoch(path)
    except (OSError, ValueError):
        previous = None
    epoch = _new_token(previous)
    _write(epoch_path(path), {"epoch": epoch})
    return epoch


def ensure_epoch(path: Path) -> None:
    """Create the epoch file (a fresh token, equal to no earlier one) if it is missing."""
    if not epoch_path(path).exists():
        bump_epoch(path)


def raise_barrier(path: Path, turn: int, session_id: str | None = None,
                  gateway: dict[str, object] | None = None) -> int:
    """Fence effectful calls, then bump the epoch; returns the new epoch.

    Order matters: the fence goes up first, so a call checking between the two writes is already denied.
    `gateway` records which gateway instance ran the turn (recovery: a gateway that is gone cannot act).
    """
    _write(path, {"turn": turn, "t": time.time(), "pid": os.getpid(), "session": session_id,
                  "gateway": gateway})
    return bump_epoch(path)


def clear_barrier(path: Path) -> None:
    """Drop the fence and move the epoch, so nothing authorized under the fenced epoch can still execute."""
    if not path.exists():
        return
    bump_epoch(path)  # first: a call that read the fenced epoch is denied even if it checks after the unlink
    path.unlink(missing_ok=True)


def activity_path(barrier: Path, pid: int) -> Path:
    return barrier.with_name(f"tools-{pid}.json")


class ToolActivity:
    """maki-tools' record of effectful calls in flight (read by barrier recovery). Fail closed on read."""

    def __init__(self, barrier: Path) -> None:
        self.path = activity_path(barrier, os.getpid())
        self.inflight = 0
        self._lock = threading.Lock()

    def _publish(self) -> None:
        with contextlib.suppress(OSError):  # recovery treats a missing/old file conservatively
            _write(self.path, {"pid": os.getpid(), "inflight": self.inflight, "t": time.time()})

    @contextlib.contextmanager
    def effect(self) -> Iterator[None]:
        with self._lock:
            self.inflight += 1
            self._publish()
        try:
            yield
        finally:
            with self._lock:
                self.inflight -= 1
                self._publish()


def tools_activity(barrier: Path) -> list[dict[str, object]]:
    """Activity records of LIVE maki-tools processes; an unreadable record of a live process counts as busy."""
    out: list[dict[str, object]] = []
    for f in barrier.parent.glob("tools-*.json"):
        try:
            pid = int(f.stem.removeprefix("tools-"))
        except ValueError:
            continue
        if not psutil.pid_exists(pid):
            continue
        try:
            rec = json.loads(f.read_text(encoding="utf-8"))
            out.append(rec if isinstance(rec, dict) else {"pid": pid, "inflight": 1, "unreadable": True})
        except (OSError, ValueError):
            out.append({"pid": pid, "inflight": 1, "unreadable": True})
    return out


def barrier_info(path: Path) -> dict[str, object] | None:
    """The barrier record; {} if present but unreadable; None if there is no barrier."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def writer_alive(info: dict[str, object]) -> bool:
    """Is the client that raised this barrier still running? Unknown counts as alive."""
    pid = info.get("pid")
    if not isinstance(pid, int):
        return True
    return pid == os.getpid() or psutil.pid_exists(pid)


def barrier_active(path: Path) -> bool:
    """Up while the file exists (no age or writer-liveness exemption); unreadable state counts as up."""
    try:
        path.stat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True
