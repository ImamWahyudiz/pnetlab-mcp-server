"""Reset orchestration must distinguish API acknowledgment from device readiness."""

from unittest.mock import AsyncMock

import pytest

from pnetlab_mcp_server import orchestration
from pnetlab_mcp_server.client import PNetLabClient
from pnetlab_mcp_server.models import CommandResult


def command_result(output="Version 1"):
    return CommandResult(
        execution_id="test", lab_path="/a.unl", node_id=1, command="show version",
        started_at="now", timeout_seconds=30, status="completed",
        completion_verified=True, command_success=None, output=output,
    )


@pytest.mark.asyncio
async def test_reset_push_boot_verifies_each_stage(tmp_path):
    client = PNetLabClient(execution_log_dir=str(tmp_path))
    states = iter([2, 0, 2])
    client.get_node = AsyncMock(side_effect=lambda *_: {
        "name": "R1", "template": "iol", "config": "1", "status": next(states)
    })
    ack = {"code": 200, "status": "success"}
    client.stop_node = AsyncMock(return_value=ack)
    client.wipe_node = AsyncMock(return_value=ack)
    client.push_node_config = AsyncMock(return_value=ack)
    client.get_node_config = AsyncMock(return_value="hostname R1\r\n")
    client.start_node = AsyncMock(return_value=ack)
    client.execute_command = AsyncMock(return_value=command_result())
    result = await client.reset_push_boot_node(
        "a", 1, "hostname R1\n", "show version", "Version 1", 30
    )
    assert result["status"] == "ready" and result["stage"] == "readiness"
    assert result["steps"] == [
        "stop_acknowledged", "stopped_observed", "wipe_acknowledged",
        "push_acknowledged", "startup_config_readback_verified",
        "start_acknowledged", "running_observed", "readiness_text_verified",
    ]
    assert "hostname R1" not in (tmp_path / f"{result['operation_id']}.json").read_text()
    await client.close()


@pytest.mark.asyncio
async def test_missing_wipe_ack_stops_before_push(tmp_path):
    client = PNetLabClient(execution_log_dir=str(tmp_path))
    client.get_node = AsyncMock(return_value={"template": "iol", "config": "1", "status": 0})
    client.wipe_node = AsyncMock(return_value={"code": 200, "status": "unknown"})
    client.push_node_config = AsyncMock()
    result = await client.reset_push_boot_node(
        "a", 1, "hostname R1", "show version", "Version 1", 30
    )
    assert result["status"] == "failed" and result["error"] == "wipe_acknowledgment_missing"
    client.push_node_config.assert_not_awaited()
    await client.close()


@pytest.mark.asyncio
async def test_reset_declines_exact_initial_dialog_once(monkeypatch, tmp_path):
    client = PNetLabClient(execution_log_dir=str(tmp_path))
    states = iter([0, 2])
    client.get_node = AsyncMock(side_effect=lambda *_: {
        "name": "R1", "template": "iol", "config": "1", "status": next(states)
    })
    ack = {"code": 200, "status": "success"}
    client.wipe_node = AsyncMock(return_value=ack)
    client.push_node_config = AsyncMock(return_value=ack)
    client.get_node_config = AsyncMock(return_value="hostname R1")
    client.start_node = AsyncMock(return_value=ack)
    dialog = command_result("")
    dialog.status = "unsupported"
    dialog.completion_verified = False
    dialog.error = "Cisco initial configuration dialog is open; answer no on console"
    client.execute_command = AsyncMock(side_effect=[dialog, command_result()])
    dismiss = AsyncMock(return_value=True)
    monkeypatch.setattr(orchestration, "_dismiss_initial_cisco_dialog", dismiss)
    result = await client.reset_push_boot_node(
        "a", 1, "hostname R1", "show version", "Version 1", 30
    )
    assert result["status"] == "ready"
    assert "initial_dialog_declined" in result["steps"]
    dismiss.assert_awaited_once()
    await client.close()
