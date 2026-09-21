import asyncio
import os

from pnetlab_mcp_server.client import PNetLabClient, iol_interface_index
from pnetlab_mcp_server.models import AddNodeInput

LAB = "/Praktikum-2-Network-Assessment.unl"


async def main() -> None:
    client = PNetLabClient(
        base_url=os.environ["PNETLAB_HOST"], username=os.environ["PNETLAB_USERNAME"],
        password=os.environ["PNETLAB_PASSWORD"], verify_ssl=False,
    )
    await client.login()
    try:
        nodes = await client.list_nodes(LAB)
        ids = {node["name"]: int(node["id"]) for node in nodes.values()}
        await client.stop_all_nodes(LAB)
        for name in ("AUDITOR-PC", "SERVER-TARGET", "INTERNAL-HOST"):
            await client.delete_node(LAB, ids[name])

        qemu_specs = [
            ("AUDITOR-PC", 100, 180, "Desktop.png"),
            ("SERVER-TARGET", 100, 360, "Server.png"),
            ("INTERNAL-HOST", 920, 360, "Desktop.png"),
        ]
        for name, left, top, icon in qemu_specs:
            await client.add_node(LAB, AddNodeInput(
                lab_path=LAB, template="linux", node_type="qemu", name=name,
                image="linux-debian-10", icon=icon, ram=1024, cpu=1,
                ethernet=1, console="vnc", left=left, top=top,
            ))

        nodes = await client.list_nodes(LAB)
        ids = {node["name"]: int(node["id"]) for node in nodes.values()}
        sw, router = ids["SW-ACCESS"], ids["R1-GATEWAY"]
        await client.connect_p2p(LAB, ids["AUDITOR-PC"], 0, sw, iol_interface_index("e0/0"))
        await client.connect_p2p(LAB, ids["SERVER-TARGET"], 0, sw, iol_interface_index("e0/1"))
        await client.connect_p2p(LAB, ids["INTERNAL-HOST"], 0, router, iol_interface_index("e0/1"))
        print(ids)
    finally:
        await client.close()


if __name__ == "__main__":
    asyncio.run(main())
