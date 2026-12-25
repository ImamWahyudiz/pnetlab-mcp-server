"""MCP server exposing PNETLab network-lab operations as tools.

A drop-in-compatible fork of ``eveng-mcp-server``: same tool names and shapes,
but the client talks to PNETLab's session-bound API (see :mod:`.client`).

Environment variables:

    PNETLAB_HOST        Base URL of the PNETLab server (default ``https://pnetlab.example``)
    PNETLAB_USERNAME    Local (offline) username (default ``admin``)
    PNETLAB_PASSWORD    Local (offline) password (default ``pnet``)
    PNETLAB_VERIFY_SSL  ``true``/``false`` — verify TLS cert (default ``true``)
    PNETLAB_HTML_CONSOLE ``1`` HTML5 console, ``0`` native (default ``1``)
"""

from __future__ import annotations

import base64
import json
import logging
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from functools import wraps
from pathlib import Path
from typing import Any

import asyncssh
import httpx2
from mcp.server import MCPServer
from mcp.server.mcpserver import Image
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, ImageContent, TextContent, ToolAnnotations
from pydantic import ValidationError
from websockets.exceptions import WebSocketException

from . import __version__
from .bootstrap import ConsoleAction
from .client import PNetLabClient, PNetLabClientError, iol_interface_index
from .models import AddNodeInput, CommandResult, ProbeResult
from .profiles import load_environment

logger = logging.getLogger(__name__)

_client: PNetLabClient | None = None


@asynccontextmanager
async def _lifespan(_server: MCPServer) -> AsyncIterator[dict[str, Any]]:
    """The client is created on first use, so startup never needs PNETLab to be up."""
    global _client
    try:
        yield {}
    finally:
        if _client is not None:
            await _client.close()
            _client = None


mcp = MCPServer(
    "pnetlab-mcp-server",
    version=__version__,
    instructions=(
        "MCP server for programmatic control of a PNETLab network-emulation "
        "server.  Create, wire, configure, and run virtual network topologies. "
        "PNETLab is session-bound: tools take a lab_path and the server opens "
        "that lab automatically before operating on it. "
        "Use run_commands to read several show commands or several routers at once."
    ),
    lifespan=_lifespan,
)

# Hints let a client auto-approve reads and warn before state is lost. No tool is marked
# idempotent: that invites replay, and a mutation is only ever dispatched once.
READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)
CHANGE = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
DESTROY = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)

# Failures whose message helps the caller. Anything else stays in the server log.
_EXPECTED = (PNetLabClientError, ValueError, OSError, httpx2.HTTPError, asyncssh.Error,
             WebSocketException)


def _fmt(data: Any) -> str:
    if isinstance(data, str):
        return data
    return json.dumps(data, separators=(",", ":"), ensure_ascii=False, default=str)


def summarize_topology(topology: dict) -> dict:
    """What planning and wiring need; canvas positions and hardware settings are left out."""
    def pick(item: dict, *keys: str) -> dict:
        return {key: item[key] for key in keys if item.get(key) not in (None, "")}

    nodes = {}
    for node_id, node in topology["nodes"].items():
        ports = {**node.get("ethernets", {}), **node.get("serials", {})} \
            if isinstance(node.get("serials"), dict) else node.get("ethernets", {})
        nodes[node_id] = {
            **pick(node, "name", "template", "type", "status", "image"),
            "interfaces": {index: pick(port, "name", "network_id", "remote_id", "remote_if")
                           for index, port in ports.items()},
        }
    return {"lab": pick(topology["lab"], "name", "path", "description"), "nodes": nodes,
            "networks": {key: pick(value, "name", "type")
                         for key, value in topology["networks"].items()}}


