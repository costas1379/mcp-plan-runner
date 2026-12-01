# Make your MCP server work well in plans

mcp-plan-runner works with any MCP server. But a model writes better plans, with fewer
probe calls and fewer re-plans, when the server gives it six things. Each one is small, and
each one helps every MCP client, not only this runner.

In the benchmarks, output schemas, `readOnlyHint` and parallel-safe calls (items 1, 2 and 4) cut the
average plan-runner run from 6.7 turns to 4.6, and a typical run to 3
([benchmarks.md](benchmarks.md), rounds 1 and 2).

## Checklist

| # | Do this | Why it matters in a plan |
| --- | --- | --- |
| 1 | Give every read tool an **output schema** and return **structured content** | The model writes JMESPath over the result (`find.messages[].id`) before it sees any data. Without a schema it must first make a probe `call` to see the shape. Text results cannot be filtered at all. |
| 2 | Mark read tools **`readOnlyHint: true`** | A plan may only run read-only or allow-listed tools. Unmarked tools are rejected until the user adds them to `allow_in_plans`. |
| 3 | Make errors **visible**: a short reason and a status (`403 quota exceeded`, `404 not found`) | The plan's `retry` and `on_error` and the model's next step depend on the reason. A hidden error ("Error executing tool") makes the model guess and re-plan. |
| 4 | Be **safe for parallel calls**, or say that you are not | `for_each` runs up to `parallel` calls at the same time (default limit 4 per server). A server that is not thread-safe needs `max_parallel: 1`, which makes plans slower. |
| 5 | Return a **cursor** for long lists (`next_page_token`) and accept it as an argument | The `paginate` step can then read all pages in one step. |
| 6 | Put a **clear first line** in each description, and return **ids** that other tools accept | `list_tools` without a query shows the first line only. Plans chain tools by id (`search` gives `thread_id`, `get_thread` takes it). |

Also useful: keep results small (no raw HTML or base64 unless asked), and say in the
description when a tool is rate-limited.

## Python (MCP Python SDK)

A typed return value gives the output schema. `ToolError` gives an error text that the
client sees. The SDK hides the text of any other exception.

```python
from typing import TypedDict
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations

mcp = MCPServer("mail")

class Hit(TypedDict):
    thread_id: str
    subject: str

class Page(TypedDict):
    results: list[Hit]
    next_page_token: str | None

@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def search(query: str, page_token: str = "") -> Page:
    """Search messages. Returns one page of hits and a next_page_token."""
    try:
        return backend.search(query, page_token)
    except QuotaError as e:
        raise ToolError(f"403 quota exceeded, try again in about 60 s: {e}") from e
```

## TypeScript (MCP TypeScript SDK)

```ts
server.registerTool(
  "search",
  {
    description: "Search messages. Returns one page of hits and a next_page_token.",
    inputSchema: { query: z.string(), page_token: z.string().optional() },
    outputSchema: {
      results: z.array(z.object({ thread_id: z.string(), subject: z.string() })),
      next_page_token: z.string().nullable(),
    },
    annotations: { readOnlyHint: true },
  },
  async ({ query, page_token }) => {
    const page = await backend.search(query, page_token);
    return { content: [{ type: "text", text: JSON.stringify(page) }], structuredContent: page };
  },
);
```

Errors: return `{ isError: true, content: [{ type: "text", text: "403 quota exceeded ..." }] }`.

## Check your server

Put your server in the runner's `config.json`, connect the runner to a client, and call
`list_tools` with a query, for example `list_tools(query="search")`. It shows each tool's
`output_schema` and `plan_ok`. A `null` schema or `plan_ok: false` on a read tool means
that item 1 or 2 of the checklist is missing. (With `"output_schema_learned": true`, the
runner learned the schema from earlier results; the server still declares none.)

## Text for an issue or pull request

Copy this to suggest the changes to the maintainer of a server you use:

> **Make tool results structured and mark read-only tools**
>
> Clients that run several tool calls in one go (for example
> [mcp-plan-runner](https://github.com/costas1379/mcp-plan-runner), and code-mode clients)
> need to know the shape of a result before they call a tool. These changes would help:
>
> 1. An `outputSchema` and `structuredContent` for the read tools: <list the tools>.
> 2. `annotations: { readOnlyHint: true }` on the tools that do not change anything.
> 3. Error results with a short reason and status (for example "403 quota exceeded") instead
>    of a generic error.
>
> The changes are backward compatible: clients that do not use them see the same text
> content as now. Details and examples:
> https://github.com/costas1379/mcp-plan-runner/blob/main/docs/server-guide.md
