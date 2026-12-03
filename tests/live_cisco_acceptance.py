"""Live Cisco IOL acceptance on the dedicated smoke lab via MCP stdio.

Run one stage at a time: inventory, create, start, verify, reset, stop.
Only the named node in /mcp-ssh-smoke-20261007.unl is changed.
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
NAME = "Cisco-Acceptance"
IMAGE = "i86bi_Linux-L3-AdvEnterpriseK9-M2_157_3_May_2018.bin"


def unpack(result):
    if result.isError:
        raise RuntimeError([item.text for item in result.content if item.type == "text"])
    if result.structuredContent:
        data = result.structuredContent
        if set(data) == {"result"}:
            value = data["result"]
            for _ in range(2):
                if isinstance(value, str) and value.lstrip().startswith(("{", '"')):
                    value = json.loads(value)
            return value
        return data
    return "\n".join(item.text for item in result.content if item.type == "text")


async def main(stage):
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "pnetlab_mcp_server"], cwd=ROOT
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()

        async def call(name, arguments, seconds=60):
            value = unpack(await session.call_tool(
                name, arguments, read_timeout_seconds=timedelta(seconds=seconds)
            ))
            if isinstance(value, str) and value.startswith("Error "):
                raise RuntimeError(value)
            return value

        topology = await call("get_lab", {"lab_path": LAB})
        nodes = topology.get("nodes", {}) if isinstance(topology, dict) else {}
        matches = [int(key) for key, node in nodes.items() if node.get("name") == NAME]
        if len(matches) > 1:
            raise RuntimeError("Ambiguous Cisco acceptance node; refusing mutation")
        node_id = matches[0] if matches else None
        if stage == "inventory":
            print(json.dumps({
                "lab": LAB, "cisco_node": node_id,
                "nodes": {key: row.get("name") for key, row in nodes.items()},
                "debian_identity": {key: nodes.get("2", {}).get(key) for key in
                                    ("id", "uuid", "firstmac", "image", "session")},
            }))
            return
        if stage == "create":
            if node_id is not None:
                raise RuntimeError("Cisco acceptance node already exists")
            value = await call("add_node", {
                "lab_path": LAB, "template": "iol", "node_type": "iol",
                "name": NAME, "image": IMAGE, "config": "1", "ethernet": 1,
                "left": 1090, "top": 180,
            })
            print(value)
            return
        if stage in {"start-debian", "stop-debian"}:
            tool = "start_node" if stage == "start-debian" else "stop_node"
            print(await call(tool, {"lab_path": LAB, "node_id": 2}))
            return
        if stage == "inspect-debian":
            result = await session.call_tool("prepare_linux_node", {
                "lab_path": LAB, "node_id": 2, "action": "inspect",
            }, read_timeout_seconds=timedelta(seconds=60))
            print(json.dumps(result.structuredContent, ensure_ascii=False))
            return
        if node_id is None:
            raise RuntimeError("Cisco acceptance node not found")
        if stage == "wire":
            debian = nodes.get("2", {})
            vpcs = nodes.get("3", {})
            cisco = nodes.get(str(node_id), {})
            if any(int(node.get("status", -1)) != 0 for node in (debian, vpcs, cisco)):
                raise RuntimeError("Stop Debian, VPCS and Cisco before changing test links")
            debian_network = debian.get("ethernets", {}).get("0", {}).get("network_id")
            vpcs_network = vpcs.get("ethernets", {}).get("0", {}).get("network_id")
            cisco_network = cisco.get("ethernets", {}).get("0", {}).get("network_id")
            if not debian_network or debian_network != vpcs_network or cisco_network:
                raise RuntimeError("Unexpected topology; refusing to change test links")
            print(await call("disconnect_nodes", {
                "lab_path": LAB, "node_id": 3, "node_interface": "0"
            }))
            print(await call("connect_nodes", {
                "lab_path": LAB, "node1_id": 2, "node1_interface": "0",
                "node2_id": node_id, "node2_interface": "0",
            }))
            return
        if stage == "start":
            print(await call("start_node", {"lab_path": LAB, "node_id": node_id}))
        elif stage == "verify":
            for name, command in (("execute_command", "show version"),
                                  ("get_running_config", None)):
                args = {"lab_path": LAB, "node_id": node_id, "timeout_seconds": 90}
                if command:
                    args["command"] = command
                result = await call(name, args, 110)
                print(name, json.dumps(result, ensure_ascii=False)[:10000])
        elif stage == "reset":
            result = await call("reset_push_boot_node", {
                "lab_path": LAB, "node_id": node_id,
                "config": "hostname MCP-IOL-TEST\nno ip domain-lookup\n",
                "readiness_command": "show running-config",
                "expected_text": "hostname MCP-IOL-TEST",
                "timeout_seconds": 420,
            }, 480)
            print("reset_push_boot_node", json.dumps(result, ensure_ascii=False)[:14000])
        elif stage == "reset-ssh":
            result = await call("reset_push_boot_node", {
                "lab_path": LAB, "node_id": node_id,
                "config": "hostname MCP-IOL-SSH\nip domain-name mcp.local\n"
                          "interface Ethernet0/0\n ip address 10.77.0.1 255.255.255.0\n"
                          " no shutdown\nline vty 0 4\n transport input ssh\n",
                "readiness_command": "show running-config",
                "expected_text": "hostname MCP-IOL-SSH",
                "timeout_seconds": 420,
            }, 480)
            print("reset_ssh", json.dumps(result, ensure_ascii=False)[:4000])
        elif stage == "generate-key":
            print(await call("send_console", {
                "lab_path": LAB, "node_id": node_id,
                "commands": [
                    "configure terminal",
                    "crypto key generate rsa general-keys modulus 1024",
                    "end",
                    "write memory",
                ],
            }, 180))
        elif stage == "ssh-status":
            result = await call("execute_command", {
                "lab_path": LAB, "node_id": node_id,
                "command": "show ip ssh", "timeout_seconds": 30,
            })
            print(json.dumps({
                "status": result.get("status"), "output": result.get("output"),
                "completion_verified": result.get("completion_verified"),
                "error": result.get("error"),
                "raw_output": result.get("raw_output"),
            }))
        elif stage == "stop":
            print(await call("stop_node", {"lab_path": LAB, "node_id": node_id}))
        else:
            raise ValueError(stage)


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1]))
