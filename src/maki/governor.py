"""Resource governor: keep Maki's local model out of the way of games and other GPU work, and bring it back.

What it manages: the Maki-owned llama-server only (PID file + exact exe path, maki.model_server). Unloading it
frees its VRAM (measured ~8.9 GB for Qwen3.5-9B Q4 with 64K context). Whisper lives in the voice client and is
unloaded by Hermes after `stt_unload_idle_s`. Nothing else is touched: other applications are only observed
(Windows PDH counters and the foreground window's owner pid, read-only), never signalled, focused, or sent input.

Signals (one sample every `interval_s`; PDH costs ~1 ms, no process spawn):
- `game`: the FOREGROUND process has sustained 3D utilization >= `game_util_pct` (or is user-listed). A busy GPU
  alone does not mean a game: a background renderer or video is `contention`, not gaming.
- `contention`: any external (non-Maki, non-system) process with heavy 3D utilization.
- adapter VRAM used/total, Maki activity (last turn) and whether Maki is mid-task (`busy`).
No built-in game list; Maki's own processes are excluded from every signal.

Modes (manual override, `maki governor mode X`; persisted in <home>/run/governor.json):
  auto   - automatic: idle unload; gaming per `gaming_policy`; unload under VRAM pressure from other GPU work
  work   - keep the model loaded (no automatic unload)
  gaming - act as if a game is running (no automatic reload while set)
  ml     - your own GPU/ML work comes first: unload whenever free VRAM < reserve; reload only on request and
           only if the model fits
  idle   - unload now; the next request reloads (and returns to auto)
gaming_policy: "pressure" (default: unload only when free VRAM < reserve while gaming), "unload" (always unload
while gaming), "keep" (never unload for games).
Safety: never unloads while Maki is executing a task (`busy`); hysteresis (`enter_samples`/`exit_samples`) and a
minimum dwell between automatic actions prevent flapping.
"""

from __future__ import annotations

import contextlib
import ctypes
import json
import sys
import time
from collections.abc import Callable
from ctypes import wintypes
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, ClassVar

SYSTEM_GPU_PROCESSES = frozenset({"dwm.exe", "explorer.exe", "csrss.exe", "searchhost.exe", "textinputhost.exe",
                                  "shellexperiencehost.exe", "startmenuexperiencehost.exe", "applicationframehost.exe",
                                  "widgetboard.exe"})
MODES = ("auto", "work", "gaming", "ml", "idle")
LEGACY_MODES = {"normal": "auto", "dev": "work"}
MODEL_VRAM_MB = 9000  # Qwen3.5-9B Q4 + 64K context, measured 8.9 GB; refined from the live server when seen


@dataclass
class GovernorConfig:
    interval_s: float = 10.0
    game_util_pct: float = 25.0
    enter_samples: int = 2  # ~20 s of sustained foreground 3D load before "gaming"
    exit_samples: int = 6  # ~60 s without it before "not gaming"
    min_dwell_s: float = 120.0  # no automatic unload/reload sooner than this after the last one
    reserve_vram_mb: int = 1500  # unload when free VRAM drops below this (gaming/contention/ml)
    idle_unload_min: float = 30.0  # unload after this long without a Maki turn (0 = never)
    gaming_policy: str = "pressure"
    reload_after_game: bool = True
    game_processes: list[str] = field(default_factory=list)  # user-listed exe names, lower-case


@dataclass
class Sample:
    t: float
    vram_used_mb: int | None
    vram_total_mb: int | None
    game: str | None  # foreground heavy-3D process (or user-listed), or None
    game_util: float = 0.0
    model_loaded: bool = True
    last_activity: float = 0.0  # monotonic time of the last Maki turn
    contention: str | None = None  # any external heavy-3D process
    busy: bool = False  # Maki is executing a turn / an effectful tool call
    model_need_mb: int = MODEL_VRAM_MB  # VRAM the active brain's server takes (the advanced brain needs more)


