import asyncio
import json
import os
import sys
from pathlib import Path
from datetime import datetime

from pnetlab_mcp_server.server import _get_client
from pnetlab_mcp_server.bootstrap import console_step
from pnetlab_mcp_server.client import _guac_instr
from pnetlab_mcp_server.guac_screen import parse_instructions
from pnetlab_mcp_server.models import AddNodeInput

STATE = Path('artifacts/executions/cloud-trial.json')

async def main():
    client = _get_client()
    client.management_config['network_type'] = 'pnet0'  # Trial only; not deployment config.
    action = sys.argv[1]
    try:
        await client.login()
        if action == 'create':
            if STATE.exists():
                raise RuntimeError('Trial already recorded; inspect instead of duplicating')
            inventory = await client.list_labs()
            name = 'MCP-Cloud-Trial-' + datetime.now().strftime('%Y%m%d-%H%M%S')
            folder = inventory['folder']
            await client.create_lab(name, folder)
            lab = client._normalize_lab_path(folder.rstrip('/') + '/' + name)
            session = (await client.get_session_info()).get('lab')
            state = {'lab': lab, 'session': str(session)}
            STATE.parent.mkdir(parents=True, exist_ok=True)
            STATE.write_text(json.dumps(state))
            print(json.dumps(state), flush=True)
            result = await client.create_linux_node(lab, 'Debian-Cloud-Probe')
            print(json.dumps(result), flush=True)
            if result.get('status') != 'created':
                return
            state['node'] = result['node_id']
            STATE.write_text(json.dumps(state))
            print(json.dumps({'start': await client.start_node(lab, state['node'])}), flush=True)
            return
        state = json.loads(STATE.read_text())
        if '/MCP-Cloud-Trial-' not in state['lab']:
            raise RuntimeError('Refusing non-trial lab')
        info = await client.get_session_info()
        if str(info.get('lab')) != state['session']:
            raise RuntimeError('Active session changed; refusing console/mutation')
        client._current_lab = state['lab']
        if action == 'stop_trial':
            expected = {int(state['node']): 'Debian-Cloud-Probe'}
            expected.update({int(node): 'DHCP-' + cloud.upper()
                             for cloud, node in state.get('cloud_tests', {}).items()})
            for node_id, name in expected.items():
                node = await client.get_node(state['lab'], node_id)
                if node.get('name') != name:
                    raise RuntimeError('Unexpected node identity; refusing stop')
                if int(node.get('status', 0)) == 2:
                    print(json.dumps({'node_id': node_id,
                                      'stop': await client.stop_node(state['lab'], node_id)}))
        elif action in ('cycle_cloud', 'retry_cloud'):
            kind = sys.argv[2]
            if kind not in {f'pnet{i}' for i in range(3, 10)}:
                raise RuntimeError('Outside remaining trial clouds')
            tested = state.get('tested_clouds', [])
            if kind in tested and action != 'retry_cloud':
                raise RuntimeError('Cloud already tested')
            node_id = int(state['cloud_tests']['pnet1'])
            node = await client.get_node(state['lab'], node_id)
            if node.get('name') != 'DHCP-PNET1' or int(node.get('status', 0)) != 0:
                raise RuntimeError('Trial VPCS identity/state changed; refusing rewire')
            try:
                networks = await client.list_networks(state['lab'])
                matched = [int(i) for i, n in networks.items()
                           if n.get('name') == 'MCP-TRIAL-' + kind and n.get('type') == kind]
                if not matched:
                    await client._api_post('/api/labs/session/networks/add',
                                           {'name': 'MCP-TRIAL-' + kind, 'type': kind})
                    networks = await client.list_networks(state['lab'])
                    matched = [int(i) for i, n in networks.items()
                               if n.get('name') == 'MCP-TRIAL-' + kind and n.get('type') == kind]
                if len(matched) != 1:
                    raise RuntimeError('Cloud not uniquely created')
                await client._api_post('/api/labs/session/interfaces/edit',
                                       {'node_id': node_id, 'data': {'0': matched[0]}})
                node = await client.get_node(state['lab'], node_id)
                if int(node['ethernets']['0']['network_id']) != matched[0]:
                    raise RuntimeError('Cloud wiring did not verify')
                await client.start_node(state['lab'], node_id)
                await client.read_console(state['lab'], node_id, ['ip dhcp'], capture=9)
                await client.read_console(state['lab'], node_id, ['show ip'], capture=4)
                png = await client.read_console(state['lab'], node_id,
                                                ['show ip'], capture=4)
                image = STATE.parent / ('cloud-' + kind + '.png')
                image.write_bytes(png)
                print(json.dumps({'cloud': kind, 'screenshot': str(image.resolve())}),
                      flush=True)
                if kind not in tested:
                    tested.append(kind)
                state['tested_clouds'] = tested
                STATE.write_text(json.dumps(state))
            finally:
                node = await client.get_node(state['lab'], node_id)
                if node.get('name') == 'DHCP-PNET1' and int(node.get('status', 0)) == 2:
                    await client.stop_node(state['lab'], node_id)
        elif action == 'test_cloud':
            kind = sys.argv[2]
            if kind not in ('pnet1', 'pnet2'):
                raise RuntimeError('Only limited alternate trial clouds are allowed')
            existing = state.get('cloud_tests', {})
            if kind in existing:
                raise RuntimeError('Cloud already has a trial node')
            await client._api_post('/api/labs/session/networks/add',
                                   {'name': 'MCP-TRIAL-' + kind, 'type': kind})
            networks = await client.list_networks(state['lab'])
            matched = [int(i) for i, n in networks.items()
                       if n.get('name') == 'MCP-TRIAL-' + kind and n.get('type') == kind]
            if len(matched) != 1:
                raise RuntimeError('Trial cloud creation not uniquely verified')
            before = set(await client.list_nodes(state['lab']))
            await client.add_node(state['lab'], AddNodeInput(
                lab_path=state['lab'], template='vpcs', node_type='vpcs',
                name='DHCP-' + kind.upper(), ethernet=1, console='telnet'))
            after = set(await client.list_nodes(state['lab']))
            added = after - before
            if len(added) != 1:
                raise RuntimeError('New VPCS not uniquely identified')
            node_id = int(added.pop())
            existing[kind] = node_id
            state['cloud_tests'] = existing
            STATE.write_text(json.dumps(state))
            await client._api_post('/api/labs/session/interfaces/edit',
                                   {'node_id': node_id, 'data': {'0': matched[0]}})
            print(json.dumps({'cloud':kind, 'node_id':node_id,
                              'node': await client.get_node(state['lab'], node_id)}))
            print(json.dumps({'start':await client.start_node(state['lab'], node_id)}))
        elif action == 'vpcs_console':
            node_id = state['cloud_tests'][sys.argv[2]]
            command = [sys.argv[3]] if len(sys.argv) > 3 else None
            png = await client.read_console(state['lab'],node_id,command,capture=5)
            image = STATE.parent / ('cloud-' + sys.argv[2] + '.png')
            image.write_bytes(png)
            print(json.dumps({'screenshot':str(image.resolve())}))
        elif action == 'recover':
            ws = await client._open_console_ws(state['node'])
            async def pump():
                leftover = ''
                async for chunk in ws:
                    rows, leftover = parse_instructions(leftover + chunk)
                    for row in rows:
                        if row[0] == 'sync':
                            await ws.send(_guac_instr(*row))
            task = asyncio.create_task(pump())
            try:
                await asyncio.sleep(1)
                for key in [48,65505,65506,65507,65508,65513,65514]:
                    await ws.send(_guac_instr('key',key,0))
                    await asyncio.sleep(.1)
                await ws.send(_guac_instr('key',65507,1))
                await asyncio.sleep(.1)
                await ws.send(_guac_instr('key',ord('c'),1))
                await asyncio.sleep(.1)
                await ws.send(_guac_instr('key',ord('c'),0))
                await asyncio.sleep(.1)
                await ws.send(_guac_instr('key',65507,0))
                await asyncio.sleep(3)
            finally:
                task.cancel()
                await asyncio.gather(task,return_exceptions=True)
                await ws.close()
            print('Released console keys and interrupted malformed input in trial guest.')
        elif action == 'prepare':
            previous = state.get('attempt')
            if previous:
                previous['key'] = tuple(previous['key'])
                client.bootstrap_attempts[(state['lab'], state['node'])] = previous
            result = await client.prepare_linux_node(state['lab'], state['node'], sys.argv[2])
            state['attempt'] = client.bootstrap_attempts.get((state['lab'], state['node']))
            STATE.write_text(json.dumps(state))
            print(result.model_dump_json())
        elif action == 'add':
            if await client.list_nodes(state['lab']):
                raise RuntimeError('Trial already has nodes; inspect before retrying')
            result = await client.create_linux_node(state['lab'], 'Debian-Cloud-Probe')
            print(json.dumps(result), flush=True)
            if result.get('status') == 'created':
                state['node'] = result['node_id']
                STATE.write_text(json.dumps(state))
                print(json.dumps({'start': await client.start_node(state['lab'], state['node'])}))
        elif action == 'status':
            node = await client.get_node(state['lab'], state['node'])
            print(json.dumps({k: node.get(k) for k in ('id','name','status','ethernets')}))
        elif action in ('inspect', 'password', 'terminal', 'command', 'click_terminal'):
            if action == 'click_terminal':
                ws = await client._open_console_ws(state['node'])
                await asyncio.sleep(1)
                await ws.send(_guac_instr('mouse', 439, 743, 1))
                await ws.send(_guac_instr('mouse', 439, 743, 0))
                await asyncio.sleep(1)
                await ws.close()
            text = None
            if action == 'password':
                text = os.environ['PNETLAB_DEBIAN10_PASSWORD']
            elif action == 'command':
                text = sys.argv[2]
            png = await console_step(client, state['node'], text, action == 'terminal')
            image = STATE.parent / 'cloud-trial.png'
            image.write_bytes(png)
            print(json.dumps({'screenshot': str(image.resolve())}))
    finally:
        await client.close()

asyncio.run(main())
