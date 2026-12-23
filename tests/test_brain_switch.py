"""Fast/advanced brain: one model at a time, verified switch, rollback on a failed load, never a false 'switched'."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import re
import pytest

from maki import brain, governor, hermes_bridge, model_server
from maki.config import load_config
from maki.governor import GovernorConfig, Sample, State, decide
from maki.inference import get_backend


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("MAKI_HOME", str(tmp_path))
    monkeypatch.delenv("MAKI_BACKEND", raising=False)
    conf = tmp_path / "maki.toml"  # switching mechanics on the 9B/27B pair, whatever advanced brain the user chose
    conf.write_text(re.sub(r"(?m)^(advanced_)?backend *=.*$", "", (Path("config") / "maki.toml").read_text("utf-8")),
                    encoding="utf-8")
    monkeypatch.setenv("MAKI_CONFIG", str(conf))
    monkeypatch.delenv("MAKI_EVAL_RUN", raising=False)
    return load_config()


class World:
    """Fake GPU + server: which model is serving, and how much VRAM is used."""

    def __init__(self, fail: set[str] | None = None, busy: bool = False) -> None:
        self.serving: str | None = "qwen3.5-9b"
        self.fail = fail or set()
        self.busy = busy
        self.hermes: list[str] = []
        self.roles: list[str | None] = []
        self.started: list[str] = []
        self.blocks: list[int | None] = []

    def install(self, mp: pytest.MonkeyPatch) -> None:
        mp.setattr(governor.Governor, "busy", lambda _s: self.busy)
        mp.setattr(governor.Governor, "observe", lambda _s: {"maki_vram_mb": 9000 if self.serving else 0})
        mp.setattr(governor.Governor, "_sample_vram", lambda _s: 9600 if self.serving else 600)
        mp.setattr(governor, "vram_total_mb", lambda: 16303)
        mp.setattr(governor.Governor, "own_vram_mb", lambda _s: 0)

        def unload(_s: Any, why: str) -> dict[str, Any]:
            self.serving = None
            return {"event": "unload", "why": why, "exited": True}
        mp.setattr(governor.Governor, "unload", unload)
        mp.setattr(model_server, "status", lambda _c, _b: SimpleNamespace(running=bool(self.serving),
                                                                           healthy=bool(self.serving)))

        def start(_c: Any, b: Any, **_k: Any) -> Any:
            self.started.append(b.served_model)
            self.blocks.append(_k.get("cpu_ffn_blocks"))
            if b.served_model in self.fail:
                raise RuntimeError("llama-server exited with 1")
            self.serving = b.served_model
            return SimpleNamespace(healthy=True, pid=1)
        mp.setattr(model_server, "start", start)
        mp.setattr(model_server, "stop", lambda _c, **_k: setattr(self, "serving", None) or True)
        mp.setattr(brain, "_served_identity", lambda b, cfg=None: self.serving)
        mp.setattr(hermes_bridge, "write_config", lambda _c, b, role=None: (self.hermes.append(b.served_model),
                                                                     self.roles.append(role)))


def test_default_is_the_fast_brain_and_bad_state_falls_back(cfg: Any) -> None:
    assert brain.active(cfg.home) == "fast" and cfg.backend == cfg.fast_backend == "llama-cpp-qwen3.5-9b"
    brain.state_path(cfg.home).parent.mkdir(parents=True, exist_ok=True)
    brain.state_path(cfg.home).write_text('{"active": "root", "phase": "ready"}', encoding="utf-8")
    assert brain.active(cfg.home) == "fast"


def test_switch_to_advanced_and_back(cfg: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    w = World()
    w.install(monkeypatch)
    r = brain.switch(cfg, "advanced")
    assert r["ok"] and r["active"] == "advanced" and w.serving == "qwen3.8-27b"
    assert w.hermes == ["qwen3.8-27b"]  # Hermes is told only after the new model is verified
    assert load_config().backend == "llama-cpp-qwen3.8-27b"  # every Maki process now resolves the advanced brain
    r = brain.switch(cfg, "fast")
    assert r["ok"] and w.serving == "qwen3.5-9b" and brain.read_state(cfg.home)["phase"] == "ready"


def test_a_web_escalation_loads_the_configured_web_backend_then_the_27b_again(cfg: Any,
                                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    w = World()
    w.install(monkeypatch)
    cfg.advanced_web_backend = "llama-cpp-qwen3.8-27b-kv8"
    assert brain.backend_name(cfg, "advanced", "not-configured") == "llama-cpp-qwen3.8-27b"  # never an arbitrary one
    r = brain.switch(cfg, "advanced", variant="llama-cpp-qwen3.8-27b-kv8")
    assert r["ok"] and w.serving == "qwen3.8-27b" and w.hermes[-1] == "qwen3.8-27b"
    assert brain.backend_name(cfg, "advanced") == "llama-cpp-qwen3.8-27b-kv8"  # what is loaded
    r = brain.switch(cfg, "advanced")  # a desktop escalation: the 27B, not "already active"
    assert r["ok"] and w.serving == "qwen3.8-27b" and w.started[-1] == "qwen3.8-27b"
    assert brain.switch(cfg, "advanced")["why"] == "already active"


def test_failed_load_restores_previous_brain_truthfully(cfg: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    w = World(fail={"qwen3.8-27b"})
    w.install(monkeypatch)
    r = brain.switch(cfg, "advanced")
    assert not r["ok"] and r["active"] == "fast" and "could not load" in r["why"]
    assert w.serving == "qwen3.5-9b" and w.started == ["qwen3.8-27b", "qwen3.5-9b"]
    assert brain.read_state(cfg.home)["active"] == "fast"
    assert "qwen3.8-27b" not in w.hermes


def test_failed_restore_is_degraded_not_ready(cfg: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    w = World(fail={"qwen3.8-27b", "qwen3.5-9b"})
    w.install(monkeypatch)
    r = brain.switch(cfg, "advanced")
    assert not r["ok"] and r["phase"] == "degraded" and w.serving is None
    assert brain.read_state(cfg.home)["phase"] == "degraded"


def test_refused_while_a_task_runs(cfg: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    w = World(busy=True)
    w.install(monkeypatch)
    r = brain.switch(cfg, "advanced")
    assert not r["ok"] and "executing a task" in r["why"] and w.serving == "qwen3.5-9b" and w.started == []


def test_preflight_uses_measured_free_vram(cfg: Any) -> None:
    measured = {brain.need_key(get_backend("llama-cpp-qwen3.8-27b")): 14555}  # without MTP
    governor.save(cfg.home, governor.State(), {"model_vram_mb_by_backend": measured})
    big = get_backend("llama-cpp-qwen3.8-27b")
    ok, _, k = brain.preflight(cfg, big, current_vram_mb=9000, sample=lambda: (9600, 16303),
                               ram_available_mb=lambda: 16000)
    assert ok and k == 0  # 15.7 GB free once the 9B is released: all of it on the GPU
    ok, why, _ = brain.preflight(cfg, big, current_vram_mb=9000, sample=lambda: (15000, 16303),
                                 ram_available_mb=lambda: 16000)
    assert not ok and "graphics memory" in why  # a game holding ~5 GB: refuse, never spill
    ok, why, _ = brain.preflight(cfg, big, current_vram_mb=0, sample=lambda: (600, 16303),
                                 ram_available_mb=lambda: 2000)
    assert not ok and "free memory" in why


def test_offload_plan_picks_the_fewest_cpu_blocks_that_keep_the_real_reserve(cfg: Any) -> None:
    big, small = get_backend("llama-cpp-qwen3.8-27b"), get_backend("llama-cpp-qwen3.5-9b")
    governor.save(cfg.home, governor.State(), {"model_vram_mb_by_backend": {brain.need_key(big): 14555}})
    # measured 22 Nov: usable 15995 MiB (16303 - 308 reserved), desktop 1240 MiB, 9B released
    k, need = brain.offload_plan(cfg, big, 15995 - 1240, "standard")
    assert k == 5 and need == 14555 - 5 * brain.BLOCK_MB + brain.VRAM_RESERVE_MB and 15995 - 1240 >= need
    assert brain.offload_plan(cfg, big, 14555 + brain.VRAM_RESERVE_MB, "standard")[0] == 0  # light desktop: full GPU
    assert brain.offload_plan(cfg, big, 9000, "standard")[0] is None  # beyond max_cpu_ffn_blocks: refuse
    assert brain.offload_plan(cfg, small, 9000, "standard")[0] is None  # no offload for the 9B, needs 8.5 GB + 768
    assert brain.offload_plan(cfg, small, 15000, "standard")[0] == 0
    # voice: at least the voice minimum, plus Whisper's room unless this process already holds it
    kv, _ = brain.offload_plan(cfg, big, 15995 - 1240, "voice")
    kv_loaded, _ = brain.offload_plan(cfg, big, 15995 - 1240 - 1300, "voice", own_vram_mb=1300)
    assert kv is not None and kv >= big.voice_cpu_ffn_blocks and kv > 5 and kv_loaded is not None


def test_usable_total_excludes_the_driver_reserve(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("maki.tools.core.gpu_status", lambda: {"vram_total_mb": 16303, "vram_reserved_mb": 308})
    assert governor.vram_total_mb() == 15995
    monkeypatch.setattr("maki.tools.core.gpu_status", lambda: {"vram_total_mb": 16303, "vram_reserved_mb": None})
    assert governor.vram_total_mb() == 16303
    monkeypatch.setattr("maki.tools.core.gpu_status", lambda: None)
    assert governor.vram_total_mb() is None


def test_switch_passes_the_planned_blocks_and_corrects_a_short_margin(cfg: Any,
                                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    measured = {brain.need_key(get_backend("llama-cpp-qwen3.8-27b")): 14555}  # without MTP
    governor.save(cfg.home, governor.State(), {"model_vram_mb_by_backend": measured})
    w = World()
    w.install(monkeypatch)
    loads = iter([15700, 15000])  # first load leaves 295 MiB real (< 768): restart once with more blocks
    monkeypatch.setattr(governor.Governor, "_sample_vram",
                        lambda _s: (next(loads, 15000) if w.serving == "qwen3.8-27b" else 9600) if w.serving else 600)
    r = brain.switch(cfg, "advanced")
    assert r["ok"] and w.started == ["qwen3.8-27b", "qwen3.8-27b"]
    k0 = w.blocks[0]
    assert k0 == 0 and r["fit"]["cpu_ffn_blocks"] == 0 + -(-(768 - 603) // brain.BLOCK_MB) + 1
    assert r["fit"]["margin_mb"] == 16303 - 15000 and w.blocks[1] == r["fit"]["cpu_ffn_blocks"]


def test_stray_env_override_is_ignored_outside_the_harness(cfg: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAKI_BACKEND", "llama-cpp-qwen3.8-27b")
    assert load_config().backend == "llama-cpp-qwen3.5-9b"
    monkeypatch.setenv("MAKI_EVAL_RUN", "1")
    assert load_config().backend == "llama-cpp-qwen3.8-27b"
    assert not brain.switch(load_config(), "advanced")["ok"]  # no switching under a comparison override


def test_reload_need_is_per_brain() -> None:
    g = GovernorConfig(min_dwell_s=0)
    st = State(unloaded_by="pressure")
    s = Sample(t=1000.0, vram_used_mb=5000, vram_total_mb=16303, game=None, model_loaded=False, model_need_mb=14600)
    assert decide(g, st, s)[0] is None  # 11.3 GB free: enough for the 9B, not for the 27B + reserve
    s.model_need_mb = 9000
    assert decide(g, st, s)[0] == "reload"


# --- security review fixes -------------------------------------------------------------------------------------

def test_interrupted_switch_reads_degraded_not_stuck(cfg: Any) -> None:
    brain.state_path(cfg.home).parent.mkdir(parents=True, exist_ok=True)
    brain.state_path(cfg.home).write_text('{"active": "advanced", "phase": "loading"}', encoding="utf-8")
    assert brain.read_state(cfg.home)["phase"] == "degraded"  # the switching process is gone: no permanent refusal
    with brain._exclusive(cfg.home):  # a live switch: the phase is real
        assert brain.read_state(cfg.home)["phase"] == "loading" and brain.switching(cfg.home)


def test_second_switch_is_refused_while_one_runs(cfg: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    w = World()
    w.install(monkeypatch)
    with brain._exclusive(cfg.home):
        r = brain.switch(cfg, "advanced")
        with pytest.raises(RuntimeError):
            with brain._exclusive(cfg.home):
                pass
    assert not r["ok"] and "being loaded or switched" in r["why"] and w.started == []


def test_governor_stands_still_during_a_switch(cfg: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    gov = governor.Governor(cfg, cfg.governor.policy())
    monkeypatch.setattr(governor.Governor, "observe", lambda _s: pytest.fail("must not sample or act mid-switch"))
    with brain._exclusive(cfg.home):
        assert gov.step()["action"] is None


def test_unexpected_error_after_unload_is_degraded(cfg: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    w = World()
    w.install(monkeypatch)

    def boom(_c: Any, _b: Any, role: Any = None) -> None:
        raise OSError("disk full")
    monkeypatch.setattr(hermes_bridge, "write_config", boom)
    r = brain.switch(cfg, "advanced")
    assert not r["ok"] and r["phase"] == "degraded" and w.serving is None  # never a running-but-unannounced model
    assert brain.read_state(cfg.home)["phase"] == "degraded" and not brain.switching(cfg.home)


def test_cli_refuses_while_a_conversation_client_is_open(cfg: Any, capsys: pytest.CaptureFixture[str]) -> None:
    from maki import cli
    from maki.barrier import single_client
    with single_client(cfg.interrupt_barrier):
        assert cli.main(["brain", "advanced"]) == 1
    assert "/brain advanced" in capsys.readouterr().err


def test_hermes_config_write_is_atomic(cfg: Any) -> None:
    import json
    hermes_bridge.write_config(cfg, get_backend(cfg.advanced_backend))
    assert json.loads((cfg.home / "config.yaml").read_text(encoding="utf-8"))["model"]["default"] == "qwen3.8-27b"
    assert not list(cfg.home.glob("config.yaml.*.tmp"))


def _degraded(cfg: Any) -> None:
    brain.write_state(cfg.home, active="fast", phase="degraded", detail="test")


def test_degraded_with_the_right_model_running_is_verified_ready(cfg: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    w = World()
    w.install(monkeypatch)
    monkeypatch.setattr(governor.Governor, "model_loaded", lambda _s: bool(w.serving))
    _degraded(cfg)
    assert governor.Governor(cfg, cfg.governor.policy()).ensure_model() == (True, "")
    assert brain.read_state(cfg.home)["phase"] == "ready"


def test_degraded_with_the_wrong_model_running_replaces_it(cfg: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    w = World()
    w.install(monkeypatch)
    w.serving = "qwen3.8-27b"  # left by an interrupted switch; the selected brain is fast
    monkeypatch.setattr(governor.Governor, "model_loaded", lambda _s: bool(w.serving))

    def reload(_s: Any, _why: str, **_k: Any) -> dict[str, Any]:
        w.serving = "qwen3.5-9b"
        return {"healthy": True}
    monkeypatch.setattr(governor.Governor, "reload", reload)
    _degraded(cfg)
    assert governor.Governor(cfg, cfg.governor.policy()).ensure_model() == (True, "")
    assert w.serving == "qwen3.5-9b" and brain.read_state(cfg.home)["phase"] == "ready"


def test_ensure_model_waits_out_a_running_switch(cfg: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(governor.Governor, "model_loaded", lambda _s: False)
    with brain._exclusive(cfg.home):
        ok, msg = governor.Governor(cfg, cfg.governor.policy()).ensure_model()
    assert not ok and "switching brains" in msg



def test_ctrl_c_during_load_is_degraded_and_propagates(cfg: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    w = World()
    w.install(monkeypatch)

    def start(_c: Any, _b: Any, **_k: Any) -> Any:
        raise KeyboardInterrupt
    monkeypatch.setattr(model_server, "start", start)
    with pytest.raises(KeyboardInterrupt):
        brain.switch(cfg, "advanced")
    assert brain.read_state(cfg.home)["phase"] == "degraded" and w.serving is None and not brain.switching(cfg.home)


def test_status_reports_loaded_identity_not_just_selection(cfg: Any, monkeypatch: pytest.MonkeyPatch,
                                                          capsys: pytest.CaptureFixture[str]) -> None:
    import json

    from maki import cli
    w = World()
    w.install(monkeypatch)
    brain.write_state(cfg.home, active="advanced", phase="ready")  # selected 27B, but the 9B is what runs
    monkeypatch.setattr(model_server, "status", lambda _c, _b: SimpleNamespace(running=True, healthy=True))
    assert cli.main(["brain", "status"]) == 0
    st = json.loads(capsys.readouterr().out)
    assert st["selected_model"] == "qwen3.8-27b" and st["loaded_model"] == "qwen3.5-9b" and st["ready"] is False


def test_prompt_state_caching_never_blocks_stop_or_start(cfg: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    big = get_backend("llama-cpp-qwen3.8-27b")
    monkeypatch.setattr(model_server, "props", lambda _b: (_ for _ in ()).throw(AttributeError("bad json")))
    assert model_server.save_slot(cfg, big, "standard") is False  # any error: no save, no exception
    slots = cfg.home / "run" / "slots"
    slots.mkdir(parents=True, exist_ok=True)
    bad = slots / model_server._slot_file(big, "standard")
    bad.write_bytes(b"truncated")
    monkeypatch.setattr(model_server, "_slot_post", lambda *_a, **_k: False)
    assert model_server.restore_slot(cfg, big, "standard") is False and not bad.exists()  # never retried
    (slots / "x.bin").write_bytes(b"kv")
    assert model_server.clear_slots(cfg.home) == 1 and not list(slots.glob("*.bin"))


def test_unload_records_freed_vram_only_for_the_model_that_was_serving(
        cfg: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A 27B left running while the 9B is the selected brain must not be measured as the 9B's need (the bug that
    made the governor refuse to load the 9B: 'needs 15 GB')."""
    big, small = get_backend("llama-cpp-qwen3.8-27b"), get_backend("llama-cpp-qwen3.5-9b")
    samples = iter([15000, 600, 9800, 600])
    monkeypatch.setattr(governor.Governor, "_sample_vram", lambda _s: next(samples))
    monkeypatch.setattr(governor.Governor, "model_loaded", lambda _s: False)
    monkeypatch.setattr(governor.time, "sleep", lambda _s: None)
    monkeypatch.setattr(model_server, "stop", lambda _c: True)
    monkeypatch.setattr(model_server, "save_slot", lambda *_a: None)
    monkeypatch.setattr(model_server, "last_profile", lambda _c: "standard")
    g = governor.Governor(cfg, GovernorConfig())
    monkeypatch.setattr(model_server, "last_command", lambda _c: ["llama-server", "--alias", big.served_model])
    g.unload("idle")  # the selected brain is the 9B, the server was the 27B
    by = governor._read_state(cfg.home).get("model_vram_mb_by_backend", {})
    assert brain.need_key(small) not in by
    monkeypatch.setattr(model_server, "last_command", lambda _c: ["llama-server", "--alias", small.served_model])
    g.unload("idle")
    assert governor._read_state(cfg.home)["model_vram_mb_by_backend"][brain.need_key(small)] == 9200


