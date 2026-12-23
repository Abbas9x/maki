"""`maki` entry point.

maki setup            write the isolated Hermes config under <root>/.maki-home (HERMES_HOME)
maki doctor           verify isolation, the per-platform tool allowlist, the tools server, and the model backend
maki model start|stop start or stop the local model server
maki talk             persistent text conversation (recommended)
maki chat [args...]   start Hermes' interactive chat with Maki's config (extra args go to `hermes chat`)
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from typing import Any

from maki import hermes_bridge
from maki.barrier import bump_epoch
from maki.config import load_config
from maki.inference import get_backend


def _hermes_exe() -> str:
    from pathlib import Path

    exe = Path(sys.executable).with_name("hermes.exe")
    return str(exe) if exe.is_file() else "hermes"


def cmd_setup(_: argparse.Namespace) -> int:
    cfg = load_config()
    path = hermes_bridge.write_config(cfg, get_backend(cfg.backend))
    cfg.workspace.mkdir(parents=True, exist_ok=True)
    print(f"wrote {path}")
    print(f"HERMES_HOME={cfg.home}")
    return 0


def _toolsets_report() -> dict[str, dict[str, list[str]]]:
    """Run Hermes' resolver in a child with HERMES_HOME set (Hermes reads it at import)."""
    cfg = load_config()
    code = (
        "import json;from maki import hermes_bridge as h;"
        "print(json.dumps({p: {'toolsets': sorted(h.effective_toolsets(p)), 'tools': h.effective_tools(p)} "
        "for p in h.HERMES_PLATFORMS}))"
    )
    r = subprocess.run([sys.executable, "-c", code], env=hermes_bridge.hermes_env(cfg),  # noqa: S603 — own interpreter, fixed code
                       capture_output=True, text=True, timeout=120, check=False)
    if r.returncode != 0:
        raise RuntimeError(f"toolset resolution failed: {r.stderr.strip()[-800:]}")
    return json.loads(r.stdout.strip().splitlines()[-1])


def _model_probe(base_url: str) -> dict[str, Any]:
    from maki.model_server import LOCAL
    try:
        with LOCAL.open(base_url.rstrip("/") + "/models", timeout=3) as resp:
            return {"reachable": True, "models": [m.get("id") for m in json.load(resp).get("data", [])]}
    except (urllib.error.URLError, OSError, ValueError) as e:
        return {"reachable": False, "error": str(e)}


def cmd_doctor(_: argparse.Namespace) -> int:
    cfg = load_config()
    backend = get_backend(cfg.backend)
    ok = True
    print(f"HERMES_HOME        {cfg.home}  (exists: {cfg.home.is_dir()})")
    print(f"effectful tools    {'ENABLED' if cfg.effectful_enabled else 'disabled (security gate not cleared)'}")
    try:
        report = _toolsets_report()
        # This probe has no MCP connection, so every platform must expose ZERO built-in Hermes tools, except the
        # approval-gated MAKI_BUILTINS on MAKI_PLATFORMS. Maki's tools arrive only through the maki MCP server.
        bad = {p: extra for p, r in report.items() if (extra := [t for t in r["tools"] if p not in
               hermes_bridge.MAKI_PLATFORMS or t not in hermes_bridge.MAKI_BUILTINS])}
        mcp_leak = {p: r["toolsets"] for p, r in report.items()
                    if p not in hermes_bridge.MAKI_PLATFORMS and hermes_bridge.MCP_SERVER_NAME in r["toolsets"]}
        bad |= mcp_leak
        print(f"tool allowlist     cli toolsets={report['cli']['toolsets']}; "
              f"built-in tools exposed on any platform: {sorted(bad) or 'none'}")
        if bad:
            ok = False
            print(f"  VIOLATION: {bad}")
    except (RuntimeError, subprocess.SubprocessError, json.JSONDecodeError) as e:
        ok = False
        print(f"tool allowlist     ERROR {e}")
    src = "  (MAKI_BACKEND override, not config)" if os.environ.get("MAKI_BACKEND") else ""
    print(f"backend            {backend.name}{src}  files: {backend.files_present(cfg)}")
    probe = _model_probe(backend.base_url)
    print(f"model server       {backend.base_url}  {probe}")
    if not probe["reachable"]:
        print("  (no local model server running; chat needs one — see README.md)")
    return 0 if ok else 1


def cmd_chat(args: argparse.Namespace) -> int:
    cfg = load_config()
    if not (cfg.home / "config.yaml").is_file():
        cmd_setup(args)
    cmd = [_hermes_exe(), "chat", *args.rest]
    # cwd = workspace so Hermes doesn't load developer context files (AGENTS.md etc.) from the repo root.
    cfg.workspace.mkdir(parents=True, exist_ok=True)
    try:
        return subprocess.call(cmd, env=hermes_bridge.hermes_env(cfg), cwd=cfg.workspace)  # noqa: S603
    finally:  # a tools call still in flight from an interrupted/ended chat turn must not execute
        bump_epoch(cfg.interrupt_barrier)


