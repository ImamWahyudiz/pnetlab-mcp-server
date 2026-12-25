"""Evidence operations must not turn transport success into a semantic verdict."""

import asyncio
import hashlib
from unittest.mock import AsyncMock

import httpx2
import pytest

from test_batch import lab, router
from test_execution import console

from pnetlab_mcp_server import probes, research
from pnetlab_mcp_server.bootstrap import _tcp22_listening, set_experiment_address
from pnetlab_mcp_server.client import PNetLabClient, PNetLabClientError, UnknownDispatchError
from pnetlab_mcp_server.models import CommandResult
from pnetlab_mcp_server.research import ROUTER_COMMANDS


def evidence(command="show version", status="completed", exit_code=None):
    return CommandResult(
        execution_id="e1", lab_path="/trial.unl", node_id=1, command=command,
        started_at="now", timeout_seconds=30, status=status,
        completion_verified=status == "completed", exit_code=exit_code,
        raw_output="raw", output="Cisco IOS", command_success=True,
    )


@pytest.mark.asyncio
async def test_reset_trial_preflights_all_hashes_before_mutation(tmp_path):
    client = PNetLabClient()
    artifact = tmp_path / "r1.cfg"
    artifact.write_text("hostname R1\n", encoding="utf-8")
    client.get_node = AsyncMock(return_value={"template": "iol", "config": "1"})
    client.reset_push_boot_node = AsyncMock()
    result = await client.reset_trial("trial", [
        {"node_id": 1, "artifact_path": str(artifact), "sha256": "0" * 64},
    ])
    assert result["status"] == "failed"
    client.reset_push_boot_node.assert_not_awaited()
    await client.close()


@pytest.mark.asyncio
async def test_reset_trial_reports_partial_and_stops(tmp_path):
    client = PNetLabClient()
    artifact = tmp_path / "r.cfg"
    data = b"hostname R\n"
    artifact.write_bytes(data)
    def spec(nid):
        return {"node_id": nid, "artifact_path": str(artifact),
                "sha256": hashlib.sha256(data).hexdigest()}
    client.get_node = AsyncMock(return_value={"template": "iol", "config": "1"})
    client.reset_push_boot_node = AsyncMock(return_value={"status": "timeout"})
    result = await client.reset_trial("trial", [spec(1), spec(2)])
    assert result["status"] == "partial"
    assert list(result["nodes"]) == ["1"]
    assert client.reset_push_boot_node.await_count == 1
    await client.close()


@pytest.mark.asyncio
async def test_reset_trial_releases_session_lock_for_node_reset(tmp_path):
    client = PNetLabClient()
    artifact = tmp_path / "r.cfg"
    data = b"hostname R\n"
    artifact.write_bytes(data)
    client.get_node = AsyncMock(return_value={"template": "iol", "config": "1"})

    async def reset(*_args):
        await asyncio.wait_for(client.get_node("trial", 1), 0.2)
        return {"status": "ready"}

    client.reset_push_boot_node = AsyncMock(side_effect=reset)
    result = await client.reset_trial("trial", [{"node_id": 1,
        "artifact_path": str(artifact), "sha256": hashlib.sha256(data).hexdigest()}])
    assert result["status"] == "ready"
    await client.close()


@pytest.mark.asyncio
async def test_router_bundle_preserves_cli_error_as_partial(monkeypatch):
    async with console(router([], output={"show ip route": "% Invalid input"})) as port:
        client = PNetLabClient()
        lab(monkeypatch, client, port)
        result = await client.collect_router_evidence("trial", 1)
        await client.close()
    assert result["status"] == "partial" and list(result["commands"]) == list(ROUTER_COMMANDS)
    assert result["commands"]["routing_table"]["raw_output"].startswith("show ip route")
    assert result["commands"]["routing_table"]["command_success"] is False


@pytest.mark.asyncio
async def test_router_bundle_uses_one_session_without_deadlock(monkeypatch):
    log = []
    async with console(router(log)) as port:
        client = PNetLabClient()
        lab(monkeypatch, client, port)
        async with asyncio.timeout(10):
            result = await client.collect_router_evidence("trial", 1)
        await client.close()
    assert result["status"] == "completed"
    assert log == ["connect", "terminal length 0", *ROUTER_COMMANDS.values()]
    assert all(e["completion_verified"] for e in result["commands"].values())


