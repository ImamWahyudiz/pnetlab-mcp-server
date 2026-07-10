import asyncio, os, sys, json
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from pnetlab_mcp_server.client import PNetLabClient

RESTORE = "/Your labs from PNETLab Store/claude-test-lab.unl"


async def main():
    c = PNetLabClient(base_url=os.environ["PNETLAB_HOST"], username=os.environ["PNETLAB_USERNAME"],
                      password=os.environ["PNETLAB_PASSWORD"],
                      verify_ssl=os.environ.get("PNETLAB_VERIFY_SSL", "true").lower() != "false")
    await c.login()
    await c.open_lab("/mcp-selftest.unl")

    auth = (await c._client.get("/api/auth")).json()
    print("AUTH data keys:", list((auth.get("data") or {}).keys()))
    print("AUTH data:", json.dumps(auth.get("data"), default=str)[:400])

    topo = (await c._client.get("/api/labs/session/topology")).json()
    info = (topo.get("data") or {}).get("labinfo", {})
    print("LABINFO:", json.dumps(info, default=str)[:400])

    # candidate lab_session values
    cand = {}
    for src in (auth.get("data") or {}, info):
        for k in ("lab_session", "session", "id", "lab", "lab_session_id", "lid"):
            if isinstance(src, dict) and k in src:
                cand[k] = src[k]
    print("CANDIDATE lab_session values:", cand)

    for name, val in cand.items():
        r = await c._client.post("/api/labs/session/factory/destroy", json={"lab_session": val})
        print(f"  destroy(lab_session={name}={val!r}) -> [{r.status_code}] {r.text[:120]}")
        if r.status_code < 300 and '"status":"success"' in r.text:
            print("  >>> DESTROY SUCCEEDED with", name)
            break

    try:
        await c.open_lab(RESTORE); print("restored", RESTORE)
    except Exception as e:
        print("restore note:", e)
    await c.close()

asyncio.run(main())
