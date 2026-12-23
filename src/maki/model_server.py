"""Lifecycle of the Maki-owned local llama-server: start, health, stop, status.

Ownership is tracked by a PID file plus the exact executable path, so `stop` can never kill an unrelated
process that happens to reuse the PID. Binds to 127.0.0.1 only. Never starts automatically.
"""

from __future__ import annotations

import contextlib
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psutil

from maki.config import MakiConfig
from maki.inference import Backend


@dataclass
class ServerStatus:
    running: bool
    pid: int | None = None
    healthy: bool = False
    rss_mb: int | None = None
    detail: str = ""


def _pid_file(cfg: MakiConfig) -> Path:
    return cfg.home / "run" / "llama-server.json"


def _exe(cfg: MakiConfig) -> Path:
    return cfg.root / ".runtime" / "llama.cpp" / "llama-server.exe"


def _allowed(cfg: MakiConfig) -> set[Path]:
    """The only executables Maki starts or stops: its own llama-server and its own Basalt."""
    from maki.inference import ENGINES, engine_exe
    return {engine_exe(cfg, e).resolve() for e in ENGINES}


def _owned_process(cfg: MakiConfig) -> psutil.Process | None:
    """The running llama-server we started, verified by PID *and* executable path."""
    pf = _pid_file(cfg)
    if not pf.is_file():
        return None
    try:
        pid = int(json.loads(pf.read_text(encoding="utf-8"))["pid"])
        p = psutil.Process(pid)
        exe = Path(p.exe()).resolve()
    except (psutil.Error, OSError, ValueError, KeyError):
        return None
    return p if exe in _allowed(cfg) else None  # PID reused by something else: never touch it


# loopback only: an opener without proxies (urlopen would send prompts and screenshots to an HTTP_PROXY or a
# registry proxy, since 127.0.0.1 is not exempt under "<local>"; security review 5 Dec)
LOCAL = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def health(base_url: str, timeout: float = 2.0) -> bool:
    root = base_url.rsplit("/v1", 1)[0]
    try:
        with LOCAL.open(root + "/health", timeout=timeout) as r:
            body = json.load(r)
    except (urllib.error.URLError, OSError, ValueError):
        return False
    # Basalt answers "ok" from the moment its HTTP front is up, with "loaded": false until the weights are in (10 Dec:
    # a switch saw "ready in 1.1s" and then failed the identity check); llama-server has no "loaded" field
    return body.get("status") == "ok" and body.get("loaded", True) is not False


def listener_is_ours(cfg: MakiConfig, backend: Backend) -> bool:
    """The process listening on the backend's loopback port is our server or one of its children, so a program that
    took the port first is never mistaken for Maki's model (security review 9 Dec)."""
    p = _owned_process(cfg)
    if p is None:
        return False
    port = int(backend.base_url.rsplit(":", 1)[1].split("/")[0])
    try:
        ours = {p.pid} | {c.pid for c in p.children(recursive=True)}
        return any(c.status == psutil.CONN_LISTEN and c.laddr and c.laddr.port == port and c.pid in ours
                   for c in psutil.net_connections("tcp"))
    except (psutil.Error, OSError):
        return False


def status(cfg: MakiConfig, backend: Backend) -> ServerStatus:
    p = _owned_process(cfg)
    if p is None:
        return ServerStatus(False, detail="not running")
    try:
        rss = round(p.memory_info().rss / 2**20)
    except psutil.Error:
        rss = None
    return ServerStatus(True, p.pid, health(backend.base_url), rss)


def start(cfg: MakiConfig, backend: Backend, *, vision: bool = True, reasoning: str | None = None,
          reasoning_budget: int | None = None, timeout: float = 180.0, profile: str | None = None,
          cpu_ffn_blocks: int | None = None) -> ServerStatus:
    existing = status(cfg, backend)
    if existing.running:
        return existing  # never start a second copy
    if profile is None:  # voice while a `maki voice` session holds its lock, else standard
        from maki import brain
        profile = brain.profile(cfg.home)
    skip = {backend.mmproj_file if not vision else None, backend.draft_file if profile != "standard" else None}
    missing = [k for k, ok in backend.files_present(cfg).items() if not ok and k not in skip]
    if missing:
        raise FileNotFoundError(f"missing artifacts: {missing}; run tools/fetch_artifacts.sh")
    if reasoning is None:  # the backend's own mode (inference.Backend.reasoning)
        reasoning, reasoning_budget = backend.reasoning, backend.reasoning_budget
    cmd = backend.server_command(cfg, vision=vision, reasoning=reasoning,
                                 reasoning_budget=-1 if reasoning_budget is None else reasoning_budget,
                                 profile=profile, cpu_ffn_blocks=cpu_ffn_blocks)
    return launch(cfg, backend, cmd, timeout=timeout, profile=profile)