def cmd_talk(args: argparse.Namespace) -> int:
    """Persistent conversation over Hermes' gateway (no per-message process start)."""
    import asyncio

    from maki import brain
    from maki.barrier import ClientBusyError, single_client
    from maki.session import repl

    cfg = load_config()
    try:
        with single_client(cfg.interrupt_barrier):
            _ensure_profile(cfg)  # back to the faster standard profile if the last session was a voice one
            asyncio.run(repl(cfg, args.resume))
    except (ClientBusyError, brain.Busy) as e:  # another client, voice session or model switch holds the lock
        print(e, file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        pass
    return 0


def _ensure_profile(cfg: Any) -> None:
    from maki import brain
    r = brain.ensure_profile(cfg)
    if r.get("changed"):
        print(f"restarted the {brain.active(cfg.home)} brain in its {r['profile']} profile in {r.get('switch_s')} s",
              file=sys.stderr)
    elif not r.get("ok"):
        print(f"could not change the model profile: {r.get('why')}", file=sys.stderr)


def cmd_stop(_: argparse.Namespace) -> int:
    """Stop Maki's Hermes gateway daemon now (it otherwise exits after the configured idle period)."""
    cfg = load_config()
    return subprocess.call([_hermes_exe(), "gateway", "stop"], env=hermes_bridge.hermes_env(cfg))  # noqa: S603


def cmd_model(args: argparse.Namespace) -> int:
    from maki import model_server

    cfg = load_config()
    backend = get_backend(cfg.backend)
    if args.action == "start":
        s = model_server.start(cfg, backend, vision=not args.no_vision, reasoning=args.reasoning,
                               reasoning_budget=args.reasoning_budget if args.reasoning else None)
        print(f"llama-server pid={s.pid} healthy={s.healthy} rss={s.rss_mb}MB {s.detail}")
        return 0 if s.healthy else 1
    if args.action == "stop":
        print("stopped" if model_server.stop(cfg) else "not running")
        from maki import brain  # no model is loaded: a delegated "advanced" left by a run (e2e harness) is stale
        brain.write_state(cfg.home, active="fast", target="fast", phase="ready", detail="", delegated=None)
        return 0
    s = model_server.status(cfg, backend)
    print(f"running={s.running} pid={s.pid} healthy={s.healthy} rss={s.rss_mb}MB {s.detail}")
    return 0


def cmd_governor(args: argparse.Namespace) -> int:
    """Resource governor: status, mode (persisted), one evaluation step, or a measured manual unload/reload."""
    from maki import governor as g

    cfg = load_config()
    if args.action == "mode":
        if not args.value:
            print(f"mode: {g.load_mode(cfg.home)} (choices: {', '.join(g.MODES)})")
            return 0
        g.set_mode(cfg.home, args.value)
        print(f"mode set to {g.normalize_mode(args.value)} (takes effect at the next sample)")
        return 0
    gov = g.Governor(cfg, cfg.governor.policy())
    if args.action == "status":
        obs = gov.observe()
        state = g._read_state(cfg.home)
        print(json.dumps({"mode": gov.st.mode, "model_loaded": gov.model_loaded(), "busy": gov.busy(),
                          "observed": obs, "policy": vars(cfg.governor),
                          "unloaded_by": state.get("unloaded_by"), "last_step": state.get("last")},
                         indent=1, default=str))
        return 0
    if args.action == "step":
        print(json.dumps(gov.step(), indent=1, default=str))
        return 0
    if args.action == "unload":
        if gov.busy():
            print("Maki is executing a task; not unloading")
            return 2
        gov.st.unloaded_by = "manual"
        print(json.dumps(gov.unload("manual"), indent=1))
        return 0
    ok, why = gov.ensure_model()  # reload (respects mode and free VRAM)
    print(json.dumps({"ready": ok, "message": why, "events": gov.events}, indent=1))
    return 0 if ok else 1


def cmd_brain(args: argparse.Namespace) -> int:
    """Which brain answers: fast (everyday, default) or advanced (slower, stronger on app tasks). One at a time."""
    from maki import brain

    cfg = load_config()
    if args.action == "status":
        st = brain.read_state(cfg.home)
        from maki import model_server
        from maki.inference import get_backend as gb
        b = gb(brain.backend_name(cfg, st["active"]))
        srv = model_server.status(cfg, b)
        loaded = brain._served_identity(b, cfg) if srv.running and srv.healthy else None
        # selected = what the next turn uses; loaded = what Maki's own server verifiably serves right now
        from maki import model_server as ms
        print(json.dumps({**st, "selected_model": b.served_model, "server_running": srv.running,
                          "profile_wanted": brain.profile(cfg.home),
                          "profile_running": ms.last_profile(cfg) if srv.running else None,
                          "healthy": srv.healthy, "loaded_model": loaded,
                          "ready": st["phase"] == "ready" and loaded == b.served_model,
                          "brains": {k: brain.backend_name(cfg, k) for k in brain.BRAINS}}, indent=1))
        return 0
    from maki.barrier import client_attached
    if client_attached(cfg.interrupt_barrier):  # its turn could be mid-generation: switch from inside it
        print("a Maki talk/voice session is open: type `/brain " + args.action + "` there (it switches between "
              "turns), or close it first", file=sys.stderr)
        return 1
    print(f"switching to the {args.action} brain...", file=sys.stderr)
    r = brain.switch(cfg, args.action)
    print(json.dumps(r, indent=1, default=str))
    return 0 if r.get("ok") else 1


def cmd_barrier(args: argparse.Namespace) -> int:
    """Trusted local recovery of the interrupt barrier (never an MCP tool: the model cannot reach it)."""
    import asyncio

    from maki.barrier import barrier_info, clear_barrier, read_epoch, tools_activity
    from maki.recovery import NO_GATEWAY, assess, audit, gateway_identity
    from maki.session import query_running

    cfg = load_config()
    b = cfg.interrupt_barrier
    cur = gateway_identity(cfg.home)

    async def running(sid: str | None) -> bool | None:
        return await query_running(cfg, sid) if cur else None  # only ask a gateway that is really up

    a = asyncio.run(assess(b, running, current=cur))
    info = barrier_info(b)
    try:
        epoch: object = read_epoch(b)
    except (OSError, ValueError) as e:
        epoch = f"unreadable ({e})"
    print(f"barrier: {'UP' if info is not None else 'down'} {json.dumps(info) if info else ''}".rstrip())
    gw = "not running" if cur is NO_GATEWAY else (cur or "unknown (state unreadable)")
    print(f"epoch: {epoch}; gateway now: {gw}; maki-tools: {tools_activity(b) or 'none'}")
    print(f"safe to lift: {a.safe} ({a.explain()})")
    if args.action == "status" or info is None:
        return 0
    if a.safe:
        clear_barrier(b)
        audit(b, "lifted", a, by="maki barrier clear")
        print("barrier lifted (epoch advanced: approvals from before cannot be used)")
        return 0
    if not args.force:
        print("NOT lifted: the interrupted turn may still be able to act. Wait for it to finish, or stop the gateway "
              "(`maki stop`) and run this again. Use --force only if you are sure nothing is still running.")
        return 2
    if not sys.stdin.isatty():
        print("--force needs an interactive terminal")
        return 2
    if input("Type LIFT to remove the barrier anyway: ").strip() != "LIFT":
        print("not lifted")
        return 2
    clear_barrier(b)
    audit(b, "forced", a, by="maki barrier clear --force")
    print("barrier lifted by force (recorded in run/barrier-audit.jsonl)")
    return 0


def main(argv: list[str] | None = None) -> int:
    os.environ.setdefault("PYTHONUTF8", "1")
    ap = argparse.ArgumentParser(prog="maki")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("setup").set_defaults(fn=cmd_setup)
    sub.add_parser("doctor").set_defaults(fn=cmd_doctor)
    sub.add_parser("stop").set_defaults(fn=cmd_stop)
    talk = sub.add_parser("talk", help="persistent text conversation")
    talk.add_argument("--resume", default=None, help="session id to continue")
    talk.set_defaults(fn=cmd_talk)
    model = sub.add_parser("model", help="start/stop/status of the local llama-server")
    model.add_argument("action", choices=["start", "stop", "status"])
    model.add_argument("--no-vision", action="store_true", help="start without the vision projector")
    model.add_argument("--reasoning", choices=["off", "on", "auto"], default=None,
                       help="Qwen thinking mode (default off: direct answers)")
    model.add_argument("--reasoning-budget", type=int, default=1024, help="max thinking tokens when --reasoning on")
    model.set_defaults(fn=cmd_model)
    gov = sub.add_parser("governor", help="resource governor: status | mode [auto|work|gaming|ml|idle] | step | "
                                           "unload | reload")
    gov.add_argument("action", choices=["status", "mode", "step", "unload", "reload"])
    gov.add_argument("value", nargs="?", default=None)
    gov.set_defaults(fn=cmd_governor)
    br = sub.add_parser("brain", help="fast (default) | advanced | status: which model answers (one loaded at a time)")
    br.add_argument("action", choices=["status", "fast", "advanced"])
    br.set_defaults(fn=cmd_brain)
    barrier = sub.add_parser("barrier", help="inspect / recover the interrupt barrier (local user only)")
    barrier.add_argument("action", choices=["status", "clear"])
    barrier.add_argument("--force", action="store_true", help="lift even when safety cannot be shown (asks)")
    barrier.set_defaults(fn=cmd_barrier)
    chat = sub.add_parser("chat")
    chat.add_argument("rest", nargs=argparse.REMAINDER)
    chat.set_defaults(fn=cmd_chat)
    args = ap.parse_args(argv)
    return int(args.fn(args))


if __name__ == "__main__":
    sys.exit(main())
