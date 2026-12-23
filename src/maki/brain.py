"""Fast / advanced brain: exactly one language model on the GPU, switched on the user's explicit request.

fast     = `backend` in config/maki.toml (Qwen3.5-9B): everyday, voice-latency brain. The default.
advanced = `advanced_backend` (Qwen3.8-27B): slower, much better at app tasks.

State (<home>/run/brain.json, written atomically): {"active": "fast"|"advanced", "phase": PHASE, ...}.
`active` names the brain whose server is (or, once reloaded, will be) running; it changes only after the new
server is verified. Phases: ready, unloading, loading, restoring (going back after a failed load), degraded
(no brain could be started: the next request reports it, nothing pretends to work).

Switch sequence (switch()):
  refuse while Maki executes a tool call, or while another switch runs (exclusive lock file)
  preflight: dedicated VRAM after the current model is released >= target need + reserve; host RAM headroom
  bump the interrupt epoch (a tool call from a turn racing the switch is denied, never replayed on the new model)
  stop Maki's own llama-server (exact pid + exe), verify the process exited and its VRAM came back
  start the target with its exact configured command; verify health and the served model identity (/props)
  rewrite Hermes' config: the gateway adopts the new model at the next turn of the same session (history kept,
  Hermes' own config-sync, tui_gateway/model_switch.py); tool permissions are identical for both brains
  on failure: stop the partial server, restore the previous brain if it fits, else phase=degraded
Nothing here grants a permission: authorization stays in maki-tools and never reads the brain state. Only a local
user command (CLI, the talk REPL's /brain) calls switch(); model output and tool results cannot.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

BRAINS = ("fast", "advanced")
PHASES = ("ready", "unloading", "loading", "restoring", "degraded")
SWITCH_PHASES = ("unloading", "loading", "restoring")
VRAM_RESERVE_MB = 768  # REAL free VRAM left after the target loads, counted against the usable total (the
# driver's reserved ~308 MiB excluded; governor.vram_total_mb). Until 22 Nov the total included that reserve, so
# this "768" was ~460 MiB of real headroom and the eval-only 300 was ~0: spill had begun at 126-182 MiB real (27B +
# MTP), the 27B ran clean at 540-810 MiB real.
BLOCK_MB = 140  # VRAM one 27B FFN block frees when kept on the CPU: 143-150 projected (llama-fit-params), 156
# measured (6 blocks: 938 MiB); the low value never over-promises
WHISPER_ROOM_MB = 1450  # voice: GPU Whisper (large-v3-turbo) beside the model, 1.2 GB resident, 1.42 GB peak
RAM_RESERVE_MB = 4096  # available host RAM required before loading (27B uses ~2-3 GB of host memory)


def state_path(home: Path) -> Path:
    return home / "run" / "brain.json"


def read_state(home: Path) -> dict[str, Any]:
    try:
        data = json.loads(state_path(home).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"active": "fast", "phase": "ready"}
    if not isinstance(data, dict) or data.get("active") not in BRAINS or data.get("phase") not in PHASES:
        return {"active": "fast", "phase": "ready"}  # unreadable state: the safe default brain
    if data["phase"] in SWITCH_PHASES and not _lock_held(home):  # the switching process died mid-way
        return {**data, "phase": "degraded", "detail": "a brain switch was interrupted"}
    return data


def write_state(home: Path, **fields: Any) -> dict[str, Any]:
    from maki.barrier import write_text_atomic
    st = {**read_state(home), **fields, "updated": time.time()}
    write_text_atomic(state_path(home), json.dumps(st))  # per-process tmp + replace: never a torn file
    return st


def switching(home: Path) -> bool:
    """A switch is running right now (its process holds the lock): the governor must not touch the model."""
    return _lock_held(home)


def active(home: Path) -> str:
    return str(read_state(home)["active"])


def backend_name(cfg: Any, brain: str, variant: str = "") -> str:
    """The backend of `brain`: for "advanced", the one loaded now (a web escalation may load `advanced_web_backend`),
    or `variant` when it is one of the configured advanced backends."""
    if brain not in BRAINS:
        raise ValueError(f"brain must be one of {BRAINS}")
    if brain == "fast":
        return cfg.fast_backend
    if variant and variant in (cfg.advanced_backend, getattr(cfg, "advanced_web_backend", "")):
        return variant
    st = read_state(cfg.home)
    loaded = st.get("active") == "advanced" and not variant
    held = str(st.get("advanced_backend") or "")  # from this model mode only (maki.modes): never the other mode's
    ok = held in (cfg.advanced_backend, getattr(cfg, "advanced_web_backend", ""))
    return held if loaded and ok and held else cfg.advanced_backend


class Busy(RuntimeError):
    """The model lifecycle lock is held (a switch, or the governor loading/unloading)."""


_HELD: set[Path] = set()  # locks this process holds (a byte-range lock can't be probed by its own holder)


@contextlib.contextmanager
def _exclusive(home: Path) -> Any:
    """One switch at a time (a second `maki brain` while one runs is refused, not queued). An OS byte-range lock:
    Windows releases it if the switching process dies, so a crash never leaves a stale lock."""
    with _os_lock(home / "run" / "brain.lock"):
        yield


def _held_elsewhere(lock: Path) -> bool:
    if lock in _HELD:
        return True
    if not lock.exists():
        return False
    try:
        with _os_lock(lock):
            return False
    except Busy:
        return True


@contextlib.contextmanager
def voice_session(home: Path) -> Any:
    """Held by `maki voice` for its lifetime: models started meanwhile use their voice profile (room for GPU
    Whisper). Released by Windows if the process dies."""
    with _os_lock(home / "run" / "voice.lock"):
        yield


def profile(home: Path) -> str:
    return "voice" if _held_elsewhere(home / "run" / "voice.lock") else "standard"


def full_gpu_need(backend: Any, cmd: list[str] | None, freed_mb: int) -> int:
    """Normalize VRAM measured for a command line to the backend's full-GPU need (k CPU blocks freed k*BLOCK_MB)."""
    from maki.inference import cpu_ffn_blocks
    return freed_mb + cpu_ffn_blocks(cmd) * BLOCK_MB


