"""Offline only: local console/SSH servers and HTTP mocks, no PNETLab credentials."""

import asyncio
import json
from contextlib import asynccontextmanager

import asyncssh
import httpx2
import pytest

from pnetlab_mcp_server import execution
from pnetlab_mcp_server.client import PNetLabClient, PNetLabClientError
from pnetlab_mcp_server.models import CommandResult


@asynccontextmanager
async def console(handler):
    tasks = set()

    async def connected(reader, writer):
        task = asyncio.current_task()
        tasks.add(task)
        try:
            await handler(reader, writer)
        finally:
            writer.close()
            tasks.discard(task)

    server = await asyncio.start_server(connected, "127.0.0.1", 0)
    try:
        yield server.sockets[0].getsockname()[1]
    finally:
        server.close()
        await server.wait_closed()
        for task in tasks.copy():
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def fake_node(monkeypatch, client, port=23, template="iol", **overrides):
    node = {
        "id": 1,
        "session": "s1",
        "name": "R1",
        "type": "iol",
        "template": template,
        "image": "test-image",
        "console": "telnet",
        "status": 2,
        "url": f"telnet://127.0.0.1:{port}",
        **overrides,
    }

    async def get_node(*args):
        return node

    monkeypatch.setattr(client, "get_node", get_node)

    async def get_session_info():
        return {"lab": "s1"}

    monkeypatch.setattr(client, "get_session_info", get_session_info)


async def handshake(reader, writer, prompt=b"R1#"):
    # Send Telnet WILL ECHO and WILL SUPPRESS-GO-AHEAD to exercise IAC decoding.
    writer.write(b"\xff\xfb\x01\xff\xfb\x03\r\n" + prompt)
    await writer.drain()


@pytest.mark.asyncio
async def test_telnet_fragmented_pager_invalid_command_and_evidence(monkeypatch, tmp_path):
    commands = []

    async def handler(reader, writer):
        await handshake(reader, writer)
        while data := await reader.readline():
            if b"terminal length 0" in data:
                writer.write(b"terminal length 0\r\nR1#")
                await writer.drain()
            if b"show bad" in data:
                commands.append(data)
                writer.write(b"show bad\r\n\x1b[31m% Invalid input\x1b[0m\r\n--More--")
                await writer.drain()
                assert await reader.readexactly(1) == b" "
                writer.write(b"\x08" * 8 + b"        " + b"\x08" * 8 + b"detail\r\nR")
                await writer.drain()
                await asyncio.sleep(0.03)
                writer.write(b"1#")
                await writer.drain()

    async with console(handler) as port:
        client = PNetLabClient(execution_log_dir=str(tmp_path))
        fake_node(monkeypatch, client, port)
        result = await client.execute_command("/a.unl", 1, "show bad", 3)
        await client.close()
    assert result.status == "completed", result
    assert result.completion_verified and result.command_sent
    assert result.command_success is False
    assert result.stdout is result.stderr is result.exit_code is None
    assert "\x1b[31m" in result.raw_output and "\x1b" not in result.output
    assert "detail" in result.output and len(commands) == 1
    assert json.loads((tmp_path / f"{result.execution_id}.json").read_text())["session_id"] == "s1"


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["timeout", "disconnect", "limit"])
async def test_incomplete_output_never_completes_or_retries(monkeypatch, end):
    commands = []

    async def handler(reader, writer):
        await handshake(reader, writer)
        while data := await reader.readline():
            if b"terminal length 0" in data:
                writer.write(b"terminal length 0\r\nR1#")
                await writer.drain()
            if b"show long" in data:
                commands.append(data)
                writer.write(b"show long\r\npartial " + (b"x" * 256 if end == "limit" else b""))
                await writer.drain()
                if end == "disconnect":
                    return

    if end == "limit":
        monkeypatch.setattr(execution, "MAX_OUTPUT_BYTES", 128)
    async with console(handler) as port:
        client = PNetLabClient()
        fake_node(monkeypatch, client, port)
        result = await client.execute_command("a", 1, "show long", 3)
        await client.close()
    assert (
        result.status
        == {"timeout": "timeout", "disconnect": "connection_error", "limit": "output_limit"}[end]
    )
    assert result.command_sent and not result.completion_verified
    assert "partial" in result.raw_output and len(commands) == 1
    assert result.timed_out == (end == "timeout")


