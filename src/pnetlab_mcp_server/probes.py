"""Probes run inside the selected Linux guest, never on the MCP machine."""

from __future__ import annotations

import ipaddress
import json
import math
import re
import shlex
import time
import uuid
from datetime import datetime, timezone

from .execution import execute
from .models import ProbeResult
from .profiles import resolve_profile, runtime_key


async def probe_path(client, lab_path: str, node_id: int, target: str,
                     timeout_seconds: float = 30, max_hops: int = 30,
                     source_interface: str | None = None,
                     source_address: str | None = None) -> dict:
    """Return traceroute evidence, including failures, without deciding path correctness."""
    started = datetime.now(timezone.utc).isoformat()
    started_clock = time.monotonic()
    result = dict(operation_id=str(uuid.uuid4()), lab_path=client._normalize_lab_path(lab_path),
                  node_id=node_id, target=target, max_hops=max_hops, started_at=started,
                  finished_at=None, transport_status="not_started",
                  completion_status="not_started", raw_output="", stderr=None,
                  exit_code=None, timed_out=False, truncated=False, error=None,
                  execution=None)
    try:
        destination = ipaddress.ip_address(target)
        if not 1 <= max_hops <= 64 or not 5 <= timeout_seconds <= 600:
            raise ValueError("Use max_hops 1..64 and timeout 5..600 seconds")
        async with client.operation():
            node = await client.get_node(result["lab_path"], node_id)
            await client.get_session_info()
            profile = resolve_profile(client.execution_profiles, result["lab_path"], node_id,
                                      node)
            profile.update(client.runtime_bindings.get(
                runtime_key(client, result["lab_path"], node_id, node), {}))
            interface = source_interface or profile.get("experiment_interface")
            address = source_address or profile.get("experiment_address")
        if not interface or not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,15}", interface):
            raise ValueError("Verified experiment interface required")
        if not address or ipaddress.ip_address(address).version != destination.version:
            raise ValueError("Experiment source address must match target IP family")
        command = (f"env LC_ALL=C traceroute -n -i {shlex.quote(interface)} "
                   f"-s {shlex.quote(address)} -m {max_hops} -w 1 -q 1 "
                   f"{shlex.quote(str(destination))}")
        evidence = await execute(client, result["lab_path"], node_id, command,
                                 timeout_seconds, transport="ssh", required_profile="linux",
                                 probe_source=(interface, address, "traceroute"))
        result.update(source_interface=interface, source_address=address, command=command,
                      execution=evidence.model_dump(), transport_status=evidence.status,
                      completion_status=("completed" if evidence.completion_verified else
                                         "unverified"), raw_output=evidence.raw_output,
                      stderr=evidence.stderr, exit_code=evidence.exit_code,
                      timed_out=evidence.timed_out, truncated=evidence.truncated,
                      error=evidence.error)
        if evidence.status == "completed" and evidence.exit_code != 0:
            result["completion_status"] = "command_error"
            if evidence.exit_code == 127:
                result["action_required"] = "Install traceroute in the selected Linux guest."
    except (ValueError, OSError) as exc:
        result.update(completion_status="invalid_request", error=str(exc))
    finally:
        result["finished_at"] = datetime.now(timezone.utc).isoformat()
        result["duration_ms"] = round((time.monotonic() - started_clock) * 1000, 3)
    from .research import _save
    return _save(client, result)


