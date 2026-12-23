"""Maki paths and settings. Everything Maki/Hermes writes lives under the project root ."""

from __future__ import annotations

import os
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit
from typing import TYPE_CHECKING

from maki.authz import DEFAULT_AUTO_ALLOW_APPS

if TYPE_CHECKING:
    from maki.governor import GovernorConfig


@dataclass
class VoiceConfig:
    """Hermes voice settings Maki renders into config.yaml. tts "piper" (default) is fully local; "edge" is an
    ONLINE Microsoft service, opt-in, and even then used only for public, non-sensitive reply text
    (voice.tts_provider)."""

    # "kokoro" (default, local, natural: Kokoro-82M on the CPU, maki.tts_kokoro; Piper speaks while its weights are
    # not installed), "piper" (local), "edge" (online, opt-in; local voice for anything private)
    tts: str = "kokoro"
    edge_voice: str = "en-US-AriaNeural"
    piper_voice: str = "en_US-lessac-medium"
    kokoro_voice: str = "af_heart"
    kokoro_speed: float = 1.0
    # measured: large-v3-turbo on CUDA int8_float16 = ~180 ms warm, 1.3 GB VRAM. Hermes falls back to CPU int8
    # (~5.5 s) on CUDA failure.
    stt_model: str = "large-v3-turbo"
    stt_device: str = "cuda"  # "cuda" | "cpu" | "auto"
    stt_compute: str = "int8_float16"
    stt_language: str = ""  # "" = auto-detect (multilingual); "en" forces English
    stt_unload_idle_s: int = 300  # free the Whisper model after 5 min idle
    silence_s: float = 0.7  # trailing silence that ends an utterance
    barge_in: bool = True
    wake_phrase: str = "hey maki"
    wake_sensitivity: float = 0.3  # live mic: 3/3 at <=0.3 vs 2/3 at 0.4; synthetic false fires same as 0.4
    wake_capture: str = "auto"  # "local" mic in the gateway, "client" = a front end streams PCM via wake.feed
    # barge-in (talking over Maki) needs the mic to not hear Maki's own voice: "headset" = only when the default
    # playback device is headphones/headset (validated at start), "on" = user asserts it, "off" = never
    duplex: str = "headset"
    wake_chime_volume: float = 0.25  # short synthesized cue when the wake phrase is heard; 0 = off


@dataclass
class GovernorSettings:
    """[governor] in config/maki.toml. The mode itself is a runtime choice (`maki governor mode`), persisted in
    <home>/run/governor.json, not here."""

    enabled: bool = True
    interval_s: float = 10.0
    gaming_policy: str = "pressure"  # "pressure" | "unload" | "keep"
    reserve_vram_mb: int = 1500
    idle_unload_min: float = 30.0
    min_dwell_s: float = 120.0
    game_util_pct: float = 25.0
    game_processes: list[str] = field(default_factory=list)

    def policy(self) -> GovernorConfig:
        from maki.governor import GovernorConfig
        return GovernorConfig(interval_s=self.interval_s, gaming_policy=self.gaming_policy,
                              reserve_vram_mb=self.reserve_vram_mb, idle_unload_min=self.idle_unload_min,
                              min_dwell_s=self.min_dwell_s, game_util_pct=self.game_util_pct,
                              game_processes=[g.lower() for g in self.game_processes])


@dataclass
class BrowserSettings:
    """[browser] in config/maki.toml: Maki's isolated Edge (no user profile, cookies or logins)."""

    enabled: bool = True
    headless: bool = True  # no window: never steals focus (e.g. from a game)
    allow_domains: list[str] = field(default_factory=list)  # sites opened without asking (e.g. "wikipedia.org")
    # Exact origins exempt from the private-address rule (scheme://host:port). EVAL FIXTURES ONLY; empty for users.
    fixture_origins: list[str] = field(default_factory=list)
    # "list": page text + a separate element list; "tree": the accessibility tree with refs inline (Agent Browser /
    # Playwright MCP format); "auto" (default): tree on pages with many controls, where its
    # structure and -35% payload pay off (live 6 Dec, 2 passes: tree 9/12 in 327 s, list 8/12 in 435 s), list on
    # simple pages. Same refs and policy either way.
    snapshot: str = "auto"
    # MolmoWeb 2 visual hint tool (src/maki/vision_specialist.py): opt-in, proposal only. A config switch because
    # Hermes starts maki-tools with a fixed environment (the old MAKI_VISUAL_SPECIALIST env never reached it).
    visual_specialist: bool = False


