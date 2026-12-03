"""Operator-side MCP-only live trial driver. Never talks to PNET directly."""
import asyncio
import hashlib
import base64
import json
import sys
from datetime import timedelta
from pathlib import Path

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

ROOT = Path(__file__).resolve().parents[1]
LAB = "/topo01-mcp-trial-20261008.unl"
STATE = ROOT / "artifacts" / "executions" / "topo01-full-state.json"


def data(result):
    if result.structuredContent is not None:
        value = result.structuredContent
        while isinstance(value, dict) and set(value) == {"result"}:
            value = value["result"]
        if isinstance(value, str) and value.startswith("{"):
            try:
                return json.loads(value)
            except json.JSONDecodeError:
                pass
        return value
    parts = [part.text for part in result.content if part.type == "text"]
    if len(parts) == 1:
        try:
            return json.loads(parts[0])
        except json.JSONDecodeError:
            return parts[0]
    return parts


def object_value(value):
    if isinstance(value, list) and len(value) == 1:
        value = value[0]
    if isinstance(value, str) and value.startswith("{"):
        return json.loads(value)
    return value


async def main():
    params = StdioServerParameters(command=sys.executable,
                                   args=["-m", "pnetlab_mcp_server"], cwd=ROOT)
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()

        async def call(tool_name, **kwargs):
            result = await session.call_tool(tool_name, kwargs,
                                             read_timeout_seconds=timedelta(seconds=420))
            for part in result.content:
                if part.type == "image":
                    target = ROOT / ".tmp" / "topo01-console.png"
                    target.write_bytes(base64.b64decode(part.data))
                    print(json.dumps({"console_image": str(target)}), flush=True)
            obj = data(result)
            if result.isError:
                raise RuntimeError(f"{tool_name}: {obj}")
            return obj

        action = sys.argv[1]
        if action == "inventory":
            result = await call("get_lab", lab_path=LAB)
            print(json.dumps(result, ensure_ascii=False))
        elif action == "images":
            print(json.dumps(await call("list_image_details", template="iol")))
        elif action == "create":
            lab = await call("get_lab", lab_path=LAB)
            parsed = json.loads(lab) if isinstance(lab, str) else lab
            nodes = parsed.get("nodes", {})
            by_name = {node["name"]: int(nid) for nid, node in nodes.items()}
            for name in ("R2", "R3", "R4"):
                if name not in by_name:
                    output = await call("add_node", lab_path=LAB, template="iol",
                                        node_type="iol", name=name,
                                        image="i86bi_Linux-L3-AdvEnterpriseK9-M2_157_3_May_2018.bin",
                                        ethernet=4, config="1")
                    print(json.dumps({"add": name, "result": output}), flush=True)
            for name in ("Host-A2", "Host-C1", "Host-C2"):
                lab = await call("get_lab", lab_path=LAB)
                parsed = json.loads(lab) if isinstance(lab, str) else lab
                by_name = {node["name"]: int(nid) for nid, node in parsed["nodes"].items()}
                if name not in by_name:
                    result = await call("create_linux_node", lab_path=LAB, name=name,
                                        ram=768, acceleration="tcg")
                    print(json.dumps({"add": name, "result": result}), flush=True)
            lab = await call("get_lab", lab_path=LAB)
            parsed = json.loads(lab) if isinstance(lab, str) else lab
            by_name = {node["name"]: int(nid) for nid, node in parsed["nodes"].items()}
            STATE.write_text(json.dumps({"lab": LAB, "nodes": by_name}, indent=2))
            print(STATE.read_text(), flush=True)
        elif action == "wire":
            state = json.loads(STATE.read_text())
            n = state["nodes"]
            before = await call("get_lab", lab_path=LAB)
            old = before["nodes"][str(n["R1"])]["ethernets"]["0"]["network_id"]
            if int(old):
                print(json.dumps({"disconnect_old_A": await call(
                    "disconnect_nodes", lab_path=LAB, node_id=n["R1"],
                    node_interface="e0/0")}), flush=True)
            for left, li, right, ri in [
                ("R1", "e0/1", "R2", "e0/0"),
                ("R2", "e0/1", "R3", "e0/1"),
                ("R1", "e0/2", "R4", "e0/0"),
                ("R4", "e0/1", "R3", "e0/2"),
            ]:
                print(json.dumps({"link": [left, right], "result": await call(
                    "connect_nodes", lab_path=LAB, node1_id=n[left], node1_interface=li,
                    node2_id=n[right], node2_interface=ri)}), flush=True)
            for lan, members in [("LAN-A", [("R1", "e0/0"), ("Host-A1", "0"),
                                              ("Host-A2", "0")]),
                                 ("LAN-C", [("R3", "e0/0"), ("Host-C1", "0"),
                                              ("Host-C2", "0")])]:
                bridge = await call("create_bridge_network", lab_path=LAB, name=lan)
                bridge_id = bridge["network_id"]
                for name, interface in members:
                    result = await call("attach_interface_to_network", lab_path=LAB,
                                        node_id=n[name], node_interface=interface,
                                        network_id=bridge_id)
                    print(json.dumps({"attach": [lan, name], "result": result}), flush=True)
        elif action == "call":
            name = sys.argv[2]
            kwargs = json.loads(sys.argv[3])
            result = await call(name, **kwargs)
            print(json.dumps(result, ensure_ascii=False), flush=True)
        elif action == "diag_host":
            nid = int(sys.argv[2])
            if nid not in {2, 6, 7, 8}:
                raise ValueError("Trial hosts only")
            ready = await call("prepare_linux_node", lab_path=LAB, node_id=nid,
                               action="rediscover", timeout_seconds=120)
            print(json.dumps({"rediscovery": ready}), flush=True)
            if not ready.get("ssh_verified"):
                return
            for command in (
                "ip -j route show default",
                "nmcli -g GENERAL.CONNECTION device show ens4",
                "nmcli -g ipv4.method,ipv4.never-default connection show 'Wired connection 2'",
                "ps -eo args | grep -E '[d]hclient|[N]etworkManager'",
            ):
                result = await call("execute_command", lab_path=LAB, node_id=nid,
                                    command=command, timeout_seconds=45)
                print(json.dumps({"command": command, "result": result}), flush=True)
        elif action == "snapshot_backup":
            state = json.loads(STATE.read_text())
            for host in ("Host-A1", "Host-A2", "Host-C1", "Host-C2"):
                prepared = await call("prepare_linux_node", lab_path=LAB,
                                      node_id=state["nodes"][host],
                                      action="rediscover", timeout_seconds=120)
                print(json.dumps({"rediscovered": host,
                                  "status": prepared.get("status")}), flush=True)
                if prepared.get("status") != "ready":
                    raise RuntimeError(f"Cannot identify OS for {host}: {prepared}")
            snapshot = await call("environment_snapshot", lab_path=LAB,
                                  version_timeout=45)
            target = ROOT / "artifacts" / "topo01-environment-20261009.json"
            target.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2),
                              encoding="utf-8")
            backup = await call("download_lab", lab_path=LAB,
                                save_path=str(ROOT / "artifacts" /
                                              "topo01-trial-final-20261009.zip"))
            print(json.dumps({"snapshot": str(target), "backup": backup,
                              "node_count": len(snapshot.get("topology", {}).get("nodes", {}))}),
                  flush=True)
        elif action == "reboot_verify":
            state = json.loads(STATE.read_text())
            n = state["nodes"]
            before = await call("prepare_linux_node", lab_path=LAB,
                                node_id=n["Host-C2"], action="rediscover",
                                timeout_seconds=120)
            if before.get("status") != "ready":
                raise RuntimeError(f"C2 not ready before reboot: {before}")
            evidence = {"before": before, "stop": await call(
                "stop_node", lab_path=LAB, node_id=n["Host-C2"])}
            for _ in range(20):
                lab = await call("get_lab", lab_path=LAB)
                if int(lab["nodes"][str(n["Host-C2"])]["status"]) == 0:
                    break
                await asyncio.sleep(2)
            else:
                raise RuntimeError("C2 stop not observed")
            evidence["start"] = await call("start_node", lab_path=LAB,
                                           node_id=n["Host-C2"])
            for retry in range(12):
                after = await call("prepare_linux_node", lab_path=LAB,
                                   node_id=n["Host-C2"], action="rediscover",
                                   timeout_seconds=120)
                print(json.dumps({"rediscover_after_reboot": retry + 1,
                                  "status": after.get("status"),
                                  "management_default_route":
                                  after.get("management_default_route")}), flush=True)
                if after.get("status") == "ready" and (
                    after.get("boot_id") != before.get("boot_id")
                ):
                    break
                await asyncio.sleep(20)
            else:
                raise RuntimeError(f"C2 reboot discovery failed: {after}")
            evidence["after"] = after
            address = object_value(await call(
                "set_linux_experiment_address", lab_path=LAB,
                node_id=n["Host-C2"], cidr="10.3.0.20/24",
                gateway="10.3.0.1", timeout_seconds=90))
            evidence["address"] = address
            if address.get("status") != "ready":
                raise RuntimeError(f"C2 experiment setup failed: {address}")
            service = object_value(await call(
                "ensure_tcp22_service", lab_path=LAB,
                node_id=n["Host-C2"], activate=False,
                timeout_seconds=90))
            evidence["service"] = service
            source = await call("prepare_linux_node", lab_path=LAB,
                                node_id=n["Host-A1"], action="rediscover",
                                timeout_seconds=120)
            evidence["source"] = source
            if source.get("status") != "ready":
                raise RuntimeError(f"A1 unavailable: {source}")
            for kind in ("ping", "tcp"):
                params = dict(lab_path=LAB, node_id=n["Host-A1"],
                              target="10.3.0.20", kind=kind, count=2,
                              timeout_seconds=45, source_interface="ens3",
                              source_address="10.1.0.10")
                if kind == "tcp":
                    params["port"] = 22
                result = await call("probe_host", **params)
                evidence[kind] = result
            destination = ROOT / "artifacts" / "topo01-reboot-20261009.json"
            destination.write_text(json.dumps(evidence, ensure_ascii=False, indent=2),
                                   encoding="utf-8")
            print(json.dumps({"saved": str(destination),
                              "boot_changed": after["boot_id"] != before["boot_id"],
                              "management_default_route":
                              after["management_default_route"],
                              "ping": evidence["ping"].get("outcome"),
                              "tcp22": evidence["tcp"].get("outcome")}), flush=True)
        elif action == "reset":
            scenario = sys.argv[2]
            if scenario not in {"ospf", "acl"}:
                raise ValueError("ospf|acl")
            state = json.loads(STATE.read_text())
            artifacts = []
            for router in ("R1", "R2", "R3", "R4"):
                path = ROOT / "artifacts" / "topo01-configs" / f"{scenario}-{router}.cfg"
                raw = path.read_bytes()
                artifacts.append({"node_id": state["nodes"][router],
                                  "artifact_path": str(path),
                                  "sha256": hashlib.sha256(raw).hexdigest(),
                                  "readiness_command": "show version",
                                  "expected_text": "Cisco"})
            result = await call("reset_trial", lab_path=LAB, artifacts=artifacts,
                                timeout_seconds=300)
            compact = {"operation_id": result.get("operation_id"),
                       "status": result.get("status"), "error": result.get("error"),
                       "nodes": {key: value.get("reset", {}).get("status")
                                 for key, value in result.get("nodes", {}).items()}}
            print(json.dumps(compact), flush=True)
        elif action == "router_check":
            state = json.loads(STATE.read_text())
            for router, commands in {
                "R1": ["show ip ospf neighbor", "show ip route 10.3.0.0",
                       "show ip ospf interface Ethernet0/1",
                       "show ip ospf interface Ethernet0/2"],
                "R3": ["show ip ospf neighbor", "show ip route 10.1.0.0"],
            }.items():
                for command in commands:
                    result = await call("execute_command", lab_path=LAB,
                                        node_id=state["nodes"][router],
                                        command=command, timeout_seconds=45)
                    print(json.dumps({"router": router, "command": command,
                                      "status": result.get("status"),
                                      "completion": result.get("completion_verified"),
                                      "output": result.get("raw_output"),
                                      "error": result.get("error")}), flush=True)
        elif action in {"stop_routers", "start_routers"}:
            state = json.loads(STATE.read_text())
            tool = "stop_node" if action == "stop_routers" else "start_node"
            for router in ("R1", "R2", "R3", "R4"):
                print(json.dumps({"router": router, "result": await call(
                    tool, lab_path=LAB, node_id=state["nodes"][router])}), flush=True)
        elif action == "cycle_host":
            old_id, new_id = int(sys.argv[2]), int(sys.argv[3])
            if {old_id, new_id} - {2, 6, 7, 8}:
                raise ValueError("Only trial host IDs are allowed")
            print(json.dumps({"stop": old_id, "result": await call(
                "stop_node", lab_path=LAB, node_id=old_id)}), flush=True)
            print(json.dumps({"start": new_id, "result": await call(
                "start_node", lab_path=LAB, node_id=new_id)}), flush=True)
        elif action == "start_full":
            state = json.loads(STATE.read_text())
            for name, cidr, gateway in [
                ("Host-A1", "10.1.0.10/24", "10.1.0.1"),
                ("Host-A2", "10.1.0.20/24", "10.1.0.1"),
                ("Host-C1", "10.3.0.10/24", "10.3.0.1"),
                ("Host-C2", "10.3.0.20/24", "10.3.0.1"),
            ]:
                nid = state["nodes"][name]
                inventory = await call("get_lab", lab_path=LAB)
                running = int(inventory["nodes"][str(nid)]["status"]) == 2
                if not running:
                    started = await call("start_node", lab_path=LAB, node_id=nid)
                    print(json.dumps({"start": name, "response": started}), flush=True)
                    if not isinstance(started, str) or not started.startswith("Node"):
                        raise RuntimeError(f"Could not start {name}")
                ready = None
                for retry in range(8):
                    ready = await call("prepare_linux_node", lab_path=LAB, node_id=nid,
                                       action="rediscover", timeout_seconds=120)
                    print(json.dumps({"rediscover": name, "try": retry + 1,
                                      "status": ready.get("status"),
                                      "reason": ready.get("action_required")}), flush=True)
                    if ready.get("status") == "ready" or (
                        ready.get("stage") == "management_route"
                        and ready.get("ssh_verified")
                    ):
                        break
                    await asyncio.sleep(20)
                if not ready or not ready.get("ssh_verified"):
                    raise RuntimeError(f"SSH rediscovery failed for {name}: {ready}")
                persistence = object_value(await call(
                    "persist_linux_management", lab_path=LAB, node_id=nid,
                    timeout_seconds=90))
                print(json.dumps({"persistence": name, "status": persistence.get("status"),
                                  "reason": persistence.get("action_required")}), flush=True)
                if persistence.get("status") != "ready":
                    raise RuntimeError(f"Management persistence failed for {name}")
                address = object_value(await call(
                    "set_linux_experiment_address", lab_path=LAB, node_id=nid,
                    cidr=cidr, gateway=gateway, timeout_seconds=90))
                print(json.dumps({"address": name, "result": address}), flush=True)
                if address.get("status") != "ready":
                    raise RuntimeError(f"Experiment address failed for {name}")
                if name.startswith("Host-C"):
                    service = object_value(await call(
                        "ensure_tcp22_service", lab_path=LAB, node_id=nid,
                        activate=True, timeout_seconds=90))
                    print(json.dumps({"service": name, "status": service.get("status"),
                                      "listener": service.get("listening_on_experiment")}),
                          flush=True)
                    if service.get("status") != "ready":
                        raise RuntimeError(f"TCP22 failed for {name}")
            for router in ("R1", "R2", "R3", "R4"):
                inventory = await call("get_lab", lab_path=LAB)
                if int(inventory["nodes"][str(state["nodes"][router])]["status"]) != 2:
                    started = await call("start_node", lab_path=LAB,
                                         node_id=state["nodes"][router])
                    print(json.dumps({"start": router, "response": started}), flush=True)
        elif action == "persist_one":
            nid = int(sys.argv[2])
            if nid not in {2, 6, 7, 8}:
                raise ValueError("Trial hosts only")
            ready = await call("prepare_linux_node", lab_path=LAB, node_id=nid,
                               action="rediscover", timeout_seconds=120)
            print(json.dumps({"rediscover": nid, "result": ready}), flush=True)
            if ready.get("status") != "ready":
                raise RuntimeError("Host is not ready")
            result = await call("persist_linux_management", lab_path=LAB,
                                node_id=nid, timeout_seconds=180)
            print(json.dumps({"persist": nid, "result": result}), flush=True)
        elif action == "probe_ospf":
            state = json.loads(STATE.read_text())
            n = state["nodes"]
            evidence = {"lab_path": LAB, "scenario": "OSPF-04",
                        "hosts": {}, "routers": {}, "ping": {}, "path": {}}
            for host in ("Host-A1", "Host-A2", "Host-C1", "Host-C2"):
                ready = await call("prepare_linux_node", lab_path=LAB,
                                   node_id=n[host], action="rediscover",
                                   timeout_seconds=120)
                evidence["hosts"][host] = {"rediscovery": ready}
                print(json.dumps({"host": host, "status": ready.get("status")}), flush=True)
                if ready.get("status") != "ready":
                    raise RuntimeError(f"Cannot rediscover {host}")
                if host.startswith("Host-C"):
                    service = object_value(await call(
                        "ensure_tcp22_service", lab_path=LAB, node_id=n[host],
                        activate=False, timeout_seconds=90))
                    evidence["hosts"][host]["tcp22"] = service
                    print(json.dumps({"tcp22": host, "status": service.get("status")}),
                          flush=True)
            for router in ("R1", "R3"):
                bundle = await call("collect_router_evidence", lab_path=LAB,
                                    node_id=n[router], timeout_seconds=45)
                evidence["routers"][router] = bundle
                print(json.dumps({"router": router, "status": bundle.get("status"),
                                  "operation_id": bundle.get("operation_id")}), flush=True)
            for source, source_ip in (("Host-A1", "10.1.0.10"),
                                      ("Host-A2", "10.1.0.20")):
                for target, target_ip in (("Host-C1", "10.3.0.10"),
                                          ("Host-C2", "10.3.0.20")):
                    result = await call("probe_host", lab_path=LAB, node_id=n[source],
                                        target=target_ip, kind="ping", count=2,
                                        timeout_seconds=45,
                                        source_interface="ens3",
                                        source_address=source_ip)
                    evidence["ping"][f"{source}->{target}"] = result
                    print(json.dumps({"ping": f"{source}->{target}",
                                      "outcome": result.get("outcome"),
                                      "received": result.get("packets_received"),
                                      "execution_status": result.get("execution", {}).get("status")}),
                          flush=True)
            path = await call("probe_path", lab_path=LAB, node_id=n["Host-A1"],
                              target="10.3.0.10", timeout_seconds=90,
                              max_hops=10, source_interface="ens3",
                              source_address="10.1.0.10")
            evidence["path"] = path
            print(json.dumps({"path_status": path.get("completion_status"),
                              "raw_output": path.get("raw_output")}), flush=True)
            target = ROOT / "artifacts" / "topo01-ospf-evidence-20261009.json"
            target.write_text(json.dumps(evidence, ensure_ascii=False, indent=2),
                              encoding="utf-8")
            print(json.dumps({"saved": str(target)}), flush=True)
        elif action == "probe_acl":
            state = json.loads(STATE.read_text())
            n = state["nodes"]
            evidence = {"lab_path": LAB, "scenario": "ACL-04", "hosts": {},
                        "routers_before": {}, "routers_after": {}, "ping": {}, "tcp22": {}}
            target_file = ROOT / "artifacts" / "topo01-acl-evidence-20261009.json"

            def save_acl():
                target_file.write_text(json.dumps(evidence, ensure_ascii=False, indent=2),
                                       encoding="utf-8")

            for host in ("Host-A1", "Host-A2", "Host-C1", "Host-C2"):
                ready = await call("prepare_linux_node", lab_path=LAB,
                                   node_id=n[host], action="rediscover",
                                   timeout_seconds=120)
                evidence["hosts"][host] = {"rediscovery": ready}
                print(json.dumps({"host": host, "status": ready.get("status")}), flush=True)
                if ready.get("status") != "ready":
                    raise RuntimeError(f"Cannot rediscover {host}: {ready}")
                if host.startswith("Host-C"):
                    service = object_value(await call(
                        "ensure_tcp22_service", lab_path=LAB, node_id=n[host],
                        activate=False, timeout_seconds=90))
                    evidence["hosts"][host]["tcp22_service"] = service
                    print(json.dumps({"service": host, "status": service.get("status"),
                                      "listener": service.get("listening_on_experiment")}), flush=True)
                save_acl()
            for router in ("R1", "R3"):
                bundle = await call("collect_router_evidence", lab_path=LAB,
                                    node_id=n[router], timeout_seconds=45)
                evidence["routers_before"][router] = bundle
                print(json.dumps({"router_before": router, "status": bundle.get("status")}), flush=True)
                save_acl()
            for source, source_ip in (("Host-A1", "10.1.0.10"),
                                      ("Host-A2", "10.1.0.20")):
                for target, target_ip in (("Host-C1", "10.3.0.10"),
                                          ("Host-C2", "10.3.0.20")):
                    pair = f"{source}->{target}"
                    ping = await call("probe_host", lab_path=LAB, node_id=n[source],
                                      target=target_ip, kind="ping", count=2,
                                      timeout_seconds=45, source_interface="ens3",
                                      source_address=source_ip)
                    evidence["ping"][pair] = ping
                    print(json.dumps({"ping": pair, "outcome": ping.get("outcome"),
                                      "received": ping.get("packets_received")}), flush=True)
                    save_acl()
                    tcp = await call("probe_host", lab_path=LAB, node_id=n[source],
                                     target=target_ip, kind="tcp", port=22,
                                     timeout_seconds=45, source_interface="ens3",
                                     source_address=source_ip)
                    evidence["tcp22"][pair] = tcp
                    print(json.dumps({"tcp22": pair, "outcome": tcp.get("outcome"),
                                      "execution_status": tcp.get("execution", {}).get("status")}),
                          flush=True)
                    save_acl()
            evidence["routers_after"]["R1"] = await call(
                "collect_router_evidence", lab_path=LAB, node_id=n["R1"],
                timeout_seconds=45)
            save_acl()
            print(json.dumps({"saved": str(target_file),
                              "router_after": evidence["routers_after"]["R1"].get("status")}),
                  flush=True)
        elif action == "pair_probe":
            scenario, source, target = sys.argv[2:5]
            if scenario not in {"ospf", "acl"} or source not in {"Host-A1", "Host-A2"} or target not in {"Host-C1", "Host-C2"}:
                raise ValueError("Invalid trial pair")
            state = json.loads(STATE.read_text())
            n = state["nodes"]
            ip = {"Host-A1": "10.1.0.10", "Host-A2": "10.1.0.20",
                  "Host-C1": "10.3.0.10", "Host-C2": "10.3.0.20"}
            artifact = ROOT / "artifacts" / f"topo01-{scenario}-{source}-{target}.json"
            evidence = {"lab_path": LAB, "scenario": scenario, "source": source,
                        "target": target, "operations": {}}

            def save():
                artifact.write_text(json.dumps(evidence, ensure_ascii=False, indent=2),
                                    encoding="utf-8")

            for router in ("R1", "R2", "R3", "R4"):
                inventory = await call("get_lab", lab_path=LAB)
                if int(inventory["nodes"][str(n[router])]["status"]) != 2:
                    response = await call("start_node", lab_path=LAB, node_id=n[router])
                    print(json.dumps({"start": router, "response": response}), flush=True)
            for host in (source, target):
                inventory = await call("get_lab", lab_path=LAB)
                if int(inventory["nodes"][str(n[host])]["status"]) != 2:
                    response = await call("start_node", lab_path=LAB, node_id=n[host])
                    print(json.dumps({"start": host, "response": response}), flush=True)
                for retry in range(9):
                    ready = await call("prepare_linux_node", lab_path=LAB,
                                       node_id=n[host], action="rediscover",
                                       timeout_seconds=120)
                    print(json.dumps({"rediscover": host, "try": retry + 1,
                                      "status": ready.get("status")}), flush=True)
                    if ready.get("status") == "ready" or (
                        ready.get("stage") == "management_route"
                        and ready.get("ssh_verified")
                    ):
                        break
                    await asyncio.sleep(20)
                if not ready.get("ssh_verified"):
                    raise RuntimeError(f"Could not rediscover {host}: {ready}")
                evidence["operations"][f"{host}_rediscover"] = ready
                gateway = "10.1.0.1" if host.startswith("Host-A") else "10.3.0.1"
                address = object_value(await call(
                    "set_linux_experiment_address", lab_path=LAB, node_id=n[host],
                    cidr=ip[host] + "/24", gateway=gateway, timeout_seconds=90))
                evidence["operations"][f"{host}_address"] = address
                print(json.dumps({"address": host, "status": address.get("status")}), flush=True)
                if address.get("status") != "ready":
                    raise RuntimeError(f"Address setup failed for {host}")
                save()
            service = object_value(await call("ensure_tcp22_service", lab_path=LAB,
                                              node_id=n[target], activate=True,
                                              timeout_seconds=90))
            evidence["operations"]["service"] = service
            save()
            print(json.dumps({"service": target, "status": service.get("status")}), flush=True)
            for command in ("show ip ospf neighbor", "show ip route 10.3.0.0"):
                route = await call("execute_command", lab_path=LAB, node_id=n["R1"],
                                   command=command, timeout_seconds=45)
                evidence["operations"][command] = route
                save()
                print(json.dumps({"router_command": command,
                                  "status": route.get("status"),
                                  "output": route.get("raw_output")}), flush=True)
            ping = await call("probe_host", lab_path=LAB, node_id=n[source],
                              target=ip[target], kind="ping", count=2,
                              timeout_seconds=45, source_interface="ens3",
                              source_address=ip[source])
            evidence["operations"]["ping"] = ping
            save()
            print(json.dumps({"ping": f"{source}->{target}",
                              "outcome": ping.get("outcome"),
                              "received": ping.get("packets_received")}), flush=True)
            if scenario == "acl":
                tcp = await call("probe_host", lab_path=LAB, node_id=n[source],
                                 target=ip[target], kind="tcp", port=22,
                                 timeout_seconds=45, source_interface="ens3",
                                 source_address=ip[source])
                evidence["operations"]["tcp22"] = tcp
                save()
                print(json.dumps({"tcp22": f"{source}->{target}",
                                  "outcome": tcp.get("outcome")}), flush=True)
            if scenario == "ospf" and source == "Host-A1" and target == "Host-C1":
                path = await call("probe_path", lab_path=LAB, node_id=n[source],
                                  target=ip[target], timeout_seconds=90,
                                  max_hops=10, source_interface="ens3",
                                  source_address=ip[source])
                evidence["operations"]["path"] = path
                save()
                print(json.dumps({"path": path.get("completion_status"),
                                  "raw_output": path.get("raw_output")}), flush=True)
            if scenario == "acl" and source == "Host-A1" and target == "Host-C1":
                acl = await call("collect_router_evidence", lab_path=LAB,
                                 node_id=n["R1"], timeout_seconds=45)
                evidence["operations"]["router_acl"] = acl
                save()
                print(json.dumps({"router_acl": acl.get("status")}), flush=True)
            for host in (source, target):
                stopped = await call("stop_node", lab_path=LAB, node_id=n[host])
                print(json.dumps({"stop": host, "response": stopped}), flush=True)
            print(json.dumps({"saved": str(artifact)}), flush=True)
        else:
            raise SystemExit("inventory|images|create|wire|call")


asyncio.run(main())