@contextlib.contextmanager
def _os_lock(lock: Path) -> Any:
    lock.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "a+b") as fh:
        fh.seek(0)
        try:
            if sys.platform == "win32":
                import msvcrt
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Busy(f"{lock.name} is held by another process") from None
        _HELD.add(lock)
        try:
            yield
        finally:
            _HELD.discard(lock)


def _lock_held(home: Path) -> bool:
    return _held_elsewhere(home / "run" / "brain.lock")


def need_key(backend: Any, prof: str = "standard") -> str:
    """Measured-need key: the backend plus the server flags of this profile, so a flag change (MTP, KV type) is
    measured afresh."""
    import hashlib
    args = repr(backend.server_args(prof)).encode()
    return f"{backend.name}#{hashlib.sha1(args).hexdigest()[:8]}"  # noqa: S324 - a cache key, not security


def need_mb(cfg: Any, backend: Any, prof: str = "standard") -> int:
    """VRAM the backend's server takes fully on the GPU: measured at its last unload (normalized for CPU blocks)
    when known, else the declared estimate."""
    from maki.governor import _read_state
    measured = _read_state(cfg.home).get("model_vram_mb_by_backend", {}).get(need_key(backend, prof))
    # Basalt grows its expert cache into whatever VRAM is free: what it held last time is not what it needs
    if isinstance(measured, int | float) and measured > 1000 and getattr(backend, "engine", "llama") == "llama":
        return int(measured)
    return int(backend.caps.vram_gb_est * 1024) + (backend.spec_vram_mb if backend.server_args(prof)
                                                   != backend.extra_args else 0)


def offload_plan(cfg: Any, backend: Any, free_mb: int, prof: str, own_vram_mb: int = 0) -> tuple[int | None, int]:
    """(k, need): the FEWEST FFN blocks to keep on the CPU so that VRAM_RESERVE_MB stays free once the server has
    loaded (k=None: not even the maximum fits). Voice adds the room GPU Whisper still needs (minus what this process
    already holds on the GPU) and never goes below the backend's voice minimum. Fewer blocks = faster decode."""
    full = need_mb(cfg, backend, prof)
    room = max(0, WHISPER_ROOM_MB - own_vram_mb) if prof == "voice" and not getattr(backend, "stt_on_cpu", False) else 0
    own = getattr(backend, "vram_reserve_mib", None)  # a measured per-model reserve (Muse) replaces the generic one
    reserve = own[prof == "voice"] if own else VRAM_RESERVE_MB
    lo = backend.voice_cpu_ffn_blocks if prof == "voice" else 0
    need = full
    for k in range(lo, max(lo, backend.max_cpu_ffn_blocks) + 1):
        need = full - k * BLOCK_MB + room + reserve
        if free_mb >= need:
            return k, need
    return None, need


