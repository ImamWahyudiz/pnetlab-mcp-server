from unittest.mock import AsyncMock

import pytest

from pnetlab_mcp_server.client import PNetLabClient, PNetLabClientError


@pytest.mark.asyncio
async def test_bridge_lan_can_attach_three_distinct_stopped_interfaces():
    client = PNetLabClient()
    state = {1: {"0": {"network_id": 0}},
             2: {"0": {"network_id": 0}},
             3: {"0": {"network_id": 0}}}
    networks = {}
    client._ensure_lab = AsyncMock()
    client.list_networks = AsyncMock(side_effect=lambda *_: networks)
    client.get_node = AsyncMock(side_effect=lambda _, nid: {
        "status": 0, "ethernets": state[nid]})

    async def post(path, body):
        if path.endswith("networks/add"):
            networks["9"] = {"name": body["name"], "type": body["type"]}
        if path.endswith("interfaces/edit"):
            state[body["node_id"]]["0"]["network_id"] = body["data"]["0"]

    client._api_post = AsyncMock(side_effect=post)
    try:
        bridge = await client.create_bridge_network("/trial.unl", "LAN-A")
        assert bridge["network_id"] == 9
        for nid in (1, 2, 3):
            result = await client.attach_interface_to_network("/trial.unl", nid, 0, 9)
            assert result["verified"]
        assert client._api_post.await_count == 4
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_bridge_attachment_rejects_overwriting_existing_link():
    client = PNetLabClient()
    client._ensure_lab = AsyncMock()
    client.list_networks = AsyncMock(return_value={"9": {"type": "bridge"}})
    client.get_node = AsyncMock(return_value={
        "status": 0, "ethernets": {"0": {"network_id": 8}}})
    client._api_post = AsyncMock()
    try:
        with pytest.raises(PNetLabClientError, match="another network"):
            await client.attach_interface_to_network("/trial.unl", 1, 0, 9)
        client._api_post.assert_not_awaited()
    finally:
        await client.close()
