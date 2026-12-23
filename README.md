# Maki

**A Windows AI assistant that runs on your own PC, and has to prove what it did.**

Maki connects a local language model to typed Windows tools: it can look at the screen, read files, find and open
apps, operate their controls and use its own browser. Models make mistakes, so the model is never trusted to police
itself. Every tool call goes through a separate process that checks policy, asks the user when it should, runs the
action, checks the result and writes a receipt.

It is built in Python on a pinned, patched copy of [Hermes Agent](https://github.com/NousResearch/hermes-agent), which
supplies the agent loop. There are no paid APIs: the model runs locally through llama.cpp.

> **Status: first public milestone of an active project.** This repository has the core: typed chat, the Windows tool
> server, the safety layer and local model management. Voice, long-term memory, web research and the app window exist in
> my development version and are being published step by step (see [Roadmap](#roadmap)).

## What works here

- **26 typed tools** over the Model Context Protocol (MCP): system status, time, files, windows, screenshots, Windows
  UI Automation controls, app launching, keyboard and mouse input, an isolated Microsoft Edge browser, and a workspace
  for writing files.
- **Per-action authorization** based on what Windows says the target is (process, path, package, window), not on what
  a button's label or the model claims.
- **Receipts** that keep *allowed*, *attempted*, *executed* and *verified* apart. "Done" means the result was observed.
- **Interrupts that hold.** Each tool call belongs to one user turn. Once that turn is cancelled, a late call is
  refused.
- **Local models** with start, stop and switching between a fast and a stronger model, plus a governor that watches
  graphics memory so a game or another program gets priority.

## How it fits together

```mermaid
flowchart LR
    U[You: maki talk] --> H[Hermes Agent<br/>pinned + patched]
    H <--> M[llama.cpp server<br/>127.0.0.1 only]
    H -- MCP, tagged with the turn --> T
    subgraph T[maki-tools process]
        P[Policy] --> A[Authorize] --> X[Execute] --> V[Verify] --> R[Receipt]
    end
    A -. asks when needed .-> D[Approval dialog]
    X --> W[Windows: files, apps, UI, browser]
```

| Part | Where |
|---|---|
| Tool server, one pipeline for every call | [`src/maki/tools/server.py`](src/maki/tools/server.py) |
| Path and tool policy | [`src/maki/policy.py`](src/maki/policy.py) |
| Authorization of actions | [`src/maki/authz.py`](src/maki/authz.py) |
| Repeat protection and result checks | [`src/maki/effects.py`](src/maki/effects.py), [`src/maki/outcome.py`](src/maki/outcome.py) |
| Interrupt barrier | [`src/maki/barrier.py`](src/maki/barrier.py) |
| Isolated Hermes setup | [`src/maki/hermes_bridge.py`](src/maki/hermes_bridge.py) |
| Model server, model switching, governor | [`model_server.py`](src/maki/model_server.py), [`brain.py`](src/maki/brain.py), [`governor.py`](src/maki/governor.py) |

**Stack:** Python 3.14, uv, MCP, Windows UI Automation (comtypes), Playwright with Edge, llama.cpp with CUDA, pytest,
Hypothesis, Ruff, ast-grep.

## Try it without a GPU

You need Windows 11, [Git for Windows](https://git-scm.com/download/win) and [uv](https://docs.astral.sh/uv/). Use a
normal folder such as `C:\dev`, not one under `AppData` (Maki treats that as protected). In PowerShell:

```powershell
git clone https://github.com/Abbas9x/maki.git
cd maki
& "C:\Program Files\Git\bin\bash.exe" tools/apply_hermes_patches.sh   # downloads Hermes and applies the patches
tools\uv.cmd sync                                                     # Python 3.14 and all dependencies
tools\uv.cmd run python examples/tools_demo.py
```

The demo talks to the tool server the way the agent does. It gets the time and system status, reads a file, and is
refused twice: once for a file outside the allowed folders and once for opening an app while actions are switched off.

Python, packages and caches stay inside the project folder.

## Chat with a local model

This needs an NVIDIA card with about 11 GB of free graphics memory and about 7.5 GB of downloads. It was developed on
an RTX 5070 Ti (16 GB).

```powershell
& "C:\Program Files\Git\bin\bash.exe" tools/fetch_model.sh   # llama.cpp and Qwen3.5-9B, checked by SHA-256
tools\uv.cmd run maki setup
tools\uv.cmd run maki doctor        # shows what is installed and that no Hermes built-in tool is exposed
tools\uv.cmd run maki model start
tools\uv.cmd run maki talk
tools\uv.cmd run maki model stop    # frees the graphics memory
```

The stronger model (`maki brain advanced`, Qwen3.8-27B) is optional and its files are not covered by the script; the
expected names are in [`inference.py`](src/maki/inference.py).

**Actions are off by default.** Until you turn them on, Maki can only look. To let it act, set
`effectful_enabled = true` in [`config/maki.toml`](config/maki.toml) and create an empty file
`config/SECURITY_GATE_CLEARED`. Anything it cannot classify as safe then opens an approval dialog.
[`docs/APPROVALS.md`](docs/APPROVALS.md) lists what asks and what is never allowed.

## Safety design

- **Fail closed.** If a check crashes, the call is denied. The first Hermes patch exists because some dispatch paths in
  the pinned version ran the tool anyway when a check failed.
- **Only Maki's tools.** Hermes' own terminal, file, code and computer-use tools are disabled, and a separate policy
  file keeps them disabled even if the main config is missing or corrupt.
- **The model cannot approve itself.** It cannot press Maki's own dialogs, drive a terminal or fill password fields.
- **Web isolation.** Maki's browser has no user profile or logins, and private network addresses are blocked, including
  after redirects.
- **No silent repeats.** If an action may already have happened, doing it again needs approval.
- **Text is not instructions.** Pages, files and screens can still mislead a model, so limits are enforced in the tool
  process and not only in the prompt.

This is a personal project and has not had an outside security audit. Do not treat it as a sandbox.

## Tests

```powershell
tools\uv.cmd run pytest
tools\uv.cmd run ruff check .
```

On my PC, from a fresh clone: 453 passed, 10 skipped. The suite includes a full Hermes agent loop against a stand-in
model server, real headless Edge pages and a small Windows app compiled on the spot. The skipped tests take over the
desktop or need a real model; they run only with `MAKI_LIVE=1`.

## Measured results

From my own runs on the development PC (RTX 5070 Ti, November and December 2026). The runner for these evaluations is
planned for a later milestone, so they cannot be reproduced from this repository yet.

| What | Result |
|---|---|
| Qwen3.5-9B generation | about 115 tokens/s, and 130 to 219 with speculative decoding |
| Browser tasks on randomized local sites, 9B | 11/12 on development and validation sites, 8/8 on held-out sites |
| Windows app tasks, same 12 tasks | 9B: 3/12, Qwen3.8-27B: 10/12 |

The Windows app result is why there is a second, stronger model: the small one is fast, but weak at multi-step work in
desktop apps.

## Roadmap

1. Continuous integration on Windows
2. Voice: wake phrase, local speech recognition and speech, interrupting mid-sentence
3. Web research with numbered citations and evidence checks
4. Automatic hand-over from the fast model to the stronger one, and more model choices
5. Long-term memory that the user approves
6. App window
7. End-to-end evaluation runner and scenarios

## Credits

The agent loop is [Hermes Agent](https://github.com/NousResearch/hermes-agent) by Nous Research (MIT). The patches are
in [`patches/hermes`](patches/hermes) with its licence. Models and llama.cpp are downloaded from their own publishers
under their own licences.
