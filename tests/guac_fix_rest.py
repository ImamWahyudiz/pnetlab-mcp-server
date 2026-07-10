"""Fix R2 subinterfaces + set the 4 VPCS IPs, all via the guac console tunnel."""
import asyncio, os, sys, base64, urllib.parse, ssl
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import websockets
from pnetlab_mcp_server.client import PNetLabClient

LAB = "/bgp-vlan-sites.unl"
ENTER = 65293

TARGETS = [
    (2, [  # R2 subinterfaces
        "", "enable", "configure terminal",
        "interface ethernet0/0.30", "ip address 10.2.30.1 255.255.255.0",
        "interface ethernet0/0.40", "ip address 10.2.40.1 255.255.255.0",
        "end", "write memory",
    ]),
    (5, ["", "ip 10.1.10.10/24 10.1.10.1", "save"]),   # PC-A1
    (6, ["", "ip 10.1.20.10/24 10.1.20.1", "save"]),   # PC-A2
    (7, ["", "ip 10.2.30.10/24 10.2.30.1", "save"]),   # PC-B1
    (8, ["", "ip 10.2.40.10/24 10.2.40.1", "save"]),   # PC-B2
]


def instr(*els):
    return ",".join(f"{len(str(e))}.{e}" for e in els) + ";"


async def type_console(c, node_id, lines):
    link = await c._api_get("/api/labs/session/console_guac_link", params={"node_id": node_id})
    b64 = link.split("/client/")[1].split("?")[0]
    token = link.split("token=")[1]
    guac_id, gtype, ds = base64.b64decode(b64).decode().split("\x00")
    cookies = "; ".join(f"{k}={v}" for k, v in c._client.cookies.items())
    host = os.environ["PNETLAB_HOST"].split("://")[1]
    qs = urllib.parse.urlencode({"token": token, "GUAC_DATA_SOURCE": ds, "GUAC_ID": guac_id,
        "GUAC_TYPE": gtype, "GUAC_WIDTH": 1024, "GUAC_HEIGHT": 768, "GUAC_DPI": 96,
        "GUAC_TIMEZONE": "UTC", "GUAC_AUDIO": "audio/L16", "GUAC_IMAGE": "image/png"})
    ws = await websockets.connect(f"wss://{host}/html5/websocket-tunnel?{qs}",
        subprotocols=["guacamole"], additional_headers={"Cookie": cookies},
        ssl=ssl.create_default_context(), max_size=None)

    async def reader():
        try:
            async for msg in ws:
                m = msg if isinstance(msg, str) else msg.decode("utf-8", "replace")
                for part in m.split(";"):
                    if part.startswith("4.sync,"):
                        await ws.send(part + ";")
        except Exception:
            pass

    rt = asyncio.create_task(reader())
    await asyncio.sleep(2.5)
    for line in lines:
        for ch in line:
            await ws.send(instr("key", ord(ch), 1))
            await ws.send(instr("key", ord(ch), 0))
            await asyncio.sleep(0.02)
        await ws.send(instr("key", ENTER, 1))
        await ws.send(instr("key", ENTER, 0))
        await asyncio.sleep(0.7)
    await asyncio.sleep(1.5)
    rt.cancel()
    await ws.close()


async def main():
    c = PNetLabClient(base_url=os.environ["PNETLAB_HOST"], username=os.environ["PNETLAB_USERNAME"],
                      password=os.environ["PNETLAB_PASSWORD"],
                      verify_ssl=os.environ.get("PNETLAB_VERIFY_SSL", "true").lower() != "false")
    await c.login()
    await c.open_lab(LAB)
    for node_id, lines in TARGETS:
        print(f"node {node_id}: sending {len(lines)} lines...")
        await type_console(c, node_id, lines)
        await asyncio.sleep(1)

    print("\nverifying R2 subinterfaces via export_config...")
    await c.export_node_config(LAB, 2)
    cfg = await c.get_node_config(LAB, 2)
    print("  .30 IP:", "ip address 10.2.30.1" in cfg, "| .40 IP:", "ip address 10.2.40.1" in cfg)
    await c.close()

asyncio.run(main())
