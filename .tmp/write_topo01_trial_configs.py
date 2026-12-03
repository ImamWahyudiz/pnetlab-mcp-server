"""Fixed test artifacts for MCP capability validation, not compiler output."""
from pathlib import Path

OUT = Path("artifacts/topo01-configs")
OUT.mkdir(parents=True, exist_ok=True)
links = {
    "R1": [("Ethernet0/0", "10.1.0.1", "255.255.255.0", None),
           ("Ethernet0/1", "10.0.12.1", "255.255.255.252", 10),
           ("Ethernet0/2", "10.0.14.1", "255.255.255.252", 100)],
    "R2": [("Ethernet0/0", "10.0.12.2", "255.255.255.252", 10),
           ("Ethernet0/1", "10.0.23.1", "255.255.255.252", 10)],
    "R3": [("Ethernet0/0", "10.3.0.1", "255.255.255.0", None),
           ("Ethernet0/1", "10.0.23.2", "255.255.255.252", 10),
           ("Ethernet0/2", "10.0.43.2", "255.255.255.252", 100)],
    "R4": [("Ethernet0/0", "10.0.14.2", "255.255.255.252", 100),
           ("Ethernet0/1", "10.0.43.1", "255.255.255.252", 100)],
}
networks = {
    "R1": ["10.1.0.0 0.0.0.255", "10.0.12.0 0.0.0.3", "10.0.14.0 0.0.0.3"],
    "R2": ["10.0.12.0 0.0.0.3", "10.0.23.0 0.0.0.3"],
    "R3": ["10.3.0.0 0.0.0.255", "10.0.23.0 0.0.0.3", "10.0.43.0 0.0.0.3"],
    "R4": ["10.0.14.0 0.0.0.3", "10.0.43.0 0.0.0.3"],
}
for scenario in ("ospf", "acl"):
    for index, (router, interfaces) in enumerate(links.items(), start=1):
        lines = [f"hostname {router}", "no ip domain-lookup", "ip routing",
                 "interface Loopback0", f" ip address 10.255.{index}.{index} 255.255.255.255",
                 " no shutdown", "!"]
        for name, ip, mask, cost in interfaces:
            lines.extend([f"interface {name}", f" ip address {ip} {mask}", " no shutdown"])
            if cost is not None:
                lines.append(f" ip ospf cost {cost}")
            if scenario == "acl" and router == "R1" and name == "Ethernet0/0":
                lines.append(" ip access-group ACL04 in")
            lines.append("!")
        lines += ["router ospf 1", f" router-id 10.255.{index}.{index}"]
        lines += [f" network {network} area 0" for network in networks[router]]
        lines += [f" network 10.255.{index}.{index} 0.0.0.0 area 0", "!"]
        if scenario == "acl" and router == "R1":
            lines += ["ip access-list extended ACL04",
                      " permit tcp host 10.1.0.10 10.3.0.0 0.0.0.255 eq 22",
                      " deny tcp host 10.1.0.20 10.3.0.0 0.0.0.255 eq 22",
                      " permit ip any any", "!"]
        (OUT / f"{scenario}-{router}.cfg").write_text("\n".join(lines) + "\n",
                                                     encoding="utf-8", newline="\n")