def tool(annotations: ToolAnnotations, description: str) -> Callable[[Callable], Callable]:
    """Register a tool: expected failures reach the model, plain dicts are sent compactly."""
    def register(function: Callable) -> Callable:
        @wraps(function)
        async def guarded(*args: Any, **kwargs: Any) -> Any:
            try:
                result = await function(*args, **kwargs)
            except ValidationError as exc:
                # The default text quotes the rejected input, which may hold a credential.
                problems = "; ".join(
                    f"{'.'.join(map(str, item['loc']))}: {item['msg']}"
                    for item in exc.errors(include_input=False, include_url=False))
                raise ToolError(f"Invalid {exc.title}: {problems}") from None
            except _EXPECTED as exc:
                raise ToolError(str(exc) or type(exc).__name__) from exc
            return _fmt(result) if type(result) is dict else result

        return mcp.tool(description=description, annotations=annotations)(guarded)
    return register


def _get_client() -> PNetLabClient:
    global _client
    if _client is None:
        load_environment()
        profiles_file = os.environ.get("PNETLAB_EXECUTION_PROFILES")
        profiles = {}
        if profiles_file:
            with open(profiles_file, encoding="utf-8") as handle:
                profiles = json.load(handle)
        _client = PNetLabClient(
            base_url=os.environ.get("PNETLAB_HOST", "https://pnetlab.example"),
            username=os.environ.get("PNETLAB_USERNAME", "admin"),
            password=os.environ.get("PNETLAB_PASSWORD", "pnet"),
            verify_ssl=os.environ.get("PNETLAB_VERIFY_SSL", "true").lower() != "false",
            html_console=int(os.environ.get("PNETLAB_HTML_CONSOLE", "1")),
            execution_profiles=profiles,
            execution_log_dir=os.environ.get("PNETLAB_EXECUTION_LOG_DIR", "artifacts/executions"),
            management_config={
                "network_type": os.environ.get("PNETLAB_MANAGEMENT_NETWORK_TYPE", ""),
                "cidr": os.environ.get("PNETLAB_MANAGEMENT_CIDR", ""),
                "network_name": os.environ.get("PNETLAB_MANAGEMENT_NETWORK_NAME", "MCP-MANAGEMENT"),
                "known_hosts_dir": os.environ.get("PNETLAB_KNOWN_HOSTS_DIR", "artifacts/ssh-hosts"),
            },
        )
    return _client


# --- Lab management --------------------------------------------------------


@tool(READ, (
    "List labs and subfolders (default: authenticated user's current workspace folder). "
    "Returns "
    "each lab's name, full path (use with open_lab/get_lab), and last-modified "
    "time. Pass a folder path to list a subfolder."
))
async def list_labs(folder: str = "") -> str:
    client = _get_client()
    return _fmt(await client.list_labs(folder)) or "No labs found."


@tool(READ, (
    "List every currently-running lab session on the server (across all users): "
    "lab path, session id, pod, and running-node count. A lab shows here whenever "
    "it has an open pod — that's what blocks deleting its .unl ('error_lab_running')."
))
async def list_running_labs() -> str:
    client = _get_client()
    rows = await client.list_running_labs()
    return _fmt(rows) if rows else "No labs are currently running."


@tool(READ, (
    "Get a lab's full topology: metadata, all nodes (with status and the "
    "interface index->name map you need for connect_nodes), and networks. "
    "summary=true returns only names, types, status and wiring, a fraction of the size."
))
async def get_lab(lab_path: str, summary: bool = False) -> str:
    result = await _get_client().get_topology(lab_path)
    return _fmt(summarize_topology(result) if summary else result)


@tool(CHANGE, "Create a new lab and open it as the active session lab.")
async def create_lab(
    name: str,
    description: str = "",
    path: str = "/",
    author: str = "",
    version: str = "1",
    body: str = "",
) -> str:
    client = _get_client()
    result = await client.create_lab(
        name=name, path=path, description=description,
        version=version, author=author, body=body,
    )
    return f"Lab '{name}' created and opened.\n{_fmt(result)}"


