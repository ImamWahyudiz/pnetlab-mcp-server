"""MCP-only SSH diagnosis with a fresh console-derived identity.

Usage: python tests/live_tcp_probe.py HOST BOOT_ID HOST_KEY_FINGERPRINT
The host is runtime data, never a permanent profile. The prior host public key
must already be present from a trusted console bootstrap.
"""

import asyncio
import json
import os
import sys
from datetime import timedelta
from pathlib import Path

import asyncssh
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from pnetlab_mcp_server.profiles import load_environment

ROOT = Path(__file__).resolve().parents[1]
LAB = "/mcp-ssh-smoke-20261007.unl"
PROFILE = ROOT / ".tmp" / "cisco-tcp-live-profile.json"
PIN = ROOT / ".tmp" / "debian-current-known_hosts"
TRUSTED_KEY = ROOT / "artifacts" / "ssh-hosts" / "debian-smoke-current.pub"


async def main(host: str, boot_id: str, fingerprint: str):
    load_environment()
    fields = TRUSTED_KEY.read_text(encoding="utf-8").split()
    public_key = asyncssh.import_public_key(" ".join(fields[1:3]))
    if public_key.get_fingerprint("sha256") != fingerprint:
        raise RuntimeError("Console host key differs from the trusted prior bootstrap")
    PIN.write_text(f"{host},[{host}]:22 {fields[1]} {fields[2]}\n", encoding="utf-8")
    PROFILE.write_text(json.dumps({"nodes": {LAB: {"2": {
        "ssh_host": host,
        "ssh_known_hosts": str(PIN),
        "expected_boot_id": boot_id,
        "experiment_interface": "ens3",
        "experiment_address": "10.77.0.2",
        "management_interface": "ens4",
        "probe_sudo": True,
    }}}}), encoding="utf-8")
    environment = os.environ.copy()
    environment["PNETLAB_EXECUTION_PROFILES"] = str(PROFILE)
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "pnetlab_mcp_server"],
        cwd=ROOT, env=environment,
    )
    try:
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            result = await session.call_tool(
                "execute_command", {
                    "lab_path": LAB, "node_id": 2,
                    "command": "cat /run/pnetlab-mcp-bootstrap.json; ip -br -4 addr; ip -4 route",
                    "timeout_seconds": 60,
                }, read_timeout_seconds=timedelta(seconds=75),
            )
            value = result.structuredContent or {}
            print(json.dumps({
                "status": value.get("status"), "stdout": value.get("stdout"),
                "stderr": value.get("stderr"), "exit_code": value.get("exit_code"),
                "completion_verified": value.get("completion_verified"),
                "error": value.get("error"),
            }, ensure_ascii=False))
            if value.get("status") != "completed" or value.get("exit_code") != 0:
                raise RuntimeError("MCP SSH identity command did not complete")
            for kind in ("ping", "tcp"):
                probe = await session.call_tool(
                    "probe_host", {
                        "lab_path": LAB, "node_id": 2,
                        "target": "10.77.0.1", "kind": kind, "port": 22,
                        "count": 2, "timeout_seconds": 45,
                    }, read_timeout_seconds=timedelta(seconds=65),
                )
                data = probe.structuredContent or {}
                execution = data.get("execution") or {}
                print(json.dumps({
                    "kind": kind, "outcome": data.get("outcome"),
                    "source_interface": data.get("source_interface"),
                    "source_address": data.get("source_address"),
                    "target": data.get("target"),
                    "status": execution.get("status"),
                    "exit_code": execution.get("exit_code"),
                    "completion_verified": execution.get("completion_verified"),
                    "log_path": execution.get("log_path"),
                }))
    finally:
        PROFILE.unlink(missing_ok=True)
        PIN.unlink(missing_ok=True)


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:4]))
