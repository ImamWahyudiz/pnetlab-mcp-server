"""Interactive MCP stdio acceptance for the isolated temporary Debian node.

Commands come from stdin so the caller can inspect each VNC screenshot before
choosing the next action. This script never uses root SSH or PNETLab web UI.
"""

import asyncio
import json
import sys
from datetime import timedelta
from pathlib import Path

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

ROOT = Path(__file__).resolve().parents[1]
LAB = "/mcp-ssh-smoke-20261007.unl"
NODE = 2


async def main():
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "pnetlab_mcp_server"], cwd=ROOT
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        while True:
            line = input("mcp> ").strip()
            if line in {"quit", "exit"}:
                break
            if not line:
                continue
            action, _, extra = line.partition(" ")
            if action == "probe":
                name = "probe_host"
                arguments = {
                    "lab_path": LAB, "node_id": NODE, "target": "10.77.0.1",
                    "kind": extra or "ping", "port": 22, "count": 2,
                    "timeout_seconds": 45,
                }
            elif action == "address":
                name = "set_linux_experiment_address"
                arguments = {
                    "lab_path": LAB, "node_id": NODE,
                    "cidr": extra or "10.77.0.2/24", "timeout_seconds": 60,
                }
            elif action == "command":
                name = "execute_command"
                arguments = {
                    "lab_path": LAB, "node_id": NODE,
                    "command": extra or "id", "timeout_seconds": 45,
                }
            else:
                name = "prepare_linux_node"
                arguments = {
                    "lab_path": LAB, "node_id": NODE, "action": action,
                    "timeout_seconds": 300,
                }
                if action == "verify":
                    arguments["console_report"] = json.loads(extra)
            result = await session.call_tool(
                name, arguments, read_timeout_seconds=timedelta(seconds=330)
            )
            print(json.dumps({
                "is_error": result.isError,
                "result": result.structuredContent or [
                    block.text for block in result.content if block.type == "text"
                ],
            }, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
