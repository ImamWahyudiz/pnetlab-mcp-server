import asyncio
import json
import os

from pnetlab_mcp_server.client import PNetLabClient, iol_interface_index
from pnetlab_mcp_server.models import AddNodeInput

LAB_NAME = "Praktikum-2-Network-Assessment"
LAB_PATH = f"/{LAB_NAME}.unl"


async def main() -> None:
    client = PNetLabClient(
        base_url=os.environ["PNETLAB_HOST"],
        username=os.environ["PNETLAB_USERNAME"],
        password=os.environ["PNETLAB_PASSWORD"],
        verify_ssl=os.environ.get("PNETLAB_VERIFY_SSL", "true").lower() != "false",
    )
    await client.login()
    try:
        labs = await client.list_labs("/")
        if LAB_NAME + ".unl" in {item.get("name") for item in labs.get("labs", [])}:
            raise RuntimeError(f"Lab {LAB_PATH} sudah ada; tidak ditimpa.")

        await client.create_lab(
            name=LAB_NAME,
            path="/",
            author="Codex",
            description="Praktikum 2 audit dan baseline jaringan eksisting",
        )

        specs = [
            AddNodeInput(lab_path=LAB_PATH, template="docker", node_type="docker",
                         name="AUDITOR-PC", image="nicolaka/netshoot:latest",
                         icon="Desktop.png", ram=256, cpu=1, ethernet=1, left=100, top=180),
            AddNodeInput(lab_path=LAB_PATH, template="l2_iol", node_type="iol",
                         name="SW-ACCESS", image="l2_iol-high_iron_20190423.bin",
                         icon="Switch-Green.png", ram=256, ethernet=1, left=380, top=240),
            AddNodeInput(lab_path=LAB_PATH, template="l3_iol", node_type="iol",
                         name="R1-GATEWAY", image="l3_iol-157_3_May_2018.bin",
                         icon="Router Blue.png", ram=256, ethernet=1, left=650, top=240),
            AddNodeInput(lab_path=LAB_PATH, template="docker", node_type="docker",
                         name="SERVER-TARGET", image="praktikum2/server-target:latest",
                         icon="Server.png", ram=256, cpu=1, ethernet=1, left=100, top=360),
            AddNodeInput(lab_path=LAB_PATH, template="docker", node_type="docker",
                         name="INTERNAL-HOST", image="nicolaka/netshoot:latest",
                         icon="Desktop.png", ram=128, cpu=1, ethernet=1, left=920, top=360),
        ]
        for spec in specs:
            await client.add_node(LAB_PATH, spec)

        nodes = await client.list_nodes(LAB_PATH)
        ids = {node["name"]: int(node["id"]) for node in nodes.values()}

        await client.connect_p2p(LAB_PATH, ids["AUDITOR-PC"], 0,
                                 ids["SW-ACCESS"], iol_interface_index("e0/0"))
        await client.connect_p2p(LAB_PATH, ids["SERVER-TARGET"], 0,
                                 ids["SW-ACCESS"], iol_interface_index("e0/1"))
        await client.connect_p2p(LAB_PATH, ids["R1-GATEWAY"], iol_interface_index("e0/0"),
                                 ids["SW-ACCESS"], iol_interface_index("e0/2"))
        await client.connect_p2p(LAB_PATH, ids["INTERNAL-HOST"], 0,
                                 ids["R1-GATEWAY"], iol_interface_index("e0/1"))

        nat = await client._api_post("/api/labs/session/networks/add", {
            "count": 1, "name": "NAT-INTERNET", "type": "nat0",
            "left": 650, "top": 60, "visibility": 1, "postfix": 0,
        })
        networks = await client.list_networks(LAB_PATH)
        nat_id = next(int(k) for k, v in networks.items() if v.get("type") == "nat0")
        await client._api_post("/api/labs/session/interfaces/edit", {
            "node_id": ids["R1-GATEWAY"],
            "data": {str(iol_interface_index("e0/2")): nat_id},
        })

        switch_config = """!
hostname SW-ACCESS
no ip domain-lookup
vtp mode transparent
spanning-tree mode pvst
interface range Ethernet0/0 - 2
 switchport mode access
 switchport access vlan 1
 spanning-tree portfast
 no shutdown
!
end
"""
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
        docker_configs = {
            "AUDITOR-PC": """ip addr flush dev eth1
ip addr add 192.168.10.10/24 dev eth1
ip link set eth1 up
ip route replace default via 192.168.10.1
""",
            "SERVER-TARGET": """ip addr flush dev eth1
ip addr add 192.168.10.20/24 dev eth1
ip link set eth1 up
ip route replace default via 192.168.10.1
""",
            "INTERNAL-HOST": """ip addr flush dev eth1
ip addr add 10.10.10.50/24 dev eth1
ip link set eth1 up
ip route replace default via 10.10.10.1
""",
        }
        await client.push_node_config(LAB_PATH, ids["SW-ACCESS"], switch_config)
        await client.push_node_config(LAB_PATH, ids["R1-GATEWAY"], router_config)
        for name, config in docker_configs.items():
            await client.push_node_config(LAB_PATH, ids[name], config)

        print(json.dumps({"lab": LAB_PATH, "nodes": ids, "nat_id": nat_id}, indent=2))
    finally:
        await client.close()


if __name__ == "__main__":
    asyncio.run(main())
