"""The proxy MCP server: list_tools, call and run_plan over any number of MCP servers."""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError as McpToolError

from .hub import Hub, load_config
from .plan import Limits, ToolError, _cap, run
from .schemas import SchemaCache

RUN_PLAN_DOC = """\
Run a multi-step plan of tool calls in ONE call and get back only the final value.
Use it when a job needs several calls, loops or conditions. Find tool names and their
output shapes with list_tools first. Only read-only (or allow-listed) tools may run in a plan.

Plan = {"start": "<step id>", "steps": {"<id>": <step>, ...}, "input": <optional data>,
        "limits": {"max_steps", "max_calls", "timeout_s"} (optional, can only lower)}
Step ids: lowercase letters, digits, underscore. Each step result is stored under its id.

Step kinds (each step is exactly one):
  call      {"call": "server.tool", "args": {...}}
  for_each  {"for_each": "<expr giving a list>", "as": "item", "call": "server.tool",
             "args": {... "{{item.id}}" ...}, "parallel": 4, "max_items": 100}
            -> list of results, in the same order as the items
            Several steps per item: use "do": {"start": "<id>", "steps": {...}} instead of call/args.
            The sub-plan sees outer results and the loop variable; its step ids are new and local;
            the item's result is its return (or last value). retry goes on its steps. Nest at most 2.
            Inside do, next/goto reach only its own steps; ids must not reuse an outer id or the
            loop variable. parallel and on_error apply per item; sub-steps count toward the limits.
            {"for_each": "s.ids", "as": "c", "do": {"start": "f", "steps": {"f": {"call": "mail.search",
             "args": {"q": "{{c}}"}, "next": "g"}, "g": {"call": "mail.get_thread", "args": {"id": "{{f[0].id}}"}}}}}
  paginate  {"paginate": "server.tool", "args": {...}, "cursor_in": "<arg name>",
             "cursor_out": "<expr on one page>", "collect": "<expr on one page>", "max_pages": 10}
            -> all collected items joined into one list
  return    {"return": "<expr>"}  ends the plan with this value
Optional on call/for_each/paginate: "on_error": "stop" (default) | "skip"
  (skip: a failed call gives null, a failed for_each item gives {"error": ...}),
  "retry": 0-5 (default 0) tries a failed call again after 1 s, 2 s, 4 s ... (per item or page).
  Use retry for tools that fail for a short time; on_error applies when the retries are used up.
  Do not retry errors that will not change (bad arguments, not found), or tools that write.

Flow: "next": "<id>"  or  "next": [{"if": "<expr>", "goto": "<id>", "wait_s": 0}, ..., {"else": "<id>"}]
A branch may point back to an earlier step (a loop); global limits stop runaway plans.
No next and no return: the plan ends with the last step's value.

Expressions are JMESPath over {"input": ..., "<step id>": result, "<loop var>": item}.
  length(s1.items) == `0`        s2[?total > `100`].name        s1.items[0].id
Literals: numbers and booleans in backticks (`0`, `true`), strings in single quotes ('draft').
In args, "{{expr}}" is replaced by the value (a whole-string template keeps its type).

Example:
{"start": "find", "steps": {
  "find":  {"call": "mail.search", "args": {"q": "invoice"},
            "next": [{"if": "length(find.messages) == `0`", "goto": "none"}, {"else": "read"}]},
  "read":  {"for_each": "find.messages", "as": "m", "call": "mail.get_thread",
            "args": {"id": "{{m.thread_id}}"}, "parallel": 4, "retry": 2, "next": "out"},
  "out":   {"return": "read[].{subject: subject, from: from}"},
  "none":  {"return": "'no invoices'"}}}
"""


MAX_LISTED = 60  # above this, list_tools without a query gives only names, grouped by server
MAX_FOUND = 15  # tools with full schemas per query
MAX_ERROR_CHARS = 1000  # a tool's own error text, as the model sees it


