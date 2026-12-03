"""Entry point for the PNETLab MCP Server.

Run with ``python -m pnetlab_mcp_server`` or the ``pnetlab-mcp-server`` script.
Communicates over stdio using the MCP protocol.
"""

from __future__ import annotations

import logging
import sys


def main() -> None:
    from .profiles import load_environment
    load_environment()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
        stream=sys.stderr,
    )
    logging.getLogger("pnetlab_mcp_server").info("Starting PNETLab MCP Server")

    from .server import mcp

    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
