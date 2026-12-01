"""Connections to the downstream MCP servers, and the tool policy."""

from __future__ import annotations

import asyncio
import fnmatch
import json
import logging
import os
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from mcp import Client, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp_types import CallToolResult, TextContent, Tool

from .plan import ToolError
from .schemas import SchemaCache, default_path

log = logging.getLogger(__name__)


@dataclass
class Hub:
    """Holds one open client per server and an index of `server.tool` names."""

    allow_in_plans: list[str] = field(default_factory=list)
    clients: dict[str, Client] = field(default_factory=dict)
    tools: dict[str, Tool] = field(default_factory=dict)  # "server.tool" -> Tool
    gates: dict[str, asyncio.Semaphore] = field(default_factory=dict)  # calls in flight per server
    schemas: SchemaCache | None = None  # learns output shapes of tools without an output schema

    async def connect(self, stack: AsyncExitStack, name: str, target: Any, max_parallel: int = 4,
                      log_path: str | None = None) -> None:
        """Open a client and keep it open for the life of `stack`. A failed server is skipped.

        With `log_path`, a stdio server's stderr is appended to that file.
        """
        self.gates[name] = asyncio.Semaphore(max(1, max_parallel))
        if log_path:
            target = stdio_with_log(target, log_path)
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
        try:
            value = normalize(result)
        except ToolError as e:
            log.warning("%s error: %s", full_name, str(e)[:300])
            raise
        t = self.tools[full_name]
        if self.schemas is not None and t.output_schema is None:
            try:
                self.schemas.observe(full_name, t.input_schema, value)
            except Exception as e:  # learning must never turn a good result into an error
                log.warning("could not learn the output schema of %s: %s", full_name, e)
        return value

    def output_schema(self, full_name: str) -> tuple[dict[str, Any] | None, bool]:
        """(schema, learned): the declared output schema, or else the one learned from results."""
        t = self.tools[full_name]
        if t.output_schema is not None:
            return t.output_schema, False
        learned = self.schemas.get(full_name, t.input_schema) if self.schemas else None
        return learned, learned is not None


@asynccontextmanager
async def stdio_with_log(params: StdioServerParameters, path: str) -> AsyncIterator[Any]:
    """A stdio transport that appends the server's stderr to `path`."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    # 0600: server stderr can hold secrets. fchmod also tightens a file that already exists.
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "a") as f:
        async with stdio_client(params, errlog=f) as streams:
            yield streams


def normalize(result: CallToolResult) -> Any:
    """Turn a tool result into plain JSON data that plan expressions can use."""
    text = [c.text for c in result.content if isinstance(c, TextContent)]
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


def load_config(path: str) -> tuple[dict[str, Any], dict[str, int], list[str], dict[str, str], str | None]:
    """Read the config file.

    Returns (server name -> Client target, server name -> max_parallel, allow_in_plans,
    server name -> stderr log path, schema cache path or None when learning is off).
    """
    with open(path) as f:
        cfg = json.load(f)
    targets: dict[str, Any] = {}
    parallel: dict[str, int] = {}
    logs: dict[str, str] = {}
    for name, s in cfg.get("servers", {}).items():
        if "." in name:
            raise ValueError(f"server name {name!r} may not contain '.'")
        if "url" in s:
            if "log" in s:
                raise ValueError(f"server {name!r}: 'log' works only for stdio servers")
            targets[name] = s["url"]
        else:
            targets[name] = StdioServerParameters(
                command=s["command"], args=s.get("args", []), env=s.get("env"), cwd=s.get("cwd"))
            if "log" in s:
                if not isinstance(s["log"], str) or not s["log"]:
                    raise ValueError(f"server {name!r}: 'log' must be a file path")
                logs[name] = os.path.expanduser(s["log"])
        if "max_parallel" in s:
            parallel[name] = int(s["max_parallel"])
    cache = cfg.get("schema_cache", True)
    if cache is True:
        cache_path: str | None = default_path()
    elif cache is False:
        cache_path = None
    elif isinstance(cache, str) and cache:
        cache_path = os.path.expanduser(cache)
    else:
        raise ValueError("'schema_cache' must be true, false or a file path")
    return targets, parallel, cfg.get("allow_in_plans", []), logs, cache_path
