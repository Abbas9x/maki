"""Replaceable local inference backends. Model-specific settings live here and nowhere else.

Capabilities are declared, then verified at runtime (`maki doctor`); a declaration is not proof.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path

from maki.config import MakiConfig

HERMES_MIN_CONTEXT = 64_000  # vendor/hermes-agent/agent/model_metadata.py:280


@dataclass(frozen=True)
class Capabilities:
    text: bool = True
    tool_calls: bool = False  # structured OpenAI tool_calls (verified by `maki doctor --model`)
    vision: bool = False  # image input (needs an mmproj projector with llama.cpp)
    context: int = 0
    vram_gb_est: float = 0.0
    offline: bool = True
    # how the model natively points into an image: "pixels" of the image it was given, or "norm1000" (0-1000 on
    # each axis, Qwen4: 6/6 synthetic screens within 1 %, while its pixel answers missed by 70-380 px on wide ones)
    coords: str = "pixels"
    # per-request reasoning effort (fast role, advanced role) when one model serves both roles: an escalation
    # raises the effort instead of reloading the same weights. () = the server's own default, never sent.
    efforts: tuple[str, ...] = ()


@dataclass(frozen=True)
class Backend:
    name: str
    served_model: str
    base_url: str
    model_file: str  # relative to <root>/models
    mmproj_file: str | None
    caps: Capabilities
    extra_args: tuple[str, ...] = field(default=())
    # the model card's THINKING sampling, appended (later flags win) when the server runs with reasoning on/auto
    think_args: tuple[str, ...] = field(default=())
    # the model's own default mode for every start (brain switch, governor, CLI without --reasoning)
    reasoning: str = "off"
    reasoning_budget: int = -1
    # Speculative decoding: standard profile only (voice needs the VRAM for GPU Whisper); costs spec_vram_mb more.
    spec_args: tuple[str, ...] = field(default=())
    spec_vram_mb: int = 0
    draft_file: str | None = None  # external MTP head (relative to <root>/models) for models whose GGUF has none
    # Minimal selective CPU offload (same weights, same precision): the FFN tensors of the LAST k transformer
    # blocks stay in RAM. `brain.offload_plan` picks the smallest k (<= max_cpu_ffn_blocks) that leaves the VRAM
    # reserve free; the voice profile never goes below voice_cpu_ffn_blocks (room for GPU Whisper).
    n_layer: int = 0
    max_cpu_ffn_blocks: int = 0
    voice_cpu_ffn_blocks: int = 0
    # "llama" = .runtime/llama.cpp/llama-server.exe
    engine: str = "llama"
    stt_on_cpu: bool = False  # voice transcribes on the CPU while this model holds the card (no GPU Whisper room)
    stt_engine: str = ""  # "parakeet": Maki's CPU Parakeet for languages it knows (maki.stt_parakeet), else Whisper

    def cpu_ffn_args(self, k: int) -> list[str]:
        if k <= 0:
            return []
        if k > self.max_cpu_ffn_blocks:
            raise ValueError(f"{self.name}: at most {self.max_cpu_ffn_blocks} CPU FFN blocks, not {k}")
        layers = "|".join(str(i) for i in range(self.n_layer - k, self.n_layer))
        return ["-ot", rf"blk\.({layers})\.ffn_.*=CPU"]

    def server_command(self, cfg: MakiConfig, *, vision: bool = True, reasoning: str = "off",
                       reasoning_budget: int = -1, profile: str = "standard",
                       cpu_ffn_blocks: int | None = None) -> list[str]:
        """llama-server command line (list form). Loopback only; context never below Hermes' floor."""
        if reasoning not in ("off", "on", "auto"):
            raise ValueError(f"reasoning must be off/on/auto, not {reasoning!r}")
        if profile not in ("standard", "voice"):
            raise ValueError(f"profile must be standard/voice, not {profile!r}")
        exe = engine_exe(cfg, self.engine)
        models = cfg.root / "models"
        port = self.base_url.rsplit(":", 1)[1].split("/")[0]
        cmd = [str(exe), "-m", str(models / self.model_file), "--jinja", "-c", str(max(self.caps.context, 65_536)),
               "-np", "1", "-ngl", "99", "--host", "127.0.0.1", "--port", port, "--alias", self.served_model,
               # bound host-RAM prompt cache (default 8 GiB). 2048 never held a 27B conversation (2.1-4.2 GB at
               # 10-30K tokens: "exceeds cache size limit, skipping"), so a one-off prompt on the single slot cost
               # a full re-prefill of the conversation (live 8 Dec: 26K tokens, 17.8 s)
               "--cache-ram", "6144",
               "--slot-save-path", str(cfg.home / "run" / "slots"),  # prompt state kept across brain switches
               "--load-mode", "none"]  # read weights into VRAM instead of keeping a mapped host copy
        if vision and self.mmproj_file:
            cmd += ["--mmproj", str(models / self.mmproj_file)]
        else:
            cmd += ["--no-mmproj"]
        # Qwen3.5 thinking: "off" = direct answers (Maki default, measured), "on" = think
        # first, bounded by reasoning_budget tokens (-1 unbounded). Thoughts are returned as reasoning_content.
        cmd += ["--reasoning", reasoning, "--reasoning-format", "deepseek"]
        if reasoning != "off":
            cmd += ["--reasoning-budget", str(int(reasoning_budget))]
        k =max(cpu_ffn_blocks or 0, self.voice_cpu_ffn_blocks if profile == "voice" else 0)
        args = [str(models / a) if a == self.draft_file else a for a in self.server_args(profile)]
        return cmd + args + (list(self.think_args) if reasoning != "off" else []) + self.cpu_ffn_args(k)

    def server_args(self, profile: str = "standard") -> tuple[str, ...]:
        if profile != "standard":
            return self.extra_args
        return self.extra_args + (("--model-draft", self.draft_file) if self.draft_file else ()) + self.spec_args


    def files_present(self, cfg: MakiConfig) -> dict[str, bool]:
        models = cfg.root / "models"
        exe = engine_exe(cfg, self.engine)
        out = {exe.name: exe.is_file(),
               self.model_file: (models / self.model_file).is_file()}
        if self.mmproj_file:
            out[self.mmproj_file] = (models / self.mmproj_file).is_file()
        if self.draft_file:
            out[self.draft_file] = (models / self.draft_file).is_file()
        return out


