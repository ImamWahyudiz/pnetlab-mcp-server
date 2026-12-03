"""Explicit inventory check; --commands also runs read-only show commands.

Run from the project root: python tests/live_text_preflight.py
Loads the local .env without displaying credentials. Login may refresh the dedicated MCP session.
"""

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from pnetlab_mcp_server.client import PNetLabClient


async def main(folder="", commands=False):
    failed = False
    env = Path(".env")
    if env.exists():
        for line in env.read_text().splitlines():
            if line.strip() and not line.lstrip().startswith("#") and "=" in line:
                name, value = line.split("=", 1)
                os.environ.setdefault(name.strip(), value.strip().strip("\"'"))
    client = PNetLabClient(
        base_url=os.environ["PNETLAB_HOST"],
        username=os.environ["PNETLAB_USERNAME"],
        password=os.environ["PNETLAB_PASSWORD"],
        verify_ssl=os.environ.get("PNETLAB_VERIFY_SSL", "true").lower() != "false",
        timeout=10,
        execution_log_dir="artifacts/executions",
    )
    try:
        await client.login()
        info = await client.get_session_info()
        print(json.dumps({"current_folder": info.get("folder"), "session_id": info.get("lab")}))
        root = await client.list_labs(folder)
        print(json.dumps({"inventory": root}, indent=2))
        folders = root.get("subfolders", [])
        if folders:
            print(json.dumps({"subfolder": await client.list_labs(folders[0])}, indent=2))
        for row in await client.list_image_details():
            print(json.dumps(row))
        # Existing session only: do not bind/open a lab as a side effect of discovery.
        info = await client.get_session_info()
        if info.get("lab"):
            topo = await client._api_get("/api/labs/session/topology")
            nodes = topo.get("nodes", {})
            for node_id, node in nodes.items() if isinstance(nodes, dict) else []:
                print(
                    json.dumps(
                        {
                            "node_id": node_id,
                            **{
                                k: node.get(k)
                                for k in (
                                    "name",
                                    "template",
                                    "image",
                                    "status",
                                    "session",
                                    "port",
                                    "console",
                                )
                            },
                        }
                    )
                )
            if commands:
                sessions = await client.list_running_labs()
                bound = next(
                    (row for row in sessions if str(row["session_id"]) == str(info["lab"])), None
                )
                if not bound:
                    raise RuntimeError("Cannot verify the currently bound lab path")
                # Verified existing binding; avoid factory/create on the running lab.
                client._current_lab = bound["lab_path"]
                for template, command in (("iol", "show version"), ("vpcs", "show ip")):
                    candidates = [
                        (nid, node)
                        for nid, node in nodes.items()
                        if node.get("template") == template and node.get("status") == 2
                    ]
                    if not candidates:
                        continue
                    nid, _ = candidates[0]
                    result = await client.execute_command(bound["lab_path"], int(nid), command, 15)
                    print(
                        json.dumps(
                            {
                                "execution": result.model_dump(
                                    exclude={"raw_output", "output", "stdout", "stderr"}
                                ),
                                "output_length": len(result.output),
                            }
                        )
                    )
                    if result.status != "completed":
                        failed = True
                        continue
                    if template == "iol":
                        result = await client.get_running_config(bound["lab_path"], int(nid), 30)
                        failed = failed or result.status != "completed"
                        print(
                            json.dumps(
                                {
                                    "running_config": result.model_dump(
                                        exclude={"raw_output", "output", "stdout", "stderr"}
                                    ),
                                    "output_length": len(result.output),
                                }
                            )
                        )
        else:
            print("No currently bound lab; console connectivity not checked.")
            failed = commands
    finally:
        await client.close()
    return 1 if failed else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--folder", default="")
    parser.add_argument("--commands", action="store_true")
    sys.exit(asyncio.run(main(**vars(parser.parse_args()))))
