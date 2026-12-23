# Patches to Hermes Agent

These files are modifications of [Hermes Agent](https://github.com/NousResearch/hermes-agent) by Nous Research, pinned
at commit `fd8a6c41ace59b476193c61002ce6a86d667b18a`. Hermes Agent is MIT licensed, Copyright (c) 2025 Nous Research;
its licence is in [LICENSE](LICENSE) and covers the code quoted in these patches. Hermes itself is not included here:
`tools/apply_hermes_patches.sh` downloads that commit from GitHub into `vendor/` and applies the patches in order.

| # | What it changes |
|---|---|
| 0001 | The outer pre-tool-call dispatchers fail closed: if a check crashes, the tool does not run |
| 0002 | An interrupted worker sends no further tool request |
| 0003 | No `AGENTS.md` / `CLAUDE.md` instructions are picked up from folders the agent works in |
| 0004 | The approval gate for saved memories fails closed |
| 0005, 0007, 0008 | Every tool call carries the user turn that caused it, so a cancelled turn can never act late |
| 0006, 0009, 0013, 0015 | Saved memory is offered only when the user asks for it, with a per-turn limit |
| 0010 | Tool calls carry the conversation id, so each conversation gets its own isolated browser |
| 0011 | A fail-closed tool allowlist kept outside `config.yaml`: a missing or corrupt config cannot re-enable Hermes' terminal, file or code tools |
| 0012 | Per-turn ceilings: 32 tool calls and 8 page loads |
| 0014 | The chosen text-to-speech provider is used for synchronous speech too |

Memory and voice are not part of this milestone. Their patches are included so the patched Hermes is the same one the
full project runs on.
