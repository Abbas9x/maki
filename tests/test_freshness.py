"""Per-turn note naming live readings already in the conversation (they are past values)."""

from __future__ import annotations

from maki.freshness import ReadingTracker


def test_no_note_before_any_live_reading() -> None:
    t = ReadingTracker()
    t.record(["mcp__maki__launch_app", "mcp__maki__read_text_file"])  # not live readings
    assert t.note() == ""


def test_earlier_live_readings_are_named_as_past_values() -> None:
    t = ReadingTracker()
    t.record(["mcp__maki__system_status", "mcp__maki__list_processes"])
    note = t.note()
    assert "system_status" in note and "list_processes" in note and "call the tool again" in note
    assert note.startswith("[maki:") and note.endswith("]\n")


def test_latest_reading_time_replaces_the_older_one() -> None:
    t = ReadingTracker()
    t.record(["mcp__maki__system_status"])
    first = t.note()
    t._seen["system_status"] = (t._seen["system_status"][0], "23:59:59")
    t.record(["mcp__maki__system_status"])
    assert t.note().count("system_status") == 1 and "23:59:59" not in t.note() and first
