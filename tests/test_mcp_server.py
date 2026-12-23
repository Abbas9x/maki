"""Real MCP stdio round trip against the maki-tools server process."""

import asyncio
import json
import sys
from pathlib import Path

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client


def _payload(result) -> dict:
    sc = getattr(result, "structured_content", None) or getattr(result, "structuredContent", None)
    if sc:
        return sc.get("result", sc) if "receipt" not in sc else sc
    return json.loads(result.content[0].text)


async def _session_calls(root: Path, calls: list[tuple[str, dict]]) -> tuple[list[str], list[dict]]:
    params = StdioServerParameters(command=sys.executable, args=["-m", "maki.tools.server"],
                                   env={"MAKI_ROOT": str(root), "MAKI_HOME": str(root / ".maki-home")})
    async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
        await s.initialize()
        names = [t.name for t in (await s.list_tools()).tools]
        outs = [_payload(await s.call_tool(n, a)) for n, a in calls]
    return names, outs


def test_mcp_round_trip(maki_cfg):
    (maki_cfg.workspace / "notes.md").write_text("# hello maki", encoding="utf-8")
    names, (listing, reading, denied) = asyncio.run(_session_calls(maki_cfg.root, [
        ("list_directory", {"path": str(maki_cfg.workspace)}),
        ("read_text_file", {"path": str(maki_cfg.workspace / "notes.md")}),
        ("read_text_file", {"path": "C:\\Windows\\win.ini"}),
    ]))
    assert {"system_status", "list_windows", "list_directory", "read_text_file", "find_files"} <= set(names)
    assert listing["receipt"]["status"] == "verified"
    assert reading["result"]["text"] == "# hello maki"
    assert denied["receipt"]["status"] == "denied"
    assert "result" not in denied
