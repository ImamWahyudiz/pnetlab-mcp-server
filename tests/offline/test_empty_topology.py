from unittest.mock import AsyncMock

import pytest

from pnetlab_mcp_server.client import PNetLabClient


@pytest.mark.asyncio
async def test_new_lab_empty_arrays_are_inventory_maps(monkeypatch):
    client = PNetLabClient()
    monkeypatch.setattr(client, '_ensure_lab', AsyncMock())
    monkeypatch.setattr(client, '_api_get', AsyncMock(return_value={'nodes': [], 'networks': []}))
    try:
        assert await client.list_nodes('/new.unl') == {}
        assert await client.list_networks('/new.unl') == {}
        assert (await client.discover_linux_nodes('/new.unl'))['status'] == 'not_found'
    finally:
        await client.close()
