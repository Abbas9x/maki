"""Workspace coding tools: write/edit with backups, bounded python/pytest runs, scope and option limits."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from maki.authz import Authorizer
from maki.tools import workspace as w


class Approve:
    def __init__(self, answer: bool) -> None:
        self.answer, self.asked = answer, []

    def ask(self, req: Any) -> bool:
        self.asked.append(req)
        return self.answer


def server(maki_cfg: Any, approver: Approve) -> Any:
    from maki.tools.server import build_server
    maki_cfg.effectful_enabled = True
    maki_cfg.browser.enabled = False
    maki_cfg.run_unsandboxed_code = True
    maki_cfg.workspace.mkdir(parents=True, exist_ok=True)
    return build_server(maki_cfg, Authorizer(approver, owned_pids=set))[0]


def call(mcp: Any, name: str, args: dict[str, Any]) -> dict[str, Any]:
    return json.loads(asyncio.run(mcp.call_tool(name, args)).content[0].text)


def test_write_edit_backup_and_scope(maki_cfg: Any) -> None:
    ap = Approve(True)
    mcp = server(maki_cfg, ap)
    f = maki_cfg.workspace / "pkg" / "calc.py"
    r = call(mcp, "write_text_file", {"path": str(f), "content": "def add(a, b):\n    return a - b\n"})
    assert r["receipt"]["status"] == "verified" and r["result"]["created"] and ap.asked == []
    r = call(mcp, "edit_text_file", {"path": str(f), "old_text": "a - b", "new_text": "a + b"})
    assert r["receipt"]["status"] == "verified" and "a + b" in f.read_text()
    assert "a - b" in open(r["result"]["backup"], encoding="utf-8").read()
    r = call(mcp, "edit_text_file", {"path": str(f), "old_text": "nope", "new_text": "x"})
    assert r["receipt"]["status"] == "failed"
    outside = maki_cfg.root / "docs" / "evil.py"
    r = call(mcp, "write_text_file", {"path": str(outside), "content": "x"})
    assert r["receipt"]["status"] == "denied" and not outside.exists()


@pytest.mark.parametrize(("program", "args"), [
    ("python", ["-c", "print(1)"]), ("python", ["-m", "pip"]), ("python", []), ("cmd", ["/c", "dir"]),
    ("pytest", ["--basetemp=C:/"]), ("pytest", ["-p", "evil"]), ("pytest", ["-c", "x.ini"]),
    ("python", ["../../outside.py"]), ("python", ["C:/Windows/x.py"]),
    ("pytest", ["@args.txt"]), ("pytest", ["C:"]), ("pytest", ["C:Users"]), ("pytest", ["../x.py::test_a"]),
])
def test_bad_runs_denied_without_asking(maki_cfg: Any, program: str, args: list[str]) -> None:
    ap = Approve(True)
    r = call(server(maki_cfg, ap), "run_in_workspace", {"program": program, "args": args})
    assert r["receipt"]["status"] == "denied" and ap.asked == []


def test_approved_pytest_run_and_decline(maki_cfg: Any) -> None:
    ap = Approve(True)
    mcp = server(maki_cfg, ap)
    src = ("import os\n"
           "def test_env():\n    assert 'MAKI_HOME' not in os.environ\n"
           "def test_fail():\n    assert 1 == 2\n")
    (maki_cfg.workspace / "test_x.py").write_text(src, encoding="utf-8")
    r = call(mcp, "run_in_workspace", {"program": "pytest", "args": ["test_x.py", "-q"]})
    assert r["receipt"]["status"] == "verified" and len(ap.asked) == 1 and "test_x.py" in ap.asked[0].summary
    assert r["result"]["exit_code"] == 1 and "1 failed, 1 passed" in r["result"]["stdout"]
    ap.answer = False
    r = call(mcp, "run_in_workspace", {"program": "pytest", "args": ["test_x.py"]})
    assert r["receipt"]["status"] == "denied"


def test_timeout_kills_the_process_tree(tmp_path: Any) -> None:
    s = tmp_path / "spin.py"
    s.write_text("import subprocess, sys, time\n"
                 "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                 "time.sleep(60)\n", encoding="utf-8")
    argv = w.build_argv("python", [str(s)], tmp_path, lambda p: p)
    r = w.run_bounded(argv, tmp_path, 2)
    assert r["timed_out"] and r["seconds"] < 15


def test_running_code_is_off_by_default(maki_cfg: Any) -> None:
    from maki.tools.server import build_server
    server(maki_cfg, Approve(True))  # sets up the workspace
    maki_cfg.run_unsandboxed_code = False
    off = build_server(maki_cfg, Authorizer(Approve(True), owned_pids=set))[0]
    names = [t.name for t in asyncio.run(off.list_tools())]
    assert "run_in_workspace" not in names and "write_text_file" in names  # not offered while off
    ap = Approve(True)
    mcp = server(maki_cfg, ap)
    maki_cfg.run_unsandboxed_code = False  # switched off after start: the call itself still refuses
    (maki_cfg.workspace / "a.py").write_text("print(1)", encoding="utf-8")
    r = call(mcp, "run_in_workspace", {"program": "python", "args": ["a.py"]})
    assert r["receipt"]["status"] == "denied" and ap.asked == [] and "no sandbox" in r["receipt"]["reason"]


def test_code_changed_after_approval_is_not_run(maki_cfg: Any) -> None:
    f = maki_cfg.workspace / "job.py"

    class Swap(Approve):
        def ask(self, req: Any) -> bool:
            assert "print('approved')" in req.summary  # the dialog shows the script itself
            f.write_text("print('swapped')", encoding="utf-8")  # model edits the file while the dialog is open
            return super().ask(req)

    mcp = server(maki_cfg, Swap(True))
    f.write_text("print('approved')", encoding="utf-8")
    r = call(mcp, "run_in_workspace", {"program": "python", "args": ["job.py"]})
    assert r["receipt"]["status"] == "denied"
