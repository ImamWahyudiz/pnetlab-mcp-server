import asyncio, os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from pnetlab_mcp_server.client import PNetLabClient

LAB = "/bgp-vlan-sites.unl"


async def main():
    c = PNetLabClient(base_url=os.environ["PNETLAB_HOST"], username=os.environ["PNETLAB_USERNAME"],
                      password=os.environ["PNETLAB_PASSWORD"],
                      verify_ssl=os.environ.get("PNETLAB_VERIFY_SSL", "true").lower() != "false")
    await c.login()
    await c.open_lab(LAB)
    before = await c.get_node_config(LAB, 1)
    print(f"R1 stored config BEFORE export: {len(before)} chars")

    cands = [
        ("GET",  "/api/labs/session/nodes/export", {"params": {"id": 1}}),
        ("POST", "/api/labs/session/nodes/export", {"json": {"id": 1}}),
        ("PUT",  "/api/labs/session/nodes/export", {"json": {"id": 1}}),
        ("GET",  "/api/labs/session/nodes/export", {}),                       # export-all?
        ("POST", "/api/labs/session/nodes/export", {"json": {"id": [1]}}),
        ("GET",  "/api/labs/session/export",       {"params": {"id": 1}}),
    ]
    winner = None
    for m, p, kw in cands:
        try:
            r = await c._client.request(m, p, **kw)
            body = r.text.replace("\n", " ")[:110]
            print(f"  {m:5} {p} {kw.get('params') or kw.get('json') or ''} -> [{r.status_code}] {body}")
            if r.status_code < 300 and '"status":"success"' in r.text and winner is None:
                winner = (m, p, kw)
        except Exception as e:
            print(f"  {m:5} {p} ERR {e}")

    if winner:
        await asyncio.sleep(2)
        after = await c.get_node_config(LAB, 1)
        grew = len(after) > len(before)
        print(f"\nWINNER: {winner[0]} {winner[1]} {winner[2].get('params') or winner[2].get('json')}")
        print(f"R1 stored config AFTER export: {len(after)} chars  (grew: {grew})")
        print("First 200 chars after:", after[:200].replace("\n", " "))
    else:
        print("\nNo export form returned success.")
    await c.close()

asyncio.run(main())
