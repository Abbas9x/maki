"""The authorization boundary must fail closed in every failure mode."""

from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from maki.policy import Policy, Risk, ToolSpec

SPECS = [
    ToolSpec("read_tool", Risk.READ, path_args=("path",)),
    ToolSpec("write_tool", Risk.WRITE, path_args=("path",), path_scope="write"),
    ToolSpec("high_tool", Risk.HIGH),
]


@pytest.fixture
def roots(tmp_path: Path) -> tuple[Path, Path]:
    read = tmp_path / "read"
    write = tmp_path / "ws"
    read.mkdir()
    write.mkdir()
    return read, write


def make(roots: tuple[Path, Path], effectful: bool = False) -> Policy:
    return Policy(SPECS, [roots[0]], [roots[1]], effectful_enabled=effectful)


def test_read_inside_root_allowed(roots):
    d = make(roots).check("read_tool", {"path": str(roots[0] / "a.txt")})
    assert d.allowed
    assert d.resolved_paths["path"] == (roots[0] / "a.txt").resolve()


BAD_PATHS = ["", "   ", r"\\server\share\x", "//server/share/x", r"C:\Windows\win.ini",
             "C:relative.txt", r"\rooted.txt", "../outside.txt", r"..\..\outside.txt"]


def test_plain_relative_path_resolves_into_the_workspace(roots):
    # live e2e regression: the model asked for "notes/plan.md" and got "D:\Maki\notes\plan.md" (outside every root)
    d = make(roots).check("read_tool", {"path": "relative/path.txt"})
    assert d.allowed and d.resolved_paths["path"] == (roots[1] / "relative" / "path.txt").resolve()


@pytest.mark.parametrize("bad", BAD_PATHS)
def test_bad_paths_denied(roots, bad):
    assert not make(roots).check("read_tool", {"path": bad}).allowed


def test_traversal_out_of_root_denied(roots):
    escape = str(roots[0] / ".." / ".." / "outside.txt")
    assert not make(roots).check("read_tool", {"path": escape}).allowed


@pytest.mark.parametrize("name", [".env", ".ssh/id_rsa", "secrets/server.pem", "AppData/x", "keys.kdbx"])
def test_protected_names_denied_even_inside_root(roots, name):
    assert not make(roots).check("read_tool", {"path": str(roots[0] / name)}).allowed


def test_unknown_tool_denied(roots):
    d = make(roots).check("rm_rf", {})
    assert not d.allowed
    assert "unknown tool" in d.reason


def test_effectful_disabled_by_default(roots):
    d = make(roots).check("write_tool", {"path": str(roots[1] / "f.txt")})
    assert not d.allowed
    assert "security gate" in d.reason


def test_write_scope_excludes_read_roots(roots):
    d = make(roots, effectful=True).check("write_tool", {"path": str(roots[0] / "f.txt")})
    assert not d.allowed


def test_high_risk_never_auto_allowed(roots):
    d = make(roots, effectful=True).check("high_tool", {})
    assert not d.allowed
    assert d.needs_confirmation


def test_internal_exception_fails_closed(roots, monkeypatch):
    p = make(roots)

    def boom(*_a, **_k):
        raise RuntimeError("policy backend down")

    monkeypatch.setattr(p, "_check", boom)
    d = p.check("read_tool", {"path": str(roots[0] / "a.txt")})
    assert not d.allowed
    assert "denied" in d.reason


def test_non_mapping_args_denied(roots):
    assert not make(roots).check("read_tool", ["not", "a", "dict"]).allowed  # type: ignore[arg-type]


@given(st.one_of(st.none(), st.integers(), st.binary(), st.lists(st.text()), st.text()))
def test_arbitrary_path_values_never_escape(value):
    base = Path(__file__).resolve().parent / "_fixture_root"
    p = Policy(SPECS, [base], [])
    d = p.check("read_tool", {"path": value})
    if d.allowed:
        assert d.resolved_paths["path"].is_relative_to(base.resolve())
