"""Offline mutation retry safety; mocked HTTP only."""
import asyncio
import json
from unittest.mock import AsyncMock

import httpx2
import pytest

from pnetlab_mcp_server.client import PNetLabClient, PNetLabClientError, UnknownDispatchError


def client_with_fake(tmp_path, response_or_error):
    client = PNetLabClient(execution_log_dir=str(tmp_path))
    client._authenticated = True
    client._client.request = AsyncMock(side_effect=response_or_error)
    return client


def events(tmp_path, state):
    return list((tmp_path / 'dispatch').glob(f'*.{state}.json'))


@pytest.mark.asyncio
async def test_mutation_intent_precedes_http_and_no_replay_on_connection_loss(tmp_path):
    async def fail(*args, **kwargs):
        assert len(events(tmp_path, 'intent')) == 1
        raise httpx2.ReadError('lost after send')
    client = client_with_fake(tmp_path, fail)
    with pytest.raises(UnknownDispatchError):
        await client._api_post('/api/labs/session/nodes/wipe', {'id': 1})
    assert client._client.request.await_count == 1
    assert len(events(tmp_path, 'unknown')) == 1
    intent = json.loads(events(tmp_path, 'intent')[0].read_text())
    assert intent['method'] == 'POST' and 'request_sha256' in intent
    assert '"id"' not in events(tmp_path, 'intent')[0].read_text()


@pytest.mark.asyncio
async def test_session_expiry_post_is_never_replayed(tmp_path):
    client = client_with_fake(tmp_path, object())
    client._parse = lambda _: (_ for _ in ()).throw(PNetLabClientError('expired', code=401))
    with pytest.raises(UnknownDispatchError):
        await client._api_post('/api/labs/session/nodes/start', {'id': 1})
    assert client._client.request.await_count == 1
    assert len(events(tmp_path, 'unknown')) == 1


