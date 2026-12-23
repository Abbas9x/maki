"""Executor: policy -> execute -> verify -> receipt, with real read-only tools."""

import json

from maki.receipts import redact
from maki.tools import core
from maki.tools.server import Executor


def test_list_directory_verified(maki_cfg):
    (maki_cfg.workspace / "hello.txt").write_text("hi", encoding="utf-8")
    out = Executor(maki_cfg).run("list_directory", {"path": str(maki_cfg.workspace)}, core.list_directory,
                                 lambda r: f"{r['count']} entries")
    assert out["receipt"]["status"] == "verified"
    assert [e["name"] for e in out["result"]["entries"]] == ["hello.txt"]


def test_denied_call_never_executes(maki_cfg, tmp_path):
    calls = []
    out = Executor(maki_cfg).run("read_text_file", {"path": str(tmp_path / "outside.txt")},
                                 lambda **k: calls.append(k) or {})
    assert out["receipt"]["status"] == "denied"
    assert not out["receipt"]["executed"]
    assert "result" not in out
    assert calls == []


def test_tool_exception_reported_as_failed(maki_cfg):
    def broken(**_k):
        raise OSError("disk gone")

    out = Executor(maki_cfg).run("list_directory", {"path": str(maki_cfg.workspace)}, broken)
    r = out["receipt"]
    assert (r["status"], r["authorized"], r["executed"], r["verified"]) == ("failed", True, False, False)
    assert "disk gone" in r["error"]


def test_failed_verification_is_uncertain_not_success(maki_cfg):
    def bad_verify(_r):
        raise ValueError("no evidence")

    out = Executor(maki_cfg).run("list_directory", {"path": str(maki_cfg.workspace)}, core.list_directory, bad_verify)
    assert out["receipt"]["status"] == "uncertain"
    assert out["receipt"]["verified"] is False


def test_audit_log_written_and_redacted(maki_cfg):
    ex = Executor(maki_cfg)
    ex.run("list_directory", {"path": str(maki_cfg.workspace), "api_key": "sk-123"}, lambda **_k: {"entries": []})
    rec = json.loads(maki_cfg.audit_log.read_text(encoding="utf-8").splitlines()[-1])
    assert rec["tool"] == "list_directory"
    assert rec["args"]["api_key"] == "[REDACTED]"


def test_redact_nested():
    assert redact({"a": {"password": "x"}, "b": [{"token": "y"}]}) == {"a": {"password": "[REDACTED]"},
                                                                     "b": [{"token": "[REDACTED]"}]}


def test_system_status_real_values():
    s = core.system_status()
    assert s["ram_total_gb"] > 0
    assert s["disks"]


def test_list_windows_real():
    w = core.list_windows()
    assert isinstance(w["windows"], list)


def test_identical_failures_are_cut_off(maki_cfg):
    ex = Executor(maki_cfg)
    calls = []

    def broken(**k):
        calls.append(k)
        raise OSError("nope")

    args = {"path": str(maki_cfg.workspace)}
    outs = [ex.run("list_directory", args, broken) for _ in range(4)]
    out = outs[-1]
    assert len(calls) == 2  # third and fourth identical attempts are refused before executing
    assert "do not retry" in out["receipt"]["error"]
