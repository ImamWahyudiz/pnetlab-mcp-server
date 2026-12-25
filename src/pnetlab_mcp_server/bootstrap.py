"""Console-assisted bootstrap; only authenticated SSH evidence can yield ready."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import json
import os
import re
import secrets
import shlex
import time
import zlib
from pathlib import Path
from typing import Literal

import asyncssh
from pydantic import BaseModel, ConfigDict
from websockets.exceptions import ConnectionClosed

from .client import PNetLabClientError, UnknownDispatchError, _guac_instr
from .execution import ExecutionProfile
from .guac_screen import GuacScreen, parse_instructions
from .profiles import resolve_profile, runtime_key


class RediscoveryPending(ValueError):
    """No trusted endpoint is reachable yet; safe to poll without changing trust."""


class PrepareResult(BaseModel):
    status: str = "requires_action"
    stage: str = "preflight"
    lab_path: str
    node_id: int
    action_required: str | None = None
    endpoint: str | None = None
    screenshot_path: str | None = None
    attempt_id: str | None = None
    boot_id: str | None = None
    experiment_interface: str | None = None
    experiment_address: str | None = None
    retryable: bool = False
    ssh_verified: bool = False
    management_default_route: bool = False


class ConsoleReport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    nonce: str
    host: str
    fingerprint: str
    boot_id: str
    management_interface: str
    experiment_interface: str
    experiment_address: str | None = None


ConsoleAction = Literal[
    "inspect",
    "rediscover",
    "open_terminal",
    "login_username",
    "login_password",
    "sudo_password",
    "configure",
    "report",
    "verify",
    "observe",
    "report_failure",
]


def identity_path(client, path: str, node_id: int, node: dict) -> Path:
    directory = Path(client.management_config.get("known_hosts_dir", "artifacts/ssh-hosts"))
    identity = (client.base_url, client.username, path, node_id,
                node.get("uuid"), node.get("image"))
    return directory / (hashlib.sha256(repr(identity).encode()).hexdigest() + ".identity.json")


async def console_step(
    client, node_id: int, text: str | list[str] | None = None, terminal: bool = False
) -> bytes:
    """Journal any VNC input before opening the socket; observe remains read-only."""
    action = lambda: _console_step_once(client, node_id, text, terminal)
    if text is not None or terminal:
        inputs = text if isinstance(text, list) else [text or "<terminal-open>"]
        return await client._run_console_mutation(node_id, inputs, action)
    return await action()


async def _console_step_once(
    client, node_id: int, text: str | list[str] | None, terminal: bool
) -> bytes:
    """Capture without nudging Enter; credentials are read locally and never returned."""
    ws = await client._open_console_ws(node_id)
    screen = GuacScreen(1024, 768)

    async def pump():
        leftover = ""
        async for message in ws:
            instructions, leftover = parse_instructions(
                leftover
                + (message if isinstance(message, str) else message.decode("utf-8", "replace"))
            )
            for instruction in instructions:
                if instruction and instruction[0] == "sync":
                    await ws.send(_guac_instr(*instruction))
                screen.handle(instruction)

    reader = asyncio.create_task(pump())
    try:
        await asyncio.sleep(1)
        if terminal:
            # The stock Debian 10 Xfce image has a terminal launcher in its
            # 1024x768 bottom dock; its Ctrl+Alt+T shortcut is not enabled.
            # Caller must first observe the unlocked stock desktop.
            await ws.send(_guac_instr("mouse", 440, 741, 1))
            await ws.send(_guac_instr("mouse", 440, 741, 0))
        if text is not None:
            for line in text if isinstance(text, list) else [text]:
                for char in line:
                    shifted = char.isupper() or char in '~!@#$%^&*()_+{}|:\"<>?'
                    if shifted:
                        await ws.send(_guac_instr("key", 65505, 1))
                    await ws.send(_guac_instr("key", ord(char), 1))
                    await ws.send(_guac_instr("key", ord(char), 0))
                    if shifted:
                        await ws.send(_guac_instr("key", 65505, 0))
                    # Match the existing VNC typing pace; faster bursts overrun QEMU input.
                    await asyncio.sleep(0.02)
                await ws.send(_guac_instr("key", 65293, 1))
                await ws.send(_guac_instr("key", 65293, 0))
                await asyncio.sleep(0.15)
        await asyncio.sleep(2)
        if reader.done():
            reader.result()
            raise ConnectionError("Console disconnected")
        return screen.png()
    finally:
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)
        await ws.close()


def guest_commands(nonce: str, configure: bool) -> list[str]:
    if not re.fullmatch(r"[0-9a-f]{24}", nonce):
        raise ValueError("Invalid bootstrap nonce")
    source = Path(__file__).with_name("guest_bootstrap.py").read_bytes()
    packed = base64.b64encode(zlib.compress(source)).decode("ascii")
    settings = json.dumps({"nonce": nonce, "configure": configure})
    path = f"/tmp/pnetlab-mcp-{nonce}.b64"
    digest = hashlib.sha256(packed.encode()).hexdigest()
    commands = [f": > {path}"]
    commands.extend(
        f"printf %s {shlex.quote(packed[i : i + 96])} >> {path}" for i in range(0, len(packed), 96)
    )
    program = (
        f"import sys,zlib,base64,hashlib;sys.argv=['bootstrap',{settings!r}];"
        f"s=open({path!r}).read();"
        f"assert hashlib.sha256(s.encode()).hexdigest()=={digest!r};"
        "exec(zlib.decompress(base64.b64decode(s)))"
    )
    commands.append("sudo -- python3 -c " + shlex.quote(program))
    return commands


def management_problem(client, node: dict, networks: dict) -> str | None:
    interfaces = node.get("ethernets", {})
    if len(interfaces) != 2:
        return (
            "Node needs exactly two NICs (experiment index 0, management index 1). "
            "Existing node was not edited or stopped."
        )
    network_type = client.management_config.get("network_type")
    if not network_type:
        return (
            "Set PNETLAB_MANAGEMENT_NETWORK_TYPE once to an externally reachable "
            "PNETLab cloud; NAT is not assumed reachable."
        )
    management = interfaces.get("1", interfaces.get(1, {}))
    network = networks.get(str(management.get("network_id")), {})
    if network.get("type") != network_type:
        return "NIC index 1 is not connected to the configured management cloud."
    experiment = interfaces.get("0", interfaces.get(0, {}))
    if str(experiment.get("network_id")) == str(management.get("network_id")):
        return "Experiment and management NICs must use different networks."
    return None


async def verify_ssh(
    client, profile: ExecutionProfile, report: ConsoleReport, key: tuple, node: dict
) -> dict:
    host = str(ipaddress.ip_address(report.host))
    username = os.environ.get(profile.username_env) if profile.username_env else profile.username
    password = os.environ.get(profile.password_env) if profile.password_env else None
    if not username or (profile.password_env and password is None):
        raise ValueError("Configured guest credentials are missing")
    accepted = []

    class PinnedClient(asyncssh.SSHClient):
        def validate_host_public_key(self, _host, _addr, _port, public_key):
            if public_key.get_fingerprint("sha256") == report.fingerprint:
                accepted.append(public_key)
                return True
            return False

    options = dict(
        username=username,
        password=password,
        known_hosts=asyncssh.import_known_hosts(""),
        client_keys=[],
        config=None,
        gss_host=None,
        agent_path=None,
        client_factory=PinnedClient,
        server_host_key_algs=["ssh-ed25519"],
    )
    if profile.ssh_key_file:
        options["client_keys"] = [profile.ssh_key_file]
    async with asyncssh.connect(host, profile.ssh_port, **options) as connection:
        check = await connection.run(
            "cat /run/pnetlab-mcp-bootstrap.json; printf '\\n'; "
            "cat /proc/sys/kernel/random/boot_id",
            check=False,
        )
        if check.exit_status != 0:
            raise ValueError("Bootstrap report unavailable over SSH")
        report_text, boot = check.stdout.strip().rsplit("\n", 1)
        observed = ConsoleReport.model_validate_json(report_text)
        if observed != report or boot != report.boot_id:
            raise ValueError("Guest identity or console report changed; rediscover via console")
        addresses = await connection.run("ip -j -4 addr", check=False)
        if addresses.exit_status != 0:
            raise ValueError("Cannot verify current interface addresses")
        links = await connection.run("ip -j link", check=False)
        if links.exit_status != 0:
            raise ValueError("Cannot verify current interfaces")
        interface_names = {row["ifname"] for row in json.loads(links.stdout)}
        current = {
            row["ifname"]: [a["local"] for a in row.get("addr_info", [])]
            for row in json.loads(addresses.stdout)
        }
        if (
            host not in current.get(report.management_interface, [])
            or report.management_interface == report.experiment_interface
            or report.experiment_interface not in interface_names
            or (
                report.experiment_address
                and report.experiment_address not in current[report.experiment_interface]
            )
        ):
            raise ValueError("Interface addresses changed; rediscover via console")
        routes = await connection.run("ip -j route show default", check=False)
        if routes.exit_status != 0 or any(
            r.get("dev") == report.management_interface for r in json.loads(routes.stdout)
        ):
            raise ValueError("Management default route would contaminate probe routing")
    if not accepted:
        raise ValueError("SSH host identity was not verified")
    directory = Path(client.management_config.get("known_hosts_dir", "artifacts/ssh-hosts"))
    directory.mkdir(parents=True, exist_ok=True)
    name = hashlib.sha256(repr(key).encode()).hexdigest() + ".known_hosts"
    path = directory / name
    path.write_text(
        f"{host},[{host}]:{profile.ssh_port} " + accepted[0].export_public_key().decode(),
        encoding="utf-8",
    )
    identity_path(client, key[2], key[3], node).write_text(json.dumps({
        "fingerprint": report.fingerprint,
        "public_key": accepted[0].export_public_key().decode().strip(),
        "management_interface": report.management_interface,
        "experiment_interface": report.experiment_interface,
        "uuid": node.get("uuid"),
        "image": node.get("image"),
    }), encoding="utf-8")
    return dict(
        ssh_host=host,
        ssh_port=profile.ssh_port,
        ssh_known_hosts=str(path.resolve()),
        expected_boot_id=report.boot_id,
        experiment_interface=report.experiment_interface,
        experiment_address=report.experiment_address,
        management_interface=report.management_interface,
        probe_sudo=True,
    )


async def rediscover_ssh(
    client, path: str, node_id: int, node: dict, profile: ExecutionProfile
) -> dict:
    """Find this node by its previously pinned host key, never by a cached IP."""
    network = ipaddress.ip_network(client.management_config["cidr"], strict=True)
    if network.version != 4 or network.num_addresses > 256:
        raise ValueError("Management CIDR must be an explicit IPv4 /24 or smaller network")
    saved = json.loads(identity_path(client, path, node_id, node).read_text(encoding="utf-8"))
    if saved.get("uuid") != node.get("uuid") or saved.get("image") != node.get("image"):
        raise ValueError("Node identity changed; bootstrap through console again")
    public_key = asyncssh.import_public_key(saved["public_key"])
    if public_key.get_fingerprint("sha256") != saved["fingerprint"]:
        raise ValueError("Stored host key fingerprint is inconsistent")
    username = os.environ.get(profile.username_env) if profile.username_env else profile.username
    password = os.environ.get(profile.password_env) if profile.password_env else None
    if not username or (profile.password_env and password is None):
        raise ValueError("Configured guest credentials are missing")

    # A connect that finds nobody costs its full 1.5 s, so width decides the scan time.
    limit = asyncio.Semaphore(128)

    async def has_ssh(address):
        async with limit:
            try:
                _reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(str(address), profile.ssh_port), 1.5
                )
                writer.close()
                await writer.wait_closed()
                return str(address)
            except (OSError, asyncio.TimeoutError):
                return None

    candidates = [host for host in await asyncio.gather(
        *(has_ssh(address) for address in network.hosts())
    ) if host]
    matches = []
    diagnostics = {"ssh_endpoints": len(candidates), "pinned_key": 0,
                   "node_uuid": 0, "network_identity": 0}
    class PinnedClient(asyncssh.SSHClient):
        def __init__(self, accepted):
            self.accepted = accepted

        def validate_host_public_key(self, _host, _addr, _port, candidate):
            if candidate.get_fingerprint("sha256") == saved["fingerprint"]:
                self.accepted.append(candidate)
                return True
            return False

    handshakes = asyncio.Semaphore(16)

    async def check(host):
        async with handshakes:
            await verify_candidate(host)

    async def verify_candidate(host):
        accepted = []

        options = dict(
            username=username, password=password, known_hosts=asyncssh.import_known_hosts(""),
            client_keys=[profile.ssh_key_file] if profile.ssh_key_file else [], config=None,
            gss_host=None, agent_path=None,
            client_factory=lambda accepted=accepted: PinnedClient(accepted),
            server_host_key_algs=["ssh-ed25519"],
            connect_timeout=8,
        )
        try:
            async with asyncssh.connect(host, profile.ssh_port, **options) as connection:
                diagnostics["pinned_key"] += 1
                # Stock Debian templates may clone the same SSH host key into
                # every guest. Bind rediscovery to PNETLab's per-node QEMU UUID
                # as well, rather than accepting the first matching key.
                uuid_check = await connection.run(
                    "sudo -S -p '' cat /sys/class/dmi/id/product_uuid",
                    input=(password or "") + "\n", check=False,
                )
                if (uuid_check.exit_status != 0 or
                        uuid_check.stdout.strip().casefold() !=
                        str(node.get("uuid") or "").casefold()):
                    return
                diagnostics["node_uuid"] += 1
                boot = await connection.run("cat /proc/sys/kernel/random/boot_id", check=False)
                links = await connection.run("ip -j link", check=False)
                addresses = await connection.run("ip -j -4 addr", check=False)
                routes = await connection.run("ip -j route show default", check=False)
                if any(item.exit_status != 0 for item in (boot, links, addresses, routes)):
                    return
                names = {row["ifname"] for row in json.loads(links.stdout)}
                current = {
                    row["ifname"]: [item["local"] for item in row.get("addr_info", [])]
                    for row in json.loads(addresses.stdout)
                }
                management = saved["management_interface"]
                experiment = saved["experiment_interface"]
                identity_checks = {
                    "management_address": host in current.get(management, []),
                    "experiment_interface": experiment in names,
                    "distinct_interfaces": management != experiment,
                    "boot_id": bool(boot.stdout.strip()),
                    "pinned_key": bool(accepted),
                }
                if (
                    not all(identity_checks.values())
                ):
                    diagnostics["identity_checks"] = identity_checks
                    return
                diagnostics["network_identity"] += 1
                experiment_addresses = current.get(experiment, [])
                matches.append((
                    host, boot.stdout.strip(),
                    experiment_addresses[0] if len(experiment_addresses) == 1 else None,
                    any(row.get("dev") == management for row in json.loads(routes.stdout)),
                ))
        except asyncssh.PermissionDenied:
            if accepted:
                raise
        except (OSError, asyncssh.Error) as exc:
            diagnostics["last_handshake_error"] = type(exc).__name__
            diagnostics["host_key_observed"] = bool(accepted)
            return
    outcomes = await asyncio.gather(*(check(host) for host in candidates), return_exceptions=True)
    failures = [outcome for outcome in outcomes if isinstance(outcome, BaseException)]
    if failures:
        # The pinned host refusing the login says more than any other failure.
        raise next((exc for exc in failures if isinstance(exc, asyncssh.PermissionDenied)),
                   failures[0])
    if len(matches) != 1:
        error = RediscoveryPending if not matches else ValueError
        raise error(
            "Trusted SSH endpoint was not unique or reachable; inspect the management cloud "
            f"(matches={len(matches)}, {diagnostics})"
        )
    host, boot_id, experiment_address, management_default_route = matches[0]
    known_hosts = identity_path(client, path, node_id, node).with_suffix(".known_hosts")
    known_hosts.write_text(
        f"{host},[{host}]:{profile.ssh_port} {saved['public_key']}\n", encoding="utf-8"
    )
    return dict(
        ssh_host=host, ssh_port=profile.ssh_port, ssh_known_hosts=str(known_hosts.resolve()),
        expected_boot_id=boot_id, management_interface=saved["management_interface"],
        experiment_interface=saved["experiment_interface"],
        experiment_address=experiment_address, probe_sudo=True,
        management_default_route=management_default_route,
    )


async def prepare(
    client,
    lab_path: str,
    node_id: int,
    action: ConsoleAction = "inspect",
    console_report: dict | None = None,
    timeout_seconds: float = 180,
) -> PrepareResult:
    path = client._normalize_lab_path(lab_path)
    result = PrepareResult(lab_path=path, node_id=node_id)

    async def operation():
        async with client.operation():
            if action not in ConsoleAction.__args__:
                raise ValueError("Unknown console action")
            # No previously verified endpoint survives another preparation attempt.
            for old_key in list(client.runtime_bindings):
                if old_key[2:4] == (path, node_id):
                    client.runtime_bindings.pop(old_key)
            node = await client.get_node(path, node_id)
            if node.get("image") != "linux-debian-10":
                result.status = "unsupported"
                result.action_required = (
                    "Automatic bootstrap currently supports linux-debian-10 only."
                )
                return
            if int(node.get("status", 0)) != 2:
                result.action_required = "Start the selected node explicitly, then prepare it."
                return
            result.action_required = management_problem(
                client, node, await client.list_networks(path)
            )
            if result.action_required:
                return
            profile = ExecutionProfile.model_validate(
                resolve_profile(client.execution_profiles, path, node_id, node)
            )
            await client.get_session_info()
            key = runtime_key(client, path, node_id, node)
            if action == "rediscover":
                result.stage = "ssh_rediscovery"
                if not client.management_config.get("cidr"):
                    result.action_required = (
                        "Set PNETLAB_MANAGEMENT_CIDR for bounded SSH rediscovery."
                    )
                    return
                if not identity_path(client, path, node_id, node).exists():
                    result.action_required = (
                        "No trusted host key for this node; complete console bootstrap once."
                    )
                    return
                binding = await rediscover_ssh(client, path, node_id, node, profile)
                management_default_route = binding.pop("management_default_route")
                client.runtime_bindings[key] = binding
                result.status = "ready"
                result.endpoint = f"{binding['ssh_host']}:{binding['ssh_port']}"
                result.boot_id = binding["expected_boot_id"]
                result.experiment_interface = binding["experiment_interface"]
                result.experiment_address = binding["experiment_address"]
                result.ssh_verified = True
                result.management_default_route = management_default_route
                if result.management_default_route:
                    result.status = "requires_action"
                    result.stage = "management_route"
                    result.action_required = (
                        "SSH identity verified, but the management NIC owns a default route. "
                        "Set the experiment address/gateway before any probe."
                    )
                return
            previous = client.bootstrap_attempts.get((path, node_id))
            if action == "inspect" or not previous or previous["key"] != key:
                client.invalidate_runtime(path, node_id)
                previous = {
                    "key": key,
                    "nonce": secrets.token_hex(12),
                    "time": time.monotonic(),
                    "report_requested": False,
                    "sudo_pending": False,
                }
                client.bootstrap_attempts[(path, node_id)] = previous
            if time.monotonic() - previous["time"] > 1800:
                result.action_required = "Bootstrap attempt expired; inspect again."
                return
            result.attempt_id = previous["nonce"]
            if action == "report_failure":
                failures = {
                    "sudo_denied": "Grant this guest account sudo access, then retry setup.",
                    "login_failed": "Verify guest credentials and the visible login prompt.",
                    "dhclient_missing": "Install isc-dhcp-client in the guest image.",
                    "management_ipv4_missing_or_ambiguous": (
                        "Check DHCP on the configured management cloud and NIC 1 wiring."
                    ),
                    "openssh_install_failed_check_package_access": (
                        "Provide working package access or preinstall openssh-server in the image."
                    ),
                    "ssh_service_inactive_run_configure": (
                        "Run configure at a guest shell to enable SSH; inspect service errors."
                    ),
                    "management_default_route_present_remove_before_probing": (
                        "Remove the management default route; "
                        "preserve the experiment default route."
                    ),
                    "console_unavailable": "Check this account's access to the VNC console.",
                }
                error = (console_report or {}).get("error")
                if not isinstance(error, str) or error not in failures:
                    raise ValueError("Unknown console failure")
                result.stage = "console_failure"
                result.action_required = failures[error]
                return
            if action == "verify":
                result.stage = "ssh_verification"
                report = ConsoleReport.model_validate(console_report)
                if not previous["report_requested"] or report.nonce != previous["nonce"]:
                    raise ValueError("Report is not from the current console attempt")
                binding = await verify_ssh(client, profile, report, key, node)
                client.runtime_bindings[key] = binding
                result.status = "ready"
                result.endpoint = f"{binding['ssh_host']}:{binding['ssh_port']}"
                result.ssh_verified = True
                result.boot_id = report.boot_id
                result.experiment_interface = report.experiment_interface
                result.experiment_address = report.experiment_address
                return
            text = None
            if action == "login_username":
                text = (
                    os.environ.get(profile.username_env)
                    if profile.username_env
                    else profile.username
                )
            elif action in {"login_password", "sudo_password"}:
                if action == "sudo_password" and not previous["sudo_pending"]:
                    raise ValueError("No bootstrap sudo request pending")
                text = os.environ.get(profile.password_env) if profile.password_env else None
                previous["sudo_pending"] = False
            elif action in {"configure", "report"}:
                text = guest_commands(previous["nonce"], action == "configure")
                previous["report_requested"] = True
                previous["sudo_pending"] = True
            if action in {"login_username", "login_password", "sudo_password"} and text is None:
                result.status = "authentication_error"
                result.action_required = "Set the credential environment variables for this image."
                return
            result.stage = "console"
            if isinstance(text, list):
                # Guacamole can close a long, high-volume VNC input stream.
                # Reconnect between small batches; the final guest checksum
                # detects an incomplete transfer before any report is trusted.
                for offset in range(0, len(text), 4):
                    png = await console_step(client, node_id, text[offset : offset + 4])
            else:
                png = await console_step(client, node_id, text, terminal=action == "open_terminal")
            directory = Path(client.execution_log_dir or "artifacts/executions") / "bootstrap"
            directory.mkdir(parents=True, exist_ok=True)
            file = directory / f"{previous['nonce']}.png"
            file.write_bytes(png)
            result.screenshot_path = str(file.resolve())
            result.action_required = (
                "Inspect the screenshot before choosing the next action. Send username/password "
                "only at the matching login prompt; open_terminal only on an unlocked desktop; "
                "configure/report only at a shell prompt; sudo_password only at the sudo prompt. "
                "If still running, use "
                "observe. Transcribe MCP_BOOTSTRAP_REPORT into console_report and call verify. "
                "No console screenshot is a network verdict."
            )

    try:
        if not 0 < timeout_seconds <= 300:
            raise ValueError("timeout_seconds must be in (0, 300]")
        await asyncio.wait_for(operation(), timeout_seconds)
    except asyncio.TimeoutError:
        result.status = "timeout"
        result.retryable = action == "rediscover"
        result.action_required = (
            "Stage timed out; observe the console before retrying any setup command."
        )
    except UnknownDispatchError:
        result.status = "unknown_dispatch"
        result.retryable = False
        result.action_required = (
            "Console input may have reached the guest; reconcile observed state "
            "before any further mutation."
        )
    except PNetLabClientError as exc:
        result.status = (
            "permission_denied"
            if exc.code == 403 or "permission" in exc.message.lower()
            else "api_error"
        )
        result.action_required = (
            "PNETLab rejected access; check account permissions and selected lab."
        )
    except asyncssh.PermissionDenied:
        result.status = "authentication_error"
        result.action_required = (
            "Guest SSH rejected credentials; inspect the console and SSH policy."
        )
    except ConnectionClosed:
        result.status = "connection_error"
        result.action_required = (
            "VNC console disconnected; check PNETLab Guacamole and guest load, "
            "then inspect the visible console before retrying setup."
        )
    except (OSError, asyncssh.Error) as exc:
        result.status = "connection_error"
        result.action_required = (
            f"SSH/console access failed ({type(exc).__name__}); "
            "verify management reachability and console host key."
        )
    except RediscoveryPending as exc:
        result.status = "verification_failed"
        result.retryable = True
        result.action_required = str(exc)
    except ValueError as exc:
        result.status = "verification_failed"
        result.action_required = str(exc)
    return result


async def set_experiment_address(
    client, lab_path: str, node_id: int, cidr: str, timeout_seconds: float = 45,
    gateway: str | None = None,
) -> dict:
    """Address the experiment NIC and optionally set its verified default gateway."""
    address = ipaddress.ip_interface(cidr)
    if address.version != 4 or not 3 <= timeout_seconds <= 120:
        raise ValueError("Use an IPv4 CIDR and timeout between 3 and 120 seconds")
    if gateway is not None and ipaddress.ip_address(gateway) not in address.network:
        raise ValueError("Gateway must belong to the experiment subnet")
    path = client._normalize_lab_path(lab_path)
    async with client.operation():
        node = await client.get_node(path, node_id)
        await client.get_session_info()
        key = runtime_key(client, path, node_id, node)
        binding = client.runtime_bindings.get(key)
        if not binding:
            return {"status": "requires_action", "action_required":
                    "Verify this boot with prepare_linux_node before configuring "
                    "its experiment NIC."}
        profile = ExecutionProfile.model_validate({
            **resolve_profile(client.execution_profiles, path, node_id, node), **binding
        })
        interface = binding["experiment_interface"]
        management = binding["management_interface"]
        username = (os.environ.get(profile.username_env) if profile.username_env
                    else profile.username)
        password = os.environ.get(profile.password_env) if profile.password_env else None
        if not username or not password:
            return {"status": "authentication_error", "action_required":
                    "Configured Debian credentials are missing."}
        client._assert_mutation_clear()

        async def operation():
            async with asyncssh.connect(
                binding["ssh_host"], binding["ssh_port"], username=username,
                password=password, known_hosts=binding["ssh_known_hosts"],
                client_keys=[], config=None, gss_host=None, agent_path=None,
            ) as connection:
                boot = await connection.run("cat /proc/sys/kernel/random/boot_id", check=False)
                if boot.exit_status != 0 or boot.stdout.strip() != binding["expected_boot_id"]:
                    raise ValueError("Guest boot identity changed; prepare it again")
                links = await connection.run("ip -j link", check=False)
                if links.exit_status != 0 or interface not in {
                    row["ifname"] for row in json.loads(links.stdout)
                } or interface == management:
                    raise ValueError("Experiment interface is absent or is the management NIC")
                addresses = await connection.run("ip -j -4 addr", check=False)
                routes = await connection.run("ip -j route show default", check=False)
                if (
                    addresses.exit_status == 0
                    and routes.exit_status == 0
                    and addresses.stdout.strip()
                    and routes.stdout.strip()
                ):
                    try:
                        current = {row["ifname"]: [item["local"] for item in row.get("addr_info", [])]
                                   for row in json.loads(addresses.stdout)}
                        defaults = json.loads(routes.stdout)
                        already_configured = (
                            str(address.ip) in current.get(interface, [])
                            and not any(row.get("dev") == management for row in defaults)
                            and (gateway is None or any(
                                row.get("dev") == interface and row.get("gateway") == gateway
                                for row in defaults
                            ))
                        )
                        if already_configured:
                            binding["experiment_address"] = str(address.ip)
                            return {"status": "ready", "interface": interface,
                                    "address": str(address), "boot_id": binding["expected_boot_id"],
                                    "gateway": gateway, "default_routes": defaults,
                                    "exit_code": 0, "completion_verified": True}
                    except (json.JSONDecodeError, KeyError, TypeError):
                        pass
                setup = ("ip link set " + interface + " up && ip addr replace "
                         + str(address) + " dev " + interface)
                if gateway is not None:
                    setup += (" && ip route replace default via " + gateway
                              + " dev " + interface)
                    setup += (" && (ip route del default dev " + management
                              + " 2>/dev/null || true)")
                command = "sudo -S -p '' -- sh -c " + shlex.quote(setup)
                changed = await client._run_ssh_mutation(
                    node_id, "set_experiment_address",
                    lambda: connection.run(command, input=password + "\n", check=False),
                )
                if changed.exit_status != 0:
                    return {"status": "configuration_failed", "exit_code": changed.exit_status,
                            "action_required": "Check guest sudo rights and the experiment NIC."}
                addresses = await connection.run("ip -j -4 addr", check=False)
                routes = await connection.run("ip -j route show default", check=False)
                if addresses.exit_status != 0 or routes.exit_status != 0:
                    raise ValueError("Cannot verify guest addresses and routes")
                current = {row["ifname"]: [item["local"] for item in row.get("addr_info", [])]
                           for row in json.loads(addresses.stdout)}
                defaults = json.loads(routes.stdout)
                if str(address.ip) not in current.get(interface, []) or any(
                    row.get("dev") == management for row in defaults
                ) or (gateway is not None and not any(
                    row.get("dev") == interface and row.get("gateway") == gateway
                    for row in defaults
                )):
                      raise ValueError("Experiment address or route verification failed")
                binding["experiment_address"] = str(address.ip)
                return {"status": "ready", "interface": interface,
                        "address": str(address), "boot_id": binding["expected_boot_id"],
                        "gateway": gateway, "default_routes": defaults,
                        "exit_code": changed.exit_status, "completion_verified": True}

        try:
            return await asyncio.wait_for(operation(), timeout_seconds)
        except asyncio.TimeoutError:
            client._assert_mutation_clear()
            return {"status": "timeout", "action_required":
                    "SSH setup timed out; inspect the guest before retrying."}
        except (OSError, asyncssh.Error):
            return {"status": "connection_error", "action_required":
                    "Restore verified management SSH access and retry."}
        except ValueError as exc:
            return {"status": "verification_failed", "action_required": str(exc)}


async def ensure_tcp22_service(client, lab_path: str, node_id: int,
                               activate: bool = False, timeout_seconds: float = 45) -> dict:
    """Inspect or activate guest sshd, then verify it listens on the experiment IP."""
    path = client._normalize_lab_path(lab_path)
    async with client.operation():
        node = await client.get_node(path, node_id)
        await client.get_session_info()
        binding = client.runtime_bindings.get(runtime_key(client, path, node_id, node))
        if not binding or not binding.get("experiment_address"):
            return {"status": "requires_action", "action_required":
                    "Prepare this boot and configure the experiment address first."}
        profile = ExecutionProfile.model_validate({
            **resolve_profile(client.execution_profiles, path, node_id, node), **binding})
        username = (os.environ.get(profile.username_env) if profile.username_env
                    else profile.username)
        password = os.environ.get(profile.password_env) if profile.password_env else None
        if not username or not password:
            return {"status": "authentication_error", "action_required":
                    "Configured guest credentials are missing."}
        if activate:
            client._assert_mutation_clear()

        async def inspect():
            async with asyncssh.connect(
                binding["ssh_host"], binding["ssh_port"], username=username,
                password=password, known_hosts=binding["ssh_known_hosts"],
                client_keys=[], config=None, gss_host=None, agent_path=None,
            ) as connection:
                boot = await connection.run("cat /proc/sys/kernel/random/boot_id", check=False)
                if boot.exit_status != 0 or boot.stdout.strip() != binding["expected_boot_id"]:
                    raise ValueError("Guest boot identity changed; prepare it again")
                service = await connection.run("systemctl is-active ssh", check=False)
                listeners = await connection.run("ss -H -ltn '( sport = :22 )'", check=False)
                address = binding["experiment_address"]
                listening = _tcp22_listening(listeners.stdout, address)
                activation = None
                if activate and not (service.exit_status == 0 and listening):
                    activation = await client._run_ssh_mutation(
                        node_id, "ensure_tcp22_service",
                        lambda: connection.run("sudo -S -p '' -- systemctl enable --now ssh",
                                               input=password + "\n", check=False),
                    )
                    service = await connection.run("systemctl is-active ssh", check=False)
                    listeners = await connection.run("ss -H -ltn '( sport = :22 )'", check=False)
                    listening = _tcp22_listening(listeners.stdout, address)
                return {"status": "ready" if service.exit_status == 0 and listening else
                        "requires_action", "lab_path": path, "node_id": node_id,
                        "experiment_address": address, "service_active": service.exit_status == 0,
                        "listening_on_experiment": listening,
                        "activation_exit_code": activation.exit_status if activation else None,
                        "service_exit_code": service.exit_status,
                        "listener_exit_code": listeners.exit_status,
                        "raw_output": service.stdout + listeners.stdout,
                        "stderr": service.stderr + listeners.stderr,
                        "action_required": None if listening and service.exit_status == 0 else
                        "Check ssh service and ListenAddress on the experiment NIC."}

        try:
            return await asyncio.wait_for(inspect(), timeout_seconds)
        except asyncio.TimeoutError:
            if activate:
                client._assert_mutation_clear()
            return {"status": "timeout", "action_required": "Guest SSH service check timed out."}
        except (OSError, asyncssh.Error, ValueError) as exc:
            return {"status": "verification_failed", "action_required": str(exc)}


def _tcp22_listening(raw_output: str, address: str) -> bool:
    """Recognize a listener bound to the experiment address or wildcard."""
    for line in raw_output.splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[3].rsplit(":", 1)[0] in {
            address, "0.0.0.0", "*", "[::]", "::"
        }:
            return True
    return False


async def persist_management_network(client, lab_path: str, node_id: int,
                                     timeout_seconds: float = 180) -> dict:
    """Make the management-only DHCP bootstrap survive guest restarts over pinned SSH."""
    path = client._normalize_lab_path(lab_path)
    async with client.operation():
        node = await client.get_node(path, node_id)
        await client.get_session_info()
        binding = client.runtime_bindings.get(runtime_key(client, path, node_id, node))
        if not binding:
            return {"status": "requires_action", "action_required":
                    "Verify this boot with prepare_linux_node first."}
        profile = ExecutionProfile.model_validate({
            **resolve_profile(client.execution_profiles, path, node_id, node), **binding})
        username = os.environ.get(profile.username_env) if profile.username_env else profile.username
        password = os.environ.get(profile.password_env) if profile.password_env else None
        if not username or not password:
            return {"status": "authentication_error", "action_required":
                    "Configured Debian credentials are missing."}
        client._assert_mutation_clear()
        source = Path(__file__).with_name("guest_bootstrap.py").read_bytes()
        packed = base64.b64encode(zlib.compress(source)).decode("ascii")
        settings = json.dumps({"nonce": secrets.token_hex(12), "configure": True})
        program = ("import sys,zlib,base64;sys.argv=['bootstrap'," + repr(settings) + "];"
                   "exec(zlib.decompress(base64.b64decode(" + repr(packed) + ")))" )

        async def operation():
            async with asyncssh.connect(
                binding["ssh_host"], binding["ssh_port"], username=username,
                password=password, known_hosts=binding["ssh_known_hosts"],
                client_keys=[], config=None, gss_host=None, agent_path=None,
            ) as connection:
                boot = await connection.run("cat /proc/sys/kernel/random/boot_id", check=False)
                if boot.exit_status != 0 or boot.stdout.strip() != binding["expected_boot_id"]:
                    raise ValueError("Guest boot identity changed; prepare it again")
                applied = await client._run_ssh_mutation(
                    node_id, "persist_management_network",
                    lambda: connection.run(
                        "sudo -S -p '' -- python3 -c " + shlex.quote(program),
                        input=password + "\n", check=False,
                    ),
                )
                if applied.exit_status != 0 or "MCP_BOOTSTRAP_REPORT" not in applied.stdout:
                    return {"status": "configuration_failed", "exit_code": applied.exit_status,
                            "raw_output": applied.stdout, "stderr": applied.stderr}
                managed = await connection.run(
                    "systemctl is-enabled pnetlab-mcp-management.service", check=False)
                if managed.exit_status != 0:
                    connection_name = await connection.run(
                        "nmcli -g GENERAL.CONNECTION device show " +
                        shlex.quote(binding["management_interface"]), check=False)
                    name = connection_name.stdout.strip()
                    if connection_name.exit_status != 0 or not name or name == "--":
                        return {"status": "verification_failed", "raw_output": applied.stdout,
                                "action_required": "Management DHCP has no persistent owner."}
                    settings_check = await connection.run(
                        "nmcli -g ipv4.method,ipv4.never-default,ipv4.ignore-auto-routes "
                        "connection show " +
                        shlex.quote(name), check=False)
                    if (settings_check.exit_status != 0 or
                            settings_check.stdout.strip().splitlines() !=
                            ["auto", "yes", "yes"]):
                        return {"status": "verification_failed", "raw_output": applied.stdout,
                                "action_required": "NetworkManager DHCP is not persistent and route-safe."}
                    method = "networkmanager_dhcp"
                else:
                    method = "systemd_dhclient"
                routes_check = await connection.run("ip -j route show default", check=False)
                if (routes_check.exit_status != 0 or any(
                    route.get("dev") == binding["management_interface"]
                    for route in json.loads(routes_check.stdout)
                )):
                    return {"status": "verification_failed", "raw_output": applied.stdout,
                            "action_required": "Management default route remains after persistence setup."}
                return {"status": "ready", "lab_path": path, "node_id": node_id,
                        "method": method, "boot_id": binding["expected_boot_id"],
                        "raw_output": applied.stdout, "stderr": applied.stderr,
                        "exit_code": applied.exit_status, "completion_verified": True}

        try:
            return await asyncio.wait_for(operation(), timeout_seconds)
        except asyncio.TimeoutError:
            client._assert_mutation_clear()
            return {"status": "timeout", "action_required":
                    "Guest management persistence timed out; inspect the console."}
        except (OSError, asyncssh.Error, ValueError) as exc:
            return {"status": "verification_failed", "action_required": str(exc)}