@pytest.mark.asyncio
async def test_snapshot_keeps_unmeasured_version_unknown():
    client = PNetLabClient()
    client.get_topology = AsyncMock(return_value={"lab": {}, "nodes": {
        "1": {"status": 0, "template": "iol", "image": "x"}}, "networks": {}})
    client.list_image_details = AsyncMock(return_value=[])
    client.execute_command = AsyncMock()
    result = await client.environment_snapshot("trial")
    assert result["versions"]["1"]["runtime_version"] == "unknown"
    client.execute_command.assert_not_awaited()
    await client.close()


@pytest.mark.asyncio
async def test_snapshot_measures_routers_and_guests_without_deadlock(monkeypatch):
    log = []
    async with console(router(log, output={"show version": "Cisco IOS"})) as port:
        client = PNetLabClient()
        nodes, _ = lab(monkeypatch, client, port, port)
        nodes["2"].update(template="linux", image="linux-debian-10")
        client.list_image_details = AsyncMock(return_value=[])

        async def command(*args):
            assert args[1:3] == (2, "cat /etc/os-release")
            await asyncio.wait_for(client.get_node("trial", 1), 0.5)
            return evidence()

        client.execute_command = AsyncMock(side_effect=command)
        result = await client.environment_snapshot("trial")
        await client.close()
    assert result["status"] == "completed", result["error"]
    assert result["versions"]["1"]["runtime_version"] == "Cisco IOS"
    assert result["versions"]["2"]["runtime_version"] == evidence().output
    assert log == ["connect", "terminal length 0", "show version"]


@pytest.mark.asyncio
async def test_http_failure_is_saved_without_its_details(monkeypatch, tmp_path):
    client = PNetLabClient(execution_log_dir=str(tmp_path))
    nodes, _ = lab(monkeypatch, client, 1)
    client.list_image_details = AsyncMock(return_value=[])

    async def session():
        raise httpx2.ReadTimeout("cookie=secret")

    client.get_session_info = session
    bundle = await client.collect_router_evidence("trial", 1)
    assert bundle["status"] == "failed" and bundle["error"] == "PNETLab request failed (ReadTimeout)"
    snapshot = await client.environment_snapshot("trial")
    assert snapshot["status"] == "completed" and snapshot["topology"]["nodes"] == nodes
    assert snapshot["versions"]["1"]["runtime_version"] == "unknown"
    assert snapshot["versions"]["1"]["error"] == "PNETLab request failed (ReadTimeout)"
    saved = [path.read_text(encoding="utf-8") for path in tmp_path.glob("*.json")]
    assert len(saved) == 2 and not any("secret" in text for text in saved)
    await client.close()


@pytest.mark.asyncio
async def test_unmeasured_consoles_do_not_hide_guests_but_a_quarantine_does(monkeypatch):
    client = PNetLabClient()
    nodes, _ = lab(monkeypatch, client, 1, 2)
    nodes["2"].update(template="linux", image="linux-debian-10")
    client.list_image_details = AsyncMock(return_value=[])
    client.execute_command = AsyncMock(return_value=evidence())
    batch = AsyncMock(side_effect=PNetLabClientError("Deadline exceeded"))
    monkeypatch.setattr(research, "execute_batch", batch)
    result = await client.environment_snapshot("trial")
    assert result["status"] == "completed"
    assert result["versions"]["1"]["error"] == "Deadline exceeded"
    assert result["versions"]["2"]["runtime_version"] == "Cisco IOS"
    batch.side_effect = UnknownDispatchError("Unresolved mutation x")
    result = await client.environment_snapshot("trial")
    assert result["status"] == "failed" and "Unresolved" in result["error"]
    await client.close()


