"""Verify delete_lab(remove_file=True) removes the .unl via DELETE /api/labs.

Creates a throwaway lab at the workspace ROOT and deletes it — proving the
per-lab delete works at root and is not blocked by other running labs. Cleans
up after itself.
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from pnetlab_mcp_server.client import PNetLabClient  # noqa: E402

LAB = "/selftest-del.unl"


def mk():
    return PNetLabClient(
        base_url=os.environ["PNETLAB_HOST"],
        username=os.environ["PNETLAB_USERNAME"],
        password=os.environ["PNETLAB_PASSWORD"],
        verify_ssl=os.environ.get("PNETLAB_VERIFY_SSL", "true").lower() != "false",
    )


async def present(c) -> bool:
    labs = await c.list_labs("/")
    return any(x["path"] == LAB for x in labs["labs"])


async def main():
    c = mk()
    await c.login()

    await c.create_lab(name="selftest-del", path="/", description="delete-file self-test")
    print("created — present:", await present(c))

    res = await c.delete_lab(LAB, remove_file=True)
    print("delete_lab(remove_file=True) ->", res)

    await asyncio.sleep(0.6)
    still = await present(c)
    print("present after:", still)
    print("RESULT:", "PASS — .unl removed at root" if not still else "FAIL — .unl still on disk")
    await c.close()


asyncio.run(main())
