"""Freshness of live readings across turns (deterministic; no phrase matching).

maki-tools stamps every result with `observed_at`, but a model that sees an earlier reading in its context will
happily repeat it (measured: Qwen answered a second "how much RAM am I using now?" from the first result without
calling a tool). The session controller knows which live-reading tools ran in earlier turns, so each new turn
carries a compact note naming them and when they were taken. The model can still quote an old reading when the
user asks about it; it just cannot present it as current without calling the tool.
"""

from __future__ import annotations

import time
from datetime import datetime

# readings that change by themselves (also used by maki-tools to mark results as live)
VOLATILE_TOOLS = frozenset({"system_status", "current_time", "list_processes", "list_windows", "observe_screen",
                            "ui_elements", "list_directory", "find_files"})
STALE_AFTER_S = 0.0  # any reading from an earlier turn is a past value


class ReadingTracker:
    def __init__(self) -> None:
        self._seen: dict[str, tuple[float, str]] = {}  # tool -> (monotonic, local hh:mm:ss)

    def record(self, tool_names: list[str]) -> None:
        now, wall = time.monotonic(), datetime.now().strftime("%H:%M:%S")
        for name in tool_names:
            short = str(name).removeprefix("mcp__maki__")
            if short in VOLATILE_TOOLS:
                self._seen[short] = (now, wall)

    def note(self) -> str:
        now = time.monotonic()
        stale = [f"{t} {wall}" for t, (mono, wall) in sorted(self._seen.items()) if now - mono >= STALE_AFTER_S]
        if not stale:
            return ""
        return ("[maki: earlier live readings in this conversation are past values, not current: "
                + ", ".join(stale) + ". For anything about the current state, call the tool again.]\n")
