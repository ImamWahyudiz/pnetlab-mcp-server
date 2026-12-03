import base64
import asyncio
import re
import zlib
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from pnetlab_mcp_server.bootstrap import console_step, guest_commands
from pnetlab_mcp_server.client import _guac_instr


def test_vnc_bootstrap_uses_short_checked_lines():
    commands = guest_commands("a" * 24, True)
    assert len(commands) > 10
    assert max(map(len, commands)) < 500
    assert commands[0].startswith(": > /tmp/pnetlab-mcp-")
    chunks = [
        re.search(r"printf %s ([A-Za-z0-9+/=]+) >>", line).group(1) for line in commands[1:-1]
    ]
    assert (
        zlib.decompress(base64.b64decode("".join(chunks)))
        == (
            Path(__file__).resolve().parents[2] / "src/pnetlab_mcp_server/guest_bootstrap.py"
        ).read_bytes()
    )
    assert "hashlib.sha256" in commands[-1]


@pytest.mark.asyncio
async def test_vnc_typing_holds_shift_for_bootstrap_punctuation():
    class WebSocket:
        def __init__(self):
            self.sent = []

        async def send(self, value):
            self.sent.append(value)

        async def close(self):
            pass

        async def __aiter__(self):
            await asyncio.Future()
            yield ""

    ws = WebSocket()
    async def journal_once(_node_id, _inputs, action):
        return await action()

    client = type("Client", (), {
        "_open_console_ws": AsyncMock(return_value=ws),
        "_run_console_mutation": staticmethod(journal_once),
    })()
    await console_step(client, 1, "A_&*+")
    for character in "A_&*+":
        pressed = _guac_instr("key", ord(character), 1)
        pos = ws.sent.index(pressed)
        assert ws.sent[pos - 1] == _guac_instr("key", 65505, 1)
        assert ws.sent[pos + 2] == _guac_instr("key", 65505, 0)
