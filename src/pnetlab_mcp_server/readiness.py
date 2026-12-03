"""Bounded infrastructure preflight, separate from every research probe/trial."""
import asyncio
import ipaddress
import time
import uuid
from datetime import datetime, timezone

from .research import _save


async def ensure_linux_ready(client, lab_path, node_id, cidr, gateway=None,
                             start_if_stopped=False, require_tcp22=False,
                             timeout_seconds=600, poll_seconds=5):
    address = ipaddress.IPv4Interface(cidr)
    if gateway is not None and ipaddress.IPv4Address(gateway) not in address.network:
        raise ValueError('Gateway must be in the experiment subnet')
    if not 0 < timeout_seconds <= 1800 or not 0 < poll_seconds <= 30:
        raise ValueError('Invalid readiness deadline or poll interval')
    result = dict(operation_id=str(uuid.uuid4()), lab_path=lab_path, node_id=node_id,
                  started_at=datetime.now(timezone.utc).isoformat(), status='pending',
                  desired=dict(cidr=cidr, gateway=gateway, require_tcp22=require_tcp22), steps=[])
    started = time.monotonic()

    def record(action, response):
        result['steps'].append(dict(action=action, elapsed_seconds=time.monotonic()-started,
                                    response=response))

    async def operation():
        start_attempted = False
        while True:
            node = await client.get_node(lab_path, node_id)
            record('get_node', {key: node.get(key) for key in ('id', 'status', 'image', 'uuid', 'session')})
            state = int(node.get('status', -1))
            if state == 0 and not start_attempted:
                if not start_if_stopped:
                    result.update(status='requires_action', reason='Node is stopped; start_if_stopped was not authorized')
                    return
                # Mark before issuing a mutation: an uncertain response is never replayed.
                start_attempted = True
                result['active_action'] = 'start'
                response = await client.start_node(lab_path, node_id)
                record('start', response)
                if response.get('status') != 'success' and response.get('code') != 200:
                    result.update(status='failed', reason='Start was not acknowledged')
                    return
            elif state == 2:
                result['active_action'] = 'rediscover'
                prepared = await client.prepare_linux_node(lab_path, node_id, 'rediscover',
                                                           timeout_seconds=min(60, timeout_seconds))
                response = prepared.model_dump()
                record('rediscover', response)
                if response.get('ssh_verified') and response.get('status') in {'ready', 'requires_action'}:
                    break
                if not response.get('retryable', False):
                    result.update(status='failed', reason='Trusted SSH preflight failed')
                    return
            elif state not in {0, 1}:
                result.update(status='failed', reason='Unknown node lifecycle state')
                return
            await asyncio.sleep(poll_seconds)
        result['active_action'] = 'set_address'
        response = await client.set_linux_experiment_address(lab_path, node_id, cidr,
                                                             timeout_seconds=45, gateway=gateway)
        record('set_address', response)
        if response.get('status') != 'ready':
            result.update(status='failed', reason='Experiment address was not verified; inspect before retry')
            return
        if require_tcp22:
            result['active_action'] = 'tcp22'
            response = await client.ensure_tcp22_service(lab_path, node_id, activate=True, timeout_seconds=45)
            record('tcp22', response)
            if response.get('status') != 'ready':
                result.update(status='failed', reason='TCP22 listener was not verified; inspect before retry')
                return
        result['active_action'] = None
        result['status'] = 'ready'

    try:
        await asyncio.wait_for(operation(), timeout_seconds)
    except asyncio.TimeoutError:
        result.update(status='timeout', reason='Infrastructure deadline exceeded; no trial/probe was attempted')
    except Exception as exc:
        # Do not expose exception strings which might contain transport credentials.
        result.update(status='failed', reason=type(exc).__name__)
    result['elapsed_seconds'] = time.monotonic()-started
    result['finished_at'] = datetime.now(timezone.utc).isoformat()
    return _save(client, result)
