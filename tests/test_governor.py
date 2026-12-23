"""Resource governor policy (pure `decide`), hysteresis/anti-oscillation, modes, and on-demand behaviour."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from maki.governor import GovernorConfig, Sample, State, decide, load_mode, set_mode
import itertools

G = GovernorConfig(interval_s=10, enter_samples=2, exit_samples=6, min_dwell_s=120, reserve_vram_mb=1500,
                   idle_unload_min=30)


def run(seq: list[dict[str, Any]], cfg: GovernorConfig = G, st: State | None = None,
        loaded: bool = True) -> tuple[list[tuple[float, str | None, str]], State]:
    """Simulate samples every 10 s; the model state follows the actions."""
    st = st or State()
    out = []
    for i, kw in enumerate(seq):
        t = 1000.0 + i * 10
        s = Sample(t=t, vram_used_mb=kw.get("used", 11500), vram_total_mb=16303, game=kw.get("game"),
                   model_loaded=loaded, last_activity=kw.get("activity", t), contention=kw.get("contention"),
                   busy=kw.get("busy", False))
        action, why = decide(cfg, st, s)
        if action == "unload":
            loaded = False
        elif action == "reload":
            loaded = True
        out.append((t, action, why))
    return out, st


def actions(res: list[tuple[float, str | None, str]]) -> list[str]:
    return [a for _, a, _ in res if a]


def test_game_with_enough_vram_keeps_the_model() -> None:
    res, st = run([{"game": "rocketleague.exe", "used": 11500}] * 10)  # 4.8 GB free
    assert actions(res) == [] and st.gaming


def test_game_under_vram_pressure_unloads_after_hysteresis_then_reloads_after_exit() -> None:
    seq = [{"game": "game.exe", "used": 15500}] * 5 + [{"game": None, "used": 6000}] * 20
    res, _ = run(seq)
    acts = [(t, a) for t, a, _ in res if a]
    assert [a for _, a in acts] == ["unload", "reload"]
    assert acts[0][0] == 1010.0  # second consecutive sample, not the first
    assert acts[1][0] - acts[0][0] >= 120  # dwell respected, and only after 6 game-free samples


def test_single_spike_is_not_a_game() -> None:
    res, st = run([{"game": "x.exe", "used": 15800}, {}, {"game": "x.exe", "used": 15800}, {}] * 5)
    assert actions(res) == [] and not st.gaming


def test_policy_unload_and_keep() -> None:
    g = GovernorConfig(**{**G.__dict__, "gaming_policy": "unload"})
    assert actions(run([{"game": "g.exe", "used": 5000}] * 3, g)[0]) == ["unload"]
    k = GovernorConfig(**{**G.__dict__, "gaming_policy": "keep"})
    assert actions(run([{"game": "g.exe", "used": 16000}] * 10, k)[0]) == []


def test_idle_unload_and_no_automatic_reload_after_idle() -> None:
    seq = [{"activity": 0.0}] * 5  # last Maki turn long ago
    res, st = run(seq, GovernorConfig(**{**G.__dict__, "idle_unload_min": 0.5}))
    assert actions(res) == ["unload"] and st.unloaded_by == "idle"


def test_modes_dev_and_idle() -> None:
    assert actions(run([{"game": "g.exe", "used": 16200}] * 10, st=State(mode="work"))[0]) == []
    assert actions(run([{}] * 3, st=State(mode="idle"))[0]) == ["unload"]


def test_mode_persistence(tmp_path: Path) -> None:
    assert load_mode(tmp_path) == "auto"
    set_mode(tmp_path, "gaming")
    assert load_mode(tmp_path) == "gaming"
    set_mode(tmp_path, "dev")  # legacy name
    assert load_mode(tmp_path) == "work"
    (tmp_path / "run" / "governor.json").write_text("{broken", encoding="utf-8")
    assert load_mode(tmp_path) == "auto"
    import pytest
    with pytest.raises(ValueError):
        set_mode(tmp_path, "turbo")


@settings(max_examples=200, deadline=None)
@given(st.lists(st.tuples(st.booleans(), st.integers(4000, 16300)), min_size=1, max_size=120),
       st.sampled_from(["pressure", "unload", "keep"]))
def test_never_oscillates_faster_than_the_dwell(seq: list[tuple[bool, int]], policy: str) -> None:
    g = GovernorConfig(**{**G.__dict__, "gaming_policy": policy, "idle_unload_min": 0})
    res, _ = run([{"game": "g.exe" if on else None, "used": used} for on, used in seq], g)
    times = [t for t, a, _ in res if a]
    assert all(b - a >= g.min_dwell_s for a, b in itertools.pairwise(times))
    kinds = actions(res)
    assert all(x != y for x, y in itertools.pairwise(kinds))  # strictly alternating unload/reload


def test_never_unloads_while_maki_is_mid_task() -> None:
    res, _ = run([{"game": "g.exe", "used": 16000, "busy": True}] * 6 + [{"game": "g.exe", "used": 16000}] * 2)
    acts = [(t, a) for t, a, _ in res if a]
    assert [a for _, a in acts] == ["unload"] and acts[0][0] == 1060.0  # first sample after the task ended


def test_background_gpu_work_is_contention_not_gaming() -> None:
    # heavy 3D in a background renderer with plenty of VRAM: nothing happens, and it is not "gaming"
    res, st = run([{"contention": "blender.exe", "used": 8000}] * 10)
    assert actions(res) == [] and not st.gaming
    # same renderer squeezing VRAM: unload for pressure, reload once it is gone and the model fits again
    seq = [{"contention": "blender.exe", "used": 15800}] * 3 + [{"used": 3000}] * 15
    res, st = run(seq)
    assert actions(res) == ["unload", "reload"]


def test_ml_mode_unloads_under_pressure_and_never_auto_reloads() -> None:
    seq = [{"used": 15500}] * 2 + [{"used": 2000}] * 30
    res, _ = run(seq, st=State(mode="ml"))
    assert actions(res) == ["unload"]


def test_foreground_rule_in_workload_classification(monkeypatch: Any) -> None:
    import psutil

    from maki.governor import gpu_workloads
    names = {1: "rocketleague.exe", 2: "blender.exe", 3: "dwm.exe", 4: "llama-server.exe"}

    class P:
        def __init__(self, pid: int) -> None:
            self.pid = pid

        def name(self) -> str:
            return names[self.pid]
    monkeypatch.setattr(psutil, "Process", P)
    raw = {"util": {1: 61.5, 2: 80.0, 3: 90.0, 4: 99.0}}
    w = gpu_workloads(raw, G, owned={4}, fg=1)
    assert (w["game"], w["contention"]) == ("rocketleague.exe", "blender.exe")
    w = gpu_workloads(raw, G, owned={4}, fg=2)  # the busy renderer is foreground: counts as the game
    assert w["game"] == "blender.exe"
    w = gpu_workloads(raw, G, owned={4}, fg=None)  # nothing foreground: contention only
    assert w["game"] is None and w["contention"] == "blender.exe"