@tool(CHANGE, (
    "Bind an existing lab to the session so subsequent tools operate on it. "
    "Usually unnecessary — every tool auto-opens its lab_path — but useful to "
    "switch the active lab explicitly."
))
async def open_lab(lab_path: str) -> str:
    client = _get_client()
    return f"Opened '{lab_path}'.\n{_fmt(await client.open_lab(lab_path))}"


@tool(DESTROY, (
    "Tear down a lab's running session — stops and wipes its nodes and "
    "unbinds it (PNETLab factory/destroy). By default the .unl file is KEPT "
    "on disk. Pass delete_file=true to ALSO permanently delete the .unl file "
    "from disk (irreversible). Works for labs at the workspace root or in a "
    "subfolder, and is not blocked by other running labs."
))
async def delete_lab(lab_path: str, delete_file: bool = False) -> str:
    client = _get_client()
    result = await client.delete_lab(lab_path, remove_file=delete_file)
    what = "deleted (session + .unl file removed)" if delete_file else "session destroyed (.unl kept)"
    return f"Lab '{lab_path}' {what}.\n{_fmt(result)}"


# --- Images / templates ----------------------------------------------------


@tool(READ, "List installed node templates/images (missing/uninstalled ones filtered out).")
async def list_images() -> str:
    client = _get_client()
    return _fmt(await client.list_node_templates()) or "No templates found."


@tool(READ, (
    "List exact default image identifiers and image choices from PNETLab templates. "
    "Does not claim a measured OS version or checksum."
))
async def list_image_details(template: str = "") -> list[dict[str, Any]]:
    return await _get_client().list_image_details(template)


@tool(READ, "Snapshot topology, image identifiers and measured runtime version evidence. Unknown versions remain unknown.")
async def environment_snapshot(lab_path: str, version_timeout: float = 30) -> dict:
    return await _get_client().environment_snapshot(lab_path, version_timeout)


@tool(READ, "Collect raw Cisco route, OSPF, interface, ACL and running-config command evidence. No semantic PASS/FAIL verdict.")
async def collect_router_evidence(lab_path: str, node_id: int,
                                  timeout_seconds: float = 45) -> dict:
    return await _get_client().collect_router_evidence(lab_path, node_id, timeout_seconds)


@tool(DESTROY, (
    "Execute one command and return text evidence, timing and completion status. "
    "Cisco/VPCS use Telnet console; Linux requires a configured SSH profile. "
    "completed is not a network PASS. Console stdout/stderr/exit_code are null. "
    "Never automatically retries a sent command."
))
async def execute_command(lab_path: str, node_id: int, command: str,
                          timeout_seconds: float = 30, transport: str = "auto") -> CommandResult:
    return await _get_client().execute_command(
        lab_path, node_id, command, timeout_seconds, transport,
    )


@tool(READ, (
    "Run read-only show/ping/traceroute commands on one or more Cisco or VPCS nodes in "
    "one call: nodes run in parallel, each over a single console session. Prefer this to "
    "repeated execute_command calls. IOS filters (| include, exclude, begin, section, "
    "count) are allowed; anything that can change state is rejected before sending. "
    "timeout_seconds covers the whole batch. status 'completed' is not a network PASS; "
    "a node stops at its first incomplete command. log_path holds the raw evidence."
))
async def run_commands(lab_path: str, node_ids: list[int], commands: list[str],
                       timeout_seconds: float = 60) -> dict:
    return await _get_client().run_commands(lab_path, node_ids, commands, timeout_seconds)


@tool(READ, (
    "Read Cisco running-config as text via the live console, without exporting or "
    "overwriting stored startup-config. Check completion_verified and truncated."
))
async def get_running_config(lab_path: str, node_id: int,
                             timeout_seconds: float = 60) -> CommandResult:
    return await _get_client().get_running_config(lab_path, node_id, timeout_seconds)