@pytest.mark.asyncio
async def test_console_login_password_redacted(monkeypatch):
    monkeypatch.setenv("TEST_CONSOLE_PASSWORD", "test-secret")

    async def handler(reader, writer):
        await reader.readline()
        writer.write(b"Username:")
        await writer.drain()
        assert (await reader.readline()).strip() == b"operator"
        writer.write(b"Password:")
        await writer.drain()
        assert (await reader.readline()).strip() == b"test-secret"
        writer.write(b"\r\nR1#")
        await writer.drain()
        assert (await reader.readline()).strip() == b"terminal length 0"
        writer.write(b"terminal length 0\r\nR1#")
        await writer.drain()
        assert (await reader.readline()).strip() == b"show version"
        writer.write(b"show version\r\ntest-secret\r\nR1#")
        await writer.drain()
        await reader.read()

    async with console(handler) as port:
        client = PNetLabClient(
            execution_profiles={
                "/a.unl": {
                    "1": {
                        "username": "operator",
                        "password_env": "TEST_CONSOLE_PASSWORD",
                    }
                }
            }
        )
        fake_node(monkeypatch, client, port)
        result = await client.execute_command("a", 1, "show version", 3)
        await client.close()
    assert result.status == "completed", result
    assert "test-secret" not in result.model_dump_json()


@pytest.mark.asyncio
async def test_lock_queue_deadline_and_no_cross_lab_operations(monkeypatch):
    client = PNetLabClient()
    calls = []

    async def api(method, path, **kwargs):
        calls.append((path, client._current_lab))
        await asyncio.sleep(0.02)
        if path.endswith("topology"):
            return {"nodes": {"1": {"name": client._current_lab, "ethernets": {}}}}
        return {}

    monkeypatch.setattr(client, "_request", api)
    a, b = await asyncio.gather(client.get_node("a", 1), client.get_node("b", 1))
    assert a["name"] == "/a.unl" and b["name"] == "/b.unl"
    before = len(calls)
    async with client.operation():
        result = await client.execute_command("c", 1, "show version", 0.03)
        assert result.timeout_phase == "queue" and not result.command_sent
    assert len(calls) == before
    await client.close()


@pytest.mark.asyncio
async def test_cisco_initial_dialog_is_action_required_before_command(monkeypatch):
    async def handler(reader, writer):
        writer.write(b"Would you like to enter the initial configuration dialog? [yes/no]: ")
        await writer.drain()
        await reader.read()

    async with console(handler) as port:
        client = PNetLabClient()
        fake_node(monkeypatch, client, port)
        result = await client.execute_command("a", 1, "show version", 3)
        assert result.status == "unsupported"
        assert "initial configuration dialog" in result.error
        assert not result.command_sent
        await client.close()


class SSHServer(asyncssh.SSHServer):
    def begin_auth(self, username):
        return False


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["nonzero", "timeout", "limit", "bad_key", "no_exit_status"])
async def test_ssh_real_streams_and_host_key_check(monkeypatch, tmp_path, mode):
    async def process(proc):
        proc.stdout.write("hello\n" if mode != "limit" else "x" * 256)
        proc.stderr.write("problem\n")
        if mode == "timeout":
            await asyncio.sleep(60)
        if mode == "no_exit_status":
            proc.channel.close()
            return
        proc.exit(7)

    key = asyncssh.generate_private_key("ssh-ed25519")
    server = await asyncssh.create_server(
        SSHServer, "127.0.0.1", 0, server_host_keys=[key], process_factory=process, gss_host=None
    )
    port = server.get_port()
    known = tmp_path / "known_hosts"
    public = (
        (asyncssh.generate_private_key("ssh-ed25519") if mode == "bad_key" else key)
        .export_public_key()
        .decode()
        .strip()
    )
    known.write_text(f"[127.0.0.1]:{port} {public}\n")
    client = PNetLabClient(
        execution_profiles={
            "/a.unl": {
                "1": {
                    "ssh_host": "127.0.0.1",
                    "ssh_port": port,
                    "username": "test",
                    "ssh_known_hosts": str(known),
                }
            }
        }
    )
    fake_node(monkeypatch, client, template="linux")
    if mode == "limit":
        monkeypatch.setattr(execution, "MAX_OUTPUT_BYTES", 128)
    try:
        result = await client.execute_command("a", 1, "anything", 20)
        expected = {
            "nonzero": "completed",
            "timeout": "timeout",
            "limit": "output_limit",
            "bad_key": "connection_error",
            "no_exit_status": "connection_error",
        }
        assert result.status == expected[mode], result
        if mode == "nonzero":
            assert result.stdout == "hello\n" and result.stderr == "problem\n"
            assert result.exit_code == 7 and result.command_success is False
        if mode == "timeout":
            assert result.stdout == "hello\n" and not result.completion_verified
        if mode == "bad_key":
            assert not result.command_sent
    finally:
        await client.close()
        server.close()
        await server.wait_closed()


