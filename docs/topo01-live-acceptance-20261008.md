# TOPO-01 MCP live acceptance — 2026-10-09

The isolated lab `/topo01-mcp-trial-20261008.unl` on PNETLab `192.168.202.131`
contains R1–R4 (Cisco IOL), Host-A1/A2 and Host-C1/C2 (Debian 10), two LAN
bridges, and both R1–R3 paths through R2 and R4. Its eight nodes were running
together for the final probes. All lab changes and network evidence below were
obtained through the local MCP stdio server; Praktikum 4 was not changed.

The PNET VM was increased from 4 GB to 7 GB RAM before the full trial. Debian
guests use TCG because nested KVM is unavailable. The test configurations in
`artifacts/topo01-configs/` are fixed trial artifacts with recorded SHA-256;
they are not outputs from the research compiler. The evaluator/oracle remains
outside MCP, so the observations below are evidence, not MCP-issued verdicts.

| Operation | Evidence and observation |
| --- | --- |
| Inventory | `artifacts/topo01-environment-20261009.json`, operation `2207befb-cfd3-44f9-bc3e-1016fe41af34`: eight nodes, interfaces, links, status, image IDs and measured versions. IOS 15.7(3)M2 and Debian GNU/Linux 10 (buster) were read from live text. |
| OSPF baseline | `reset_trial` operation `2e303098-77cd-4702-88e3-2a203989d63f`: R1–R4 all `ready`. Each artifact hash matched startup-config readback byte-for-byte; `show version` completed after boot. |
| OSPF and path | `artifacts/topo01-ospf-evidence-20261009.json`: R1/R3 command bundles completed, four A1/A2→C1/C2 pings each received 2/2 replies. R1 saw R2 and R4 `FULL`, learned `10.3.0.0/24` via R2 (`10.0.12.2`, metric 30). Numeric traceroute A1→C1 completed with hops `10.1.0.1 → 10.0.12.2 → 10.0.23.2 → 10.3.0.10`. |
| ACL baseline | `reset_trial` operation `2f799436-e5ac-4fe9-934a-02d0bbad6999`: R1–R4 all `ready`, startup readback byte-exact. |
| ACL probes | `artifacts/topo01-acl-evidence-20261009.json`: four pings each received 2/2 replies. TCP/22 A1→C1/C2 `connected`; A2→C1/C2 `unreachable`. Every probe completed with raw SSH output. C1/C2 service checks confirmed listeners on their experiment addresses. |
| ACL state | R1 running-config and `show ip interface` confirm ACL04 inbound on Ethernet0/0. Post-probe `show access-lists` shows permit A1 TCP/22 8 matches, deny A2 TCP/22 2 matches, and permit other IP 357 matches. R1/R3 router bundles completed. |
| Backup | `artifacts/topo01-trial-final-20261009.zip` exported through MCP (59,146 bytes). Raw per-operation logs are under `artifacts/executions/`. |
| Reboot recovery | `artifacts/topo01-reboot-20261009.json`: C2 boot ID changed; MCP rediscovered its SSH endpoint, verified the management default route stayed absent, restored `10.3.0.20/24` on `ens3`, and observed A1→C2 ping `reachable` and TCP/22 `connected`. |

Debian management rediscovery now checks the pinned SSH key **and** the guest's
QEMU UUID, because stock Debian clones share the same SSH host key. After a
reboot, MCP detected a DHCP default route on the management NIC and reported
`requires_action`; it did not run probes in that state. MCP applied a persistent
NetworkManager profile that ignores DHCP routes, removed the existing route,
re-established each experiment gateway, and verified on a fresh MCP session
that all four hosts returned `ready`. Probe traffic was bound to `ens3` and the
LAN source address. The PNET node IDs remain lab-local runtime identifiers.

The live test verifies that MCP can collect the minimum TOPO-01 evidence for
REACH-01, OSPF-04 and ACL-04. A deterministic assurance/oracle evaluator still
needs to consume the raw manifests and decide PASS/FAIL for research runs.