@dataclass
class State:
    mode: str = "auto"
    gaming: bool = False
    seen: int = 0
    unseen: int = 0
    last_change: float = -1e9
    unloaded_by: str | None = None  # "gaming" | "pressure" | "idle" | "mode" | "ml"


def decide(cfg: GovernorConfig, st: State, s: Sample) -> tuple[str | None, str]:
    """Pure policy step: updates `st` and returns (action, reason); action is "unload", "reload" or None."""
    if s.game:
        st.seen, st.unseen = st.seen + 1, 0
    else:
        st.seen, st.unseen = 0, st.unseen + 1
    if not st.gaming and st.seen >= cfg.enter_samples:
        st.gaming = True
    elif st.gaming and st.unseen >= cfg.exit_samples:
        st.gaming = False
    gaming = st.gaming or st.mode == "gaming"
    dwell_ok = s.t - st.last_change >= cfg.min_dwell_s
    free = (s.vram_total_mb - s.vram_used_mb) if s.vram_total_mb and s.vram_used_mb is not None else None
    pressure = free is not None and free < cfg.reserve_vram_mb

    def act(action: str, why: str, by: str | None) -> tuple[str, str]:
        st.last_change, st.unloaded_by = s.t, by
        return action, why

    if s.model_loaded and s.busy and st.mode != "work":
        return None, "Maki is executing a task: any unload waits for it to finish"
    if st.mode == "work":
        return None, "work mode: model kept loaded"
    if st.mode == "idle":
        return (act("unload", "idle mode", "mode") if s.model_loaded else (None, "idle mode: unloaded"))
    if st.mode == "ml":
        if s.model_loaded and pressure and dwell_ok:
            return act("unload", f"ml mode: free VRAM {free} MB < reserve {cfg.reserve_vram_mb}", "ml")
        return None, "ml mode: reload on request only" if not s.model_loaded else "ml mode: enough VRAM"
    if s.model_loaded:
        if gaming and dwell_ok:
            if cfg.gaming_policy == "unload":
                return act("unload", f"gaming ({s.game or 'gaming mode'}); policy unload", "gaming")
            if cfg.gaming_policy == "pressure" and pressure:
                return act("unload", f"gaming ({s.game or 'gaming mode'}); free VRAM {free} MB < reserve "
                           f"{cfg.reserve_vram_mb}", "gaming")
        if s.contention and pressure and dwell_ok and not (gaming and cfg.gaming_policy == "keep"):
            return act("unload", f"{s.contention} needs the GPU; free VRAM {free} MB < reserve "
                       f"{cfg.reserve_vram_mb}", "pressure")
        idle_s = s.t - s.last_activity
        if cfg.idle_unload_min > 0 and idle_s >= cfg.idle_unload_min * 60 and dwell_ok:
            return act("unload", f"no Maki activity for {idle_s / 60:.0f} min", "idle")
        return None, "gaming, model kept (enough VRAM)" if gaming else "auto"
    # model not loaded
    if st.unloaded_by == "gaming" and not gaming and cfg.reload_after_game and dwell_ok:
        return act("reload", "game ended", None)
    if st.unloaded_by == "pressure" and not s.contention and not gaming and dwell_ok and free is not None \
            and free >= s.model_need_mb + cfg.reserve_vram_mb:
        return act("reload", "GPU contention ended", None)
    return None, "unloaded" + (f" ({st.unloaded_by})" if st.unloaded_by else "")


# ---- sampling: Windows PDH (read-only performance counters) ------------------------------------------------
class _FmtValue(ctypes.Structure):
    _fields_ = [("CStatus", wintypes.DWORD), ("doubleValue", ctypes.c_double)]  # union padded to 8 bytes


class _FmtItem(ctypes.Structure):
    _fields_ = [("szName", ctypes.c_wchar_p), ("FmtValue", _FmtValue)]