@tool(READ, (
    "Run ping or TCP connect from a specified Linux lab node over its configured SSH "
    "management connection. Target must be an IP address. TCP requires guest python3; "
    "ping requires guest ping. A probe timeout does not prove ACL correctness."
))
async def probe_host(lab_path: str, node_id: int, target: str, kind: str = "ping",
                     port: int = 22, count: int = 3, timeout_seconds: float = 15,
                     source_interface: str | None = None,
                     source_address: str | None = None) -> ProbeResult:
    return await _get_client().probe_host(
        lab_path, node_id, target, kind, port, count, timeout_seconds, source_interface, source_address,
    )


@tool(READ, "Numerical traceroute from a verified Linux experiment NIC/address, returning complete raw SSH evidence.")
async def probe_path(lab_path: str, node_id: int, target: str,
                     timeout_seconds: float = 30, max_hops: int = 30,
                     source_interface: str | None = None,
                     source_address: str | None = None) -> dict:
    return await _get_client().probe_path(lab_path, node_id, target, timeout_seconds,
                                         max_hops, source_interface, source_address)


# --- Node management -------------------------------------------------------


@tool(READ, "Discover accessible labs or Debian image candidates in a selected lab. Explicitly choose a node when several candidates exist.")
async def discover_linux_nodes(lab_path: str = "", folder: str = "") -> dict:
    try:
        return await _get_client().discover_linux_nodes(lab_path, folder)
    except PNetLabClientError as exc:
        return {"status": "permission_denied" if exc.code == 403 else "api_error",
                "action_required": "Check account access to the selected lab/folder."}


@tool(CHANGE, "Create a stopped Debian10 with experiment NIC 0 and management NIC 1. Choose tcg where nested KVM is unavailable; SSH readiness requires prepare_linux_node.")
async def create_linux_node(lab_path: str, name: str = "Debian-Probe",
                            ram: int = 1024, acceleration: str = "tcg") -> dict:
    try:
        return await _get_client().create_linux_node(lab_path, name, ram, acceleration)
    except PNetLabClientError as exc:
        return {"status": "permission_denied" if exc.code == 403 else "api_error",
                "action_required": "PNETLab rejected creation. Inspect inventory before retrying; partial resources may exist."}


@tool(CHANGE, (
    "Prepare Debian SSH using staged, trusted VNC inspection. Begin with inspect; view the returned "
    "screenshot before choosing an action. After the first verified bootstrap, rediscover scans only "
    "the configured management CIDR and verifies the pinned SSH host key and boot identity. "
    "Choose login_username, login_password, open_terminal, configure, sudo_password "
    "or observe. Never send credentials unless the matching password/login prompt is visible. "
    "Use report for an already configured guest. Transcribe the console MCP_BOOTSTRAP_REPORT into "
    "console_report for verify, or use report_failure with console_report.error for a visible setup failure. "
    "console_report for verify. Only verified SSH output and exit status yield ready. "
    "Re-run after reboot/wipe; no automatic stop/wipe or existing NIC edits."
))
async def prepare_linux_node(lab_path: str, node_id: int, action: ConsoleAction = "inspect",
                             console_report: dict | None = None,
                             timeout_seconds: float = 180) -> CallToolResult:
    result = await _get_client().prepare_linux_node(
        lab_path, node_id, action, console_report, timeout_seconds)
    content = [TextContent(type="text", text=result.model_dump_json())]
    if result.screenshot_path:
        content.append(ImageContent(type="image", mime_type="image/png",
                       data=base64.b64encode(Path(result.screenshot_path).read_bytes()).decode()))
    return CallToolResult(content=content, structured_content=result.model_dump())


@tool(CHANGE, (
    "Assign an IPv4 CIDR to a Debian node's experiment NIC over verified management SSH. "
    "Requires prepare_linux_node ready on this boot; never changes the management NIC "
    "and only changes the default route when gateway is supplied for the experiment subnet."
))
async def set_linux_experiment_address(lab_path: str, node_id: int, cidr: str,
                                       timeout_seconds: float = 45,
                                       gateway: str | None = None) -> dict:
    return await _get_client().set_linux_experiment_address(
        lab_path, node_id, cidr, timeout_seconds, gateway)