@pytest.mark.asyncio
async def test_delayed_response_cancel_is_unknown_without_replay(tmp_path):
    started = asyncio.Event()
    async def delayed(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()
    client = client_with_fake(tmp_path, delayed)
    task = asyncio.create_task(client._api_post('/api/labs/session/nodes/stop', {'id': 1}))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert client._client.request.await_count == 1
    assert len(events(tmp_path, 'unknown')) == 1


@pytest.mark.asyncio
async def test_failed_journal_is_proven_pre_dispatch(tmp_path):
    client = client_with_fake(tmp_path, object())
    client._dispatch_event = lambda *args: (_ for _ in ()).throw(OSError('disk unavailable'))
    with pytest.raises(OSError):
        await client._api_post('/api/labs/session/nodes/wipe', {'id': 1})
    client._client.request.assert_not_awaited()


@pytest.mark.asyncio
async def test_read_only_session_retry_still_available(tmp_path):
    client = client_with_fake(tmp_path, [object(), object()])
    calls = 0
    def parse(_):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise PNetLabClientError('expired', code=401)
        return {'ok': True}
    client._parse = parse
    client.login = AsyncMock()
    result = await client._api_get('/api/labs/session/topology')
    assert result == {'ok': True}
    assert client._client.request.await_count == 2
    assert not (tmp_path / 'dispatch').exists()

@pytest.mark.asyncio
async def test_process_crash_after_intent_leaves_unresolved_marker(tmp_path):
    async def abrupt_exit(*args, **kwargs):
        raise SystemExit('simulated process loss after send')
    client = client_with_fake(tmp_path, abrupt_exit)
    with pytest.raises(SystemExit):
        await client._api_post('/api/labs/session/nodes/wipe', {'id': 1})
    assert client._client.request.await_count == 1
    assert len(events(tmp_path, 'intent')) == 1
    assert not events(tmp_path, 'completed')
    # On restart, this intent is quarantined until remote-state reconciliation.

@pytest.mark.asyncio
async def test_restart_quarantines_unresolved_mutation(tmp_path):
    first = client_with_fake(tmp_path, httpx2.ReadError('ambiguous'))
    with pytest.raises(UnknownDispatchError):
        await first._api_post('/api/labs/session/nodes/wipe', {'id': 1})
    restarted = client_with_fake(tmp_path, object())
    with pytest.raises(UnknownDispatchError):
        await restarted._api_post('/api/labs/session/nodes/start', {'id': 1})
    restarted._client.request.assert_not_awaited()

@pytest.mark.asyncio
async def test_nested_reset_preserves_unknown_dispatch(tmp_path):
    from types import SimpleNamespace
    from pnetlab_mcp_server.orchestration import reset_push_boot
    fake = SimpleNamespace(
        _normalize_lab_path=lambda value: value,
        get_node=AsyncMock(return_value={'template': 'iol', 'config': '1', 'status': 0, 'name': 'R1'}),
        wipe_node=AsyncMock(side_effect=UnknownDispatchError('unknown remote wipe')),
        execution_log_dir=str(tmp_path),
    )
    result = await reset_push_boot(fake, '/topo01.unl', 1, 'hostname R1', 'show version', 'Cisco', 30)
    assert result['status'] == 'unknown_dispatch'
    fake.wipe_node.assert_awaited_once()


@pytest.mark.asyncio
async def test_reset_trial_preserves_unknown_node_status(tmp_path):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from pnetlab_mcp_server.research import reset_trial
    config = tmp_path / 'R1.cfg'
    config.write_text('hostname R1\n')
    digest = __import__('hashlib').sha256(config.read_bytes()).hexdigest()
    @asynccontextmanager
    async def operation():
        yield
    fake = SimpleNamespace(
        _normalize_lab_path=lambda value: value,
        operation=operation,
        get_node=AsyncMock(return_value={'template': 'iol', 'config': '1'}),
        reset_push_boot_node=AsyncMock(return_value={'status': 'unknown_dispatch'}),
        execution_log_dir=str(tmp_path),
    )
    result = await reset_trial(fake, '/topo01.unl', [{'node_id':1, 'artifact_path':str(config),
        'sha256':digest, 'readiness_command':'show version', 'expected_text':'Cisco'}], 30)
    assert result['status'] == 'unknown_dispatch'
    fake.reset_push_boot_node.assert_awaited_once()

@pytest.mark.asyncio
async def test_hypothetical_retry_middleware_is_outside_client_guard(tmp_path):
    inner_sends = []
    async def hidden_retry(*args, **kwargs):
        inner_sends.extend(['first', 'second'])
        return object()
    client = client_with_fake(tmp_path, hidden_retry)
    client._parse = lambda _: {'accepted': True}
    await client._api_post('/api/labs/session/nodes/wipe', {'id': 1})
    assert client._client.request.await_count == 1
    assert len(inner_sends) == 2  # Negative proof: a lower-layer retry would bypass this guard.


@pytest.mark.asyncio
async def test_console_partial_send_is_not_replayed_and_is_quarantined(tmp_path):
    client = PNetLabClient(execution_log_dir=str(tmp_path))
    client._ensure_lab = AsyncMock()
    client._current_lab = '/topo01.unl'
    async def partial(*args):
        assert len(events(tmp_path, 'intent')) == 1
        raise ConnectionError('closed after first keystroke')
    client._send_console_once = AsyncMock(side_effect=partial)
    with pytest.raises(UnknownDispatchError):
        await client.send_console('/topo01.unl', 1, ['configure terminal', 'router ospf 1'])
    client._send_console_once.assert_awaited_once()
    assert len(events(tmp_path, 'unknown')) == 1
    assert 'configure terminal' not in events(tmp_path, 'intent')[0].read_text()
    with pytest.raises(UnknownDispatchError):
        await client.send_console('/topo01.unl', 1, ['show version'])
    client._send_console_once.assert_awaited_once()
    await client.close()


@pytest.mark.asyncio
async def test_console_rejects_retry_and_requires_durable_intent(tmp_path):
    client = PNetLabClient(execution_log_dir=str(tmp_path))
    client._ensure_lab = AsyncMock()
    client._send_console_once = AsyncMock()
    with pytest.raises(ValueError):
        await client.send_console('/topo01.unl', 1, ['show version'], retries=3)
    client._ensure_lab.assert_not_awaited()
    client._dispatch_event = lambda *args: (_ for _ in ()).throw(OSError('disk full'))
    with pytest.raises(OSError):
        await client.send_console('/topo01.unl', 1, ['show version'])
    client._send_console_once.assert_not_awaited()
    await client.close()


@pytest.mark.asyncio
async def test_console_success_records_only_local_send(tmp_path):
    client = PNetLabClient(execution_log_dir=str(tmp_path))
    client._ensure_lab = AsyncMock()
    client._send_console_once = AsyncMock()
    result = await client.send_console('/topo01.unl', 1, ['show version'])
    assert result['attempts'] == 1
    completed = json.loads(events(tmp_path, 'completed')[0].read_text())
    assert completed['response_status'] == 'locally_sent_unverified'
    await client.close()


class FakeConsoleSocket:
    def __init__(self, fail_after=None):
        self.sent = []
        self.fail_after = fail_after
        self.closed = False

    def __aiter__(self):
        async def messages():
            if False:
                yield ''
        return messages()

    async def send(self, payload):
        self.sent.append(payload)
        if self.fail_after is not None and len(self.sent) >= self.fail_after:
            raise ConnectionError('closed after partial keystrokes')

    async def close(self):
        self.closed = True


@pytest.mark.asyncio
async def test_read_console_command_partial_send_quarantines_without_replay(tmp_path, monkeypatch):
    from pnetlab_mcp_server import client as module
    client = PNetLabClient(execution_log_dir=str(tmp_path))
    client._ensure_lab = AsyncMock()
    socket = FakeConsoleSocket(fail_after=2)
    async def open_socket(*args):
        assert len(events(tmp_path, 'intent')) == 1
        return socket
    client._open_console_ws = AsyncMock(side_effect=open_socket)
    monkeypatch.setattr(module, 'GuacScreen', lambda *_: None)
    with pytest.raises(UnknownDispatchError):
        await client.read_console('/topo01.unl', 1, ['configure terminal'], settle=0, per_line=0, capture=0)
    assert len(events(tmp_path, 'unknown')) == 1
    assert len(socket.sent) == 2
    with pytest.raises(UnknownDispatchError):
        await client.read_console('/topo01.unl', 1, ['show version'], settle=0, per_line=0, capture=0)
    client._open_console_ws.assert_awaited_once()
    await client.close()


@pytest.mark.asyncio
async def test_read_console_without_commands_types_nothing(tmp_path, monkeypatch):
    from pnetlab_mcp_server import client as module
    client = PNetLabClient(execution_log_dir=str(tmp_path))
    client._ensure_lab = AsyncMock()
    socket = FakeConsoleSocket()
    client._open_console_ws = AsyncMock(return_value=socket)
    monkeypatch.setattr(module, 'GuacScreen', lambda *_: type('Screen', (), {'png': lambda self: b'PNG'})())
    assert await client.read_console('/topo01.unl', 1, settle=0, capture=0) == b'PNG'
    assert socket.sent == []
    assert events(tmp_path, 'intent') == []
    await client.close()


@pytest.mark.asyncio
async def test_bootstrap_vnc_input_intent_precedes_socket_and_unknown_blocks_restart(tmp_path):
    from pnetlab_mcp_server.bootstrap import console_step
    client = PNetLabClient(execution_log_dir=str(tmp_path))
    async def lost(*args):
        assert len(events(tmp_path, 'intent')) == 1
        raise ConnectionError('VNC closed after input might have started')
    client._open_console_ws = AsyncMock(side_effect=lost)
    with pytest.raises(UnknownDispatchError):
        await console_step(client, 1, 'guest-password')
    assert len(events(tmp_path, 'unknown')) == 1
    assert 'guest-password' not in events(tmp_path, 'intent')[0].read_text()
    with pytest.raises(UnknownDispatchError):
        await console_step(client, 1, 'again')
    client._open_console_ws.assert_awaited_once()
    await client.close()


@pytest.mark.asyncio
async def test_initial_dialog_probe_journal_precedes_telnet_keystroke(tmp_path, monkeypatch):
    import telnetlib3
    from pnetlab_mcp_server import orchestration
    client = PNetLabClient(execution_log_dir=str(tmp_path))
    client.get_node = AsyncMock(return_value={'template': 'iol'})
    monkeypatch.setattr(orchestration, 'resolve_profile', lambda *_: {})
    monkeypatch.setattr(orchestration, 'console_endpoint', lambda *_: ('127.0.0.1', 1234))

    class Reader:
        async def read(self, _size):
            return 'Would you like to enter the initial configuration dialog? [yes/no]:'

    class Writer:
        def write(self, _text):
            assert len(events(tmp_path, 'intent')) == 1
            raise ConnectionError('telnet closed after possible write')
        def close(self):
            pass

    async def open_connection(*args, **kwargs):
        assert len(events(tmp_path, 'intent')) == 1
        return Reader(), Writer()
    monkeypatch.setattr(telnetlib3, 'open_connection', open_connection)
    with pytest.raises(UnknownDispatchError):
        await orchestration._dismiss_initial_cisco_dialog(client, '/topo01.unl', 1)
    assert len(events(tmp_path, 'unknown')) == 1
    await client.close()


@pytest.mark.asyncio
async def test_session_rebind_blocked_when_mutation_unresolved(tmp_path):
    first = client_with_fake(tmp_path, httpx2.ReadError('ambiguous'))
    with pytest.raises(UnknownDispatchError):
        await first._api_post('/api/labs/session/nodes/wipe', {'id': 1})
    client = client_with_fake(tmp_path, [object(), object()])
    client._current_lab = '/topo01.unl'
    client._parse = lambda _: (_ for _ in ()).throw(PNetLabClientError('expired', code=401))
    client.login = AsyncMock()
    client._client.post = AsyncMock()
    with pytest.raises(UnknownDispatchError):
        await client._api_get('/api/labs/session/topology')
    client._client.post.assert_not_awaited()


@pytest.mark.asyncio
async def test_guest_ssh_mutation_intent_and_quarantine(tmp_path, monkeypatch):
    import asyncssh
    from pnetlab_mcp_server.profiles import runtime_key
    client = PNetLabClient(
        management_config={'network_type': 'pnet1', 'known_hosts_dir': str(tmp_path)},
        execution_log_dir=str(tmp_path),
    )
    node = {'image': 'linux-debian-10', 'uuid': 'u1', 'template': 'linux', 'status': 2, 'session': '1'}
    monkeypatch.setattr(client, 'get_node', AsyncMock(return_value=node))
    monkeypatch.setattr(client, 'get_session_info', AsyncMock(return_value={'lab': '1'}))
    monkeypatch.setenv('PNETLAB_DEBIAN10_USERNAME', 'guest')
    monkeypatch.setenv('PNETLAB_DEBIAN10_PASSWORD', 'secret-pw')
    client.runtime_bindings[runtime_key(client, '/a.unl', 7, node)] = {
        'ssh_host': '127.0.0.1', 'ssh_port': 22, 'ssh_known_hosts': str(tmp_path / 'kh'),
        'expected_boot_id': 'b1', 'management_interface': 'eth1',
        'experiment_interface': 'eth0', 'experiment_address': '10.77.0.2',
    }

    class FakeResult:
        def __init__(self, stdout='', exit_status=0):
            self.stdout = stdout
            self.stderr = ''
            self.exit_status = exit_status

    class FakeConn:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        async def run(self, cmd, **kwargs):
            if 'boot_id' in cmd:
                return FakeResult('b1\n')
            if 'ip -j link' in cmd:
                return FakeResult('[{"ifname":"eth0"},{"ifname":"eth1"}]')
            if cmd.startswith('sudo -S'):
                assert len(events(tmp_path, 'intent')) == 1
                assert 'secret-pw' not in events(tmp_path, 'intent')[0].read_text()
                raise asyncssh.ConnectionLost('dropped mid sudo')
            return FakeResult()

    monkeypatch.setattr(asyncssh, 'connect', lambda *a, **kw: FakeConn())
    with pytest.raises(UnknownDispatchError):
        await client.set_linux_experiment_address('a', 7, '10.77.0.2/24')
    assert len(events(tmp_path, 'unknown')) == 1
    with pytest.raises(UnknownDispatchError):
        await client.ensure_tcp22_service('a', 7, activate=True)
    with pytest.raises(UnknownDispatchError):
        await client.persist_linux_management('a', 7)
    await client.close()


@pytest.mark.asyncio
async def test_router_telnet_mutating_command_journals_and_quarantines(tmp_path, monkeypatch):
    import telnetlib3
    from pnetlab_mcp_server import execution
    client = PNetLabClient(execution_log_dir=str(tmp_path))
    monkeypatch.setattr(client, 'get_node', AsyncMock(return_value={
        'id': 1, 'session': 's1', 'name': 'R1', 'type': 'iol', 'template': 'iol',
        'image': 'test', 'console': 'telnet', 'status': 2, 'url': 'telnet://127.0.0.1:2300',
    }))
    monkeypatch.setattr(client, 'get_session_info', AsyncMock(return_value={'lab': 's1'}))

    steps = []
    class Reader:
        async def read(self, _size):
            steps.append('read')
            if len(steps) == 1:
                return 'R1#'
            if len(steps) == 3:
                return 'terminal length 0\r\nR1#'
            raise asyncio.TimeoutError()

    class Writer:
        def write(self, text):
            if 'configure terminal' in text:
                assert len(events(tmp_path, 'intent')) == 1
                raise ConnectionError('dropped after mutating command write')
        async def drain(self):
            pass
        def close(self):
            pass

    async def open_conn(*args, **kwargs):
        return Reader(), Writer()

    monkeypatch.setattr(telnetlib3, 'open_connection', open_conn)
    with pytest.raises(UnknownDispatchError):
        await client.execute_command('/a.unl', 1, 'configure terminal', 3)
    assert len(events(tmp_path, 'unknown')) == 1
    with pytest.raises(UnknownDispatchError):
        await client.execute_command('/a.unl', 1, 'show version', 3)
    await client.close()