def preflight(cfg: Any, target: Any, *, current_vram_mb: int, sample: Callable[[], tuple[int | None, int | None]],
              ram_available_mb: Callable[[], int], own_vram_mb: int = 0) -> tuple[bool, str, int]:
    """Will the target fit once the current model is released, and with how many CPU FFN blocks? Real
    measurements against the usable VRAM total, never assumptions. Returns (ok, why, cpu_ffn_blocks)."""
    used, total = sample()
    if used is None or total is None:
        return False, "GPU memory could not be measured; not switching", 0
    free_after = total - used + current_vram_mb
    k, need = offload_plan(cfg, target, free_after, profile(cfg.home), own_vram_mb)
    if k is None:
        return False, (f"not enough graphics memory: about {free_after / 1024:.1f} GB would be free, the "
                       f"{target.served_model} brain needs {need / 1024:.1f} GB including a safety margin. "
                       "Close something that uses the GPU (a game, video tools) and ask again."), 0
    ram = ram_available_mb()
    if ram < RAM_RESERVE_MB:
        return False, (f"not enough free memory ({ram / 1024:.1f} GB available, {RAM_RESERVE_MB / 1024:.0f} GB "
                       "needed)"), 0
    return True, f"fits: {free_after} MB free after release, needs {need} MB with {k} CPU FFN blocks", k


def _served_identity(backend: Any, cfg: Any = None) -> str | None:
    from maki import model_server
    if cfg is not None and not model_server.listener_is_ours(cfg, backend):
        return "port held by another program"
    if getattr(backend, "engine", "llama").startswith("basalt"):  # no /props: we started it with our file
        try:
            with model_server.LOCAL.open(backend.base_url.rsplit("/v1", 1)[0] + "/health", timeout=5) as r:
                h = json.load(r)
        except (OSError, ValueError):
            return None
        return str(h.get("model") or "") if h.get("loaded") else None
    try:
        p = model_server.props(backend)
    except (OSError, ValueError):
        return None
    # the alias is ours (--alias); the weights file proves which model actually loaded
    path = str(p.get("model_path") or "").replace("\\", "/")
    if not path.endswith(backend.model_file.replace("\\", "/")):
        return f"wrong weights: {path}"
    return str(p.get("model_alias") or "")