def fake_api(routes):
    """Serve canned replies per (method, path, sorted query); record every request."""
    seen = []

    def handler(request):
        seen.append(request)
        reply = routes[(request.method, request.url.path, tuple(sorted(request.url.params.items())))]
        return reply.pop(0) if isinstance(reply, list) else reply

    return httpx2.MockTransport(handler), seen


def reply(body, status=200, **kwargs):
    return httpx2.Response(status, json=body, **kwargs)


@pytest.mark.asyncio
async def test_inventory_queries_preserve_choices_and_reauth_binding():
    lab = {"file": "a.unl", "path": "/nested folder/a.unl"}
    images = {"value": "one.bin", "options": {"one.bin": "One", "two.bin": "Two"}}
    transport, seen = fake_api({
        ("GET", "/api/folders", (("path", "/nested folder"),)):
            reply({"data": {"labs": [lab], "folders": []}}),
        ("GET", "/api/list/templates/iol", ()): reply({"data": {"options": {"image": images}}}),
        ("GET", "/api/labs/session/topology", ()): [
            reply({"code": 401, "message": "90001"}, 401), reply({"data": {"nodes": {}}})],
        ("GET", "/store/public/auth/login/logout", ()): reply({}),
        ("GET", "/", ()): httpx2.Response(
            200, headers={"set-cookie": "XSRF-TOKEN=test-token; Path=/"}),
        ("POST", "/store/public/auth/login/login", ()): reply({"result": True}),
        ("POST", "/api/labs/session/factory/create", ()): reply({"code": 200}),
    })
    client = PNetLabClient("http://pnet.test", transport=transport)
    client._authenticated = True
    client._current_lab = "/a.unl"
    assert (await client.list_labs("nested folder"))["labs"][0]["name"] == "a.unl"
    assert (await client.list_image_details("iol"))[0]["image_options"]["two.bin"] == "Two"
    await client.list_nodes("a")
    paths = [request.url.path for request in seen]
    login = seen[paths.index("/store/public/auth/login/login")]
    assert login.headers["X-XSRF-TOKEN"] == "test-token"
    assert paths.count("/api/labs/session/topology") == 2
    assert paths.count("/api/labs/session/factory/create") == 1
    assert client._current_lab == "/a.unl"
    await client.close()


@pytest.mark.asyncio
async def test_rejected_login_leaks_nothing_to_stdout_or_log(capsys, caplog):
    transport, _ = fake_api({
        ("GET", "/store/public/auth/login/logout", ()): reply({}),
        ("GET", "/", ()): httpx2.Response(200),
        ("POST", "/store/public/auth/login/login", ()):
            reply({"result": False, "message": "denied", "echo": "sensitive-body"}),
    })
    client = PNetLabClient("http://pnet.test", transport=transport)
    with pytest.raises(PNetLabClientError, match="denied"):
        await client.login()
    # stdout carries the MCP protocol; a stray print corrupts the session.
    assert capsys.readouterr().out == ""
    assert "sensitive-body" not in caplog.text
    await client.close()


