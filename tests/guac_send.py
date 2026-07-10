"""Send keystrokes to a PNETLab node console via the Guacamole WebSocket tunnel.
Responds to sync keepalives, types command lines (keysym = ord for ASCII), Enter=0xFF0D.
Then verifies via export_config that the subinterface IPs took."""
import asyncio, os, sys, base64, urllib.parse, ssl
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import websockets
from pnetlab_mcp_server.client import PNetLabClient

LAB = "/bgp-vlan-sites.unl"
NODE = 1  # R1
LINES = [
    "",                # wake console
    "enable",
    "configure terminal",
    "interface ethernet0/0.10",
    "ip address 10.1.10.1 255.255.255.0",
    "interface ethernet0/0.20",
    "ip address 10.1.20.1 255.255.255.0",
    "end",
    "write memory",
]
ENTER = 65293


def instr(*els):
    return ",".join(f"{len(str(e))}.{e}" for e in els) + ";"


async def get_ws(c, node_id):
    link = await c._api_get("/api/labs/session/console_guac_link", params={"node_id": node_id})
    b64 = link.split("/client/")[1].split("?")[0]
    token = link.split("token=")[1]
    guac_id, gtype, ds = base64.b64decode(b64).decode().split("\x00")
    cookies = "; ".join(f"{k}={v}" for k, v in c._client.cookies.items())
    host = os.environ["PNETLAB_HOST"].split("://")[1]
    qs = urllib.parse.urlencode({"token": token, "GUAC_DATA_SOURCE": ds, "GUAC_ID": guac_id,
        "GUAC_TYPE": gtype, "GUAC_WIDTH": 1024, "GUAC_HEIGHT": 768, "GUAC_DPI": 96,
        "GUAC_TIMEZONE": "UTC", "GUAC_AUDIO": "audio/L16", "GUAC_IMAGE": "image/png"})
    url = f"wss://{host}/html5/websocket-tunnel?{qs}"
    return await websockets.connect(url, subprotocols=["guacamole"],
                                    additional_headers={"Cookie": cookies},
                                    ssl=ssl.create_default_context(), max_size=None)


async def type_console(c, node_id, lines):
    ws = await get_ws(c, node_id)
    alive = {"on": True}

    async def reader():   # echo sync keepalives; ignore display
        try:
            async for msg in ws:
                m = msg if isinstance(msg, str) else msg.decode("utf-8", "replace")
                for part in m.split(";"):
                    if part.startswith("4.sync,"):
                        await ws.send(part + ";")
        except Exception:
            alive["on"] = False

    async def send_key(ks):
        await ws.send(instr("key", ks, 1))
        await ws.send(instr("key", ks, 0))

    rt = asyncio.create_task(reader())
    await asyncio.sleep(2.5)              # let console settle
    for line in lines:
        for ch in line:
            await send_key(ord(ch))
            await asyncio.sleep(0.02)
        await send_key(ENTER)
        await asyncio.sleep(0.7)          # let IOS process each line
    await asyncio.sleep(2)
    rt.cancel()
    await ws.close()
    return alive["on"]


async def main():
    c = PNetLabClient(base_url=os.environ["PNETLAB_HOST"], username=os.environ["PNETLAB_USERNAME"],
                      password=os.environ["PNETLAB_PASSWORD"],
                      verify_ssl=os.environ.get("PNETLAB_VERIFY_SSL", "true").lower() != "false")
    await c.login()
    await c.open_lab(LAB)
    print(f"typing {len(LINES)} lines to node {NODE} console via guac tunnel...")
    ok = await type_console(c, NODE, LINES)
    print("  console stayed alive:", ok)

    print("verifying via export_config...")
    await asyncio.sleep(2)
    await c.export_node_config(LAB, NODE)
    cfg = await c.get_node_config(LAB, NODE)
    has10 = "ip address 10.1.10.1" in cfg
    has20 = "ip address 10.1.20.1" in cfg
    print("\n--- R1 subinterface section ---")
    grab = False
    for ln in cfg.splitlines():
        if "Ethernet0/0" in ln:
            grab = True
        if grab:
            print("  ", ln.rstrip())
        if grab and ln.startswith("interface Ethernet0/1"):
            break
    print(f"\nRESULT: .10 IP set: {has10} | .20 IP set: {has20}")
    print("=> CONSOLE-SEND WORKS! 🎉" if (has10 and has20) else "=> did not take — needs tuning")
    await c.close()

asyncio.run(main())
