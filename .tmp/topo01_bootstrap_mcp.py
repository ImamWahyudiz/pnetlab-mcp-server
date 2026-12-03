"""Persistent MCP session for staged VNC setup of one TOPO-01 guest."""
import asyncio
import json
import sys
from datetime import timedelta
from pathlib import Path

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

ROOT = Path(__file__).resolve().parents[1]
LAB = "/topo01-mcp-trial-20261008.unl"


async def main():
    node_id = int(sys.argv[1])
    params = StdioServerParameters(command=sys.executable,
                                   args=["-m", "pnetlab_mcp_server"], cwd=ROOT)
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        while True:
            line = input("mcp> ").strip()
            if line in {"quit", "exit"}:
                break
            if not line:
                continue
            action, _, extra = line.partition(" ")
            if action == "address":
                cidr, gateway = extra.split()
                name = "set_linux_experiment_address"
                args = {"lab_path": LAB, "node_id": node_id,
                        "cidr": cidr, "gateway": gateway, "timeout_seconds": 90}
            elif action == "service":
                name = "ensure_tcp22_service"
                args = {"lab_path": LAB, "node_id": node_id,
                        "activate": True, "timeout_seconds": 90}
            elif action == "command":
                name = "execute_command"
                args = {"lab_path": LAB, "node_id": node_id,
                        "command": extra, "timeout_seconds": 45}
            else:
                name = "prepare_linux_node"
                args = {"lab_path": LAB, "node_id": node_id,
                        "action": action, "timeout_seconds": 300}
                if action == "verify":
                    args["console_report"] = json.loads(extra)
            result = await session.call_tool(name, args,
                                             read_timeout_seconds=timedelta(seconds=330))
            obj = result.structuredContent
            while isinstance(obj, dict) and set(obj) == {"result"}:
                obj = obj["result"]
            if obj is None:
                obj = [part.text for part in result.content if part.type == "text"]
            print(json.dumps({"tool": name, "error": result.isError,
                              "result": obj}, ensure_ascii=False), flush=True)


asyncio.run(main())
