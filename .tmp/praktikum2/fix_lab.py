import asyncio
import os

from pnetlab_mcp_server.client import PNetLabClient, iol_interface_index
from pnetlab_mcp_server.models import AddNodeInput

LAB = "/Praktikum-2-Network-Assessment.unl"


def docker_config(address: str, gateway: str) -> str:
    return (
        "sh -c 'i=$(ip -o link show | sed -n \"3{s/^[0-9]*: //;s/@.*//;p}\"); "
        f"ip addr flush dev \"$i\"; ip addr add {address} dev \"$i\"; "
        f"ip link set \"$i\" up; ip route replace default via {gateway}'\n"
    )


async def main() -> None:
    c = PNetLabClient(
        base_url=os.environ["PNETLAB_HOST"], username=os.environ["PNETLAB_USERNAME"],
        password=os.environ["PNETLAB_PASSWORD"], verify_ssl=False,
    )
    await c.login()
    try:
        nodes = await c.list_nodes(LAB)
        ids = {n["name"]: int(n["id"]) for n in nodes.values()}
        await c.delete_node(LAB, ids["R1-GATEWAY"])
        await c.add_node(LAB, AddNodeInput(
            lab_path=LAB, template="l3_iol", node_type="iol", name="R1-GATEWAY",
            image="i86bi_linux_l3-L3-ADVENTERPRISEK9-M-15.4-2T.bin",
            icon="Router Blue.png", ram=1024, ethernet=1, left=650, top=240,
        ))
        nodes = await c.list_nodes(LAB)
        ids = {n["name"]: int(n["id"]) for n in nodes.values()}
        router = ids["R1-GATEWAY"]

        await c.connect_p2p(LAB, router, iol_interface_index("e0/0"),
                            ids["SW-ACCESS"], iol_interface_index("e0/2"))
        await c.connect_p2p(LAB, ids["INTERNAL-HOST"], 0,
                            router, iol_interface_index("e0/1"))
        networks = await c.list_networks(LAB)
        nat_id = next(int(k) for k, v in networks.items() if v.get("type") == "nat0")
        await c._api_post("/api/labs/session/interfaces/edit", {
            "node_id": router, "data": {str(iol_interface_index("e0/2")): nat_id},
        })

        router_config = """!
hostname R1-GATEWAY
no ip domain-lookup
ip routing
interface Ethernet0/0
 description LAN_AUDIT
 ip address 192.168.10.1 255.255.255.0
 ip nat inside
 no shutdown
interface Ethernet0/1
 description INTERNAL_LAN
 ip address 10.10.10.1 255.255.255.0
 ip nat inside
 no shutdown
interface Ethernet0/2
 description WAN_NAT_PNETLAB
 ip address dhcp
 ip nat outside
 no shutdown
access-list 1 permit 192.168.10.0 0.0.0.255
access-list 1 permit 10.10.10.0 0.0.0.255
ip nat inside source list 1 interface Ethernet0/2 overload
line con 0
 exec-timeout 0 0
 logging synchronous
end
"""
        await c.push_node_config(LAB, router, router_config)
        await c.push_node_config(LAB, ids["AUDITOR-PC"], docker_config("192.168.10.10/24", "192.168.10.1"))
        await c.push_node_config(LAB, ids["SERVER-TARGET"], docker_config("192.168.10.20/24", "192.168.10.1"))
        await c.push_node_config(LAB, ids["INTERNAL-HOST"], docker_config("10.10.10.50/24", "10.10.10.1"))

        for name in ("AUDITOR-PC", "SERVER-TARGET", "INTERNAL-HOST"):
            await c.stop_node(LAB, ids[name])
            await c.wipe_node(LAB, ids[name])
        print(ids)
    finally:
        await c.close()


if __name__ == "__main__":
    asyncio.run(main())