class GpuCounters:
    """Per-process 3D utilization and dedicated VRAM, plus adapter VRAM, from PDH. Keep one instance alive
    (utilization is a rate: it needs the previous collection)."""

    PATHS: ClassVar[dict[str, str]] = {"util": r"\GPU Engine(*engtype_3D)\Utilization Percentage",
                                       "pmem": r"\GPU Process Memory(*)\Dedicated Usage",
                                       "amem": r"\GPU Adapter Memory(*)\Dedicated Usage"}

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise OSError("PDH counters are Windows-only")
        self.pdh = ctypes.WinDLL("pdh")
        self.q = ctypes.c_void_p()
        if self.pdh.PdhOpenQueryW(None, None, ctypes.byref(self.q)) != 0:
            raise OSError("PdhOpenQuery failed")
        self.c: dict[str, ctypes.c_void_p] = {}
        for k, path in self.PATHS.items():
            h = ctypes.c_void_p()
            if self.pdh.PdhAddEnglishCounterW(self.q, path, None, ctypes.byref(h)) == 0:
                self.c[k] = h
        self.pdh.PdhCollectQueryData(self.q)

    def _array(self, h: ctypes.c_void_p) -> list[tuple[str, float]]:
        size, count = wintypes.DWORD(0), wintypes.DWORD(0)
        fmt = 0x200 | 0x8000  # PDH_FMT_DOUBLE | PDH_FMT_NOCAP100
        self.pdh.PdhGetFormattedCounterArrayW(h, fmt, ctypes.byref(size), ctypes.byref(count), None)
        if not size.value:
            return []
        buf = ctypes.create_string_buffer(size.value)
        if self.pdh.PdhGetFormattedCounterArrayW(h, fmt, ctypes.byref(size), ctypes.byref(count), buf) != 0:
            return []
        items = ctypes.cast(buf, ctypes.POINTER(_FmtItem))
        return [(items[i].szName or "", items[i].FmtValue.doubleValue) for i in range(count.value)
                if items[i].FmtValue.CStatus in (0, 1)]

    @staticmethod
    def _pid(instance: str) -> int | None:
        if instance.startswith("pid_"):
            try:
                return int(instance.split("_", 2)[1])
            except ValueError:
                return None
        return None

    def sample(self) -> dict[str, Any]:
        self.pdh.PdhCollectQueryData(self.q)
        util: dict[int, float] = {}
        mem: dict[int, float] = {}
        for name, v in self._array(self.c["util"]) if "util" in self.c else []:
            if (pid := self._pid(name)) is not None:
                util[pid] = util.get(pid, 0.0) + v
        for name, v in self._array(self.c["pmem"]) if "pmem" in self.c else []:
            if (pid := self._pid(name)) is not None:
                mem[pid] = mem.get(pid, 0.0) + v / 2**20
        adapter = sum(v for _, v in self._array(self.c["amem"])) / 2**20 if "amem" in self.c else None
        return {"util": util, "vram_mb": mem, "adapter_used_mb": adapter}

    def close(self) -> None:
        self.pdh.PdhCloseQuery(self.q)


class _PerfInfo(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD)] + [(n, ctypes.c_size_t) for n in (
        "CommitTotal", "CommitLimit", "CommitPeak", "PhysicalTotal", "PhysicalAvailable", "SystemCache",
        "KernelTotal", "KernelPaged", "KernelNonpaged", "PageSize")] + [
        (n, wintypes.DWORD) for n in ("HandleCount", "ProcessCount", "ThreadCount")]


# Host-RAM pressure (32 GB with Qwen4 resident, 9 Dec). Basalt's guard parks/refuses below its 3 GiB reserve, so Maki
# lets idle helpers go first: pressure below RAM_LOW_GB available or COMMIT_LOW_GB commit headroom.
RAM_LOW_GB, COMMIT_LOW_GB = 4.5, 3.0


