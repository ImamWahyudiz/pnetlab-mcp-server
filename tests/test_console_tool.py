"""Verify the wired send_console client method + auto-reauth on 90001."""
import asyncio, os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from pnetlab_mcp_server.client import PNetLabClient

LAB = "/bgp-vlan-sites.unl"
MARKER = "MCP-SEND-CONSOLE-OK"


async def main():
    c = PNetLabClient(base_url=os.environ["PNETLAB_HOST"], username=os.environ["PNETLAB_USERNAME"],
                      password=os.environ["PNETLAB_PASSWORD"],
                      verify_ssl=os.environ.get("PNETLAB_VERIFY_SSL", "true").lower() != "false")
    await c.login()
    await c.open_lab(LAB)

    # --- send_console: set a harmless marker on R1, verify, then remove ---
    print("send_console: writing marker to R1...")
    r = await c.send_console(LAB, 1, ["enable", "configure terminal",
                                      f"snmp-server contact {MARKER}", "end"])
    print("  ->", r)
    await c.export_node_config(LAB, 1)
    cfg = await c.get_node_config(LAB, 1)
    set_ok = MARKER in cfg
    print(f"  marker present after send: {set_ok}")

    print("send_console: removing marker...")
    await c.send_console(LAB, 1, ["enable", "configure terminal", "no snmp-server contact", "end"])
    await c.export_node_config(LAB, 1)
    cfg2 = await c.get_node_config(LAB, 1)
    cleaned = MARKER not in cfg2
    print(f"  marker removed after cleanup: {cleaned}")

    # --- auto-reauth: simulate session expiry by dropping the cookie ---
    print("auto-reauth: clearing session cookie then making a call...")
    c._client.cookies.clear()
    try:
        cfg3 = await c.get_node_config(LAB, 1)
        reauth_ok = len(cfg3) > 0
    except Exception as e:
        reauth_ok = False
        print("  reauth error:", e)
    print(f"  recovered after forced expiry: {reauth_ok}")

    print(f"\nRESULT send_console_set={set_ok} cleanup={cleaned} auto_reauth={reauth_ok}")
    print("ALL PASS" if (set_ok and cleaned and reauth_ok) else "CHECK ABOVE")
    await c.close()

asyncio.run(main())
