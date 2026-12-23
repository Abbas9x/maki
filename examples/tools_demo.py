"""Talk to Maki's tool server the way the agent does. No model and no GPU needed.

    tools\\uv.cmd run python examples/tools_demo.py

It runs in its own folder under .maki-home, only reads, and shows that a refused call never executes.
"""

import asyncio
import json
import shutil
import sys
from pathlib import Path

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client


async def demo(root: Path) -> None:
    ws = root / "workspace"
    ws.mkdir(parents=True)
    (ws / "hello.md").write_text("# hello from Maki's workspace", encoding="utf-8")
    server = StdioServerParameters(command=sys.executable, args=["-m", "maki.tools.server"],
                                   env={"MAKI_ROOT": str(root), "MAKI_HOME": str(root / ".maki-home")})
    calls = [
        ("current_time", {}),
        ("system_status", {}),
        ("read_text_file", {"path": str(ws / "hello.md")}),
        ("read_text_file", {"path": "C:\\Windows\\win.ini"}),  # outside the readable folders
        ("launch_app", {"name": "Calculator"}),  # changes something; that whole category is off here
    ]
    async with stdio_client(server) as (r, w), ClientSession(r, w) as session:
        await session.initialize()
        tools = (await session.list_tools()).tools
        print(f"{len(tools)} tools: {', '.join(t.name for t in tools)}\n")
        for name, args in calls:
            out = json.loads((await session.call_tool(name, args)).content[0].text)
            receipt = out["receipt"]
            print(f"{name}({json.dumps(args)})")
            print(f"  status: {receipt['status']}  {receipt.get('reason') or receipt.get('evidence') or ''}")
            if "result" in out:
                print(f"  result: {json.dumps(out['result'])[:160]}")


if __name__ == "__main__":
    folder = Path(__file__).resolve().parents[1] / ".maki-home" / "tools-demo"
    shutil.rmtree(folder, ignore_errors=True)
    asyncio.run(demo(folder))
