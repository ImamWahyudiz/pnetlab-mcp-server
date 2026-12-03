import asyncio
import json
import sys

from pnetlab_mcp_server.server import _get_client
from pnetlab_mcp_server.client import _guac_instr
from pnetlab_mcp_server.bootstrap import console_step
from pathlib import Path
from pnetlab_mcp_server.models import AddNodeInput


LAB = "/mcp-ssh-smoke-20261007.unl"


async def main():
    client = _get_client()
    try:
        await client.login()
        stage = sys.argv[1]
        if stage == "create":
            current = await client.list_labs("/")
            if any(row["path"] == LAB for row in current["labs"]):
                raise RuntimeError("Smoke lab already exists; refusing to create duplicate")
            print("create_lab:", await client.create_lab("mcp-ssh-smoke-20261007", description="Temporary SSH bootstrap verification"))
            print("create_linux_node:", json.dumps(await client.create_linux_node(LAB)))
            print("topology:", json.dumps(await client.get_topology(LAB)))
        elif stage == "node":
            nodes = await client.list_nodes(LAB)
            if nodes:
                raise RuntimeError("Smoke lab already has a node")
            print("create_linux_node:", json.dumps(await client.create_linux_node(LAB)))
            print("topology:", json.dumps(await client.get_topology(LAB)))
        elif stage == "inspect":
            print("topology:", json.dumps(await client.get_topology(LAB)))
        elif stage == "start":
            nodes = await client.list_nodes(LAB)
            if len(nodes) != 1:
                raise RuntimeError(f"Expected one node, found {len(nodes)}")
            node_id = int(next(iter(nodes)))
            print("start_node:", await client.start_node(LAB, node_id))
            print("node_id:", node_id)
        elif stage == "prepare":
            nodes = await client.list_nodes(LAB)
            node_id = int(next(iter(nodes)))
            result = await client.prepare_linux_node(LAB, node_id)
            print("prepare:", result.model_dump_json())
        elif stage == "template":
            schema = await client.get_template("linux")
            print(json.dumps({key: schema.get(key) for key in ("qemu_options", "qemu_arch", "qemu_version", "qemu_nic", "ram", "cpu", "ethernet", "console", "image")}))
        elif stage == "tcg":
            nodes = await client.list_nodes(LAB)
            if any(row.get("name") == "Debian-TCG" for row in nodes.values()):
                raise RuntimeError("TCG test node already exists")
            schema = await client.get_template("linux")
            body = {key: value for key, value in schema.items() if key in {
                "type", "template", "image", "name", "icon", "ram", "cpu", "cpulimit",
                "ethernet", "serial", "nvram", "keepalive", "size", "left", "top",
                "config", "config_script", "console", "uuid", "firstmac", "first_nic",
                "qemu_arch", "qemu_nic", "qemu_version", "qemu_options", "script_timeout",
                "eth_name", "eth_format", "delay",
            }}
            body.update(type="qemu", template="linux", image="linux-debian-10",
                        name="Debian-TCG", ethernet=2, console="vnc", config="0",
                        qemu_options=schema["qemu_options"].replace("accel=kvm", "accel=tcg"))
            await client._ensure_lab(LAB)
            await client._api_post("/api/labs/session/nodes/add", body)
            nodes = await client.list_nodes(LAB)
            tcg = [row for row in nodes.values() if row.get("name") == "Debian-TCG"]
            if len(tcg) != 1:
                raise RuntimeError("TCG node creation not uniquely verified")
            node_id = int(tcg[0]["id"])
            networks = await client.list_networks(LAB)
            management = [int(key) for key, row in networks.items() if row.get("name") == "MCP-MANAGEMENT"]
            if len(management) != 1:
                raise RuntimeError("Management network missing or ambiguous")
            await client._api_post("/api/labs/session/interfaces/edit", {"node_id": node_id, "data": {"1": management[0]}})
            print("tcg_node:", json.dumps(await client.get_node(LAB, node_id)))
        elif stage == "start_tcg":
            nodes = await client.list_nodes(LAB)
            tcg = [row for row in nodes.values() if row.get("name") == "Debian-TCG"]
            if len(tcg) != 1:
                raise RuntimeError("TCG node missing")
            node_id = int(tcg[0]["id"])
            print("start_tcg:", await client.start_node(LAB, node_id))
            print("status:", (await client.get_node(LAB, node_id))["status"])
        elif stage in {"prepare_tcg", "continue_tcg"}:
            nodes = await client.list_nodes(LAB)
            tcg = [row for row in nodes.values() if row.get("name") == "Debian-TCG"]
            node_id = int(tcg[0]["id"])
            attempt_file = Path(".tmp/smoke-attempt.json")
            if stage == "continue_tcg":
                saved = json.loads(attempt_file.read_text())
                saved["key"] = tuple(saved["key"])
                client.bootstrap_attempts[(LAB, node_id)] = saved
            for action in (["inspect", *sys.argv[2:]] if stage == "prepare_tcg" else sys.argv[2:]):
                result = await client.prepare_linux_node(LAB, node_id, action)
                print(f"{action}:", result.model_dump_json())
            attempt = client.bootstrap_attempts.get((LAB, node_id))
            if attempt:
                attempt_file.write_text(json.dumps(attempt))
        elif stage == "verify_tcg":
            attempt_file = Path(".tmp/smoke-attempt.json")
            saved = json.loads(attempt_file.read_text())
            saved["key"] = tuple(saved["key"])
            client.bootstrap_attempts[(LAB, 2)] = saved
            report = {
                "nonce": "cd9d1a3489cfc8d7a378319f",
                "host": "192.168.202.133",
                "fingerprint": "SHA256:cjl0/38hxgliUEcP9lH2cXGjoq68GjWaBcNH7GiivpE",
                "boot_id": "bd2d33af-50f2-43f2-a11d-08f883156d32",
                "management_interface": "ens4",
                "experiment_interface": "ens3",
                "experiment_address": "10.77.0.2",
            }
            prepared = await client.prepare_linux_node(LAB, 2, "verify", report, 45)
            print("verified:", prepared.model_dump_json())
            if not prepared.ssh_verified:
                return
            command = await client.execute_command(LAB, 2, "printf verified-text", 45)
            print("command:", json.dumps({
                "status": command.status,
                "stdout": command.stdout,
                "exit_code": command.exit_code,
                "completion_verified": command.completion_verified,
            }))
            probe = await client.probe_host(LAB, 2, "10.77.0.1", kind="ping", count=2, timeout_seconds=30)
            print("probe:", json.dumps({
                "outcome": probe.outcome,
                "source_address": probe.source_address,
                "exit_code": probe.execution.exit_code,
                "completion_verified": probe.execution.completion_verified,
            }))
        elif stage == "click_terminal":
            await client._ensure_lab(LAB)
            ws = await client._open_console_ws(2)
            try:
                await asyncio.sleep(1)
                await ws.send(_guac_instr("mouse", 440, 741, 1))
                await ws.send(_guac_instr("mouse", 440, 741, 0))
                await asyncio.sleep(5)
                print("terminal dock icon clicked")
            finally:
                await ws.close()
        elif stage == "console_check":
            await client._ensure_lab(LAB)
            png = await console_step(client, 2, [
                "sudo -n true && echo SUDO_NOPASSWD || echo SUDO_NEEDS_PASSWORD",
                "ip -br -4 addr",
                "command -v dhclient",
                "systemctl is-active ssh",
                "ip -4 route",
            ])
            target = Path("artifacts/executions/bootstrap/console-check.png")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(png)
            print("screenshot:", target.resolve())
        elif stage == "console_key":
            await client._ensure_lab(LAB)
            png = await console_step(client, 2, "ssh-keygen -l -f /etc/ssh/*ed25519*pub")
            target = Path("artifacts/executions/bootstrap/console-key.png")
            target.write_bytes(png)
            print("screenshot:", target.resolve())
        elif stage == "execute_tcg":
            known = Path("artifacts/ssh-hosts/debian-smoke-current.pub").resolve()
            client.execution_profiles = {LAB: {"2": {
                "ssh_host": "192.168.202.133",
                "ssh_known_hosts": str(known),
                "management_interface": "ens4",
                "experiment_interface": "ens3",
                "experiment_address": "10.77.0.2",
                "probe_sudo": True,
            }}}
            command = " ".join(sys.argv[2:]) or "id; ip -br -4 addr; ip -4 route"
            result = await client.execute_command(LAB, 2, command, 45)
            print(json.dumps({
                "status": result.status,
                "exit_code": result.exit_code,
                "completion_verified": result.completion_verified,
                "stdout": result.stdout,
                "stderr": result.stderr,
                "error": result.error,
            }, indent=2))
        elif stage == "probe_tcg":
            known = Path("artifacts/ssh-hosts/debian-smoke-current.pub").resolve()
            client.execution_profiles = {LAB: {"2": {
                "ssh_host": "192.168.202.133",
                "ssh_known_hosts": str(known),
                "management_interface": "ens4",
                "experiment_interface": "ens3",
                "experiment_address": "10.77.0.2",
                "probe_sudo": True,
            }}}
            for kind in ("ping", "tcp"):
                result = await client.probe_host(LAB, 2, "10.77.0.1", kind=kind, port=22, count=2, timeout_seconds=30)
                print(json.dumps({
                    "kind": kind,
                    "outcome": result.outcome,
                    "source_address": result.source_address,
                    "execution_status": result.execution.status,
                    "exit_code": result.execution.exit_code,
                    "completion_verified": result.execution.completion_verified,
                    "action_required": result.action_required,
                }))
        elif stage == "wire_experiment":
            nodes = await client.list_nodes(LAB)
            tcg = [row for row in nodes.values() if row.get("name") == "Debian-TCG"]
            if len(tcg) != 1:
                raise RuntimeError("Expected one TCG node")
            debian_id = int(tcg[0]["id"])
            await client.stop_node(LAB, debian_id)
            vpcs = await client.add_node(LAB, AddNodeInput(
                lab_path=LAB, template="vpcs", node_type="vpcs",
                name="Probe-Target", ethernet=1, config="0",
            ))
            vpcs_id = int(vpcs["id"])
            await client.connect_p2p(LAB, debian_id, 0, vpcs_id, 0)
            nodes = await client.list_nodes(LAB)
            networks = await client.list_networks(LAB)
            print(json.dumps({
                "debian_id": debian_id, "vpcs_id": vpcs_id,
                "debian_interfaces": nodes[str(debian_id)]["ethernets"],
                "vpcs_interfaces": nodes[str(vpcs_id)]["ethernets"],
                "networks": networks,
            }, indent=2))
        elif stage == "start_pair":
            nodes = await client.list_nodes(LAB)
            for name in ("Debian-TCG", "Probe-Target"):
                node = next(row for row in nodes.values() if row.get("name") == name)
                await client.start_node(LAB, int(node["id"]))
            nodes = await client.list_nodes(LAB)
            print(json.dumps({row["name"]: row["status"] for row in nodes.values()}))
        elif stage == "stop_pair":
            nodes = await client.list_nodes(LAB)
            for name in ("Debian-TCG", "Probe-Target"):
                node = next(row for row in nodes.values() if row.get("name") == name)
                if int(node["status"]) == 2:
                    await client.stop_node(LAB, int(node["id"]))
            nodes = await client.list_nodes(LAB)
            print(json.dumps({row["name"]: row["status"] for row in nodes.values()}))
        elif stage == "execute_vpcs":
            command = " ".join(sys.argv[2:]) or "show ip"
            result = await client.execute_command(LAB, 3, command, 30)
            print(json.dumps({
                "status": result.status,
                "exit_code": result.exit_code,
                "completion_verified": result.completion_verified,
                "output": result.output[-1000:] if result.output else None,
                "error": result.error,
            }, indent=2))
        else:
            raise ValueError(stage)
    finally:
        await client.close()


asyncio.run(main())
