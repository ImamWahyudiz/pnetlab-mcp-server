"""Probe the correct list-labs and delete-lab endpoints, safely."""
import asyncio, os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from pnetlab_mcp_server.client import PNetLabClient, PNetLabClientError

RESTORE = "/Your labs from PNETLab Store/claude-test-lab.unl"


async def try_call(c, method, path, body=None):
    try:
        if method == "GET":
            r = await c._client.get(path)
        else:
            r = await c._client.post(path, json=body or {})
        txt = r.text.replace("\n", " ")
        return f"[{r.status_code}] {txt[:160]}"
    except Exception as e:
        return f"ERR {e}"


async def main():
    c = PNetLabClient(base_url=os.environ["PNETLAB_HOST"], username=os.environ["PNETLAB_USERNAME"],
                      password=os.environ["PNETLAB_PASSWORD"],
                      verify_ssl=os.environ.get("PNETLAB_VERIFY_SSL", "true").lower() != "false")
    await c.login()
    print("LIST candidates:")
    for m, p in [("GET", "/api/labs"), ("GET", "/api/labs/"),
                 ("POST", "/store/public/admin/labs/list"),
                 ("GET", "/store/public/admin/labs/data"),
                 ("POST", "/store/public/admin/labs/get")]:
        print(f"  {m} {p} -> {await try_call(c, m, p)}")

    print("\nDELETE test on throwaway 'mcp-selftest':")
    # bind the throwaway lab first so factory/destroy can only hit it
    await c.open_lab("/mcp-selftest.unl")
    print(f"  bound: {c._current_lab}")
    for m, p, b in [("POST", "/api/labs/session/factory/destroy", {"path": "/mcp-selftest.unl"}),
                    ("POST", "/api/labs/session/factory/destroy", {})]:
        print(f"  {m} {p} {b} -> {await try_call(c, m, p, b)}")
        break  # only try the first form; if it worked the lab is gone

    print(f"\nrestore: {RESTORE}")
    try:
        await c.open_lab(RESTORE)
        print("  restored")
    except PNetLabClientError as e:
        print(f"  restore failed (harmless): {e}")
    await c.close()


asyncio.run(main())
