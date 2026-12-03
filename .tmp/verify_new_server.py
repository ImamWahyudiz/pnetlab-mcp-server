import asyncio
import json
import os

from pnetlab_mcp_server.server import _get_client


async def main():
    client = _get_client()
    try:
        await client.login()
        session = await client.get_session_info()
        labs = await client.list_labs()
        images = (await client.list_image_details("linux"))[0]["image_options"]
        networks = await client._api_get("/api/list/networks")
        print(json.dumps({
            "session": {k: session.get(k) for k in ("username", "role", "folder", "lab")},
            "labs": labs,
            "images": {name: name in images for name in ("linux-debian-10", "linux-alpine-base-3-20-3")},
            "network_types": list(networks),
            "management_network_type_configured": bool(os.environ.get("PNETLAB_MANAGEMENT_NETWORK_TYPE")),
        }, indent=2))
    finally:
        await client.close()


asyncio.run(main())
