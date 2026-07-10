import asyncio, os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from pnetlab_mcp_server.client import PNetLabClient


async def hit(c, method, path, **kw):
    try:
        r = await c._client.request(method, path, **kw)
        return r.status_code, r.text
    except Exception as e:
        return "ERR", f"{type(e).__name__}: {e}"


async def main():
    c = PNetLabClient(base_url=os.environ["PNETLAB_HOST"], username=os.environ["PNETLAB_USERNAME"],
                      password=os.environ["PNETLAB_PASSWORD"],
                      verify_ssl=os.environ.get("PNETLAB_VERIFY_SSL", "true").lower() != "false")
    await c.login()
    # bind a session (open the running lab) so /session/* endpoints work
    await c.open_lab("/bgp-vlan-sites.unl")
    print("session bound to:", c._current_lab)
    for m, p, kw in [
        ("GET", "/api/labs/session/folders", {}),
        ("GET", "/api/labs/session/folders", {"params": {"path": "/"}}),
        ("GET", "/api/labs/session/folders/", {"params": {"path": "/"}}),
        ("GET", "/api/labs/session/folders", {"params": {"path": "/Your labs from PNETLab Store"}}),
        ("GET", "/api/labs/session/labs", {}),
    ]:
        s, t = await hit(c, m, p, **kw)
        print(f"\n--- {m} {p} {kw.get('params','')} -> [{s}]")
        print(str(t)[:900].replace("\n", " "))
    await c.close()

asyncio.run(main())