def ram_sample() -> dict[str, float]:
    """Available physical RAM and commit (charge, limit) in GB (GetPerformanceInfo; read-only)."""
    p = _PerfInfo()
    p.cb = ctypes.sizeof(p)
    if sys.platform != "win32" or not ctypes.windll.psapi.GetPerformanceInfo(ctypes.byref(p), p.cb):
        return {}
    g = lambda v: round(v * p.PageSize / 2**30, 2)  # noqa: E731
    return {"avail_gb": g(p.PhysicalAvailable), "commit_gb": g(p.CommitTotal), "limit_gb": g(p.CommitLimit)}


def ram_pressure(s: dict[str, float] | None = None) -> bool:
    s = ram_sample() if s is None else s
    return bool(s) and (s["avail_gb"] < RAM_LOW_GB or s["limit_gb"] - s["commit_gb"] < COMMIT_LOW_GB)


RAM_GUARD_GB = 3.0  # Basalt's --ram-reserve-mib 3072: below it the engine refuses requests
TRIM_COOLDOWN_S = 60.0
_TRIM = {"t": -1e9}


def make_room(need_gb: float, home: Path | None = None) -> dict[str, Any]:
    """Before a helper allocates `need_gb` (MiniCheck ~2.6 GB): if that would take available RAM under Basalt's guard,
    trim the Maki-owned Basalt engine's working set. Measured 9 Dec: 9-12 GB of its working set is clean pages of
    the memory-mapped expert file, which Windows does not count as available; trimming moves them to standby
    (+3-4 GB available, ~0 page-file writes) and the next request re-reads ~1.6 GB (0.8 s first token once).
    Call it only between model calls (a tool runs while the single-slot model waits), never during generation.
    Never touches any other process; at most once per TRIM_COOLDOWN_S."""
    s = ram_sample()
    if not s or s["avail_gb"] - need_gb >= RAM_GUARD_GB + 0.5:
        return {"trimmed": False, "why": "enough RAM", **s}
    if time.monotonic() - _TRIM["t"] < TRIM_COOLDOWN_S:
        return {"trimmed": False, "why": "cooldown", **s}
    import os

    import psutil
    from maki import model_server
    from maki.config import load_config
    cfg = load_config()
    brain_home = home or Path(os.environ.get("MAKI_BRAIN_HOME") or cfg.home)  # eval: brains live in the user home
    from dataclasses import replace
    srv = model_server._owned_process(replace(cfg, home=brain_home))  # verified by pid file AND executable path
    if srv is None or Path(srv.exe()).name.lower() != "basalt.exe":
        return {"trimmed": False, "why": "no Maki-owned Basalt", **s}
    try:
        kids = srv.children(recursive=True)
        engine = max(kids, key=lambda p: p.memory_info().private) if kids else srv
        if Path(engine.exe()).resolve() not in model_server._allowed(cfg):  # review 9 Dec: only Maki's own engine
            return {"trimmed": False, "why": "engine is not Maki's Basalt", **s}
    except (psutil.Error, OSError):
        return {"trimmed": False, "why": "engine not readable", **s}
    _TRIM["t"] = time.monotonic()
    h = ctypes.windll.kernel32.OpenProcess(0x1000 | 0x0100, False, engine.pid)  # QUERY_LIMITED_INFORMATION|SET_QUOTA
    ok = bool(h) and bool(ctypes.windll.psapi.EmptyWorkingSet(h))
    if h:
        ctypes.windll.kernel32.CloseHandle(h)
    return {"trimmed": ok, "why": "below guard + need", "before": s, "after": ram_sample()}


def vram_total_mb() -> int | None:
    """USABLE dedicated VRAM: the board total minus what the driver reserves (nvidia-smi "Reserved", ~308 MiB on
    this RTX 5070 Ti). Adapter "used" counters never include that reserve, so total - used over-stated free VRAM."""
    from maki.tools.core import gpu_status
    g = gpu_status()
    total = g.get("vram_total_mb") if g else None
    return None if g is None or total is None else total - int(g.get("vram_reserved_mb") or 0)