@tool(CHANGE, "Inspect or enable SSH/TCP22 inside a prepared Debian guest and verify the listener covers its experiment address.")
async def ensure_tcp22_service(lab_path: str, node_id: int, activate: bool = False,
                               timeout_seconds: float = 45) -> dict:
    return await _get_client().ensure_tcp22_service(lab_path, node_id, activate,
                                                    timeout_seconds)


@tool(CHANGE, (
    "Persist the verified Debian management DHCP setup across reboot over pinned SSH. "
    "Never installs a management default route; returns the verified owner."
))
async def persist_linux_management(lab_path: str, node_id: int,
                                   timeout_seconds: float = 180) -> dict:
    return await _get_client().persist_linux_management(
        lab_path, node_id, timeout_seconds)


@tool(CHANGE, (
    "Add a node to a lab. Common templates: 'vpcs' (type vpcs), "
    "'i86bi_linux_l3' Cisco IOL router / 'i86bi_linux_l2' IOL switch (type iol), "
    "'c3725' etc. (type dynamips). Use list_images for what's installed. "
    "Nodes are created with startup-config ENABLED so push_config loads on boot. "
    "Note: VPCS ignores startup-config — set its IP on the live console."
))
async def add_node(
    lab_path: str,
    template: str,
    name: str = "",
    node_type: str = "iol",
    ram: int | None = None,
    cpu: int | None = None,
    ethernet: int | None = None,
    serial: int | None = None,
    image: str = "",
    icon: str = "",
    console: str = "",
    left: int = 100,
    top: int = 200,
    config: str = "1",
    delay: int | None = None,
) -> str:
    client = _get_client()
    node_input = AddNodeInput(
        lab_path=lab_path, template=template, name=name, node_type=node_type,
        ram=ram, cpu=cpu, ethernet=ethernet, serial=serial, image=image,
        icon=icon, console=console, left=left, top=top, config=config, delay=delay,
    )
    return f"Node added.\n{_fmt(await client.add_node(lab_path, node_input))}"


@tool(CHANGE, "Start a single node in a lab.")
async def start_node(lab_path: str, node_id: int) -> str:
    client = _get_client()
    return f"Node {node_id} started.\n{_fmt(await client.start_node(lab_path, node_id))}"


@tool(DESTROY, "Stop a single node in a lab.")
async def stop_node(lab_path: str, node_id: int) -> str:
    client = _get_client()
    return f"Node {node_id} stopped.\n{_fmt(await client.stop_node(lab_path, node_id))}"


@tool(CHANGE, "Start all nodes in a lab.")
async def start_all(lab_path: str) -> str:
    client = _get_client()
    return f"Starting all nodes.\n{_fmt(await client.start_all_nodes(lab_path))}"


@tool(DESTROY, "Stop all nodes in a lab.")
async def stop_all(lab_path: str) -> str:
    client = _get_client()
    return f"Stopping all nodes.\n{_fmt(await client.stop_all_nodes(lab_path))}"


@tool(DESTROY, (
    "Delete a single node from a lab (and its links). Prefer deleting a node "
    "BEFORE re-wiring its neighbors — on PNETLab, editing links after the fact "
    "can drop interface bindings. Use get_lab to find the node_id."
))
async def delete_node(lab_path: str, node_id: int) -> str:
    client = _get_client()
    return f"Node {node_id} deleted.\n{_fmt(await client.delete_node(lab_path, node_id))}"


@tool(DESTROY, (
    "Wipe a node — clear its NVRAM/runtime state so it reboots fresh from the "
    "stored startup-config (PNETLab 'Wipe'). Use to factory-reset a device or "
    "force a pushed config to reload. Also frees a stuck console line."
))
async def wipe_node(lab_path: str, node_id: int) -> str:
    client = _get_client()
    return f"Node {node_id} wiped.\n{_fmt(await client.wipe_node(lab_path, node_id))}"


