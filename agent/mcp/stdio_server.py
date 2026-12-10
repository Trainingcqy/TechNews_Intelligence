"""Serves the NewsDB MCP server over stdio: python -m agent.mcp.stdio_server."""

from __future__ import annotations

import anyio
from mcp.server.stdio import stdio_server

from common.script_env import load_env

from .server import build_newsdb_server


async def _serve() -> None:
    server = build_newsdb_server()
    # stdout carries only protocol messages: while serving, the SDK points fd 1 at stderr, where logging also writes.
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def main() -> int:
    load_env()
    anyio.run(_serve)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
