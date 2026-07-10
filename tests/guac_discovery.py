"""Discovery: connect PNETLab's Guacamole WebSocket tunnel for R1 and dump the
handshake so we learn how to drive a node console programmatically."""
import asyncio, os, sys, base64, urllib.parse
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import websockets
from pnetlab_mcp_server.client import PNetLabClient

LAB = "/bgp-vlan-sites.unl"


def instr(*els):
    return ",".join(f"{len(str(e))}.{e}" for e in els) + ";"


async def main():
    c = PNetLabClient(base_url=os.environ["PNETLAB_HOST"], username=os.environ["PNETLAB_USERNAME"],
                      password=os.environ["PNETLAB_PASSWORD"],
                      verify_ssl=os.environ.get("PNETLAB_VERIFY_SSL", "true").lower() != "false")
    await c.login()
    await c.open_lab(LAB)
    link = (await c._api_get("/api/labs/session/console_guac_link", params={"node_id": 1}))
    print("console link:", link)
    # link like /html5/#/client/<b64>?token=<tok>
    b64 = link.split("/client/")[1].split("?")[0]
    token = link.split("token=")[1]
    dec = base64.b64decode(b64).decode("utf-8", "replace")
    guac_id, gtype, ds = dec.split("\x00")
    print(f"GUAC_ID={guac_id} TYPE={gtype} DATA_SOURCE={ds} token={token[:12]}...")

    cookies = "; ".join(f"{k}={v}" for k, v in c._client.cookies.items())
    host = os.environ["PNETLAB_HOST"].replace("https://", "").replace("http://", "")
    qs = urllib.parse.urlencode({
        "token": token, "GUAC_DATA_SOURCE": ds, "GUAC_ID": guac_id, "GUAC_TYPE": gtype,
        "GUAC_WIDTH": 1024, "GUAC_HEIGHT": 768, "GUAC_DPI": 96, "GUAC_TIMEZONE": "UTC",
        "GUAC_AUDIO": "audio/L16", "GUAC_IMAGE": "image/png",
    })
    ws_url = f"wss://{host}/html5/websocket-tunnel?{qs}"
    print("WS:", ws_url[:80], "...")

    import ssl
    ctx = ssl.create_default_context()
    async with websockets.connect(ws_url, subprotocols=["guacamole"],
                                   additional_headers={"Cookie": cookies},
                                   ssl=ctx, max_size=None) as ws:
        print("WS connected. Reading handshake...")
        sent_handshake = False
        for _ in range(40):
            try:
                msg = await asyncio.wait_for(ws.recv(), timeout=3)
            except asyncio.TimeoutError:
                print("(timeout waiting for more)")
                break
            m = msg if isinstance(msg, str) else msg.decode("utf-8", "replace")
            print("RECV:", m[:180])
            if m.startswith("4.args") and not sent_handshake:
                # respond with display capabilities + connect
                await ws.send(instr("size", 1024, 768, 96))
                await ws.send(instr("audio", "audio/L16"))
                await ws.send(instr("video"))
                await ws.send(instr("image", "image/png", "image/jpeg"))
                await ws.send(instr("timezone", "UTC"))
                # connect: echo args count as blanks (server fills from DB)
                nargs = m.rstrip(";").split(",")[1:]
                await ws.send(instr("connect", *([""] * len(nargs))))
                sent_handshake = True
                print("  -> sent handshake + connect")
            if m.startswith("5.ready"):
                print("  -> READY. Sending a test Enter keystroke.")
                await ws.send(instr("key", 65293, 1))  # Enter press
                await ws.send(instr("key", 65293, 0))  # Enter release
    print("done")

asyncio.run(main())
