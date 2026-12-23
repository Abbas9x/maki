"""An app name that matches an already-open window is reported as that window (observation only, never a launch).

Live e2e evidence (thinking off and on alike): asked to act "in Device settings" / "in Notebook Lite" with that window
open, the model searched installed apps, launched or asked about unrelated system apps, or wrote the file directly
instead of using the open app."""

from __future__ import annotations

from typing import Any

from maki.tools import core

WINS: list[dict[str, Any]] = [
    {"hwnd": 11, "title": "Device settings", "process": "makifixture.exe"},
    {"hwnd": 12, "title": "Notebook Lite - untitled", "process": "makifixture.exe"},
    {"hwnd": 13, "title": "Calculator", "process": "ApplicationFrameHost.exe"},
    {"hwnd": 14, "title": "", "process": "explorer.exe"},
    {"hwnd": 15, "title": "Inbox - Outlook", "process": "olk.exe"},
]


def names(name: str) -> list[str]:
    return [w["title"] for w in core.open_windows_matching(name, WINS)]


def test_named_window_is_found_whichever_way_the_words_nest() -> None:
    assert names("Device settings") == ["Device settings"]
    assert names("settings") == ["Device settings"]              # the request's word is in the title
    assert names("Notebook Lite") == ["Notebook Lite - untitled"]  # the title adds a document name
    assert names("the calculator app") == ["Calculator"]          # the whole title is in the request
    assert names("Calculator") == ["Calculator"]


def test_no_match_without_shared_meaningful_words() -> None:
    assert names("Windows Backup") == []
    assert names("Computer Management") == []
    assert names("ab") == []      # too short to mean anything
    assert names("") == []
    assert all(w["hwnd"] != 14 for w in core.open_windows_matching("explorer", WINS))  # untitled windows never match


def test_result_carries_only_what_is_needed_to_act_on_it() -> None:
    assert core.open_windows_matching("Outlook inbox", WINS) == [
        {"hwnd": 15, "title": "Inbox - Outlook", "process": "olk.exe"}]