def foreground_pid() -> int | None:
    """Owner pid of the foreground window (read-only; no focus change, no input)."""
    if sys.platform != "win32":
        return None
    u32 = ctypes.windll.user32
    hwnd = u32.GetForegroundWindow()
    if not hwnd:
        return None
    pid = wintypes.DWORD(0)
    u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value or None


def gpu_workloads(raw: dict[str, Any], cfg: GovernorConfig, owned: set[int], fg: int | None) -> dict[str, Any]:
    """Classify external 3D load: the foreground heavy one is a game; any heavy one is contention."""
    import psutil
    game: tuple[str | None, float, int | None] = (None, 0.0, None)
    busiest: tuple[str | None, float] = (None, 0.0)
    for pid, u in raw["util"].items():
        if pid in owned:
            continue
        try:
            name = psutil.Process(pid).name().lower()
        except psutil.Error:
            continue
        if name in SYSTEM_GPU_PROCESSES:
            continue
        heavy = u >= cfg.game_util_pct
        if heavy and u > busiest[1]:
            busiest = (name, round(u, 1))
        if ((heavy and pid == fg) or name in cfg.game_processes) and u > game[1]:
            game = (name, round(u, 1), pid)
    return {"game": game[0], "game_util": game[1], "game_pid": game[2], "contention": busiest[0],
            "contention_util": busiest[1]}


# ---- persistence + actions --------------------------------------------------------------------------------
def state_path(home: Path) -> Path:
    return home / "run" / "governor.json"


def normalize_mode(mode: str) -> str:
    mode = LEGACY_MODES.get(mode, mode)
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}")
    return mode


def load_mode(home: Path) -> str:
    try:
        return normalize_mode(str(_read_state(home).get("mode", "auto")))
    except ValueError:
        return "auto"


def save(home: Path, st: State, extra: dict[str, Any] | None = None) -> None:
    p = state_path(home)
    p.parent.mkdir(parents=True, exist_ok=True)
    prev = _read_state(home)
    keep = {k: prev[k] for k in ("model_cmd", "model_cmd_backend", "model_vram_mb", "model_vram_mb_by_backend",
                                 "last") if k in prev}
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps({**keep, **asdict(st), **(extra or {}), "updated": time.time()}), encoding="utf-8")
    tmp.replace(p)


def set_mode(home: Path, mode: str) -> None:
    st = State(mode=normalize_mode(mode))
    prev = _read_state(home)
    st.unloaded_by = prev["unloaded_by"] if isinstance(prev.get("unloaded_by"), str) else None
    save(home, st)