@tool(READ, "Get a node's status (0=stopped,1=building,2=running), console URL, and interfaces.")
async def get_node_status(lab_path: str, node_id: int) -> str:
    client = _get_client()
    node = await client.get_node_status(lab_path, node_id)
    status_map = {0: "stopped", 1: "building", 2: "running"}
    if isinstance(node, dict):
        node["status_text"] = status_map.get(int(node.get("status", 0)), "unknown")
    return _fmt(node)


# --- Configuration ---------------------------------------------------------


@tool(DESTROY, (
    "Push a startup-config to a node (stored; loads on next boot). "
    "For IOL L2 switches, include 'vtp mode transparent' before 'vlan N' or "
    "the VLAN won't persist. VPCS nodes ignore startup-config — configure "
    "their IP on the live console instead."
))
async def push_config(lab_path: str, node_id: int, config: str) -> str:
    client = _get_client()
    await client.push_node_config(lab_path, node_id, config)
    return f"Configuration pushed to node {node_id}."


@tool(READ, "Get a node's current startup-config text.")
async def get_node_config(lab_path: str, node_id: int) -> str:
    client = _get_client()
    cfg = await client.get_node_config(lab_path, node_id)
    return cfg or f"Node {node_id} has no startup configuration."


@tool(DESTROY, (
    "Explicitly stop, wipe, push startup-config, boot, and poll one selected node. "
    "Requires a node created with startup-config enabled. Returns acknowledgments, "
    "readback, running state and CLI readiness evidence as separate stages. "
    "Only ready when the verified command output contains expected_text."
))
async def reset_push_boot_node(
    lab_path: str, node_id: int, config: str, readiness_command: str,
    expected_text: str, timeout_seconds: float = 300,
) -> dict:
    return await _get_client().reset_push_boot_node(
        lab_path, node_id, config, readiness_command, expected_text, timeout_seconds
    )


@tool(DESTROY, "Preflight SHA-256-pinned config artifacts for every selected router, then reset/push/boot sequentially with per-node stage evidence. Stops at first failure.")
async def reset_trial(lab_path: str, artifacts: list[dict],
                      timeout_seconds: float = 300) -> dict:
    return await _get_client().reset_trial(lab_path, artifacts, timeout_seconds)


@tool(DESTROY, (
    "Save a RUNNING node's live running-config into its stored startup-config "
    "(PNETLab 'Export CFG'), so changes made on the device (write mem) survive "
    "a wipe/reopen. The node must be running. Pass node_id=0 to export ALL "
    "running nodes at once. Also refreshes what get_node_config returns."
))
async def export_config(lab_path: str, node_id: int = 0) -> str:
    client = _get_client()
    if node_id == 0:
        return f"Exported all running nodes.\n{_fmt(await client.export_all_configs(lab_path))}"
    await client.export_node_config(lab_path, node_id)
    return f"Node {node_id}: running-config exported to startup-config."


# --- Connectivity ----------------------------------------------------------


@tool(DESTROY, (
    "Type commands on a node's LIVE console via the Guacamole tunnel — for "
    "what push_config CAN'T do: VPCS IPs, IOL dot1Q subinterface IPs (dropped "
    "from startup-config), live 'write mem', etc. Node must be running. Pass "
    "commands as a list of lines (each sent + Enter); for IOS include 'enable' "
    "and 'configure terminal' as needed, e.g. ['enable','configure terminal',"
    "'interface e0/0.10','ip address 10.1.10.1 255.255.255.0','end','write memory']. "
    "For VPCS: ['ip 10.1.10.10/24 10.1.10.1','save']. This is write-only (no "
    "output is read back) — verify with export_config/get_node_config. Each "
    "console write is attempted once; ambiguous disconnects are quarantined "
    "and must be reconciled before another mutation. Close any open browser "
    "console tab for the node first (one connection allowed)."
))
async def send_console(lab_path: str, node_id: int, commands: list[str]) -> str:
    client = _get_client()
    res = await client.send_console(lab_path, node_id, commands)
    return (
        f"Sent {res['lines_sent']} line(s) to node {node_id} console. "
        f"Verify with export_config/get_node_config."
    )


