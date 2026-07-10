import asyncio, os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from pnetlab_mcp_server.client import PNetLabClient


async def hit(c, method, path, **kw):
    try:
        r = await c._client.request(method, path, **kw)
        t = r.text.replace("\n", " ")
        return f"[{r.status_code}] {t[:220]}"
    except Exception as e:
        return f"ERR {type(e).__name__}: {e}"


async def main():
    c = PNetLabClient(base_url=os.environ["PNETLAB_HOST"], username=os.environ["PNETLAB_USERNAME"],
                      password=os.environ["PNETLAB_PASSWORD"],
                      verify_ssl=os.environ.get("PNETLAB_VERIFY_SSL", "true").lower() != "false")
    await c.login()
    folder = "/Your labs from PNETLab Store"
    candidates = [
        ("GET", "/api/labs", {"params": {"path": "/"}}),
        ("GET", "/api/labs", {"params": {"path": folder}}),
        ("GET", "/api/labs/", {"params": {"path": "/"}}),
        ("GET", "/api/folders/", None),
        ("GET", "/api/folders" + folder, None),
        ("POST", "/api/labs", {"json": {"path": "/"}}),
        ("GET", "/api/labs/session/folders", None),
        ("GET", "/api/list/folders/", None),
        ("GET", "/store/public/admin/labs/tree", None),
        ("POST", "/store/public/admin/labs/tree", {"json": {"path": "/"}}),
    ]
    for m, p, kw in candidates:
        print(f"{m:5} {p:45} {await hit(c, m, p, **(kw or {}))}")
    await c.close()

asyncio.run(main())