def _read_state(home: Path) -> dict[str, Any]:
    try:
        data = json.loads(state_path(home).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _inflight(a: dict[str, object]) -> int:
    n = a.get("inflight", 1)
    return n if isinstance(n, int) else 1


class Governor:
    """Runs `decide` on live samples and applies the action to the Maki-owned llama-server (only)."""

    def __init__(self, cfg: Any, gcfg: GovernorConfig | None = None,
                 busy: Callable[[], bool] | None = None) -> None:
        self.cfg, self.g = cfg, gcfg or GovernorConfig()
        _ = self.backend  # fail fast on an unknown backend name
        prev = _read_state(cfg.home)
        self.st = State(mode=load_mode(cfg.home))
        self.st.unloaded_by = prev["unloaded_by"] if isinstance(prev.get("unloaded_by"), str) else None
        self.counters: GpuCounters | None = None
        self.total = vram_total_mb()
        self.last_activity = time.monotonic()
        self.last: dict[str, Any] = {}
        self.events: list[dict[str, Any]] = []
        self._busy = busy or (lambda: False)

    @property
    def backend(self) -> Any:
        """The ACTIVE brain's backend, re-read each time: a long-running client follows `maki brain` switches."""
        import os

        from maki import brain
        from maki.inference import get_backend
        eval_override = bool(os.environ.get("MAKI_BACKEND")) and os.environ.get("MAKI_EVAL_RUN") == "1"
        if eval_override or not hasattr(self.cfg, "fast_backend"):
            return get_backend(self.cfg.backend)
        return get_backend(brain.backend_name(self.cfg, brain.active(self.cfg.home)))

    def need_mb(self) -> int:
        from maki import brain
        return brain.need_mb(self.cfg, self.backend, brain.profile(self.cfg.home))

    def own_vram_mb(self) -> int:
        """Dedicated VRAM this process holds (GPU Whisper in a voice session); 0 when unknown."""
        import os
        if self.counters is None:
            self.counters = GpuCounters()
        return round(self.counters.sample()["vram_mb"].get(os.getpid(), 0.0))

    def plan(self) -> tuple[int | None, int]:
        """(cpu_ffn_blocks, need) for starting the active brain now (brain.offload_plan on live counters)."""
        from maki import brain
        used = self._sample_vram()
        if not self.total or used is None:
            return None, self.need_mb()
        return brain.offload_plan(self.cfg, self.backend, self.total - used, brain.profile(self.cfg.home),
                                  self.own_vram_mb())

    def touch(self) -> None:
        """A Maki turn happened (resets the idle clock)."""
        self.last_activity = time.monotonic()

    def busy(self) -> bool:
        """Maki mid-task: a voice/text turn running, or an effectful maki-tools call in flight."""
        from maki.barrier import tools_activity
        try:
            inflight = any(_inflight(a) > 0 for a in tools_activity(self.cfg.interrupt_barrier))
        except OSError:
            inflight = True
        return inflight or self._busy()

    def owned_pids(self) -> set[int]:
        import os

        import psutil
        from maki import model_server
        pids = {os.getpid()}
        p = model_server._owned_process(self.cfg)
        if p is not None:
            pids.add(p.pid)
            with contextlib.suppress(psutil.Error):  # Basalt's engine child holds the VRAM, not basalt.exe
                pids |= {c.pid for c in p.children(recursive=True)}
        with contextlib.suppress(psutil.Error):
            pids |= {c.pid for c in psutil.Process().children(recursive=True)}
        return pids

    def model_loaded(self) -> bool:
        from maki import model_server
        return model_server.status(self.cfg, self.backend).running

    def _sample_vram(self) -> int | None:
        if self.counters is None:
            self.counters = GpuCounters()
        used = self.counters.sample()["adapter_used_mb"]
        return round(used) if used is not None else None

    def observe(self) -> dict[str, Any]:
        if self.counters is None:
            self.counters = GpuCounters()
        raw = self.counters.sample()
        owned = self.owned_pids()
        w = gpu_workloads(raw, self.g, owned, foreground_pid())
        used = round(raw["adapter_used_mb"]) if raw["adapter_used_mb"] is not None else None
        maki_vram = round(sum(raw["vram_mb"].get(p, 0.0) for p in owned))
        return {**w, "vram_used_mb": used, "vram_total_mb": self.total, "maki_vram_mb": maki_vram}

    def step(self) -> dict[str, Any]:
        from maki import brain
        if brain.switching(self.cfg.home):  # the switch owns the model process until it finishes
            self.last = {"t": time.time(), "action": None, "decision": "brain switch in progress"}
            return self.last
        return self._step()

    def _step(self) -> dict[str, Any]:
        self.st.mode = load_mode(self.cfg.home)  # manual override can change between samples
        o = self.observe()
        loaded = self.model_loaded()
        s = Sample(t=time.monotonic(), vram_used_mb=o["vram_used_mb"], vram_total_mb=self.total, game=o["game"],
                   game_util=o["game_util"], model_loaded=loaded, last_activity=self.last_activity,
                   contention=o["contention"], busy=self.busy(), model_need_mb=self.need_mb())
        action, why = decide(self.g, self.st, s)
        result = None
        if action in ("unload", "reload"):
            from maki import brain
            try:
                with brain._exclusive(self.cfg.home):  # act only while no switch can start (or is running)
                    result = self._act(action, why)
            except brain.Busy:
                action, why = None, "brain switch in progress"
        self.last = {"t": time.time(), "mode": self.st.mode, "gaming": self.st.gaming, **o, "busy": s.busy,
                     "model_loaded": loaded, "decision": why, "action": action, "result": result}
        save(self.cfg.home, self.st, {"last": self.last})
        return self.last

    def _act(self, action: str, why: str) -> dict[str, Any]:
        from maki import brain
        if action == "reload":
            return self.reload(why)
        result = self.unload(why)
        if self.st.unloaded_by == "idle" and brain.active(self.cfg.home) == "advanced":
            # on-demand brain: the next request gets the fast one
            brain.write_state(self.cfg.home, active="fast", phase="ready",
                              detail="advanced brain unloaded after idle; fast brain next")
        return result

    def unload(self, why: str) -> dict[str, Any]:
        """Stop Maki's llama-server (exact pid + exe), confirm it exited, and measure the VRAM released."""
        from maki import model_server
        cmd = model_server.last_command(self.cfg)
        prof = model_server.last_profile(self.cfg)
        name = self.backend.name
        with contextlib.suppress(Exception):  # caching is best effort; the stop below must always run
            model_server.save_slot(self.cfg, self.backend, prof or "standard")  # next start skips the cold prefill
        before = self._sample_vram()
        t0 = time.monotonic()
        stopped = model_server.stop(self.cfg)
        ms = round((time.monotonic() - t0) * 1000)
        exited = not self.model_loaded()
        time.sleep(1.0)  # let the driver return the allocation before measuring
        after = self._sample_vram()
        freed = before - after if before is not None and after is not None else None
        extra: dict[str, Any] = ({"model_cmd": cmd, "model_cmd_backend": name, "model_cmd_profile": prof}
                                 if cmd else {})
        # attribute the measurement only to the model that was actually serving: after a brain switch or an eval
        # override the selected brain can differ, and a 27B's 14.8 GB once got recorded as the 9B's need
        served = cmd[cmd.index("--alias") + 1] if cmd and "--alias" in cmd[:-1] else None
        if freed and freed > 1000 and served == self.backend.served_model:
            from maki import brain
            extra["model_vram_mb"] = freed
            by = _read_state(self.cfg.home).get("model_vram_mb_by_backend")
            by = {k: v for k, v in (by if isinstance(by, dict) else {}).items()  # drop old keys of this backend
                  if "#" in k and not k.startswith(f"{name}#")}
            key = brain.need_key(self.backend, prof or "standard")
            extra["model_vram_mb_by_backend"] = {**by, key: brain.full_gpu_need(self.backend, cmd, freed)}
        save(self.cfg.home, self.st, extra)
        ev = {"event": "unload", "why": why, "stopped": stopped, "exited": exited, "ms": ms,
              "vram_before_mb": before, "vram_after_mb": after, "vram_freed_mb": freed}
        self.events.append(ev)
        return ev

    def reload(self, why: str, cpu_ffn_blocks: int | None = None) -> dict[str, Any]:
        """Restart the active brain with the exact command line that was stopped (same model/flags), or with its
        configured command when the stopped one belonged to the other brain or profile, or keeps a different
        number of FFN blocks on the CPU than fits now; verify health."""
        from maki import brain, hermes_bridge, model_server
        from maki.inference import cpu_ffn_blocks as blocks_in
        prof = brain.profile(self.cfg.home)
        if cpu_ffn_blocks is None:
            k, _ = self.plan()
            cpu_ffn_blocks = self.backend.max_cpu_ffn_blocks if k is None else k
        state = _read_state(self.cfg.home)
        cmd = state.get("model_cmd") if state.get("model_cmd_backend") == self.backend.name else None
        if isinstance(cmd, list) and (state.get("model_cmd_profile") != prof
                                      or blocks_in([str(c) for c in cmd]) != cpu_ffn_blocks):
            cmd = None  # voice started/ended or the free VRAM changed meanwhile: use the configured command
        t0 = time.monotonic()
        try:
            if isinstance(cmd, list) and cmd:
                s = model_server.launch(self.cfg, self.backend, [str(c) for c in cmd], profile=prof)
            else:
                s = model_server.start(self.cfg, self.backend, profile=prof, cpu_ffn_blocks=cpu_ffn_blocks)
            ev = {"event": "reload", "why": why, "healthy": s.healthy, "pid": s.pid, "model": self.backend.served_model,
                  "ms": round((time.monotonic() - t0) * 1000)}
            if s.healthy:
                hermes_bridge.write_config(self.cfg, self.backend)  # Hermes names the model that is now loaded
        except Exception as e:  # noqa: BLE001 — reported truthfully; Maki is not ready
            ev = {"event": "reload", "why": why, "healthy": False, "error": f"{type(e).__name__}: {e}"}
        self.events.append(ev)
        return ev

    def ensure_model(self) -> tuple[bool, str]:
        """Before a turn: (ready, spoken message). Reloads on demand when the mode and resources allow it."""
        from maki import brain
        if brain.read_state(self.cfg.home)["phase"] == "ready" and self.model_loaded():
            return True, ""  # the common case: no lock, no contention with the governor's sampling
        try:
            with brain._exclusive(self.cfg.home):  # a switch or another reload owns the model right now
                return self._ensure_model()
        except brain.Busy:
            return False, "I'm switching brains right now. Ask again in a few seconds."

    def _ensure_model(self) -> tuple[bool, str]:
        from maki import brain, model_server
        phase = brain.read_state(self.cfg.home)["phase"]
        if phase in ("unloading", "loading", "restoring"):
            return False, "I'm switching brains right now. Ask again in a few seconds."
        if self.model_loaded():
            if phase != "degraded":
                return True, ""
            b = self.backend
            if brain._served_identity(b, self.cfg) == b.served_model:  # e.g. left by an interrupted switch: verify it
                brain.write_state(self.cfg.home, phase="ready", detail="verified the running model")
                return True, ""
            model_server.stop(self.cfg)  # not the brain the user selected: replace it, never use it unannounced
        self.st.mode = load_mode(self.cfg.home)
        if self.st.mode == "idle":
            set_mode(self.cfg.home, "auto")  # a request ends idle mode
            self.st.mode = "auto"
        if self.st.mode == "gaming" or (self.st.gaming and self.g.gaming_policy != "keep"):
            return False, ("My full AI is paused while you're gaming, to keep your GPU free. I'll be back after "
                           "your game, or you can switch me to work mode.")
        k, need = self.plan()
        used = self._sample_vram()
        if k is None and self.total and used is not None:
            return False, (f"There isn't enough free graphics memory to load my AI right now, about "
                           f"{(self.total - used) / 1024:.0f} of the {need / 1024:.0f} gigabytes I need. "
                           "Close something heavy and ask again.")
        ev = self.reload("request needs the model", cpu_ffn_blocks=k)
        if not ev.get("healthy"):
            return False, "I couldn't restart my AI model. The details are in Maki's log."
        if phase == "degraded":
            b = self.backend
            if brain._served_identity(b, self.cfg) != b.served_model:
                return False, "I couldn't restart my AI model. The details are in Maki's log."
            brain.write_state(self.cfg.home, phase="ready", detail="recovered by a reload")
        self.st.unloaded_by, self.st.last_change = None, time.monotonic()
        save(self.cfg.home, self.st)
        return True, ""