def cpu_ffn_blocks(cmd: list[str] | None) -> int:
    """How many FFN blocks a server command line keeps on the CPU (0: full GPU or unknown)."""
    import re
    from itertools import pairwise
    if not cmd:
        return 0
    for flag, val in pairwise(cmd):
        if flag == "-ot" and (m := re.fullmatch(r"blk\\\.\(([0-9|]+)\)\\\.ffn_\.\*=CPU", val)):
            return len(m.group(1).split("|"))
    return 0

BACKENDS: dict[str, Backend] = {
    # Lightweight baseline from the architecture. Tool-call and vision support are DECLARED pending
    # verification against the real model (see `maki doctor --model`).
    "llama-cpp-qwen3.5-9b": Backend(
        name="llama-cpp-qwen3.5-9b",
        served_model="qwen3.5-9b",
        base_url="http://127.0.0.1:8080/v1",
        model_file="Qwen3.5-9B-UD-Q4_K_XL.gguf",
        mmproj_file="mmproj-F16.gguf",
        caps=Capabilities(tool_calls=True, vision=True, context=65_536, vram_gb_est=8.5),
        # External MTP head (a4lg Q4_K_M, Apache-2.0), k=3, q8 draft KV. Measured: tool-call
        # JSON 115 -> 219 tok/s (acceptance 0.86), prose 115 -> 130, decode after an 18K prompt 101 -> 132, needles
        # 2/2, prefill -9%; +1.5 GB VRAM (standard profile only, like the 27B's built-in MTP).
        draft_file="mtp/Qwen3.5-9B-MTP-ONLY-Q4_K_M.gguf",
        spec_args=("--spec-type", "draft-mtp", "--spec-draft-n-max", "3", "-ctkd", "q8_0", "-ctvd", "q8_0",
                   "--spec-draft-n-ubatch", "64"),
        spec_vram_mb=1550,
    ),
    # Advanced brain (`maki brain advanced`). Same runtime; the model card's
    # non-thinking sampling. 64K context (Hermes' floor) with q8_0 KV (q4_0 failed a 30K needle), vision projector on
    # CPU (2.5 s per image) and -ub 256 (halves the vocab-sized compute buffer). The "1.1 GB margin" measured then
    # ignored the driver's 308 MiB reserve and a light desktop; see the CPU FFN block plan below.
    # MTP (standard profile only; voice would not fit beside GPU Whisper): the GGUF's own next-token head drafts 3
    # tokens (q8_0 draft KV, draft ubatch 64). It costs ~1.15 GB (~8 more CPU FFN blocks at the same reserve). Same
    # desktop, auto k:
    # tool-call JSON 44 -> 75 tok/s (90% accepted), prose 44 -> 50, decode after 27K 39 -> 43, prefill -16%, needles
    # 2/2. (The earlier "spilled at <0.5 GB margin" result was before the 768 MiB reserve plan.)
# Voice: Whisper (cuda, ~1 GB) beside it spills ~0.4 GB to shared memory; Whisper on CPU avoided that but added ~9 s
# per utterance (voice_stop 9 s -> 27 s), so STT placement is unchanged.
    "llama-cpp-qwen3.8-27b": Backend(
        name="llama-cpp-qwen3.8-27b",
        served_model="qwen3.8-27b",
        base_url="http://127.0.0.1:8080/v1",
        model_file="exp/q38-27b/Qwen3.8-27B-UD-Q3_K_XL.gguf",
        mmproj_file="exp/q38-27b/mmproj-F16.gguf",
        caps=Capabilities(tool_calls=True, vision=True, context=65_536, vram_gb_est=14.3),
        extra_args=("--temp", "0.7", "--top-p", "0.8", "--top-k", "20", "--min-p", "0", "--presence-penalty", "1.5",
                    "-ctk", "q5_1", "-ctv", "q5_1", "--no-mmproj-offload", "-ub", "256"),  # q5_1: see kv8 below
        spec_args=("--spec-type", "draft-mtp", "--spec-draft-n-max", "3", "-ctkd", "q8_0", "-ctvd", "q8_0",
                   "--spec-draft-n-ubatch", "64"),
        spec_vram_mb=1200,
        # Full GPU without MTP: 14555 MiB (llama.cpp: weights 11671 + KV/recurrent 2329 + compute 338 + CUDA context),
        # which leaves ~150 MiB of real headroom beside a ~1.3 GB desktop: the standard profile therefore keeps the
        # fewest FFN blocks in RAM that leave the 768 MiB reserve (~145 MiB each; brain.offload_plan).
        # Voice profile: at least 6 blocks in RAM, plus the room GPU Whisper (1.2 GB resident, 1.42 GB peak) needs.
        n_layer=64, max_cpu_ffn_blocks=16, voice_cpu_ffn_blocks=6,
    ),
}
# The advanced brain's KV cache is q5_1 (4 Dec, production switch path, 28K two-needle): vs q8_0, 4 instead of 7 CPU
# FFN blocks, decode 61.1 vs 55.8 tok/s, margin 1065 vs 800 MiB, needles 2/2 both, mfacc 10/12 both on the same code.
# Q4 KV failed a needle (22 Nov). q8_0 is kept selectable as a rollback (`advanced_backend`).
BACKENDS["llama-cpp-qwen3.8-27b-kv8"] = replace(
    BACKENDS["llama-cpp-qwen3.8-27b"], name="llama-cpp-qwen3.8-27b-kv8",
    extra_args=tuple("q8_0" if a == "q5_1" else a for a in BACKENDS["llama-cpp-qwen3.8-27b"].extra_args))



def engine_exe(cfg: MakiConfig, engine: str) -> Path:
    """The one executable Maki may start for `engine` (model_server refuses anything else)."""
    if engine != "llama":
        raise ValueError(f"unknown engine {engine!r}")
    return cfg.root / ".runtime" / "llama.cpp" / "llama-server.exe"


ENGINES = ("llama",)


def get_backend(name: str) -> Backend:
    if name not in BACKENDS:
        raise KeyError(f"unknown backend {name!r}; known: {', '.join(BACKENDS)}")
    b = BACKENDS[name]
    if b.caps.context < HERMES_MIN_CONTEXT:
        raise ValueError(f"{name}: context {b.caps.context} is below Hermes' {HERMES_MIN_CONTEXT} floor")
    return b


def models_dir(cfg: MakiConfig) -> Path:
    return cfg.root / "models"