@dataclass
class SeatSettings:
    """[seat] in config/maki.toml: Maki's hidden background desktop (maki.tools.seat). Off unless opted in.
    apps: name -> [absolute exe path, fixed args...]; the model can only start these, by name, with these args."""

    enabled: bool = False
    apps: dict[str, list[str]] = field(default_factory=dict)
    # prefer: launch_app starts a configured app on the background desktop, and ui_elements / act_on_element /
    # observe_screen / check_outcome work on its windows there (the same checks, approvals and receipts)
    prefer: bool = False


def project_root() -> Path:
    env = os.environ.get("MAKI_ROOT")
    if env:
        return Path(env)
    return Path(__file__).resolve().parents[2]  # src/maki/config.py -> project root


@dataclass
class MakiConfig:
    root: Path
    home: Path  # used as HERMES_HOME: Hermes config, memory, sessions, logs
    workspace: Path  # the only default write root
    read_roots: list[Path] = field(default_factory=list)
    effectful_enabled: bool = False
    backend: str = "llama-cpp-qwen3.5-9b"  # the ACTIVE brain's backend (see maki.brain); toml `backend` = fast
    fast_backend: str = "llama-cpp-qwen3.5-9b"
    advanced_backend: str = "llama-cpp-qwen3.8-27b"
    advanced_web_backend: str = ""  # optional: the advanced brain for escalations from browser-only work (routing)
    # model mode (maki.modes): "standard" = the toml backends above; "unbound" = `[modes] unbound` for both roles
    model_mode: str = "standard"
    unbound_backend: str = ""
    muse_backend: str = ""  # [modes] muse (21 Dec)
    standard_backends: tuple[str, str, str] = ("", "", "")  # (backend, advanced_backend, advanced_web_backend)
    # user-confirmation channel for actions of unknown effect: "dialog" (native Windows prompt) or "deny"
    confirmations: str = "deny"
    # run_in_workspace is NOT a sandbox (approved code runs with the user's rights). Off unless opted in.
    run_unsandboxed_code: bool = False
    ui_auto_allow_apps: list[str] = field(default_factory=lambda: list(DEFAULT_AUTO_ALLOW_APPS))  # package families
    launch_auto_allow: list[str] = field(default_factory=list)  # exact Start-menu AppIDs the user pre-approved
    # personal-agent mode: routine desktop actions (click, type, scroll, focus, open an app or a page) run without a
    # dialog; destructive / sending / buying / system / code-running ones still ask (docs/APPROVALS.md)
    personal_agent: bool = True
    voice: VoiceConfig = field(default_factory=VoiceConfig)
    governor: GovernorSettings = field(default_factory=GovernorSettings)
    browser: BrowserSettings = field(default_factory=BrowserSettings)
    seat: SeatSettings = field(default_factory=SeatSettings)

    @property
    def audit_log(self) -> Path:
        return self.home / "logs" / "maki-actions.jsonl"

    @property
    def model_cache(self) -> Path:
        """Downloaded model files (STT, wake word, Piper). MAKI_MODEL_CACHE lets an isolated home (the e2e harness)
        reuse the user's copies instead of downloading them again."""
        return Path(os.environ.get("MAKI_MODEL_CACHE") or self.home / "cache")

    @property
    def interrupt_barrier(self) -> Path:
        """Present while an interrupted voice turn is winding down: maki-tools denies effectful calls."""
        return self.home / "run" / "interrupt-barrier"