def _start_verified(cfg: Any, backend: Any, timeout: float, cpu_ffn_blocks: int = 0,
                    sample: Callable[[], tuple[int | None, int | None]] | None = None,
                    room_mb: int = 0) -> dict[str, Any]:
    """Start the backend's own configured server; raise unless it is healthy AND serves that exact model.
    With `sample`, the real margin is measured once loaded (KV, compute buffers and CUDA context are allocated at
    start): below the reserve, restart ONCE with enough more CPU FFN blocks to cover the shortfall. Returns
    {"cpu_ffn_blocks", "margin_mb"}."""
    from maki import model_server

    def start(k: int) -> int | None:
        s = model_server.start(cfg, backend, timeout=timeout, cpu_ffn_blocks=k)
        ident = _served_identity(backend, cfg)
        if not s.healthy or ident != backend.served_model:
            msg = f"server not ready or serving the wrong model ({ident!r}, expected {backend.served_model!r})"
            raise RuntimeError(msg)
        if sample is None:
            return None
        time.sleep(0.5)  # let the allocation show in the adapter counters
        used, total = sample()
        return None if used is None or total is None else total - used - room_mb

    k = cpu_ffn_blocks
    margin = start(k)
    if margin is not None and margin < VRAM_RESERVE_MB and k < backend.max_cpu_ffn_blocks:
        k = min(backend.max_cpu_ffn_blocks, k + -(-(VRAM_RESERVE_MB - margin) // BLOCK_MB) + 1)
        model_server.stop(cfg)
        time.sleep(1.0)  # the driver returns the allocation
        margin = start(k)
    return {"cpu_ffn_blocks": k, "margin_mb": margin}


def ensure_profile(cfg: Any, *, busy: Callable[[], bool] | None = None) -> dict[str, Any]:
    """Called by `maki voice` (after taking its voice lock) and `maki talk` at start: if Maki's running server was
    started in the other profile, restart the same brain in the right one (the verified switch sequence, with its
    rollback). Nothing to do when no server runs: the next start picks the profile itself."""
    from maki import model_server
    from maki.inference import get_backend
    st = read_state(cfg.home)
    b = get_backend(backend_name(cfg, st["active"]))
    want, have = profile(cfg.home), model_server.last_profile(cfg)
    srv = model_server.status(cfg, b)
    if not srv.running or have is None or have == want:
        return {"ok": True, "changed": False, "profile": want}
    r = switch(cfg, st["active"], busy=busy, reprofile=True)
    return {**r, "changed": bool(r.get("ok")), "profile": want if r.get("ok") else have}


def switch(cfg: Any, target_brain: str, *, busy: Callable[[], bool] | None = None,
           timeout: float = 240.0, reprofile: bool = False, variant: str = "",
           prev_backend: str = "") -> dict[str, Any]:
    """Make `target_brain` the one loaded model. Returns a truthful report (ok, active, phase, timings, why).
    `prev_backend`: what is serving now when `cfg` already names the target (a model-mode switch, maki.modes)."""
    import psutil

    from maki import governor, model_server
    from maki.inference import get_backend

    pair = os.environ.get("MAKI_EVAL_RUN") == "1" and os.environ.get("MAKI_ADVANCED_BACKEND")  # e2e: both brains set
    if os.environ.get("MAKI_BACKEND") and not pair:
        return {"ok": False, "why": "a model-comparison override (MAKI_BACKEND) is set in this shell; not switching"}
    target_name = backend_name(cfg, target_brain, variant or cfg.advanced_backend)  # a switch names what it loads
    target = get_backend(target_name)
    st = read_state(cfg.home)
    prev_brain = st["active"] if st["phase"] == "ready" else "fast"
    prev = get_backend(prev_backend or backend_name(cfg, prev_brain))
    report: dict[str, Any] = {"ok": False, "from": prev_brain, "to": target_brain, "model": target.served_model}
    gov = governor.Governor(cfg, cfg.governor.policy(), busy=busy)
    if gov.busy():
        return {**report, "why": "Maki is executing a task; switch after it finishes"}
    if _lock_held(cfg.home):
        return {**report, "why": "the model is being loaded or switched right now; ask again in a moment"}
    loaded = model_server.status(cfg, prev)
    if (not reprofile and st["phase"] == "ready" and prev_brain == target_brain and prev.name == target.name
            and loaded.running and loaded.healthy):
        return {**report, "ok": True, "active": target_brain, "phase": "ready", "why": "already active"}
    # unified brain (both roles name one backend, e.g. Qwen4): a role change is no model change, so never reload it
    if (not reprofile and st["phase"] == "ready" and prev.name == target.name and loaded.running and loaded.healthy
            and _served_identity(target, cfg) == target.served_model):
        try:
            with _exclusive(cfg.home):  # a concurrent real switch never has its state overwritten
                from maki import hermes_bridge
                hermes_bridge.write_config(cfg, target, role=target_brain)  # same weights, the role's effort
                write_state(cfg.home, active=target_brain, backend=target.name)
        except Busy:
            return {**report, "why": "the model is being loaded or switched right now; ask again in a moment"}
        return {**report, "ok": True, "active": target_brain, "phase": "ready", "why": "same model for both roles",
                "switch_s": 0.0}

    def sample() -> tuple[int | None, int | None]:
        return gov._sample_vram(), gov.total

    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(_exclusive(cfg.home))
        except Busy:
            return {**report, "why": "the model is being loaded or switched right now; ask again in a moment"}
        owned = gov.observe()["maki_vram_mb"] if loaded.running else 0
        own = gov.own_vram_mb()
        ok, why, k = preflight(cfg, target, current_vram_mb=owned, sample=sample, own_vram_mb=own,
                               ram_available_mb=lambda: round(psutil.virtual_memory().available / 2**20))
        report["preflight"] = why
        if not ok:
            return {**report, "active": prev_brain, "phase": st["phase"], "why": why}
        try:
            return _switch_locked(cfg, gov, report, st, prev, prev_brain, target, target_brain, loaded, sample,
                                  timeout, k, own)
        except BaseException as e:
            with contextlib.suppress(Exception):
                model_server.stop(cfg)  # never leave a half-started or unverified server behind
            write_state(cfg.home, active="fast", phase="degraded", detail=f"switch aborted: {type(e).__name__}")
            if not isinstance(e, Exception):
                raise  # Ctrl+C / exit still propagate, after the state is truthful
            return {**report, "active": None, "phase": "degraded", "why": f"switch aborted: {type(e).__name__}: {e}"}


def _switch_locked(cfg: Any, gov: Any, report: dict[str, Any], st: dict[str, Any], prev: Any, prev_brain: str,
                   target: Any, target_brain: str, loaded: Any, sample: Callable[[], tuple[int | None, int | None]],
                   timeout: float, cpu_ffn_blocks: int = 0, own_vram_mb: int = 0) -> dict[str, Any]:
    from maki import hermes_bridge, model_server
    room = max(0, WHISPER_ROOM_MB - own_vram_mb) if profile(cfg.home) == "voice" else 0
    from maki.barrier import bump_epoch
    t0 = time.monotonic()
    write_state(cfg.home, phase="unloading", target=target_brain, detail="")
    bump_epoch(cfg.interrupt_barrier)  # a tool call racing the switch is denied, never replayed on the new model
    if loaded.running:
        ev = gov.unload(f"switch to {target_brain} brain")
        report["unload"] = ev
        if not ev.get("exited"):
            write_state(cfg.home, phase="degraded", detail="the previous model did not exit")
            return {**report, "active": prev_brain, "phase": "degraded", "why": "previous model did not exit"}
    report["unload_s"] = round(time.monotonic() - t0, 1)
    write_state(cfg.home, phase="loading")
    t1 = time.monotonic()
    try:
        report["fit"] = _start_verified(cfg, target, timeout, cpu_ffn_blocks, sample, room)
    except Exception as e:  # noqa: BLE001 — every failure is reported and rolled back
        model_server.stop(cfg)  # a partial or wrong server never stays up
        report["error"] = f"{type(e).__name__}: {e}"
        write_state(cfg.home, phase="restoring")
        try:
            used, total = sample()
            k_prev, _ = offload_plan(cfg, prev, (total or 0) - (used or 0), profile(cfg.home), own_vram_mb)
            _start_verified(cfg, prev, timeout, prev.max_cpu_ffn_blocks if k_prev is None else k_prev, sample, room)
            restored = True
        except Exception as e2:  # noqa: BLE001
            restored, report["restore_error"] = False, f"{type(e2).__name__}: {e2}"
        if restored:
            hermes_bridge.write_config(cfg, prev, role=prev_brain)
            write_state(cfg.home, active=prev_brain, phase="ready", detail=f"switch failed: {report['error']}",
                        backend=prev.name)
            return {**report, "active": prev_brain, "phase": "ready",
                    "why": f"could not load the {target_brain} brain; back on the {prev_brain} brain"}
        model_server.stop(cfg)
        write_state(cfg.home, active="fast", phase="degraded", detail=report["error"])
        return {**report, "active": None, "phase": "degraded", "why": "no brain could be started"}
    report["load_s"] = round(time.monotonic() - t1, 1)
    hermes_bridge.write_config(cfg, target, role=target_brain)  # the gateway adopts it at the next turn (same session)
    write_state(cfg.home, active=target_brain, phase="ready", detail="", backend=target.name,
                advanced_backend=target.name if target_brain == "advanced" else None)
    report["vram_used_mb"], _ = sample()
    report["switch_s"] = round(time.monotonic() - t0, 1)
    return {**report, "ok": True, "active": target_brain, "phase": "ready", "why": "switched"}
