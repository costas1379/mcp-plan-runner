"""A tiny stdio MCP server for tests: prints one line to stderr at start."""

import sys

from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations

print("stderr-server started", file=sys.stderr, flush=True)
s = MCPServer("echo")


@s.tool(annotations=ToolAnnotations(read_only_hint=True))
def echo(text: str) -> str:
    """Return the text."""
    return text


s.run("stdio")