async def probe(
    client,
    lab_path: str,
    node_id: int,
    target: str,
    kind: str = "ping",
    port: int = 22,
    count: int = 3,
    timeout_seconds: float = 15,
    source_interface: str | None = None,
    source_address: str | None = None,
) -> ProbeResult:
    address = str(ipaddress.ip_address(target))
    if (
        kind not in {"ping", "tcp"}
        or not 1 <= port <= 65535
        or not 1 <= count <= 20
        or not math.isfinite(timeout_seconds)
        or not 3 <= timeout_seconds <= 600
    ):
        raise ValueError("Use ping/tcp, port 1..65535, count 1..20, timeout 3..600 seconds")
    if not source_interface or not source_address:
        async with client.operation():
            path = client._normalize_lab_path(lab_path)
            node = await client.get_node(path, node_id)
            await client.get_session_info()
            profile = resolve_profile(client.execution_profiles, path, node_id, node)
            profile.update(
                client.runtime_bindings.get(runtime_key(client, path, node_id, node), {})
            )
            source_interface = source_interface or profile.get("experiment_interface")
            source_address = source_address or profile.get("experiment_address")
    if not source_interface or not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,15}", source_interface):
        raise ValueError(
            "A verified experiment source interface is required; prepare the Linux node first"
        )
    if (
        not source_address
        or ipaddress.ip_address(source_address).version != ipaddress.ip_address(address).version
    ):
        raise ValueError("An experiment source address in the target IP family is required")
    # Leave room for PNETLab discovery, SSH setup, and returning the guest verdict.
    remote_timeout = max(1, int(timeout_seconds) - 10)
    if kind == "ping":
        family = "-6" if ipaddress.ip_address(address).version == 6 else "-4"
        command = (
            f"LC_ALL=C ping {family} -n -I {shlex.quote(source_interface)} "
            f"-I {shlex.quote(source_address)} -c {count} "
            f"-w {remote_timeout} {shlex.quote(address)}"
        )
    else:
        script = f"""import errno, json, socket
s = socket.socket(socket.AF_INET6 if ':' in {address!r} else socket.AF_INET, socket.SOCK_STREAM)
s.settimeout({remote_timeout})
try:
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, {source_interface!r}.encode() + b'\\0')
    s.bind(({source_address!r}, 0))
    s.connect(({address!r}, {port}))
    result = {{'outcome': 'connected', 'source_address': s.getsockname()[0]}}
except OSError as e:
    outcomes = {{errno.ECONNREFUSED: 'refused', errno.ETIMEDOUT: 'timeout',
                errno.ENETUNREACH: 'unreachable', errno.EHOSTUNREACH: 'unreachable'}}
    outcome = outcomes.get(e.errno, 'execution_error')
    if isinstance(e, socket.timeout):
        outcome = 'timeout'
    result = {{'outcome': outcome, 'errno': e.errno}}
finally:
    s.close()
print(json.dumps(result))
"""
        command = "python3 -c " + shlex.quote("exec(" + repr(script) + ")")
    execution = await execute(
        client,
        lab_path,
        node_id,
        command,
        timeout_seconds,
        transport="ssh",
        required_profile="linux",
        probe_source=(source_interface, source_address, kind),
    )
    result = ProbeResult(
        source_lab=execution.lab_path,
        source_node_id=node_id,
        source_interface=source_interface,
        source_address=source_address,
        target=address,
        kind=kind,
        port=port if kind == "tcp" else None,
        count=count if kind == "ping" else None,
        execution=execution,
    )
    if execution.status != "completed" or not execution.completion_verified or execution.truncated:
        result.outcome = "execution_error"
        result.action_required = "Restore verified SSH access and the experiment source interface."
        return result
    if kind == "ping":
        match = re.search(
            r"(\d+) packets transmitted, (\d+) (?:packets )?received", execution.stdout or ""
        )
        if match and execution.exit_code in {0, 1}:
            result.packets_sent, result.packets_received = map(int, match.groups())
            result.outcome = "reachable" if result.packets_received else "no_reply"
        elif execution.exit_code not in {0, 1}:
            result.outcome = "execution_error"
    elif execution.exit_code == 0:
        try:
            data = json.loads(execution.stdout or "")
            if data.get("outcome") in {
                "connected",
                "refused",
                "timeout",
                "unreachable",
                "execution_error",
            }:
                result.outcome = data["outcome"]
                result.source_address = data.get("source_address", source_address)
                if data.get("errno") in {1, 13}:
                    result.action_required = (
                        "Guest denied binding to the experiment interface. Verify sudo rights "
                        "for the prepared Debian profile; no unbound fallback was attempted."
                    )
        except (ValueError, AttributeError):
            pass
    else:
        result.outcome = "execution_error"
        result.action_required = (
            "Check guest sudo access, python3/ping availability and source address."
        )
    return result
