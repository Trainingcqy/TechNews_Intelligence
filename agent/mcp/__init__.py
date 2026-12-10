"""MCP entry point: the NewsDB tools and corpus overview served through the MCP SDK."""

from .server import build_newsdb_server, call_tool

__all__ = ["build_newsdb_server", "call_tool"]
