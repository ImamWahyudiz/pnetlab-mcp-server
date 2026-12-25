"""MCP evidence operations; semantic verdicts belong to the evaluator."""

from __future__ import annotations

import hashlib
import json
import math
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import httpx2

from .batch import MAX_NODES_AT_ONCE, answered, execute_batch
from .client import PNetLabClientError, UnknownDispatchError


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _save(client, result: dict) -> dict:
    if client.execution_log_dir:
        try:
            directory = Path(client.execution_log_dir)
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / f"{result['operation_id']}.json"
            path.write_text(json.dumps(result, indent=2), encoding="utf-8")
            result["log_path"] = str(path.resolve())
        except OSError as exc:
            result["log_error"] = type(exc).__name__
    return result


def _reason(exc: Exception) -> str:
    """Transport errors can quote the request, so only their type is kept."""
    if isinstance(exc, httpx2.HTTPError):
        return f"PNETLab request failed ({type(exc).__name__})"
    return str(exc)


async def environment_snapshot(client, lab_path: str, version_timeout: float = 30) -> dict:
    """Combine one topology snapshot with measured version evidence where available."""
    path = client._normalize_lab_path(lab_path)
    result = dict(operation_id=str(uuid.uuid4()), lab_path=path, started_at=_now(),
                  status="completed", topology=None, images=[], versions={}, error=None)
    started = time.monotonic()
    try:
        if not 1 <= version_timeout <= 120:
            raise ValueError("version_timeout must be 1..120 seconds")
        result["topology"] = await client.get_topology(path)
        nodes = result["topology"].get("nodes", {})
        templates = {n.get("template") for n in nodes.values() if n.get("template")}
        for template in sorted(templates):
            result["images"].extend(await client.list_image_details(template))
        running = [int(nid) for nid, node in nodes.items() if int(node.get("status", 0)) == 2]
        guests = [nid for nid in running if nodes[str(nid)].get("image") == "linux-debian-10"]
        consoles = [nid for nid in running if nid not in guests]
        measured, unmeasured = {}, {}
        if consoles:
            rounds = math.ceil(len(consoles) / MAX_NODES_AT_ONCE)
            try:
                batch = await execute_batch(client, path, consoles, ["show version"],
                                            version_timeout * rounds, version_timeout)
                measured = {nid: rows[0] for nid, rows in batch.items()}
            except UnknownDispatchError:
                raise
            except (PNetLabClientError, httpx2.HTTPError) as exc:
                unmeasured = {nid: {"error": _reason(exc)} for nid in consoles}
        for nid in guests:
            measured[nid] = await client.execute_command(
                path, nid, "cat /etc/os-release", version_timeout)
        for nid in nodes:
            evidence = measured.get(int(nid))
            result["versions"][str(nid)] = {
                "runtime_version": evidence.output if evidence and answered(evidence)
                else "unknown",
                "evidence": evidence.model_dump() if evidence else None,
                **unmeasured.get(int(nid), {}),
            }
    except (PNetLabClientError, ValueError) as exc:
        result["status"] = "permission_denied" if getattr(exc, "code", None) == 403 else "failed"
        result["error"] = str(exc)
    finally:
        result["finished_at"] = _now()
        result["duration_ms"] = round((time.monotonic() - started) * 1000, 3)
    return _save(client, result)


ROUTER_COMMANDS = {
    "routing_table": "show ip route",
    "ospf_neighbors": "show ip ospf neighbor detail",
    "ospf_interfaces_cost": "show ip ospf interface",
    "interface_state": "show ip interface brief",
    "acl_attachment": "show ip interface",
    "acl_rules_counters": "show access-lists",
    "running_config": "show running-config",
}


async def collect_router_evidence(client, lab_path: str, node_id: int,
                                  timeout_seconds: float = 45) -> dict:
    path = client._normalize_lab_path(lab_path)
    result = dict(operation_id=str(uuid.uuid4()), lab_path=path, node_id=node_id,
                  started_at=_now(), status="completed", commands={}, error=None)
    started = time.monotonic()
    try:
        if not 1 <= timeout_seconds <= 120:
            raise ValueError("timeout_seconds must be 1..120")
        batch = await execute_batch(client, path, [node_id], list(ROUTER_COMMANDS.values()),
                                    timeout_seconds * len(ROUTER_COMMANDS), timeout_seconds,
                                    resume=True)
        for name, evidence in zip(ROUTER_COMMANDS, batch[node_id]):
            result["commands"][name] = evidence.model_dump()
            if not answered(evidence):
                result["status"] = "partial"
    except (PNetLabClientError, ValueError, httpx2.HTTPError) as exc:
        result["status"] = "permission_denied" if getattr(exc, "code", None) == 403 else "failed"
        result["error"] = _reason(exc)
    finally:
        result["finished_at"] = _now()
        result["duration_ms"] = round((time.monotonic() - started) * 1000, 3)
    return _save(client, result)


async def reset_trial(client, lab_path: str, artifacts: list[dict],
                      timeout_seconds: float = 300) -> dict:
    """Preflight all artifacts before invoking the existing node reset sequence."""
    path = client._normalize_lab_path(lab_path)
    result = dict(operation_id=str(uuid.uuid4()), lab_path=path, started_at=_now(),
                  status="preflight", nodes={}, error=None)
    started = time.monotonic()
    try:
        if not artifacts or not 1 <= timeout_seconds <= 1200:
            raise ValueError("Provide artifacts and timeout 1..1200 seconds")
        prepared = []
        seen = set()
        async with client.operation():
            for item in artifacts:
                nid = int(item["node_id"])
                if nid < 1 or nid in seen:
                    raise ValueError("Node IDs must be positive and unique")
                seen.add(nid)
                file = Path(item["artifact_path"]).resolve(strict=True)
                data = file.read_bytes()
                digest = hashlib.sha256(data).hexdigest()
                if digest != item["sha256"].lower():
                    raise ValueError(f"Artifact hash mismatch for node {nid}")
                config = data.decode("utf-8")
                if not config.strip():
                    raise ValueError(f"Empty config for node {nid}")
                node = await client.get_node(path, nid)
                if node.get("template") == "vpcs" or str(node.get("config")) != "1":
                    raise ValueError(f"Node {nid} does not support startup-config deployment")
                command = item.get("readiness_command", "show version")
                expected = item.get("expected_text", "Cisco")
                if not command.strip() or not expected:
                    raise ValueError(f"Readiness check missing for node {nid}")
                prepared.append((nid, config, command, expected, digest, str(file)))
        # reset_push_boot_node owns bounded sub-tasks; holding this task's session
        # lock across it would deadlock those sub-tasks before any reset stage.
        result["status"] = "running"
        for nid, config, command, expected, digest, file in prepared:
            node_result = await client.reset_push_boot_node(
                path, nid, config, command, expected, timeout_seconds)
            result["nodes"][str(nid)] = {
                "artifact_path": file, "artifact_sha256": digest, "reset": node_result}
            if node_result["status"] != "ready":
                result["status"] = ("unknown_dispatch" if node_result["status"] == "unknown_dispatch"
                                    else "partial")
                break
        else:
            result["status"] = "ready"
    except UnknownDispatchError as exc:
        result["status"] = "unknown_dispatch"
        result["error"] = str(exc)
    except (KeyError, OSError, UnicodeError, ValueError, PNetLabClientError) as exc:
        result["status"] = "permission_denied" if getattr(exc, "code", None) == 403 else "failed"
        result["error"] = str(exc)
    finally:
        result["finished_at"] = _now()
        result["duration_ms"] = round((time.monotonic() - started) * 1000, 3)
    return _save(client, result)
