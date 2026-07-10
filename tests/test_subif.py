"""Empirically test whether a re-pushed startup-config makes IOL subinterface
IPs stick after a reload — i.e. can push+reload fix R1, or is live config required?"""
import asyncio, os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from pnetlab_mcp_server.client import PNetLabClient

LAB = "/bgp-vlan-sites.unl"
R1 = 1
CFG = """hostname R1
no ip domain-lookup
interface Ethernet0/0
 no ip address
 no shutdown
interface Ethernet0/0.10
 encapsulation dot1Q 10
 ip address 10.1.10.1 255.255.255.0
 no shutdown
interface Ethernet0/0.20
 encapsulation dot1Q 20
 ip address 10.1.20.1 255.255.255.0
 no shutdown
interface Ethernet0/1
 ip address 172.16.0.1 255.255.255.252
 no shutdown
router bgp 65001
 bgp router-id 1.1.1.1
 neighbor 172.16.0.2 remote-as 65002
 network 10.1.10.0 mask 255.255.255.0
 network 10.1.20.0 mask 255.255.255.0
end
"""


async def main():
    c = PNetLabClient(base_url=os.environ["PNETLAB_HOST"], username=os.environ["PNETLAB_USERNAME"],
                      password=os.environ["PNETLAB_PASSWORD"],
                      verify_ssl=os.environ.get("PNETLAB_VERIFY_SSL", "true").lower() != "false")
    await c.login()
    await c.open_lab(LAB)
    print("re-pushing R1 startup-config (with 'no shutdown' on subifs)...")
    await c.push_node_config(LAB, R1, CFG)
    print("reloading R1 (stop -> start)...")
    await c.stop_node(LAB, R1)
    await asyncio.sleep(4)
    await c.start_node(LAB, R1)

    # wait for boot + config apply
    for i in range(30):
        await asyncio.sleep(8)
        try:
            n = await c.get_node(LAB, R1)
            st = int(n.get("status", 0))
        except Exception:
            st = -1
        print(f"  t+{(i+1)*8:>3}s  status={st}")
        if st == 2 and i >= 6:  # running and ~56s+ elapsed for config to settle
            break

    await asyncio.sleep(10)
    await c.export_node_config(LAB, R1)
    cfg = await c.get_node_config(LAB, R1)
    has10 = "ip address 10.1.10.1" in cfg
    has20 = "ip address 10.1.20.1" in cfg
    print("\n--- R1 subinterface lines after reload ---")
    for line in cfg.splitlines():
        if "0/0.10" in line or "0/0.20" in line or "10.1.10.1" in line or "10.1.20.1" in line or ("Ethernet0/0.1" in line):
            print("  ", line.strip())
    print(f"\nRESULT: subif .10 IP stuck: {has10} | .20 IP stuck: {has20}")
    print("=> PUSH+RELOAD FIXES IT" if (has10 and has20) else "=> PUSH+RELOAD does NOT stick -> live/console config required")
    await c.close()

asyncio.run(main())