@tool(DESTROY, (
    "Read a node's LIVE console as a screenshot (the read side send_console "
    "lacks). Returns a PNG image of the current terminal for you to read. "
    "Without commands, no keys are sent. Passing 'commands' types them first "
    "and is a mutating, one-shot operation; ambiguous dispatch is quarantined. "
    "Use type+read in ONE call to avoid console contention. Node "
    "must be running; close any open browser console tab for it. Great for "
    "verifying 'show' commands, ping results, and boot state."
))
async def read_console(lab_path: str, node_id: int, commands: list[str] | None = None):
    client = _get_client()
    png = await client.read_console(lab_path, node_id, commands or [])
    return Image(data=png, format="png")


@tool(CHANGE, "Create or find a named bridge LAN within the selected lab; returns its verified network ID.")
async def create_bridge_network(lab_path: str, name: str) -> dict:
    return await _get_client().create_bridge_network(lab_path, name)


@tool(CHANGE, "Attach one free interface of a stopped node to an existing bridge LAN; verifies the binding without editing node options.")
async def attach_interface_to_network(lab_path: str, node_id: int,
                                      node_interface: str, network_id: int) -> dict:
    return await _get_client().attach_interface_to_network(
        lab_path, node_id, iol_interface_index(node_interface), network_id)


@tool(CHANGE, (
    "Create a point-to-point link between two node interfaces. "
    "Interfaces may be given as an index or an interface name. "
    "IMPORTANT: IOL interfaces are indexed 0/16/32/48 (e0/0=0, e0/1=16, "
    "e0/2=32, e0/3=48); VPCS uses 0. You can pass 'e0/1' and it is converted "
    "automatically. Use get_lab to see each node's interface map. "
    "Do NOT connect nodes after editing them — wire the topology, then start."
))
async def connect_nodes(
    lab_path: str,
    node1_id: int,
    node1_interface: str,
    node2_id: int,
    node2_interface: str,
    network_name: str = "",
    network_type: str = "bridge",
) -> str:
    client = _get_client()
    if1 = iol_interface_index(node1_interface)
    if2 = iol_interface_index(node2_interface)
    await client.connect_p2p(lab_path, node1_id, if1, node2_id, if2)
    return (
        f"Connected node {node1_id} (if {node1_interface}->{if1}) to "
        f"node {node2_id} (if {node2_interface}->{if2})."
    )


@tool(DESTROY, (
    "Remove the link on a node's interface (deletes the underlying network). "
    "For a point-to-point link this disconnects BOTH ends, so you only pass one "
    "side. Interface may be an index or an 'e0/1'-style name (IOL 0/16/32/48). "
    "Use get_lab to see which interfaces are connected."
))
async def disconnect_nodes(lab_path: str, node_id: int, node_interface: str) -> str:
    client = _get_client()
    idx = iol_interface_index(node_interface)
    await client.disconnect(lab_path, node_id, idx)
    return f"Disconnected node {node_id} interface {node_interface} (->{idx})."


# --- Templates / folders ---------------------------------------------------


@tool(READ, (
    "Get a node template's add-node option schema — the valid/default fields "
    "for that image (e.g. ram, ethernet count, image filename, nvram). Use "
    "before add_node to pick correct parameters. Get template keys from list_images."
))
async def get_template_options(template: str) -> str:
    client = _get_client()
    return _fmt(await client.get_template(template)) or f"No options for '{template}'."


@tool(CHANGE, "Create a workspace subfolder for organizing labs. path='/' for the root.")
async def create_folder(name: str, path: str = "/") -> str:
    client = _get_client()
    return f"Folder '{name}' created in '{path}'.\n{_fmt(await client.create_folder(path, name))}"


