"""Connections to the downstream MCP servers, and the tool policy."""

from __future__ import annotations

import asyncio
import fnmatch
import json
import logging
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import Any

from mcp import Client, StdioServerParameters
from mcp_types import CallToolResult, Tool

from .plan import ToolError

log = logging.getLogger(__name__)


@dataclass
class Hub:
    """Holds one open client per server and an index of `server.tool` names."""

    allow_in_plans: list[str] = field(default_factory=list)
    clients: dict[str, Client] = field(default_factory=dict)
    tools: dict[str, Tool] = field(default_factory=dict)  # "server.tool" -> Tool
    gates: dict[str, asyncio.Semaphore] = field(default_factory=dict)  # calls in flight per server

    async def connect(self, stack: AsyncExitStack, name: str, target: Any, max_parallel: int = 4) -> None:
        """Open a client and keep it open for the life of `stack`. A failed server is skipped."""
        self.gates[name] = asyncio.Semaphore(max(1, max_parallel))
        try:
            client = await stack.enter_async_context(Client(target))
            cursor = None
            while True:
                page = await client.list_tools(cursor=cursor)
                for t in page.tools:
                    self.tools[f"{name}.{t.name}"] = t
                cursor = page.next_cursor
                if not cursor:
                    break
            self.clients[name] = client
            log.info("connected %s", name)
        except Exception as e:  # one bad server must not stop the others
            log.error("could not connect %s: %s", name, e)

    def why_blocked(self, full_name: str) -> str | None:
        """None if the tool may run without a human check, else the reason."""
        tool = self.tools.get(full_name)
        if tool is None:
            return "does not exist (use list_tools)"
        if tool.annotations and tool.annotations.read_only_hint:
            return None
        if any(fnmatch.fnmatchcase(full_name, p) for p in self.allow_in_plans):
            return None
        return ("is not marked read-only and is not in allow_in_plans; "
                "call it directly on its own server so a human can approve it")

    async def call(self, full_name: str, args: dict[str, Any]) -> Any:
        server, _, tool = full_name.partition(".")
        async with self.gates[server]:
            result = await self.clients[server].call_tool(tool, args)
        return normalize(result)


def normalize(result: CallToolResult) -> Any:
    """Turn a tool result into plain JSON data that plan expressions can use."""
    text = [c.text for c in result.content if getattr(c, "type", None) == "text"]
    if result.is_error:
        raise ToolError(" ".join(text) or "tool returned an error")
    if result.structured_content is not None:
        return result.structured_content
    parsed = [_maybe_json(t) for t in text]
    if len(parsed) == 1:
        return parsed[0]
    return parsed


def _maybe_json(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        return text


def load_config(path: str) -> tuple[dict[str, Any], dict[str, int], list[str]]:
    """Read the config file.

    Returns (server name -> Client target, server name -> max_parallel, allow_in_plans).
    """
    with open(path) as f:
        cfg = json.load(f)
    targets: dict[str, Any] = {}
    parallel: dict[str, int] = {}
    for name, s in cfg.get("servers", {}).items():
        if "." in name:
            raise ValueError(f"server name {name!r} may not contain '.'")
        if "url" in s:
            targets[name] = s["url"]
        else:
            targets[name] = StdioServerParameters(
                command=s["command"], args=s.get("args", []), env=s.get("env"), cwd=s.get("cwd"))
        if "max_parallel" in s:
            parallel[name] = int(s["max_parallel"])
    return targets, parallel, cfg.get("allow_in_plans", [])
