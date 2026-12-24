"""What an MCP client sees: hints, readable failures, compact answers."""

import json
from unittest.mock import AsyncMock

import pytest
from mcp import Client
from pydantic import BaseModel, ConfigDict

from pnetlab_mcp_server import server
from pnetlab_mcp_server.client import PNetLabClientError, UnknownDispatchError


@pytest.fixture
def backend(monkeypatch):
    fake = AsyncMock()
    monkeypatch.setattr(server, "_client", fake)
    return fake


def text(result):
    assert len(result.content) == 1
    return result.content[0].text


async def test_hints_separate_reads_from_losses_and_never_invite_replay(backend):
    async with Client(server.mcp) as client:
        tools = {tool.name: tool.annotations for tool in (await client.list_tools()).tools}
    for name in ("run_commands", "get_lab", "get_running_config", "probe_host"):
        assert tools[name].read_only_hint, name
    for name in ("wipe_node", "delete_lab", "reset_trial", "execute_command", "stop_all"):
        assert not tools[name].read_only_hint and tools[name].destructive_hint, name
    assert not any(hints.idempotent_hint for hints in tools.values())


@pytest.mark.parametrize("error", [
    PNetLabClientError("Node 9 not found in lab", code=404),
    UnknownDispatchError("Unresolved mutation abc; reconcile before any new mutation"),
    ValueError("Provide unique node IDs"),
])
async def test_expected_failure_reaches_the_caller(backend, error):
    backend.get_topology.side_effect = error
    async with Client(server.mcp) as client:
        result = await client.call_tool("get_lab", {"lab_path": "a"})
    assert result.is_error and str(error) in text(result)


async def test_internal_and_validation_errors_do_not_expose_values(backend):
    class Profile(BaseModel):
        model_config = ConfigDict(extra="forbid")

    async with Client(server.mcp) as client:
        backend.get_topology.side_effect = RuntimeError("cookie=hunter2")
        internal = await client.call_tool("get_lab", {"lab_path": "a"})
        backend.get_topology.side_effect = lambda _p: Profile(password="hunter2")
        invalid = await client.call_tool("get_lab", {"lab_path": "a"})
    assert internal.is_error and "hunter2" not in text(internal)
    assert invalid.is_error and "password" in text(invalid) and "hunter2" not in text(invalid)


async def test_lab_summary_keeps_wiring_and_drops_the_rest(backend):
    backend.get_topology.return_value = {
        "lab": {"name": "a", "path": "/a.unl", "author": "x"},
        "nodes": {"1": {"name": "R1", "template": "iol", "type": "iol", "status": 2, "left": 9,
                        "image": "i", "ram": 512, "serials": [], "interfaces": {"0": "e0/0"},
                        "ethernets": {"0": {"name": "e0/0", "network_id": 3, "style": "Solid"}}}},
        "networks": {"3": {"name": "Net", "type": "bridge", "left": 1}},
    }
    async with Client(server.mcp) as client:
        full = json.loads(text(await client.call_tool("get_lab", {"lab_path": "a"})))
        brief = json.loads(text(await client.call_tool(
            "get_lab", {"lab_path": "a", "summary": True})))
    assert full == backend.get_topology.return_value
    assert brief == {
        "lab": {"name": "a", "path": "/a.unl"},
        "nodes": {"1": {"name": "R1", "template": "iol", "type": "iol", "status": 2, "image": "i",
                        "interfaces": {"0": {"name": "e0/0", "network_id": 3}}}},
        "networks": {"3": {"name": "Net", "type": "bridge"}},
    }
