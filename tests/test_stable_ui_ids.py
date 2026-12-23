"""A control keeps its ui_elements id across scans of one window (live 27B Calculator loop: positional ids shifted
when the app added its expression line, and the model re-scanned after every press until the call cap)."""

from __future__ import annotations

from typing import Any

from maki.tools.server import _stable_ids


def el(i: int, name: str, typ: str = "Button", aid: str = "") -> dict[str, Any]:
    return {"id": f"e{i}", "type": typ, "name": name, "automation_id": aid}


def ids(els: list[dict[str, Any]]) -> dict[str, str]:
    return {e["name"]: e["id"] for e in els}


def test_first_scan_is_unchanged() -> None:
    first = [el(1, "Seven"), el(2, "Multiply by")]
    assert _stable_ids(first, None) == first


def test_inserted_element_does_not_shift_existing_ids() -> None:
    prev = {e["id"]: e for e in [el(1, "Display is 0", "Text"), el(2, "Seven"), el(3, "Multiply by")]}
    rescan = [el(1, "Expression is 37 x", "Text"), el(2, "Display is 37", "Text"), el(3, "Seven"),
              el(4, "Multiply by")]
    got = ids(_stable_ids(rescan, prev))
    assert got["Seven"] == "e2" and got["Multiply by"] == "e3"
    assert len(set(got.values())) == len(got)  # never two controls with one id
    assert got["Expression is 37 x"] not in {"e1", "e2", "e3"}  # a new control never takes a live id


def test_ambiguous_controls_get_fresh_ids() -> None:
    prev = {e["id"]: e for e in [el(1, "OK"), el(2, "OK")]}
    got = _stable_ids([el(1, "OK"), el(2, "OK")], prev)
    assert {e["id"] for e in got}.isdisjoint({"e1", "e2"})  # duplicates are never guessed onto an old id
    assert len({e["id"] for e in got}) == 2


def test_relabelling_does_not_mutate_the_scan() -> None:
    scan = [el(1, "Eight")]
    _stable_ids(scan, {"e5": el(5, "Eight")})
    assert scan[0]["id"] == "e1"
