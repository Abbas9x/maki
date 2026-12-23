"""Truthful action receipts: authorized / attempted / executed / verified are recorded separately."""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any


class Status(StrEnum):
    DENIED = "denied"
    FAILED = "failed"
    EXECUTED = "executed"  # ran, but outcome not independently verified
    VERIFIED = "verified"  # ran and an observation confirmed the outcome
    UNCERTAIN = "uncertain"
    CANCELLED = "cancelled"


_SECRET_KEY = re.compile(r"pass(word)?|secret|token|api[_-]?key|credential|cookie|auth", re.IGNORECASE)


def redact(value: Any, depth: int = 0) -> Any:
    if depth > 4:
        return "…"
    if isinstance(value, dict):
        return {k: ("[REDACTED]" if _SECRET_KEY.search(str(k)) else redact(v, depth + 1)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v, depth + 1) for v in value[:50]]
    if isinstance(value, str) and len(value) > 300:
        return value[:300] + "…"
    return value


@dataclass
class Receipt:
    tool: str
    args: dict[str, Any]
    authorized: bool = False
    attempted: bool = False
    executed: bool = False
    verified: bool = False
    status: Status = Status.DENIED
    reason: str = ""
    evidence: str = ""
    error: str = ""
    duration_ms: int = 0
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    ts: float = field(default_factory=time.time)
    seq: int = 0  # causal order (maki.effects counter, persisted through this log): at the call's start
    end_seq: int = 0  # ... and at its end. A check proves an effect only if check.seq > effect.end_seq
    proc: str = ""  # the maki-tools server process that ran it
    session: str = ""  # the Hermes session (turn identity) that issued it
    effect_state: str = ""  # effects only: confirmed / uncertain / disproved / ...
    data: dict[str, Any] = field(default_factory=dict)  # check_outcome: per-requirement results

    def summary(self) -> dict[str, Any]:
        return {
            "receipt_id": self.id,
            "status": self.status.value,
            "authorized": self.authorized,
            "executed": self.executed,
            "verified": self.verified,
            "reason": self.reason,
            "evidence": self.evidence,
            "error": self.error,
        }


class AuditLog:
    """Append-only JSONL log of receipts (redacted). Write failures never block the caller's result."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()

    def write(self, r: Receipt) -> bool:
        rec = asdict(r)
        rec["args"] = redact(r.args)
        rec["status"] = r.status.value
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self._lock, self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError:
            return False
        return True
