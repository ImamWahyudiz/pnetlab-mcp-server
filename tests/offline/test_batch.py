"""run_commands: read-only, one console session per node, never guesses about delivery."""

import asyncio
import json
import re
import time
from pathlib import Path

import pytest
from test_execution import console, handshake

from pnetlab_mcp_server.batch import is_read_only
from pnetlab_mcp_server.client import PNetLabClient, UnknownDispatchError
from pnetlab_mcp_server.execution import TextExecution


def plain(data):
    """A received line without the client's Telnet negotiation."""
    return re.sub(rb"\xff[\xfb-\xfe].", b"", data, flags=re.S).decode().strip()


async def until(condition):
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.02)


def router(log, *, hang=(), delay=0.0, output=None):
    """A Cisco-like console that echoes, answers, and records what reached it."""
    async def handler(reader, writer):
        log.append("connect")
        await handshake(reader, writer)
        while data := await reader.readline():
            command = plain(data)
            if not command:
                continue
            log.append(command)
            writer.write(f"{command}\r\n".encode())
            if command in hang:
                writer.write(b"partial\r\n")
                await writer.drain()
                continue
            await asyncio.sleep(delay)
            body = (output or {}).get(command, f"answer to {command}")
            writer.write(f"{body}\r\nR1#".encode())
            await writer.drain()
    return handler


def lab(monkeypatch, client, *ports, **overrides):
    calls = []
    nodes = {str(i): {"id": i, "session": f"s{i}", "name": f"R{i}", "type": "iol",
                      "template": "iol", "image": "x", "console": "telnet", "status": 2,
                      "url": f"telnet://127.0.0.1:{port}", **overrides}
             for i, port in enumerate(ports, 1)}

    async def request(method, path, **_kw):
        calls.append(path)
        return {"nodes": nodes, "lab": "s1"} if method == "GET" else {}

    monkeypatch.setattr(client, "_request", request)
    return nodes, calls


def reads(log):
    return [entry for entry in log if entry not in {"connect", "terminal length 0"}]


async def test_commands_share_one_session_and_each_leaves_evidence(monkeypatch, tmp_path):
    log = []
    async with console(router(log)) as port:
        client = PNetLabClient(execution_log_dir=str(tmp_path))
        _, calls = lab(monkeypatch, client, port)
        result = await client.run_commands("a", [1], ["show ip route", "show version"], 10)
        await client.close()
    assert result["status"] == "completed"
    assert log == ["connect", "terminal length 0", "show ip route", "show version"]
    assert calls.count("/api/labs/session/topology") == calls.count("/api/auth") == 1
    rows = result["nodes"]["1"]["results"]
    assert [row["output"] for row in rows] == ["answer to show ip route", "answer to show version"]
    for row, command in zip(rows, ["show ip route", "show version"], strict=True):
        evidence = json.loads(Path(row["log_path"]).read_text(encoding="utf-8"))
        assert evidence["command"] == command and evidence["completion_verified"]
        assert evidence["raw_output"].startswith(command)
        assert "raw_output" not in row
    assert not (tmp_path / "dispatch").exists()


async def test_nodes_run_in_parallel_and_one_failure_stays_local(monkeypatch):
    async with console(router([], delay=0.4)) as one, console(router([], delay=0.4)) as two:
        client = PNetLabClient()
        nodes, _ = lab(monkeypatch, client, one, two, one, two, one)
        nodes["3"]["status"] = 0
        nodes["4"].update(template="linux", image="linux-debian-10")
        started = time.monotonic()
        result = await client.run_commands("a", [1, 2, 3, 4, 5, 9], ["show version"], 10)
        elapsed = time.monotonic() - started
        await client.close()
    row = {nid: node["results"][0] for nid, node in result["nodes"].items()}
    assert result["status"] == "partial"
    assert [row[n]["status"] for n in "12539"] == ["completed"] * 3 + ["connection_error",
                                                                      "invalid_request"]
    assert row["4"]["status"] == "unsupported" and "execute_command" in row["4"]["error"]
    assert not any(row[n]["command_sent"] for n in "349")
    assert elapsed < 2.4  # three reachable nodes take over 0.8 s each


