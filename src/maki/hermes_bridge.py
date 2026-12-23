"""Isolated Hermes integration: dedicated HERMES_HOME, Maki-only tool allowlist on every platform."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

from maki.barrier import ensure_epoch, epoch_path
from maki.config import MakiConfig
from maki.inference import Backend

MCP_SERVER_NAME = "maki"

# Every platform Hermes knows (vendor/hermes-agent/hermes_cli/platforms.py) gets an explicit allowlist,
# so no platform falls back to its default toolset (which includes terminal/file/computer-use tools).
HERMES_PLATFORMS = (
    "cli", "telegram", "discord", "slack", "whatsapp", "whatsapp_cloud", "signal", "bluebubbles", "email",
    "mattermost", "matrix", "dingtalk", "feishu", "wecom", "wecom_callback", "weixin", "qqbot", "webhook",
    "api_server", "cron",
)
# Platforms Maki actually uses. All others get an explicit EMPTY list (zero tools, no MCP merge).
MAKI_PLATFORMS = ("cli",)
# Hermes built-ins Maki enables on its platforms: none, so every tool the model sees is a Maki tool.
MAX_TURNS = 30  # model calls per user turn: a looping model stops instead of running to the 10-min timeout
MAKI_BUILTINS: tuple[str, ...] = ()  # `memory` returns together with its approval flow
# Per-turn ceilings (patches 0006, 0012), checked BEFORE each call. A turn that needs more stops and reports; the
# user can ask it to continue.
LOOP_CAPS = {"max_memory_calls": 4, "max_tool_calls": 32, "max_navigations": 8}
POLICY_FILE = "maki-policy.json"  # patch 0011 reads <HERMES_HOME>/maki-policy.json


def tool_policy() -> dict[str, Any]:
    return {"allow": [*MAKI_BUILTINS, f"mcp__{MCP_SERVER_NAME}__*"], "loop_caps": LOOP_CAPS}


def write_policy(cfg: MakiConfig) -> Path:
    """Patch 0011: the authoritative allowlist and ceilings, beside config.yaml but never derived from it. Any
    gateway on this home obeys it, however it was started; a corrupt file denies every tool."""
    from maki.barrier import write_text_atomic
    cfg.home.mkdir(parents=True, exist_ok=True)
    path = cfg.home / POLICY_FILE
    text = json.dumps(tool_policy(), indent=2)
    if not path.exists() or path.read_text(encoding="utf-8", errors="replace") != text:
        write_text_atomic(path, text)
    return path


def hermes_env(cfg: MakiConfig) -> dict[str, str]:
    env = dict(os.environ)
    env["HERMES_HOME"] = str(cfg.home)
    env["MAKI_ROOT"] = str(cfg.root)
    env["MAKI_HOME"] = str(cfg.home)
    # local model traffic never goes through a proxy (httpx honours NO_PROXY; security review 5 Dec)
    env["NO_PROXY"] = env["no_proxy"] = ",".join(filter(None, ("127.0.0.1,localhost,::1", env.get("NO_PROXY"))))
    env.pop("NVIDIA_API_KEY", None)  # the key lives only in the gateway process (read from .env.local)
    env.pop("HERMES_ENABLE_PROJECT_PLUGINS", None)  # never load plugins from the workspace
    env["MAKI_SKIP_CONTEXT_FILES"] = "1"  # patch 0003: no AGENTS.md/CLAUDE.md from the workspace or tool paths
    env["MAKI_MEMORY_EXPLICIT_ONLY"] = "1"  # patch 0006: memory only on explicit request
    # patch 0011: only the policy file's tools are advertised or dispatched, whatever config.yaml says (a missing,
    # empty or corrupt config.yaml re-enables Hermes' default terminal/file/code toolsets without it; measured).
    # The variable marks a Maki process: with it set and the file gone, every tool is denied.
    write_policy(cfg)
    env["MAKI_TOOL_ALLOWLIST"] = ",".join(tool_policy()["allow"])
    env["MAKI_EPOCH_FILE"] = str(epoch_path(cfg.interrupt_barrier))  # patch 0005: turn epoch rides on tool calls
    ensure_epoch(cfg.interrupt_barrier)  # missing -> a fresh random token, equal to no earlier turn
    # keep model caches (faster-whisper / HF hub) under Maki's home, not in %USERPROFILE%
    env["HF_HOME"] = str(cfg.model_cache / "huggingface")
    env["HF_HUB_DISABLE_XET"] = "1"  # the Xet transfer stalled at 0 bytes here; plain HTTPS took 27 s for 1.6 GB
    # Hermes writes TTS/STT audio under tempfile.gettempdir(); keep it inside Maki's home.
    tmp = cfg.home / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    env["TEMP"] = env["TMP"] = str(tmp)
    # Process-local PATH additions (never the system PATH): see runtime_path_dirs().
    extra = [str(d) for d in runtime_path_dirs(cfg) if str(d) not in env.get("PATH", "").split(os.pathsep)]
    if extra:
        env["PATH"] = os.pathsep.join([*extra, env.get("PATH", "")])
    return env


def runtime_path_dirs(cfg: MakiConfig) -> list[Path]:
    """Project-local binaries Hermes' voice stack finds through PATH.

    - nvidia-cublas-cu12 wheel: CTranslate2 (faster-whisper) bundles cuDNN but loads cuBLAS 12 lazily.
    - .runtime/ffmpeg (tools/fetch_artifacts.sh): ffplay, Hermes' Windows player for Edge TTS MP3 replies.
    """
    import sysconfig
    site = Path(sysconfig.get_paths()["purelib"])
    return [d for d in (site / "nvidia" / "cublas" / "bin", cfg.root / ".runtime" / "ffmpeg" / "bin") if d.is_dir()]


def tools_server_command(cfg: MakiConfig) -> list[str]:
    exe = Path(sys.executable).with_name("maki-tools-server.exe")
    if exe.is_file():
        return [str(exe)]
    return [sys.executable, "-I", "-m", "maki.tools.server"]  # -I: never import from the cwd (workspace)


def builtin_toolset_names() -> list[str]:
    """Every built-in Hermes toolset at the pinned commit. All are disabled: Maki tools arrive via MCP only."""
    from toolsets import TOOLSETS

    return sorted(k for k in TOOLSETS if not k.startswith("mcp-") and k != MCP_SERVER_NAME)


def render_config(cfg: MakiConfig, backend: Backend, disabled_toolsets: list[str] | None = None) -> dict[str, Any]:
    server_cmd = tools_server_command(cfg)
    return {
        "model": {
            "default": backend.served_model,
            "provider": "custom",
            "base_url": backend.base_url,
            "api_key": "local-no-key",
            # Hermes attaches tool-result images (observe_screen) only for a model declared vision-capable
            # (agent/image_routing.py); otherwise the model gets a bare file path and guesses. Live e2e regression.
            "supports_vision": bool(getattr(backend, "mmproj_file", None)),
        },
        # Defense in depth: a platform allowlist can still re-add platform-native toolsets (observed:
        # feishu_doc/feishu_drive via tools_config._recover_platform_native_toolsets). agent.disabled_toolsets
        # is subtracted last by the CLI (cli_init_mixin.py:322) and the gateway (gateway/run_turn.py:429).
        # Hermes' own no-progress guard (read from the TOP level: agent_init.py:1147), with a HARD stop (off by
        # default for interactive platforms): a repeated failing call / no-progress loop ends the turn.
        "tool_loop_guardrails": {"hard_stop_enabled": True, "exact_failure_block_after": 3,
                                 "same_tool_failure_halt_after": 6, "no_progress_block_after": 4,
                                 "loop_caps": dict(LOOP_CAPS)},
        "agent": {"max_turns": MAX_TURNS,
                  "disabled_toolsets": [t for t in (builtin_toolset_names() if disabled_toolsets is None
                                                    else disabled_toolsets) if t not in MAKI_BUILTINS]},
        "platform_toolsets": {p: ([MCP_SERVER_NAME, *MAKI_BUILTINS] if p in MAKI_PLATFORMS else [])
                              for p in HERMES_PLATFORMS},
        # Persistent memory is off in this milestone; the safe values are pinned so it can never start unapproved.
        "memory": {"memory_enabled": False, "user_profile_enabled": False, "write_approval": True,
                   "provider": "", "nudge_interval": 0},
        # Maki exposes a handful of typed tools; offer them directly rather than through Hermes' Tool Search
        # bridge (tool_search/tool_describe/tool_call), which adds an indirection small local models handle poorly.
        "tools": {"tool_search": {"enabled": "off"}},
        # The skills toolset is disabled, but pin the safe values so re-enabling it can never start from Hermes'
        # defaults (guard off, writes unstaged, curator on): every agent-created skill is scanned (scanner errors
        # block) and staged for the user's `/skills approve`; no inline shell at skill load; no idle curator.
        "skills": {"guard_agent_created": True, "write_approval": True, "inline_shell": False,
                   "creation_nudge_interval": 0},
        "curator": {"enabled": False},
        # Hermes' auto-title is a second prompt on the one local slot after a session's first turn: it evicted the
        # conversation's KV (live 8 Dec: the next turn re-prefilled 26K tokens on the 27B, 17.8 s). Titles stay on: the
        # instant title is derived from the user's message with no model call (title_generator.apply_instant_title);
        # only the model "upgrade" call, the one that shared the slot, is off.
        "auxiliary": {"title_generation": {"enabled": True, "model_upgrade_enabled": False}},
        # Hermes runs chat turns in a local gateway daemon it auto-starts (hermes_cli/oneshot.py:3). It is not an
        # installed service; it exits after this many idle seconds. `maki stop` ends it immediately.
        "gateway": {"unmanaged_idle_exit_seconds": 300},
        **render_voice(cfg, backend),
        "mcp_servers": {
            MCP_SERVER_NAME: {
                "command": server_cmd[0],
                "args": server_cmd[1:],
                "env": {"MAKI_ROOT": str(cfg.root), "MAKI_HOME": str(cfg.home), "MAKI_REQUIRE_TURN_EPOCH": "1",
                        **({"MAKI_CONFIG": os.environ["MAKI_CONFIG"]} if os.environ.get("MAKI_CONFIG") else {})},
            }
        },
    }


def render_voice(cfg: MakiConfig, backend: Backend | None = None) -> dict[str, Any]:
    """Hermes' own voice stack (gateway-owned mic, local faster-whisper, streaming TTS, sherpa wake word)."""
    v = cfg.voice
    return {
        "stt": {
            "enabled": True,
            "provider": "local",  # never a cloud STT: speech stays on this PC
            "echo_transcripts": False,
            "language": v.stt_language,
            "local": {"model": v.stt_model, "device": "cpu" if getattr(backend, "stt_on_cpu", False) else v.stt_device,
                      "compute_type": "int8" if getattr(backend, "stt_on_cpu", False) else v.stt_compute,
                      "language": v.stt_language, "vad": True,
                      "unload_after_idle_seconds": v.stt_unload_idle_s},
        },
        "tts": {
            "provider": "edge" if v.tts == "edge" else "piper",  # Kokoro is Maki's own streamer (maki.tts_kokoro)
            "edge": {"voice": v.edge_voice},
            "piper": {"voice": v.piper_voice, "voices_dir": str(cfg.model_cache / "piper-voices")},
        },
        "voice": {
            "voice_chat_mode": "chained",  # never gpt-live (billable)
            "silence_duration": v.silence_s,
            "barge_in": v.barge_in,
            "auto_tts": False,  # spoken replies only for voice turns (session voice mode), not typed ones
            "auto_tts_mode": "voice_only",
            "client_direct": False,  # no provider config/keys handed to remote clients
        },
        "wake_word": {
            "enabled": True,  # arming still needs an explicit wake.start from a Maki front end
            "surface": "auto",
            "capture": v.wake_capture,
            "provider": "sherpa",
            "phrase": v.wake_phrase,
            "sensitivity": v.wake_sensitivity,
            "start_new_session": False,  # a wake continues the current conversation
            "profile_routing": False,
            "sherpa": {"model_dir": str(cfg.model_cache / "wakewords" /
                                        "sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01")},
        },
    }


