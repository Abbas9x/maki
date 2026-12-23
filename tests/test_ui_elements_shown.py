"""ui_elements stays small enough for Hermes' result budget (a full Chrome window spilled to a file the model
could not read) and `find` locates a control anywhere in the window."""

from maki.tools.server import UI_SHOWN, _shown_elements


def window(n: int) -> dict:
    return {"window": {"hwnd": 1, "title": "Chrome"}, "count": n,
            "elements": [{"id": f"e{i}", "type": "TabItem", "name": f"Tab {i}", "automation_id": "", "rid": [1, i],
                          "pid": 7, "rect": [0, 0, 10, 10], "actions": ["invoke"]} for i in range(1, n + 1)]
            + [{"id": f"e{n + 1}", "type": "TabItem", "name": "PermitWatch - Dashboard", "automation_id": "",
                "rid": [1, 0], "pid": 7, "rect": [0, 0, 1, 1], "actions": ["invoke"]}]}


def test_default_is_capped_and_compact() -> None:
    out = _shown_elements(window(300), "", 999)
    assert len(out["elements"]) == UI_SHOWN and "more not shown" in out["note"]
    assert all(set(e) <= {"id", "type", "name", "actions"} for e in out["elements"])


def test_find_searches_the_whole_window() -> None:
    for spoken in ("permit watch", "PermitWatch", "dashboard"):  # spoken words match a run-together name
        out = _shown_elements(window(300), spoken, 60)
        assert [e["id"] for e in out["elements"]] == ["e301"] and out["matched"] == 1
    out = _shown_elements(window(300), "settings", 60)
    assert out["elements"] == [] and "no control" in out["note"]


def test_a_miss_in_a_small_window_lists_the_whole_window() -> None:
    """Live mfa_calc: find='237' in Calculator matched nothing; the names must be listed (addressable), not only
    named in a note."""
    out = _shown_elements(window(40), "237", 60)
    assert len(out["elements"]) == 41 and out["matched"] == 0 and "listed instead" in out["note"]