async def test_timeout_keeps_partial_evidence_and_sends_nothing_more(monkeypatch):
    log = []
    async with console(router(log, hang={"show tech"})) as port:
        client = PNetLabClient()
        lab(monkeypatch, client, port)
        result = await client.run_commands(
            "a", [1], ["show version", "show tech", "show clock"], 2)
        await client.close()
    first, second, third = result["nodes"]["1"]["results"]
    assert result["status"] == "partial" and first["status"] == "completed"
    assert second["status"] == "timeout" and second["command_sent"]
    assert "partial" in second["output"] and not second["completion_verified"]
    assert not third["command_sent"] and third["status"] == "cancelled" and third["error"]
    assert reads(log) == ["show version", "show tech"]


async def test_earlier_text_naming_the_next_command_is_not_its_echo(monkeypatch):
    async def handler(reader, writer):
        await handshake(reader, writer)
        while data := await reader.readline():
            command = plain(data)
            if command == "show clock":
                # Stray text holding the command and then a prompt, but no echo of it.
                writer.write(b"log: operator typed show clock\r\nR1#")
            elif command:
                writer.write(f"{command}\r\nok\r\nR1#".encode())
            await writer.drain()

    async with console(handler) as port:
        client = PNetLabClient()
        lab(monkeypatch, client, port)
        result = await client.run_commands("a", [1], ["show version", "show clock"], 2)
        await client.close()
    assert [r["status"] for r in result["nodes"]["1"]["results"]] == ["completed", "timeout"]


async def test_cli_error_is_reported_and_does_not_stop_the_node(monkeypatch):
    async with console(router([], output={"show bad": "% Invalid input detected"})) as port:
        client = PNetLabClient()
        lab(monkeypatch, client, port)
        result = await client.run_commands("a", [1], ["show bad", "show version"], 10)
        await client.close()
    bad, good = result["nodes"]["1"]["results"]
    assert result["status"] == "partial"
    assert bad["command_success"] is False and good["status"] == "completed"


async def test_caller_cancellation_leaves_evidence_and_releases_the_session(monkeypatch, tmp_path):
    log = []
    async with console(router(log, hang={"show tech"})) as port:
        client = PNetLabClient(execution_log_dir=str(tmp_path))
        lab(monkeypatch, client, port)
        task = asyncio.create_task(client.run_commands("a", [1], ["show tech", "show clock"], 30))
        await until(lambda: "show tech" in log)
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        async with asyncio.timeout(1), client.operation():
            pass
        await client.close()
    evidence = {e["command"]: e for e in map(lambda p: json.loads(p.read_text()),
                                             tmp_path.glob("*.json"))}
    assert evidence["show tech"]["status"] == "cancelled" and evidence["show tech"]["command_sent"]
    assert not evidence["show clock"]["command_sent"]