@pytest.mark.asyncio
async def test_traceroute_uses_numeric_experiment_source(monkeypatch):
    client = PNetLabClient()
    client.get_node = AsyncMock(return_value={"image": "linux-debian-10", "session": 1})
    client.get_session_info = AsyncMock(return_value={})
    execute = AsyncMock(return_value=evidence("traceroute", exit_code=0))
    monkeypatch.setattr(probes, "execute", execute)
    result = await client.probe_path("trial", 1, "10.3.0.10", 30, 8,
                                     "eth0", "10.1.0.10")
    assert result["completion_status"] == "completed"
    command = execute.await_args.args[3]
    assert "env LC_ALL=C traceroute -n -i eth0 -s 10.1.0.10 -m 8" in command
    assert result["raw_output"] == "raw"
    await client.close()


@pytest.mark.asyncio
async def test_traceroute_preserves_timeout(monkeypatch):
    client = PNetLabClient()
    client.get_node = AsyncMock(return_value={"image": "linux-debian-10", "session": 1})
    client.get_session_info = AsyncMock(return_value={})
    timed_out = evidence("traceroute", status="timeout")
    timed_out.timed_out = True
    timed_out.truncated = True
    monkeypatch.setattr(probes, "execute", AsyncMock(return_value=timed_out))
    result = await client.probe_path("trial", 1, "10.3.0.10", 30, 8,
                                     "eth0", "10.1.0.10")
    assert result["transport_status"] == "timeout"
    assert result["timed_out"] and result["truncated"]
    await client.close()


def test_tcp22_listener_requires_experiment_binding():
    assert _tcp22_listening("LISTEN 0 128 0.0.0.0:22 0.0.0.0:*", "10.3.0.10")
    assert _tcp22_listening("LISTEN 0 128 10.3.0.10:22 0.0.0.0:*", "10.3.0.10")
    assert not _tcp22_listening("LISTEN 0 128 192.168.1.10:22 0.0.0.0:*", "10.3.0.10")


@pytest.mark.asyncio
async def test_experiment_gateway_must_be_on_subnet():
    client = PNetLabClient()
    with pytest.raises(ValueError, match="experiment subnet"):
        await set_experiment_address(client, "trial", 1, "10.1.0.10/24", gateway="10.3.0.1")
    await client.close()

@pytest.mark.parametrize("fault", ["disconnect", "timeout"])
async def test_router_evidence_continues_on_a_new_session_after_a_failure(monkeypatch, fault):
    """One bad command costs its own row only; the rest arrive uncontaminated."""
    log, failing = [], "show ip ospf interface"
    answer = router(log, hang={failing} if fault == "timeout" else ())

    async def handler(reader, writer):
        if fault == "disconnect" and "dropped" not in log:
            log.append("dropped")
            read = reader.readline

            async def readline():
                data = await read()
                if failing.encode() in data:
                    writer.write(failing.encode() + b"\r\npart")
                    await writer.drain()
                    return b""
                return data

            reader.readline = readline
        await answer(reader, writer)

    async with console(handler) as port:
        client = PNetLabClient()
        lab(monkeypatch, client, port)
        result = await client.collect_router_evidence("trial", 1, 2)
        await client.close()
    rows = result["commands"]
    assert result["status"] == "partial" and list(rows) == list(ROUTER_COMMANDS)
    bad = rows.pop("ospf_interfaces_cost")
    assert bad["status"] == ("timeout" if fault == "timeout" else "connection_error")
    assert not bad["completion_verified"]
    assert {row["command"]: row["output"] for row in rows.values()} == {
        command: f"answer to {command}" for command in ROUTER_COMMANDS.values()
        if command != failing}
    assert log.count("connect") == 2


async def test_router_evidence_stops_when_a_mutation_becomes_uncertain(monkeypatch):
    log = []
    async with console(router(log, delay=1.1)) as port:  # the journal is rechecked after 1 s
        client = PNetLabClient()
        lab(monkeypatch, client, port)
        checks = iter([None])

        def clear():
            if next(checks, "uncertain"):
                raise UnknownDispatchError("reconcile first")

        monkeypatch.setattr(client, "_assert_mutation_clear", clear)
        await client.collect_router_evidence("trial", 1, 5)
        await client.close()
    assert "show ip route" in log and "show ip ospf neighbor detail" not in log