def load_config() -> MakiConfig:
    root = project_root()
    user = Path.home()
    cfg = MakiConfig(
        root=root,
        home=Path(os.environ.get("MAKI_HOME", root / ".maki-home")),
        workspace=root / "workspace",
        read_roots=[root / "workspace", root / "docs", user / "Documents", user / "Desktop", user / "Downloads"],
    )
    # MAKI_CONFIG: an alternative config (the e2e harness: evals/maki-eval.toml). The security gate stays the repo's.
    toml_path = Path(os.environ.get("MAKI_CONFIG") or root / "config" / "maki.toml")
    if toml_path.is_file():
        data = tomllib.loads(toml_path.read_text(encoding="utf-8"))
        if "workspace" in data:
            cfg.workspace = (root / str(data["workspace"])).resolve()
            cfg.read_roots = [cfg.workspace]
        if "read_roots" in data:
            cfg.read_roots = [Path(p) for p in data["read_roots"]]
        # effectful tools stay off unless explicitly enabled AND the security gate file exists
        gate = (root / "config" / "SECURITY_GATE_CLEARED").is_file()
        cfg.effectful_enabled = bool(data.get("effectful_enabled", False)) and gate
        cfg.backend = str(data.get("backend", cfg.backend))
        cfg.advanced_backend = str(data.get("advanced_backend", cfg.advanced_backend))
        cfg.advanced_web_backend = str(data.get("advanced_web_backend", ""))
        cfg.unbound_backend = str(data.get("modes", {}).get("unbound", ""))
        cfg.muse_backend = str(data.get("modes", {}).get("muse", ""))
        cfg.confirmations = "dialog" if data.get("confirmations") == "dialog" else "deny"
        cfg.run_unsandboxed_code = data.get("run_unsandboxed_code") is True
        ui = data.get("ui", {})
        if isinstance(ui.get("auto_allow_apps"), list):
            cfg.ui_auto_allow_apps = [str(p) for p in ui["auto_allow_apps"]]
        if isinstance(ui.get("personal"), bool):
            cfg.personal_agent = ui["personal"]
        launch = data.get("launch", {})
        if isinstance(launch.get("auto_allow_appids"), list):
            cfg.launch_auto_allow = [str(a) for a in launch["auto_allow_appids"]]
        voice = data.get("voice", {})
        for name, default in vars(VoiceConfig()).items():
            if name in voice:
                setattr(cfg.voice, name, type(default)(voice[name]))
        gov = data.get("governor", {})
        for name, default in vars(GovernorSettings()).items():
            if name in gov:
                value = gov[name]
                setattr(cfg.governor, name, [str(x) for x in value] if isinstance(default, list)
                        else type(default)(value))
        br = data.get("browser", {})
        for name, default in vars(BrowserSettings()).items():
            if name in br:
                value = br[name]
                setattr(cfg.browser, name, [str(x) for x in value] if isinstance(default, list)
                        else type(default)(value))
        for o in cfg.browser.fixture_origins:  # eval fixtures: loopback IP literal with an explicit port, nothing else
            fu = urlsplit(o)
            if (fu.scheme != "http" or fu.hostname not in ("127.0.0.1", "::1") or not fu.port
                    or fu.path not in ("", "/")):
                raise ValueError(f"[browser].fixture_origins: only http://127.0.0.1:PORT allowed, got {o!r}")
        seat = data.get("seat", {})
        cfg.seat.enabled = bool(seat.get("enabled", False))
        cfg.seat.prefer = cfg.seat.enabled and bool(seat.get("prefer", False))
        for app, raw in dict(seat.get("apps", {})).items():
            argv = [raw] if isinstance(raw, str) else [str(x) for x in raw]
            if not argv or not Path(argv[0]).is_absolute() or Path(argv[0]).suffix.lower() != ".exe":
                raise ValueError(f"[seat].apps.{app}: needs an absolute path to an .exe, got {argv!r}")
            cfg.seat.apps[str(app).lower()] = argv
        if cfg.browser.snapshot not in ("list", "tree", "auto"):
            raise ValueError(f"[browser].snapshot must be 'list', 'tree' or 'auto', not {cfg.browser.snapshot!r}")
        if cfg.governor.gaming_policy not in ("pressure", "unload", "keep"):
            raise ValueError("[governor].gaming_policy must be 'pressure', 'unload' or 'keep'")
        if cfg.voice.tts not in ("edge", "piper", "kokoro"):
            raise ValueError(f"[voice].tts must be 'kokoro' or 'piper' (local) or 'edge' (online), not "
                             f"{cfg.voice.tts!r}")
        if cfg.voice.duplex not in ("headset", "on", "off"):
            raise ValueError(f"[voice].duplex must be 'headset', 'on' or 'off', not {cfg.voice.duplex!r}")
    # A model comparison (tools/maki_e2e.py --backend) selects a candidate for its own processes only, and only
    # when the harness marks the process (MAKI_EVAL_RUN=1); a stray MAKI_BACKEND in the user's shell is ignored.
    if os.environ.get("MAKI_ADVANCED_BACKEND") and os.environ.get("MAKI_EVAL_RUN") == "1":
        cfg.advanced_backend = os.environ["MAKI_ADVANCED_BACKEND"]  # e2e --advanced-backend (candidate as 2nd brain)
    if os.environ.get("MAKI_ADVANCED_WEB_BACKEND") and os.environ.get("MAKI_EVAL_RUN") == "1":
        cfg.advanced_web_backend = os.environ["MAKI_ADVANCED_WEB_BACKEND"]  # e2e --advanced-web-backend
    if os.environ.get("MAKI_BACKEND"):
        if os.environ.get("MAKI_EVAL_RUN") == "1":
            cfg.backend = os.environ["MAKI_BACKEND"]
        else:
            print("maki: ignoring MAKI_BACKEND outside the eval harness; use `maki brain`", file=sys.stderr)
    cfg.standard_backends = (cfg.backend, cfg.advanced_backend, cfg.advanced_web_backend)
    from maki import brain
    # after the eval override: a candidate under test is the fast brain that delegation switches back to
    cfg.fast_backend = cfg.backend
    if brain.active(cfg.home) == "advanced":  # `maki brain advanced`, or a delegated turn
        cfg.backend = brain.backend_name(cfg, "advanced")  # the one loaded (a web escalation may load another)
    return cfg
