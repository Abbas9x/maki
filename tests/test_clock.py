"""current_time: local zone, UTC, conversions, DST, date boundaries, ambiguous/unknown places."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from maki.tools import clock
from maki.tools.clock import current_time, resolve_place


def loc(q: str, now: datetime) -> dict[str, Any]:
    return current_time(q, now_utc=now)["location"]


def test_local_time_matches_the_os_clock() -> None:
    r = current_time()
    now = datetime.now().astimezone()
    got = datetime.fromisoformat(r["local"]["iso"])
    assert abs((got - now).total_seconds()) < 5
    assert got.utcoffset() == now.utcoffset()  # same offset the OS uses
    assert r["timezone_resolved"] and "/" in r["local"]["timezone"]  # IANA id, not "Central Standard Time"


def test_utc_and_tokyo_conversion() -> None:
    now = datetime(2026, 11, 15, 17, 20, tzinfo=UTC)
    r = current_time("Japan", now_utc=now)
    assert r["utc"] == "2026-11-15T17:20:00+00:00"
    t = r["location"]
    assert t["resolved"] and t["time_24h"] == "02:20" and t["date"] == "2026-11-16" and t["utc_offset"] == "+09:00"
    assert loc("Tokyo", now)["timezone"] == "Asia/Tokyo"


def test_london_across_dst_changes() -> None:
    # 2026: BST starts 29 Mar 01:00 UTC, ends 25 Oct 01:00 UTC
    before = loc("London", datetime(2026, 3, 29, 0, 59, tzinfo=UTC))
    after = loc("London", datetime(2026, 3, 29, 1, 0, tzinfo=UTC))
    assert (before["time_24h"], before["dst"], before["utc_offset"]) == ("00:59", False, "+00:00")
    assert (after["time_24h"], after["dst"], after["utc_offset"]) == ("02:00", True, "+01:00")
    autumn = loc("Europe/London", datetime(2026, 10, 25, 1, 0, tzinfo=UTC))
    assert (autumn["time_24h"], autumn["dst"]) == ("01:00", False)


def test_date_line_differences(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(clock, "local_zone", lambda: (ZoneInfo("America/Chicago"), "America/Chicago", True))
    now = datetime(2026, 11, 15, 23, 30, tzinfo=UTC)  # 17:30 in Chicago
    assert loc("Pacific/Kiritimati", now)["day_vs_local"] == "next day"  # UTC+14
    assert loc("Pacific/Pago_Pago", now)["time_24h"] == "12:30"  # UTC-11: same day, earlier
    assert "day_vs_local" not in loc("Pacific/Pago_Pago", now)
    assert loc("Asia/Tokyo", datetime(2026, 11, 16, 5, 0, tzinfo=UTC))["day_vs_local"] == "next day"
    assert "day_vs_local" not in loc("New York", now)


@pytest.mark.parametrize("q", ["Narnia", "Atlantis City", "Xyzzyland"])
def test_unknown_places_are_not_guessed(q: str) -> None:
    r = loc(q, datetime(2026, 1, 1, tzinfo=UTC))
    assert r["resolved"] is False and "time_24h" not in r


def test_typo_gets_a_suggestion_not_a_guess() -> None:
    r = loc("Tokio", datetime(2026, 1, 1, tzinfo=UTC))
    assert r["resolved"] is False and "Asia/Tokyo" in r["suggestions"]


def test_multi_zone_country_is_ambiguous_with_distinct_offsets() -> None:
    r = loc("United States", datetime(2026, 1, 15, 18, 0, tzinfo=UTC))
    assert r["resolved"] is False and r["ambiguous"] and r["zone_count"] > 20
    offs = [c["utc_offset"] for c in r["candidates"]]
    assert len(offs) == len(set(offs)) and "-05:00" in offs and "-08:00" in offs


@pytest.mark.parametrize(("q", "zone"), [("Pakistan", "Asia/Karachi"), ("UK", "Europe/London"),
                                         ("sao paulo", "America/Sao_Paulo"), ("JP", "Asia/Tokyo"),
                                         ("UTC", "UTC"), ("Asia/Kolkata", "Asia/Kolkata")])
def test_place_resolution(q: str, zone: str) -> None:
    got = resolve_place(q)["zone"]
    assert ZoneInfo(got).utcoffset(datetime(2026, 1, 1)) == ZoneInfo(zone).utcoffset(datetime(2026, 1, 1))


@settings(max_examples=60, deadline=None)
@given(st.datetimes(min_value=datetime(2000, 1, 1), max_value=datetime(2037, 12, 31)),
       st.sampled_from(["Asia/Tokyo", "Europe/London", "America/New_York", "Australia/Lord_Howe", "Asia/Kathmandu"]))
def test_conversion_is_exact_for_any_instant(naive: datetime, zone: str) -> None:
    now = naive.replace(tzinfo=UTC)
    r = loc(zone, now)
    got = datetime.fromisoformat(r["iso"])
    assert got == now.replace(microsecond=0)  # same instant
    assert got.utcoffset() == now.astimezone(ZoneInfo(zone)).utcoffset()
    assert abs(got.utcoffset() or timedelta()) <= timedelta(hours=14)


def test_tool_result_is_stamped_and_marked_live(tmp_path: Any) -> None:
    from maki.config import MakiConfig
    from maki.tools.server import Executor
    ex = Executor(MakiConfig(root=tmp_path, home=tmp_path / "h", workspace=tmp_path / "w"))
    out = ex.run("current_time", {"location": "Tokyo"}, current_time, lambda r: "ok")
    assert out["receipt"]["status"] == "verified"
    assert "observed_at" in out and "call this tool again" in out["freshness"]
