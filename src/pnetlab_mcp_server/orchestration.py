"""Explicit, bounded node reset and startup-config deployment."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .client import PNetLabClientError, UnknownDispatchError
from .execution import ExecutionProfile, console_endpoint
from .profiles import resolve_profile


def _acknowledged(reply: object) -> bool:
    """A 2xx HTTP response alone is not a PNET operation acknowledgment."""
    if not isinstance(reply, dict):
        return False
    code = reply.get("code")
    return reply.get("status") == "success" and isinstance(code, int) and 200 <= code < 300


async def _dismiss_initial_cisco_dialog(client, lab_path: str, node_id: int) -> bool:
    """Decline IOS setup only after its exact first-boot question is observed."""
    import telnetlib3

    node = await client.get_node(lab_path, node_id)
    if node.get("template") not in {"iol", "i86bi_linux"}:
        return False
    profile = ExecutionProfile.model_validate(
        resolve_profile(client.execution_profiles, lab_path, node_id, node)
    )
    host, port = console_endpoint(client.base_url, node, profile)
    async def action() -> bool:
        reader, writer = await telnetlib3.open_connection(
            host, port, encoding="utf8", encoding_errors="replace", connect_minwait=0.05
        )
        try:
            writer.write("\r\n")
            buffer = ""
            for _ in range(20):
                try:
                    buffer += await asyncio.wait_for(reader.read(4096), 0.5)
                except asyncio.TimeoutError:
                    continue
                if "Would you like to enter the initial configuration dialog? [yes/no]:" in buffer:
                    writer.write("no\r\n")
                    await writer.drain()
                    try:
                        response = await asyncio.wait_for(reader.read(4096), 3)
                        if "Press RETURN to get started!" in response:
                            writer.write("\r\n")
                            await writer.drain()
                    except asyncio.TimeoutError:
                        pass
                    return True
                if len(buffer) > 8192:
                    return False
            return False
        finally:
            writer.close()

    return await client._run_console_mutation(node_id, ["initial_dialog_probe"], action)


async def reset_push_boot(
    client,
    lab_path: str,
    node_id: int,
    config: str,
    readiness_command: str,
    expected_text: str,
    timeout_seconds: float = 300,
) -> dict:
    """Reset one selected node and report evidence from every completed stage."""
    started = time.monotonic()
    result = {
        "operation_id": str(uuid.uuid4()),
        "lab_path": client._normalize_lab_path(lab_path),
        "node_id": node_id,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "status": "in_progress",
        "stage": "preflight",
        "steps": [],
        "config_sha256": hashlib.sha256(config.encode()).hexdigest(),
        "startup_readback_sha256": None,
        "startup_readback_comparison": None,
        "readiness_command": readiness_command,
        "expected_text": expected_text,
        "command_result": None,
        "error": None,
        "log_path": None,
    }

    def remaining() -> float:
        return timeout_seconds - (time.monotonic() - started)

    async def deadline(awaitable):
        seconds = remaining()
        if seconds <= 0:
            awaitable.close()
            raise TimeoutError("deadline_exceeded")
        return await asyncio.wait_for(awaitable, seconds)

    try:
        if (
            node_id < 1 or not config.strip() or not readiness_command.strip()
            or not expected_text or not 0 < timeout_seconds <= 1200
        ):
            result.update(
                status="invalid_request",
                error="Node, config, command, expected text and deadline are required",
            )
            return result
        node = await deadline(client.get_node(lab_path, node_id))
        if node.get("template") == "vpcs":
            result.update(status="unsupported", error="VPCS ignores startup-config")
            return result
        if str(node.get("config", "0")) != "1":
            result.update(
                status="unsupported", error="Node was not created with startup-config enabled"
            )
            return result
        result["node_name"] = node.get("name")
        if int(node.get("status", 0)) != 0:
            result["stage"] = "stop"
            reply = await deadline(client.stop_node(lab_path, node_id))
            if not _acknowledged(reply):
                raise RuntimeError("stop_acknowledgment_missing")
            result["steps"].append("stop_acknowledged")
            while remaining() > 0:
                observed = await deadline(client.get_node(lab_path, node_id))
                if int(observed.get("status", -1)) == 0:
                    break
                await deadline(asyncio.sleep(min(2, remaining())))
            else:
                raise TimeoutError("node_did_not_stop")
            result["steps"].append("stopped_observed")
        result["stage"] = "wipe"
        reply = await deadline(client.wipe_node(lab_path, node_id))
        if not _acknowledged(reply):
            raise RuntimeError("wipe_acknowledgment_missing")
        result["steps"].append("wipe_acknowledged")
        result["stage"] = "push"
        reply = await deadline(client.push_node_config(lab_path, node_id, config))
        if not _acknowledged(reply):
            raise RuntimeError("push_acknowledgment_missing")
        result["steps"].append("push_acknowledged")
        stored = await deadline(client.get_node_config(lab_path, node_id))
        result["startup_readback_sha256"] = hashlib.sha256(stored.encode()).hexdigest()
        result["startup_readback_comparison"] = (
            "byte_exact" if stored == config else "normalized_text_only"
            if stored.replace("\r\n", "\n").strip() == config.replace("\r\n", "\n").strip()
            else "mismatch"
        )
        if result["startup_readback_comparison"] == "mismatch":
            raise RuntimeError("startup_config_readback_mismatch")
        result["steps"].append("startup_config_readback_verified")
        result["stage"] = "boot"
        reply = await deadline(client.start_node(lab_path, node_id))
        if not _acknowledged(reply):
            raise RuntimeError("start_acknowledgment_missing")
        result["steps"].append("start_acknowledged")
        while remaining() > 0:
            if int((await deadline(client.get_node(lab_path, node_id))).get("status", -1)) == 2:
                break
            await deadline(asyncio.sleep(min(2, remaining())))
        else:
            raise TimeoutError("node_did_not_reach_running_state")
        result["steps"].append("running_observed")
        result["stage"] = "readiness"
        dialog_dismissed = False
        while remaining() > 0:
            command = await deadline(client.execute_command(
                lab_path, node_id, readiness_command, min(30, max(1, remaining()))
            ))
            result["command_result"] = command.model_dump()
            if (
                not dialog_dismissed
                and command.status == "unsupported"
                and command.error
                and "initial configuration dialog" in command.error
            ):
                dialog_dismissed = await deadline(
                    _dismiss_initial_cisco_dialog(client, lab_path, node_id)
                )
                if dialog_dismissed:
                    result["steps"].append("initial_dialog_declined")
                    continue
            if command.status in {"unsupported", "permission_denied", "authentication_error",
                                  "invalid_request"}:
                result.update(status="requires_action", error=command.error)
                break
            if (
                command.status == "completed" and command.completion_verified
                and not command.truncated and command.command_success is not False
                and expected_text in command.output
            ):
                result["steps"].append("readiness_text_verified")
                result["status"] = "ready"
                break
            await deadline(asyncio.sleep(min(2, remaining())))
        else:
            raise TimeoutError("readiness_not_verified")
    except asyncio.CancelledError:
        result.update(
            status="cancelled", error="Caller cancelled; last stage may have taken effect"
        )
        raise
    except (asyncio.TimeoutError, TimeoutError) as exc:
        result.update(status="timeout", error=str(exc) or "deadline_exceeded")
    except UnknownDispatchError as exc:
        result.update(status="unknown_dispatch", error=str(exc))
    except PNetLabClientError as exc:
        result.update(
            status="permission_denied" if exc.code == 403 else "api_error",
            error=f"PNETLab rejected {result['stage']} (code {exc.code})",
        )
    except (RuntimeError, OSError, ValueError) as exc:
        result.update(status="failed", error=str(exc))
    finally:
        result["finished_at"] = datetime.now(timezone.utc).isoformat()
        result["duration_ms"] = round((time.monotonic() - started) * 1000, 3)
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