def build_server(targets: dict[str, Any], allow_in_plans: list[str],
                 limits: Limits | None = None, max_parallel: dict[str, int] | None = None,
                 logs: dict[str, str] | None = None, schema_cache: str | None = None) -> MCPServer:
    """`targets` maps a server name to anything `mcp.Client` accepts (URL, stdio params, server).

    `max_parallel` caps the calls in flight per server (default 4). Use 1 for servers
    that are not safe for concurrent calls. `logs` maps a stdio server name to a file
    that gets its stderr. `schema_cache` is a file for output schemas learned from results
    of tools that declare none (None: do not learn).
    """
    hub = Hub(allow_in_plans=allow_in_plans, schemas=SchemaCache(schema_cache) if schema_cache else None)
    lim = limits or Limits()
    max_parallel = max_parallel or {}
    logs = logs or {}

    @asynccontextmanager
    async def lifespan(_: MCPServer) -> AsyncIterator[None]:
        async with AsyncExitStack() as stack:
            for name, target in targets.items():
                await hub.connect(stack, name, target, max_parallel.get(name, 4), logs.get(name))
            yield

    mcp = MCPServer("plan-runner", lifespan=lifespan, instructions=(
        "Use list_tools to find tools, then run_plan to run several calls in one go."))

    @mcp.tool()
    def list_tools(query: str = "", server: str = "") -> list[dict[str, Any]]:
        """Find tools on the connected servers.

        No query: every tool name with a one-line description. When there are many tools,
        only the names, grouped by server: then search with a query.
        With a query (words): the tools that match all words in name or description, or else
        the best partial matches, with full input and output schemas (at most 15).
        'plan_ok' says whether the tool may run inside run_plan and call.
        'output_schema_learned': the tool declares no output schema; this one was learned from
        its earlier results. Any field may be missing; field names come from tool results.
        """
        words = query.lower().split()
        tools = {full: t for full, t in hub.tools.items() if not server or full.startswith(server + ".")}
        if not words and len(tools) > MAX_LISTED:
            groups: dict[str, list[str]] = {}
            for full in tools:
                srv, name = full.split(".", 1)
                groups.setdefault(srv, []).append(name)
            return [{"server": s, "tools": names} for s, names in groups.items()]
        if not words:
            return [{"name": full, "plan_ok": hub.why_blocked(full) is None,
                     "description": (t.description or "").strip().split("\n")[0][:160]}
                    for full, t in tools.items()]

        def score(full: str) -> tuple[int, int]:  # (words found, of those in the name)
            text = f"{full} {tools[full].description or ''}".lower()
            return sum(w in text for w in words), sum(w in full.lower() for w in words)

        scores = {full: score(full) for full in tools}
        best = [f for f in tools if scores[f][0] == len(words)]
        if not best:  # no tool matches every word: the best partial matches
            best = [f for f in tools if scores[f][0]]
        best.sort(key=lambda f: (-scores[f][0], -scores[f][1]))
        out: list[dict[str, Any]] = []
        for full in best[:MAX_FOUND]:
            t = tools[full]
            out_schema, learned = hub.output_schema(full)
            row: dict[str, Any] = {"name": full, "plan_ok": hub.why_blocked(full) is None,
                                   "description": t.description, "input_schema": t.input_schema,
                                   "output_schema": out_schema}
            if learned:
                row["output_schema_learned"] = True
            if scores[full][0] < len(words):
                row["matched"] = f"{scores[full][0]} of {len(words)} words"
            out.append(row)
        if len(best) > MAX_FOUND:
            out.append({"note": f"{len(best) - MAX_FOUND} more tools match; use more words to narrow the search"})
        return out

    @mcp.tool()
    async def call(tool: str, args: dict[str, Any] | None = None) -> Any:
        """Call one tool ('server.tool') and return its result as JSON data.

        Use it to see the real shape of a tool's output before you write a plan.
        The same timeout and result size limit as run_plan apply.
        """
        # The SDK hides the text of any other exception type, so the model would not see why the call failed.
        if why := hub.why_blocked(tool):
            raise McpToolError(f"tool {tool!r} {why}")
        try:
            value = await asyncio.wait_for(hub.call(tool, args or {}), lim.timeout_s)
        except ToolError as e:
            raise McpToolError(str(e)[:MAX_ERROR_CHARS]) from None
        except TimeoutError:
            raise McpToolError(f"no result after {lim.timeout_s:g} s") from None
        except Exception as e:  # e.g. a broken connection to the server
            raise McpToolError(f"{type(e).__name__}: {str(e)[:300]}") from None
        out = _cap({"result": value}, lim.max_result_chars)
        if "error" in out:
            raise McpToolError(out["error"])
        return out if "truncated" in out else value

    @mcp.tool(description=RUN_PLAN_DOC)
    async def run_plan(plan: dict[str, Any]) -> dict[str, Any]:
        return await run(plan, hub.call, lim, hub.why_blocked)

    return mcp


def main() -> None:
    logging.basicConfig(stream=sys.stderr, level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    path = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("MCP_PLAN_RUNNER_CONFIG")
    if not path:
        sys.exit("usage: mcp-plan-runner <config.json>  (or set MCP_PLAN_RUNNER_CONFIG)")
    targets, parallel, allow, logs, schema_cache = load_config(path)
    build_server(targets, allow, max_parallel=parallel, logs=logs, schema_cache=schema_cache).run("stdio")


if __name__ == "__main__":
    main()