async def test_session_stays_held_until_every_cancelled_node_has_stopped(monkeypatch):
    client = PNetLabClient()
    lab(monkeypatch, client, 1, 2)
    waiting, held_at_exit = [], []

    async def connect(self, _node):
        waiting.append(self.result.node_id)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            if self.result.node_id == 2:
                await asyncio.sleep(0.2)
            held_at_exit.append(client._operation_lock.locked())
            raise

    monkeypatch.setattr(TextExecution, "connect", connect)
    task = asyncio.create_task(client.run_commands("a", [1, 2], ["show version"], 30))
    await until(lambda: len(waiting) == 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert held_at_exit == [True, True]
    assert not client._operation_lock.locked()
    await client.close()


@pytest.mark.parametrize("tool", ["run_commands", "execute_command"])
async def test_deadline_during_negotiation_closes_the_console(monkeypatch, tool):
    opened, closed = [], []

    async def handler(reader, writer):
        opened.append(1)
        writer.write(b"\xff\xfd\x18")  # DO TTYPE, then silence
        await writer.drain()
        while await reader.read(100):
            pass
        closed.append(1)

    async with console(handler) as port:
        client = PNetLabClient()
        lab(monkeypatch, client, port)
        if tool == "run_commands":
            await client.run_commands("a", [1], ["show version"], 0.5)
        else:
            await client.execute_command("a", 1, "show version", 0.5)
        await until(lambda: closed)
        await client.close()
    assert len(opened) == len(closed) == 1


async def test_uncertain_mutation_elsewhere_stops_a_running_batch(monkeypatch, tmp_path):
    log = []
    async with console(router(log, delay=1.3)) as port:
        client = PNetLabClient(execution_log_dir=str(tmp_path))
        lab(monkeypatch, client, port)
        task = asyncio.create_task(client.run_commands(
            "a", [1], ["show version", "show clock"], 10))
        await until(lambda: "show version" in log)
        PNetLabClient(execution_log_dir=str(tmp_path)).journal.record("b" * 32, "intent", {})
        first, second = (await task)["nodes"]["1"]["results"]
        await client.close()
    assert first["status"] == "completed" and reads(log) == ["show version"]
    assert not second["command_sent"] and "reconcile" in second["error"]


async def test_quarantine_blocks_a_batch_before_it_connects(monkeypatch, tmp_path):
    log = []
    async with console(router(log)) as port:
        client = PNetLabClient(execution_log_dir=str(tmp_path))
        lab(monkeypatch, client, port)
        client.journal.record("a" * 32, "intent", {"path": "x"})
        with pytest.raises(UnknownDispatchError):
            await client.run_commands("a", [1], ["show version"], 5)
        await client.close()
    assert log == []


@pytest.mark.parametrize("nodes,commands,timeout", [
    ([], ["show version"], 10), ([1, 1], ["show version"], 10), ([0], ["show version"], 10),
    ([1], [], 10), ([1], ["show version"], 0), ([1], ["show version"], 601),
    ([1], ["show version"], float("nan")), ([1], ["reload"], 10),
    ([1], ["show version", "clear ip ospf process"], 10),
    (list(range(1, 52)), ["show version"] * 4, 10),
])
async def test_invalid_requests_never_reach_pnetlab(monkeypatch, nodes, commands, timeout):
    client = PNetLabClient()
    _, calls = lab(monkeypatch, client, 1)
    with pytest.raises(ValueError):
        await client.run_commands("a", nodes, commands, timeout)
    assert calls == []
    await client.close()


@pytest.mark.parametrize("command,allowed", [
    ("show ip route", True), ("sh ip int br", True), ("show run | include ospf", True),
    ("show run | s router ospf", True), ("ping 10.0.0.1", True), ("trace 10.0.0.1", True),
    ("ping 2001:db8::1 repeat 2", True), ("traceroute vrf A 10.0.0.1", True),
    ("show run | redirect flash:x", False), ("show run | tee flash:x", False),
    ("show run | include a | append flash:x", False), ("ping", False), ("ping ip", False),
    ("traceroute", False), ("show ip ?", False), ("shutdown", False), ("showx", False),
    ("ping $(reboot) 10.0.0.1", False), ("show version\nreload", False), ("show a; reload", False),
    ("ping vrf A 10.0.0.1 repeat 5 timeout 1 source Loopback0", True),
    ("ping 10.0.0.1 -c 3", True),
    ("traceroute 10.0.0.1 numeric timeout 1 probe 1 ttl 1 5", True), ("show file systems", True),
    ("ping vrf 10.0.0.1", False), ("ping 10.0.0.1 -t", False),
    ("ping 10.0.0.1 repeat 2147483647", False), ("ping 10.0.0.1 -c 100000", False),
    ("show logging process ios to-file bootflash:x.log", False),
    ("show tech-support file disk0:/x", False), ("show tech-support fil disk0:/x", False),
    ("show logging process ios to-f bootflash:x", False), ("show run to flash:x", False),
    ("show ipv6 route 2001:db8::/32", True), ("show run | include Neighbor: x", True),
    ("ping 10.0.0.1 repeat 100", False), ("ping 10.0.0.1 repeat 99 timeout 9", True),
    ("ping 10.0.0.1 timeout 99", False),
    ("show run > x", False), ("configure terminal", False), ("write memory", False),
])
def test_read_only_allowlist(command, allowed):
    assert is_read_only(command) is allowed