@pytest.mark.asyncio
async def test_default_folder_uses_account_context_and_explicit_root_stays_explicit():
    transport, _ = fake_api({
        ("GET", "/api/auth", ()): reply({"data": {"folder": "/account"}}),
        ("GET", "/api/folders", (("path", "/account"),)):
            reply({"data": {"labs": [], "folders": []}}),
        ("GET", "/api/folders", (("path", "/"),)): reply({"code": 403, "message": "denied"}, 403),
    })
    client = PNetLabClient("http://pnet.test", transport=transport)
    client._authenticated = True
    assert (await client.list_labs())["folder"] == "/account"
    with pytest.raises(PNetLabClientError):
        await client.list_labs("/")
    await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "current_folder,requested,expected",
    [
        ("/", "", "/"),
        ("/admin/labs", "", "/admin/labs"),
        ("/admin/labs", "/", "/"),
        ("/student/labs", "", "/student/labs"),
    ],
)
async def test_folder_access_uses_server_context_for_any_account(
    current_folder, requested, expected
):
    transport, seen = fake_api({
        ("GET", "/api/auth", ()): reply({"data": {"folder": current_folder}}),
        ("GET", "/api/folders", (("path", expected),)):
            reply({"data": {"labs": [], "folders": []}}),
    })
    client = PNetLabClient("http://pnet.test", username="custom-account", transport=transport)
    client._authenticated = True
    assert (await client.list_labs(requested))["folder"] == expected
    assert any(r.url.path == "/api/auth" for r in seen) == (not requested)
    await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code,message,status",
    [
        (403, "Forbidden", "permission_denied"),
        (400, "You do not have permission to access folder /", "permission_denied"),
        (401, "Unauthorized", "authentication_error"),
    ],
)
async def test_api_permission_failure_never_dispatches_command(monkeypatch, code, message, status):
    client = PNetLabClient()

    async def denied(*args):
        raise PNetLabClientError(message, code=code)

    monkeypatch.setattr(client, "get_node", denied)
    result = await client.execute_command("/restricted.unl", 1, "show version")
    assert result.status == status
    assert not result.command_sent and not result.completion_verified
    await client.close()


@pytest.mark.asyncio
async def test_legacy_console_holds_binding_until_send_finishes(monkeypatch):
    client = PNetLabClient()
    sending = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def request(method, path, **kwargs):
        calls.append(path)
        return {"nodes": {}}

    async def send(*args):
        sending.set()
        await release.wait()
        assert client._current_lab == "/a.unl"

    monkeypatch.setattr(client, "_request", request)
    monkeypatch.setattr(client, "_send_console_once", send)
    first = asyncio.create_task(client.send_console("a", 1, ["show clock"]))
    await sending.wait()
    second = asyncio.create_task(client.list_nodes("b"))
    await asyncio.sleep(0)
    assert not second.done() and len(calls) == 1
    release.set()
    await asyncio.gather(first, second)
    assert client._current_lab == "/b.unl"
    await client.close()


@pytest.mark.asyncio
async def test_mcp_advertises_structured_execution_and_returns_failure(monkeypatch):
    from pnetlab_mcp_server import server

    client = PNetLabClient()
    monkeypatch.setattr(server, "_client", client)
    available = {tool.name: tool for tool in await server.mcp.list_tools()}
    assert "status" in available["execute_command"].output_schema["properties"]
    assert "execution" in available["probe_host"].output_schema["properties"]
    response = await server.mcp.call_tool(
        "execute_command",
        {
            "lab_path": "/a.unl",
            "node_id": 1,
            "command": "show\nreload",
        },
    )
    assert response.structured_content["status"] == "invalid_request"
    assert response.structured_content["command_sent"] is False
    await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "family,prompt,command",
    [
        ("iol", b"R1#", "show running-config"),
        ("vpcs", b"VPC1>", "show ip"),
    ],
)
async def test_read_only_command_success(monkeypatch, family, prompt, command):
    async def handler(reader, writer):
        await handshake(reader, writer, prompt)
        while data := await reader.readline():
            if family == "iol" and b"terminal length 0" in data:
                writer.write(b"terminal length 0\r\n" + prompt)
                await writer.drain()
            if command.encode() in data:
                ending = prompt + b"\r\n" + prompt if family == "iol" else prompt
                writer.write(command.encode() + b"\r\nverified output\r\n" + ending)
                await writer.drain()

    async with console(handler) as port:
        client = PNetLabClient()
        fake_node(monkeypatch, client, port, template=family)
        if family == "iol":
            result = await client.get_running_config("a", 1, 3)
        else:
            result = await client.execute_command("a", 1, command, 3)
        assert result.status == "completed", result
        assert result.output == "verified output"
        assert result.command_success is None  # prompt completion is not semantic success
        await client.close()