@tool(DESTROY, (
    "Delete a workspace folder AND everything inside it (irreversible). "
    "Blocked with 'error_folder_running' if any lab under it is running."
))
async def delete_folder(folder_path: str) -> str:
    client = _get_client()
    return f"Folder '{folder_path}' deleted.\n{_fmt(await client.delete_folder(folder_path))}"


@tool(DESTROY, (
    "Export a lab to a .zip backup and save it to a local file. Pass save_path "
    "as a file or directory (defaults to the current directory). Returns the "
    "saved path. Round-trips with upload_lab."
))
async def download_lab(lab_path: str, save_path: str = "") -> str:
    client = _get_client()
    filename, content = await client.download_lab(lab_path)
    target = save_path or os.path.join(os.getcwd(), filename)
    if save_path and os.path.isdir(save_path):
        target = os.path.join(save_path, filename)
    with open(target, "wb") as fh:
        fh.write(content)
    return f"Lab '{lab_path}' exported to {target} ({len(content)} bytes)."


@tool(CHANGE, (
    "Import a lab from a local .zip (previously produced by download_lab) into "
    "a workspace folder. Pass the local zip path and the destination folder "
    "(default '/'). The folder must already exist."
))
async def upload_lab(zip_file_path: str, folder: str = "/") -> str:
    client = _get_client()
    with open(zip_file_path, "rb") as fh:
        content = fh.read()
    name = os.path.basename(zip_file_path)
    result = await client.upload_lab(content, folder, name)
    return f"Imported '{name}' into '{folder}'.\n{_fmt(result)}"


@tool(CHANGE, (
    "Clone an existing lab into the same folder under a new name (copies the "
    "whole topology + configs). Great for templating — duplicate a base lab N "
    "times. 'name' is the clone's new name (no .unl needed)."
))
async def clone_lab(source_lab_path: str, name: str) -> str:
    client = _get_client()
    return f"Lab cloned to '{name}'.\n{_fmt(await client.clone_lab(source_lab_path, name))}"


@tool(CHANGE, (
    "Move a lab into another workspace folder. The destination folder must "
    "already exist (use create_folder first). Pass folder='/' for the root."
))
async def move_lab(lab_path: str, folder: str) -> str:
    client = _get_client()
    return f"Lab moved to '{folder}'.\n{_fmt(await client.move_lab(lab_path, folder))}"


@tool(CHANGE, (
    "Rename a lab (changes its .unl filename). PNETLab sanitizes the new name "
    "(special characters are stripped). Pass the new name without .unl."
))
async def rename_lab(lab_path: str, new_name: str) -> str:
    client = _get_client()
    return f"Lab renamed to '{new_name}'.\n{_fmt(await client.rename_lab(lab_path, new_name))}"


@tool(DESTROY, (
    "Fully stop a running lab across ALL its open sessions/pods (stops nodes "
    "and destroys the pods). Use this to clear 'error_lab_running' before "
    "deleting a lab that's still open — including one running under another "
    "user's session. Find running labs with list_running_labs."
))
async def stop_lab(lab_path: str) -> str:
    client = _get_client()
    return f"Stopped lab '{lab_path}'.\n{_fmt(await client.stop_lab(lab_path))}"


@tool(CHANGE, (
    "Bounded infrastructure preflight for an already enrolled Debian host: optionally start once, "
    "wait for pinned SSH and node identity, restore explicit experiment CIDR/gateway and optionally "
    "enable TCP22. No console enrollment, reset, semantic probes or automatic mutation retries. "
    "Run before trials; returns recorded steps and a deadline-bounded status."
))
async def ensure_linux_ready(lab_path: str, node_id: int, cidr: str,
                             gateway: str | None = None, start_if_stopped: bool = False,
                             require_tcp22: bool = False, timeout_seconds: float = 600) -> dict:
    return await _get_client().ensure_linux_ready(lab_path, node_id, cidr, gateway,
                                                start_if_stopped, require_tcp22, timeout_seconds)
