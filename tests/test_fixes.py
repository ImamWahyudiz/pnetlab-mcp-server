import asyncio, os, sys, json
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from pnetlab_mcp_server.client import PNetLabClient
from pnetlab_mcp_server.models import AddNodeInput

BGP = "/bgp-vlan-sites.unl"


async def main():
    c = PNetLabClient(base_url=os.environ["PNETLAB_HOST"], username=os.environ["PNETLAB_USERNAME"],
                      password=os.environ["PNETLAB_PASSWORD"],
                      verify_ssl=os.environ.get("PNETLAB_VERIFY_SSL", "true").lower() != "false")
    await c.login()

    # ---- #3: add_node trim ----
    print("=== TEST #3: add_node compact output ===")
    await c.create_lab(name="mcp-trimtest", path="/")
    res = await c.add_node("/mcp-trimtest.unl", AddNodeInput(
        lab_path="/mcp-trimtest.unl", template="vpcs", node_type="vpcs", name="TP1",
        icon="Desktop.png", ram=128, ethernet=1))
    js = json.dumps(res)
    print("  returned:", js)
    ok3 = isinstance(res, dict) and "id" in res and "nodes" not in res and len(js) < 400
    print(f"  -> compact? {ok3}  ({len(js)} chars, was ~10000+ before)")
    # cleanup throwaway
    info = await c.get_session_info()
    await c._api_post("/api/labs/session/factory/destroy", {"lab_session": info.get("lab")})
    await c._client.request("DELETE", "/api/labs", json={"path": "/mcp-trimtest.unl"})
    print("  throwaway lab torn down + file deleted")

    # ---- #2: export_config ----
    print("\n=== TEST #2: export_config on running bgp lab ===")
    await c.open_lab(BGP)
    before = len(await c.get_node_config(BGP, 1))
    r = await c.export_node_config(BGP, 1)
    after = len(await c.get_node_config(BGP, 1))
    print(f"  export R1 -> {r}")
    print(f"  R1 startup-config: {before} -> {after} chars (contains running-config: {after > 600})")
    ok2a = isinstance(r, dict) or after >= before

    print("  export ALL running nodes:")
    allres = await c.export_all_configs(BGP)
    print(f"   -> {allres}")
    ok2b = isinstance(allres, dict) and len(allres.get("exported", [])) >= 4  # at least the 4 IOS nodes

    print(f"\nRESULTS: trim={ok3}  export_one={ok2a}  export_all={ok2b}")
    print("ALL PASS" if (ok3 and ok2a and ok2b) else "CHECK ABOVE")
    await c.close()

asyncio.run(main())