@pytest.mark.asyncio
async def test_cancellation_records_evidence_and_releases_lock(monkeypatch, tmp_path):
    client = PNetLabClient(execution_log_dir=str(tmp_path))
    started = asyncio.Event()

    async def slow_node(*args):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(client, "get_node", slow_node)
    task = asyncio.create_task(client.execute_command("a", 1, "show version"))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not client._operation_lock.locked()
    saved = json.loads(next(tmp_path.glob("*.json")).read_text())
    assert saved["status"] == "cancelled" and not saved["command_sent"]
    await client.close()


@pytest.mark.asyncio
async def test_running_config_does_not_export_and_unsupported_never_sends(monkeypatch):
    client = PNetLabClient()
    fake_node(monkeypatch, client, template="win")
    result = await client.get_running_config("a", 1)
    assert result.status == "unsupported" and not result.command_sent
    assert result.command == "show running-config"
    invalid = await client.execute_command("a", 1, "show version\nreload")
    assert invalid.status == "invalid_request" and not invalid.command_sent
    await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind,stdout,code,outcome",
    [
        ("ping", "3 packets transmitted, 2 received, 33% packet loss", 1, "reachable"),
        ("ping", "3 packets transmitted, 0 received, 100% packet loss", 1, "no_reply"),
        ("tcp", '{"outcome":"refused"}', 0, "refused"),
        ("tcp", '{"outcome":"timeout"}', 0, "timeout"),
        ("tcp", "", 127, "execution_error"),
    ],
)
async def test_probe_parsing_uses_linux_guest(monkeypatch, kind, stdout, code, outcome):
    from pnetlab_mcp_server import probes

    async def fake_execute(client, lab, node, command, timeout, **kwargs):
        assert kwargs == {"transport": "ssh", "required_profile": "linux",
                          "probe_source": ("eth0", "192.0.2.2", kind)}
        assert "192.0.2.1" in command
        return CommandResult(
            execution_id="test",
            lab_path=lab,
            node_id=node,
            command=command,
            started_at="now",
            timeout_seconds=timeout,
            status="completed",
            completion_verified=True,
            stdout=stdout,
            exit_code=code,
        )

    monkeypatch.setattr(probes, "execute", fake_execute)
    client = PNetLabClient()
    result = await client.probe_host("/a.unl", 1, "192.0.2.1", kind,
                                    source_interface="eth0", source_address="192.0.2.2")
    assert result.outcome == outcome and result.source_node_id == 1
    with pytest.raises(ValueError):
        await client.probe_host("/a.unl", 1, "127.0.0.1; whoami", kind)
    await client.close()


async def test_late_answer_to_an_earlier_line_is_not_part_of_the_output(monkeypatch):
    """A slow console may still be answering the setup when the command is sent."""
    async def handler(reader, writer):
        await handshake(reader, writer)
        while data := await reader.readline():
            if b"terminal length 0" in data:
                writer.write(b"\r\nR1#")
            elif b"show clock" in data:
                writer.write(b"terminal length 0\r\nR1#show clock\r\n12:00\r\nR1#")
            await writer.drain()

    async with console(handler) as port:
        client = PNetLabClient()
        fake_node(monkeypatch, client, port)
        result = await client.execute_command("a", 1, "show clock", 5)
        await client.close()
    assert result.status == "completed" and result.output == "12:00"
    assert "terminal length 0" in result.raw_output