def last_command(cfg: MakiConfig) -> list[str] | None:
    """The command line of the server Maki last started (to restart it with the same configuration)."""
    try:
        cmd = json.loads(_pid_file(cfg).read_text(encoding="utf-8"))["cmd"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return [str(c) for c in cmd] if isinstance(cmd, list) and cmd else None


def last_profile(cfg: MakiConfig) -> str | None:
    """The profile (standard/voice) the server Maki last started was launched in (None: unknown)."""
    try:
        prof = json.loads(_pid_file(cfg).read_text(encoding="utf-8")).get("profile")
    except (OSError, ValueError, AttributeError):
        return None
    return prof if prof in ("standard", "voice") else None


def launch(cfg: MakiConfig, backend: Backend, cmd: list[str], *, timeout: float = 180.0,
           profile: str = "standard") -> ServerStatus:
    """Start llama-server with an exact command line (must be Maki's own llama-server.exe)."""
    if not cmd or Path(cmd[0]).resolve() not in _allowed(cfg):
        raise ValueError("refusing to launch anything but Maki's own llama-server.exe")
    with _launch_lock(cfg):  # status check .. pid file: two launchers never both start a server
        existing = status(cfg, backend)
        if existing.running:
            return existing  # never start a second copy
        proc, log_dir = _spawn(cfg, cmd, profile)
    s = _wait_ready(cfg, backend, proc, log_dir, timeout)
    if restore_slot(cfg, backend, profile):
        s.detail += "; prompt state restored"
    elif proc.poll() is not None or not health(backend.base_url, timeout=2.0):
        stop(cfg)  # a failed restore took the server down: report it, never "ready"
        raise RuntimeError(f"llama-server died after a prompt-state restore; see {log_dir / 'llama-server.log'}")
    return s


@contextlib.contextmanager
def _launch_lock(cfg: MakiConfig) -> Iterator[None]:
    """OS byte-range lock (released by Windows if the holder dies); waits up to ~10 s for another launcher."""
    lock = cfg.home / "run" / "launch.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "a+b") as fh:
        fh.seek(0)
        if sys.platform == "win32":
            import msvcrt
            msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)  # retries for 10 s, then OSError
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield


def _spawn(cfg: MakiConfig, cmd: list[str], profile: str = "standard") -> tuple[subprocess.Popen[bytes], Path]:
    log_dir = cfg.home / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    (cfg.home / "run" / "slots").mkdir(parents=True, exist_ok=True)  # --slot-save-path
    log = (log_dir / "llama-server.log").open("ab")
    flags = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0
    exe = Path(cmd[0])
    proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,  # noqa: S603
                            cwd=str(exe.parent), creationflags=flags)
    _pid_file(cfg).parent.mkdir(parents=True, exist_ok=True)
    from maki.barrier import write_text_atomic
    try:
        write_text_atomic(_pid_file(cfg), json.dumps({"pid": proc.pid, "cmd": cmd, "profile": profile,
                                                           "started": time.time()}))
    except BaseException:
        proc.kill()  # a server Maki can't track must not keep running
        raise
    return proc, log_dir


def _wait_ready(cfg: MakiConfig, backend: Backend, proc: subprocess.Popen[bytes], log_dir: Path,
                timeout: float) -> ServerStatus:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if proc.poll() is not None:
            raise RuntimeError(f"llama-server exited with {proc.returncode}; see {log_dir / 'llama-server.log'}")
        if health(backend.base_url, timeout=1.0):
            s = status(cfg, backend)
            s.detail = f"ready in {time.monotonic() - t0:.1f}s"
            return s
        time.sleep(0.5)
    stop(cfg)
    raise TimeoutError(f"llama-server not healthy after {timeout}s; see {log_dir / 'llama-server.log'}")


def stop(cfg: MakiConfig, grace: float = 10.0) -> bool:
    p = _owned_process(cfg)
    stopped = False
    if p is not None:
        try:  # Basalt runs a Python server and its engine as children: they hold the port, VRAM and RAM
            kids = p.children(recursive=True)
        except psutil.Error:
            kids = []
        p.terminate()
        try:
            p.wait(grace)
        except psutil.TimeoutExpired:
            p.kill()
            p.wait(5)
        for k in kids:
            with contextlib.suppress(psutil.Error):
                k.kill()
        psutil.wait_procs(kids, timeout=10)
        stopped = True
    _pid_file(cfg).unlink(missing_ok=True)
    return stopped


def _slot_file(backend: Backend, profile: str) -> str:
    from maki import brain
    return brain.need_key(backend, profile).replace("#", "-") + ".bin"  # same flags = same KV layout


def _slot_post(cfg: MakiConfig, backend: Backend, action: str, profile: str, timeout: float) -> bool:
    root = backend.base_url.rsplit("/v1", 1)[0]
    body = json.dumps({"filename": _slot_file(backend, profile)}).encode()
    req = urllib.request.Request(f"{root}/slots/0?action={action}", body,  # noqa: S310 — loopback URL from config
                                 {"Content-Type": "application/json"})
    try:
        with LOCAL.open(req, timeout=timeout) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001 — never let prompt-state caching block a stop or a start
        return False


def save_slot(cfg: MakiConfig, backend: Backend, profile: str) -> bool:
    """Before a stop: write the slot's KV/recurrent state to <home>/run/slots (private, like Hermes' sessions) so the
    next start of the same model and flags skips the cold prefill. Only if the served weights are this backend's."""
    try:
        path = str(props(backend).get("model_path") or "").replace("\\", "/")
    except Exception:  # noqa: BLE001 — a stop must never fail on this
        return False
    return path.endswith(backend.model_file.replace("\\", "/")) and _slot_post(cfg, backend, "save", profile, 60)


def restore_slot(cfg: MakiConfig, backend: Backend, profile: str) -> bool:
    """After a start: load the saved state if any. A prompt that diverges from it is simply prefilled again."""
    f = cfg.home / "run" / "slots" / _slot_file(backend, profile)
    if not f.is_file():
        return False
    if _slot_post(cfg, backend, "restore", profile, 60):
        return True
    f.unlink(missing_ok=True)  # truncated or incompatible: never try it again
    return False


def clear_slots(home: Path) -> int:
    """Delete saved prompt states (they hold conversation tokens): on forget and after eval runs."""
    n = 0
    for f in (home / "run" / "slots").glob("*.bin"):
        with contextlib.suppress(OSError):
            f.unlink()
            n += 1
    return n


def props(backend: Backend) -> dict[str, Any]:
    root = backend.base_url.rsplit("/v1", 1)[0]
    with LOCAL.open(root + "/props", timeout=5) as r:
        return json.load(r)
