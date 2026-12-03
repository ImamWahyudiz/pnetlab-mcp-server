from unittest.mock import AsyncMock
from types import SimpleNamespace
import pytest
from pnetlab_mcp_server.readiness import ensure_linux_ready


def client(tmp_path):
    return SimpleNamespace(
        execution_log_dir=str(tmp_path),
        get_node=AsyncMock(return_value={'status': 2}),
        start_node=AsyncMock(return_value={'status': 'success'}),
        prepare_linux_node=AsyncMock(return_value=SimpleNamespace(model_dump=lambda: {
            'status': 'ready', 'ssh_verified': True, 'experiment_address': None})),
        set_linux_experiment_address=AsyncMock(return_value={'status': 'ready'}),
        ensure_tcp22_service=AsyncMock(return_value={'status': 'ready'}),
    )


@pytest.mark.asyncio
async def test_restores_explicit_address_before_ready(tmp_path):
    c = client(tmp_path)
    r = await ensure_linux_ready(c, '/lab.unl', 2, '10.0.0.2/24', '10.0.0.1', require_tcp22=True)
    assert r['status'] == 'ready'
    c.set_linux_experiment_address.assert_awaited_once()
    c.ensure_tcp22_service.assert_awaited_once()
    c.start_node.assert_not_awaited()
    assert [s['action'] for s in r['steps']] == ['get_node', 'rediscover', 'set_address', 'tcp22']


@pytest.mark.asyncio
async def test_pending_boot_retries_only_readiness(tmp_path):
    c = client(tmp_path)
    ready = c.prepare_linux_node.return_value
    c.prepare_linux_node.side_effect = [SimpleNamespace(model_dump=lambda: {
        'status': 'verification_failed', 'retryable': True}), ready]
    r = await ensure_linux_ready(c, '/lab.unl', 2, '10.0.0.2/24', poll_seconds=0.01)
    assert r['status'] == 'ready'
    assert c.prepare_linux_node.await_count == 2
    c.set_linux_experiment_address.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('stage', ['prepare_linux_node', 'set_linux_experiment_address', 'ensure_tcp22_service'])
async def test_failure_stops_without_replaying_mutation(tmp_path, stage):
    c = client(tmp_path)
    value = {'status': 'authentication_error'}
    getattr(c, stage).return_value = SimpleNamespace(model_dump=lambda: value) if stage == 'prepare_linux_node' else value
    r = await ensure_linux_ready(c, '/lab.unl', 2, '10.0.0.2/24', require_tcp22=True)
    assert r['status'] == 'failed'
    assert getattr(c, stage).await_count == 1


@pytest.mark.asyncio
async def test_stopped_requires_explicit_start_flag(tmp_path):
    c = client(tmp_path)
    c.get_node.return_value = {'status': 0}
    r = await ensure_linux_ready(c, '/lab.unl', 2, '10.0.0.2/24')
    assert r['status'] == 'requires_action'
    c.start_node.assert_not_awaited()


@pytest.mark.asyncio
async def test_start_once_and_bounded_deadline(tmp_path):
    c = client(tmp_path)
    c.get_node.return_value = {'status': 0}
    r = await ensure_linux_ready(c, '/lab.unl', 2, '10.0.0.2/24', start_if_stopped=True,
                                 timeout_seconds=0.05, poll_seconds=0.01)
    assert r['status'] == 'timeout'
    c.start_node.assert_awaited_once()
    c.set_linux_experiment_address.assert_not_awaited()
    assert r['log_path']


@pytest.mark.asyncio
async def test_lifecycle_receipt_does_not_copy_node_credentials(tmp_path):
    c = client(tmp_path)
    c.get_node.return_value = {'status': 2, 'password': 'private-node-secret'}
    r = await ensure_linux_ready(c, '/lab.unl', 2, '10.0.0.2/24')
    assert 'private-node-secret' not in str(r)
    assert 'password' not in str(r)
