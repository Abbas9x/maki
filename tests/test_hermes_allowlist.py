"""Hermes' own resolver: no built-in tools, only `maki`, and only on the CLI platform."""

import json
import subprocess
import sys

from maki import hermes_bridge
from maki.inference import get_backend


def test_effective_tools_per_platform(maki_cfg):
    maki_cfg.home.mkdir(parents=True)
    env = hermes_bridge.hermes_env(maki_cfg)
    # builtin toolset list must be computed by Hermes under this HERMES_HOME
    disabled = json.loads(subprocess.run(
        [sys.executable, "-c",
         "import json;from maki.hermes_bridge import builtin_toolset_names as b;print(json.dumps(b()))"],
        env=env, capture_output=True, text=True, timeout=120, check=True).stdout)
    assert {"terminal", "file", "computer_use"} & set(disabled), "expected dangerous built-ins in the disabled list"
    conf = hermes_bridge.render_config(maki_cfg, get_backend("llama-cpp-qwen3.5-9b"), disabled)
    (maki_cfg.home / "config.yaml").write_text(json.dumps(conf), encoding="utf-8")
    code = ("import json;from maki import hermes_bridge as h;print(json.dumps({p: [sorted(h.effective_toolsets(p)),"
            " h.effective_tools(p)] for p in h.HERMES_PLATFORMS}))")
    r = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=120, check=True)
    report = json.loads(r.stdout.strip().splitlines()[-1])
    assert set(report) == set(hermes_bridge.HERMES_PLATFORMS)
    for platform, (toolsets, tools) in report.items():
        if platform in hermes_bridge.MAKI_PLATFORMS:
            assert toolsets == ["maki"] and tools == [], (platform, toolsets, tools)
        else:
            assert tools == [], f"{platform} exposes built-in tools {tools}"
            assert "maki" not in toolsets
    assert conf["memory"]["write_approval"] is True
    # skills stay disabled, but re-enabling them must never start from the unsafe Hermes defaults
    assert conf["skills"] == {"guard_agent_created": True, "write_approval": True, "inline_shell": False,
                              "creation_nudge_interval": 0}
    assert conf["memory"]["provider"] == "" and conf["memory"]["nudge_interval"] == 0
    assert conf["curator"] == {"enabled": False}
