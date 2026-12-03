"""Read available management network types and the current lab, without creating nodes."""
import asyncio
import json

from pnetlab_mcp_server.server import _get_client


async def main():
    client = _get_client()
    try:
        await client.login()
        print(json.dumps({"network_types": await client._api_get("/api/list/networks")}))
        topo = await client._api_get("/api/labs/session/topology")
        print(json.dumps({"networks": topo.get("networks"), "linux": {
            nid: {key: node.get(key) for key in ("id", "name", "image", "ethernets")}
            for nid, node in topo.get("nodes", {}).items() if node.get("template") == "linux"
        }}, indent=2))
    finally:
        await client.close()


if __name__ == "__main__":
    asyncio.run(main())