def role_effort(backend: Backend, role: str) -> str:
    """Reasoning effort for `role` on `backend` ("" = the server's default, nothing sent)."""
    e: list[str] = list(backend.caps.efforts)
    return "" if not e else e[-1] if role == "advanced" else e[0]


def write_config(cfg: MakiConfig, backend: Backend, role: str | None = None) -> Path:
    """`role`: the brain role this config serves (None = the active one in brain state); it sets the effort."""
    cfg.home.mkdir(parents=True, exist_ok=True)
    path = cfg.home / "config.yaml"
    # JSON is valid YAML; avoids adding a YAML writer beside Hermes' own ruamel.yaml.
    # atomic: Hermes re-reads it at each turn start, and an empty file would make it fall back to its defaults
    from maki.barrier import write_text_atomic
    conf = render_config(cfg, backend)
    # Hermes sends agent.reasoning_effort as the request's `reasoning_effort` (verified against a recording server,
    # 9 Dec)
    if backend.caps.efforts:
        if role is None:
            from maki import brain
            role = brain.active(cfg.home)
        conf["agent"]["reasoning_effort"] = role_effort(backend, role)  # re-read by Hermes at each turn
    write_text_atomic(path, json.dumps(conf, indent=2))
    write_policy(cfg)
    # Maki's persona replaces Hermes' default identity (Hermes reads SOUL.md from HERMES_HOME).
    write_text_atomic(cfg.home / "SOUL.md", Path(__file__).with_name("persona.md").read_text(encoding="utf-8"))
    return path


def effective_toolsets(platform: str) -> set[str]:
    """Toolsets Hermes' own resolver enables for `platform` (hermes_cli/tools_config.py:_get_platform_tools).

    Must run with HERMES_HOME already set (Hermes reads it at import).
    """
    from hermes_cli.config import load_config_readonly
    from hermes_cli.tools_config import _get_platform_tools  # pinned-commit private API; covered by tests

    return set(_get_platform_tools(load_config_readonly(), platform))


def effective_tools(platform: str) -> list[str]:
    """Final built-in tool names Hermes would send the model for `platform` (enabled minus disabled)."""
    from hermes_cli.config import load_config_readonly
    from model_tools import get_tool_definitions

    conf = load_config_readonly()
    disabled = list((conf.get("agent") or {}).get("disabled_toolsets") or [])
    defs = get_tool_definitions(enabled_toolsets=sorted(effective_toolsets(platform)),
                                disabled_toolsets=disabled, quiet_mode=True)
    return sorted(d["function"]["name"] for d in defs)
