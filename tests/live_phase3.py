"""Phase-3 live test: drive PNetLabClient through a full lifecycle against a
real PNETLab box, in a throwaway lab, then clean up and restore the prior lab.

Run:  python tests/live_phase3.py
Creds/host come from PNETLAB_* env vars.
"""

import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from pnetlab_mcp_server.client import PNetLabClient, PNetLabClientError  # noqa: E402
from pnetlab_mcp_server.models import AddNodeInput  # noqa: E402

RESTORE_LAB = "/Your labs from PNETLab Store/claude-test-lab.unl"
TEST_LAB = "mcp-selftest"


def ok(msg):
    print(f"  ✓ {msg}")


def fail(msg):
    print(f"  ✗ {msg}")


async def main():
    c = PNetLabClient(
        base_url=os.environ["PNETLAB_HOST"],
        username=os.environ["PNETLAB_USERNAME"],
        password=os.environ["PNETLAB_PASSWORD"],
        verify_ssl=os.environ.get("PNETLAB_VERIFY_SSL", "true").lower() != "false",
    )
    results = {}
    try:
        print("[1] login")
        await c.login()
        ok("authenticated")
        results["login"] = True

        print("[2] list_node_templates")
        tmpls = await c.list_node_templates()
        ok(f"{len(tmpls)} installed templates (vpcs? {'vpcs' in tmpls}, iol-l3? {'i86bi_linux_l3' in tmpls})")
        results["templates"] = len(tmpls)

        print(f"[3] create_lab '{TEST_LAB}'")
        await c.create_lab(name=TEST_LAB, path="/", description="MCP self-test")
        ok(f"created + bound (current lab = {c._current_lab})")
        lab_path = c._current_lab

        print("[4] add_node PC1 (vpcs)")
        await c.add_node(lab_path, AddNodeInput(
            lab_path=lab_path, template="vpcs", node_type="vpcs", name="PC1",
            icon="Desktop.png", ram=128, ethernet=1, left=100, top=150))
        ok("PC1 added")

        print("[5] add_node R1 (iol l3)")
        await c.add_node(lab_path, AddNodeInput(
            lab_path=lab_path, template="i86bi_linux_l3", node_type="iol", name="R1",
            image="i86bi_linux_l3-L3-ADVENTERPRISEK9-M-15.4-2T.bin",
            icon="Router.png", ram=1024, ethernet=1, left=350, top=150))
        ok("R1 added")

        print("[6] list_nodes")
        nodes = await c.list_nodes(lab_path)
        by_name = {n["name"]: int(n["id"]) for n in nodes.values()}
        ok(f"nodes: {by_name}")
        pc1, r1 = by_name["PC1"], by_name["R1"]

        print("[7] connect_nodes  PC1.eth0 (0)  <->  R1.e0/0 (name->0)")
        from pnetlab_mcp_server.client import iol_interface_index
        await c.connect_p2p(lab_path, pc1, iol_interface_index(0), r1, iol_interface_index("e0/0"))
        links = await c._api_get("/api/labs/session/links")
        ok(f"link created; ethernet links = {links.get('ethernet') if isinstance(links, dict) else links}")

        print("[8] push_config to R1")
        await c.push_node_config(lab_path, r1, "hostname R1\ninterface Ethernet0/0\n ip address 10.9.9.1 255.255.255.0\n no shutdown\nend\n")
        cfg = await c.get_node_config(lab_path, r1)
        ok(f"config stored + read back ({len(cfg)} chars, has hostname: {'hostname R1' in cfg})")

        print("[9] start R1")
        await c.start_node(lab_path, r1)
        node = await c.get_node(lab_path, r1)
        ok(f"R1 status={node.get('status')} (2=running) console={node.get('url')}")

        print("[10] stop_all")
        await c.stop_all_nodes(lab_path)
        ok("all nodes stopped")

        print(f"[11] delete_lab '{TEST_LAB}' (tests store-admin endpoint)")
        try:
            await c.delete_lab(lab_path)
            ok("delete_lab succeeded")
            results["delete_lab"] = "OK"
        except PNetLabClientError as exc:
            fail(f"delete_lab endpoint needs fixing: {exc}")
            results["delete_lab"] = f"PENDING: {exc}"

        print("[12] list_labs (tests store-admin endpoint)")
        try:
            labs = await c.list_labs("/")
            ok(f"list_labs returned: {str(labs)[:160]}")
            results["list_labs"] = "OK"
        except PNetLabClientError as exc:
            fail(f"list_labs endpoint needs fixing: {exc}")
            results["list_labs"] = f"PENDING: {exc}"

        print(f"[13] restore prior lab: {RESTORE_LAB}")
        try:
            await c.open_lab(RESTORE_LAB)
            ok("restored account's active lab")
        except PNetLabClientError as exc:
            fail(f"could not restore (harmless): {exc}")

        print("\nRESULT SUMMARY:", results)
        print("CORE LIFECYCLE: PASS" if results.get("login") and results.get("templates") else "CORE: CHECK")
    finally:
        await c.close()


if __name__ == "__main__":
    asyncio.run(main())
