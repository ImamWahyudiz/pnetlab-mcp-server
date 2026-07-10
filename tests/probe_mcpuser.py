"""Check whether mcp-user exists and can access admin's labs + consoles."""
import asyncio, os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from pnetlab_mcp_server.client import PNetLabClient, PNetLabClientError

LAB = "/bgp-vlan-sites.unl"


async def main():
    c = PNetLabClient(base_url=os.environ["PNETLAB_HOST"], username="mcp-user",
                      password=os.environ["PNETLAB_PASSWORD"],
                      verify_ssl=os.environ.get("PNETLAB_VERIFY_SSL", "true").lower() != "false")
    try:
        await c.login()
        print("[login] OK as mcp-user")
    except PNetLabClientError as e:
        print("[login] FAILED:", e)
        print(">> mcp-user does not exist / wrong password — needs creating.")
        await c.close()
        return

    info = await c.get_session_info()
    print("  role:", info.get("role"), "(0=admin) folder:", info.get("folder"))

    try:
        await c.open_lab(LAB)
        nodes = await c.list_nodes(LAB)
        print(f"[open_lab] OK — sees {len(nodes)} nodes in bgp-vlan-sites")
    except PNetLabClientError as e:
        print("[open_lab] FAILED (can't access admin's lab):", e)
        await c.close()
        return

    try:
        cfg = await c.get_node_config(LAB, 1)
        print(f"[get_config] OK — R1 config {len(cfg)} chars")
    except PNetLabClientError as e:
        print("[get_config] FAILED:", e)

    try:
        link = await c._api_get("/api/labs/session/console_guac_link", params={"node_id": 1})
        print("[console_link] OK ->", str(link)[:50], "...")
    except PNetLabClientError as e:
        print("[console_link] FAILED:", e)

    await c.close()

asyncio.run(main())
