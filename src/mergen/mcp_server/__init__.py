"""Local stdio MCP server package (read-only by default, opt-in `--allow-write`)."""

from mergen.mcp_server.envelope import build_envelope, error_envelope
from mergen.mcp_server.server import build_mcp_server, run_mcp_server

__all__ = [
    "build_envelope",
    "build_mcp_server",
    "error_envelope",
    "run_mcp_server",
]
