"""Second-brain candidates are selectable for an evaluation only; the everyday default stays the 9B."""

from __future__ import annotations

import pytest

from maki import config
from maki.inference import BACKENDS, get_backend


def test_default_backend_is_the_9b(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MAKI_BACKEND", raising=False)
    assert config.MakiConfig.__dataclass_fields__["backend"].default == "llama-cpp-qwen3.5-9b"


def test_env_selects_a_known_backend_for_this_process(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAKI_BACKEND", "llama-cpp-qwen3.8-27b")
    monkeypatch.setenv("MAKI_EVAL_RUN", "1")  # only the eval harness may override
    assert config.load_config().backend == "llama-cpp-qwen3.8-27b"


def test_a_candidate_under_test_is_the_fast_brain(monkeypatch: pytest.MonkeyPatch) -> None:
    """Delegation switches back to cfg.fast_backend: it must be the candidate, not the 9B from maki.toml."""
    monkeypatch.setenv("MAKI_BACKEND", "llama-cpp-qwen3.8-27b-kv8")
    monkeypatch.setenv("MAKI_ADVANCED_BACKEND", "llama-cpp-qwen3.8-27b")
    monkeypatch.setenv("MAKI_EVAL_RUN", "1")
    c = config.load_config()
    assert (c.fast_backend, c.advanced_backend) == ("llama-cpp-qwen3.8-27b-kv8", "llama-cpp-qwen3.8-27b")


def test_unknown_backend_name_is_refused() -> None:
    with pytest.raises(KeyError):
        get_backend("../../evil")


def test_candidates_stay_loopback_and_inside_models_dir() -> None:
    for name, b in BACKENDS.items():
        assert b.base_url.startswith("http://127.0.0.1:"), name
        assert ".." not in b.model_file and not b.model_file.startswith(("/", "\\")), name
        assert b.caps.context >= 65_536, name  # Hermes' floor
