import asyncio
import os
import sys
from pathlib import Path

import asyncssh

from pnetlab_mcp_server.profiles import load_environment


async def main():
    load_environment()
    async with asyncssh.connect(
        "192.168.202.133",
        username=os.environ["PNETLAB_DEBIAN10_USERNAME"],
        password=os.environ["PNETLAB_DEBIAN10_PASSWORD"],
        known_hosts=str(Path("artifacts/ssh-hosts/debian-smoke-current.pub").resolve()),
    ) as connection:
        commands = (
            "ip link set ens3 up",
            "ip addr replace 10.77.0.2/24 dev ens3",
        ) if sys.argv[1:] == ["experiment"] else (
            "nmcli connection modify 'Wired connection 1' ipv4.never-default yes",
            "nmcli device reapply ens4",
        )
        for command in commands:
            result = await connection.run(
                "sudo -S -p '' " + command,
                input=os.environ["PNETLAB_DEBIAN10_PASSWORD"] + "\n",
                check=False,
            )
            print(command.split()[0], "exit:", result.exit_status)
            if result.exit_status != 0:
                print("error:", result.stderr.strip()[-300:])
                return
        result = await connection.run("ip -4 route", check=False)
        print("routes:", result.stdout.strip())


asyncio.run(main())