def test_one_backend_for_both_roles_never_reloads(cfg: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Unified brain (Qwen4 9 Dec): fast and advanced name the same backend, so escalation is a role change only."""
    w = World()
    w.install(monkeypatch)
    monkeypatch.setattr(cfg, "advanced_backend", cfg.fast_backend)
    assert brain.switch(cfg, "fast")["ok"]
    loads = list(w.started)
    r = brain.switch(cfg, "advanced")
    assert r["ok"] and r["active"] == "advanced" and r["why"] == "same model for both roles"
    assert w.started == loads and brain.read_state(cfg.home)["active"] == "advanced"
    assert brain.switch(cfg, "fast")["ok"] and w.started == loads
    assert w.roles[-2:] == ["advanced", "fast"]  # each role change rewrites Hermes' config: its reasoning effort


def test_role_sets_reasoning_effort_only_for_backends_that_take_it(cfg: Any) -> None:
    import dataclasses
    import json
    small = get_backend("llama-cpp-qwen3.5-9b")
    q4 = dataclasses.replace(small, caps=dataclasses.replace(small.caps, efforts=("low", "high")))
    for role, want in (("fast", "low"), ("advanced", "high")):
        conf = json.loads(hermes_bridge.write_config(cfg, q4, role=role).read_text(encoding="utf-8"))
        assert conf["agent"]["reasoning_effort"] == want
    llama = dataclasses.replace(q4, caps=dataclasses.replace(q4.caps, efforts=()))
    conf = json.loads(hermes_bridge.write_config(cfg, llama, role="advanced").read_text(encoding="utf-8"))
    assert "reasoning_effort" not in conf["agent"]
