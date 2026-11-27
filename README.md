# mcp-plan-runner

An MCP proxy that lets a model run a whole **plan** of tool calls in one call.

A normal agent calls one tool, reads the result, decides, and calls the next tool.
Each step costs a model turn, and every intermediate result goes into the context.
With `run_plan`, the model writes the full plan once: calls, loops and conditions.
The runner executes it next to the tools and returns only the final value.

It works with any MCP server. The servers need no changes.

## Tools

The proxy connects to the servers in its config and exposes three tools:

| Tool | Purpose |
| --- | --- |
| `list_tools(query, server)` | Find tools. With a query, it returns the input and output schemas. |
| `call(tool, args)` | Call one tool and return its result as JSON. Use it to see an output shape. |
| `run_plan(plan)` | Validate and run a plan. Returns `ok`, `result`, `calls` and a short `trace`. |

Tool names are `server.tool`, for example `mail.search`.

## A plan

```json
{"start": "find", "steps": {
  "find": {"call": "mail.search", "args": {"q": "invoice"},
           "next": [{"if": "length(find.messages) == `0`", "goto": "none"}, {"else": "read"}]},
  "read": {"for_each": "find.messages", "as": "m", "call": "mail.get_thread",
           "args": {"id": "{{m.thread_id}}"}, "parallel": 4, "next": "out"},
  "out":  {"return": "read[].{subject: subject, from: from}"},
  "none": {"return": "'no invoices'"}}}
```

Step kinds:

- `call`: one tool call.
- `for_each`: one tool call for each item of a list, optionally in parallel. Gives a list.
  With `"do": {"start", "steps"}` instead of `call`, it runs a small sub-plan for each item (at most 2 levels deep).
- `paginate`: calls a tool again with the cursor from the last page until there is no cursor. Gives one list.
- `return`: ends the plan with a value.
- `retry` (optional on `call`, `for_each` and `paginate`, 0 to 5): tries a failed tool call again after 1 s, 2 s, 4 s ... Each try counts as a call.

Flow: `next` is a step id or a list of `if`/`goto` branches with a final `else`.
A branch may go back to an earlier step, for example to poll a status.

Expressions use [JMESPath](https://jmespath.org). In `args`, `"{{expr}}"` is replaced by the value.
The full grammar is in the `run_plan` tool description, which the model reads.

## First measurement

Task: "search a mailbox for the last 7 days (at most 10 results), read every thread,
answer with a table of subject, first sender and message count".
Claude Code headless (`claude -p`, Sonnet), no built-in tools.
A: the mail server's own tools. B: only this proxy in front of the same server.

**Round 1.** The mail server could not handle parallel calls (`max_parallel: 1`)
and had no output schemas, so the model first made one `call` to see the result shape.

| Average of 3 runs | A: direct tools | B: plan runner | Change |
| --- | --- | --- | --- |
| Model turns | 14.7 | 6.7 | -55% |
| New input tokens (not from cache) | 58,400 | 27,400 | -53% |
| Cost (USD) | 0.271 | 0.141 | -48% |
| Time (s) | 26.6 | 35.0 | +32% |

**Round 2.** The mail server was made thread-safe (`max_parallel: 4`) and its read tools
got output schemas and `readOnlyHint`. A: 3 runs. B: 5 runs.

| Average | A: direct tools | B: plan runner | Change |
| --- | --- | --- | --- |
| Model turns | 15.7 | 4.6 | -71% |
| Cost (USD) | 0.257 | 0.112 | -56% |
| Time (s) | 21.5 | 18.5 | -14% |

A typical B run is now three turns: `list_tools`, one `run_plan`, then the answer
(about 0.075 USD and 16 s). One of the five B runs took 11 turns and cost as much as A.
Traces showed what happened: the mail server's tools failed for some seconds and the
server hid the error text, so the model re-planned by hand. The cause of those failures
is not confirmed (they did not repeat on demand). The server now shows its errors,
retries reads and batches its search; after that, 6 of 6 B runs (3 at a time) took
3 turns: mean 0.076 USD and 14 s. Six clean runs do not prove the failures are gone.
With output schemas, the model writes the plan without a probe call.

The message counts were the same in every pair. The answers were not always word for word
the same: in one B run, the model copied an identifier with one digit missing, and in
another it used the subject of the latest message instead of the first.
**Round 3: a longer job.** Two mailboxes, up to 15 threads each, read every thread, then
one table sorted by message count with a "waiting for reply" column (27 threads, about 30
tool calls when done directly). The mail server also batches its search and retries
transient errors. 3 runs each, made with `bench/bench.py`.

| | A: direct tools | B: plan runner | Change |
| --- | --- | --- | --- |
| Model turns (median) | 31 | 3 | -90% |
| Cost, median (USD) | 0.649 | 0.105 | -84% |
| Cost, mean (USD) | 1.162 | 0.109 | -91% |
| Time, median (s) | 51 | 30 | -41% |
| New input tokens (median) | 143,260 | 17,562 | -88% |

All six answers had 27 rows with the same split by account, the same message total and the
same "waiting" count (rows were not compared word for word).
One A run cost 2.22 USD and took 142 s; B runs stayed between 0.103 and 0.118 USD.
The saving grows with the number of steps: the direct version carries every thread it has
read in its context, while the plan runner returns only the final table.
These are small samples on one mailbox; your numbers will differ.

**Round 4: two steps per item (`do` sub-plans).** For each sender in one mailbox, search a
second mailbox for that sender, then read the newest matching thread (8 senders, about 12
calls directly). 3 runs each. All three B runs used a `do` sub-plan; all six answers had the
same totals.

| Median | A: direct tools | B: plan runner |
| --- | --- | --- |
| Model turns | 13 | 4 |
| Cost (USD) | 0.126 | 0.078 |
| Time (s) | 18.8 | 16.8 |

The saving is smaller here because the direct version needs few calls and the results are
small. The plan runner pays off most when a job has many calls or large intermediate data.

## Safety

- A plan may only call tools that are marked read-only (`readOnlyHint`) or match `allow_in_plans`.
  Other tools are rejected before the plan runs. Call write tools on their own server,
  so that the normal approval prompt of your client applies.
  Note: `readOnlyHint` is the server's own claim. Only connect servers you trust, and
  prefer exact tool names in `allow_in_plans` over wildcards.
- Hard limits stop runaway plans: maximum steps, maximum tool calls (each loop item counts),
  a timeout, and a maximum result size. A plan may lower these limits, never raise them.
  Sub-plan steps and calls count toward the same limits. The loop items of a whole run
  (all levels) are capped, and so are the calls in flight across the run.
- `max_parallel` per server caps calls in flight. Use `1` for servers that cannot handle
  parallel calls.

## Setup

```bash
uv sync
cp config.example.json config.json   # edit: your servers and allow list
uv run mcp-plan-runner config.json
```

For a stdio server, `"log": "logs/name.log"` appends its stderr to that file, so you can see why it failed.
A relative path starts from the folder the proxy runs in; use an absolute path to be sure. The file is made private (mode 0600).

Add it to an MCP client (stdio), for example Claude Code:

```bash
claude mcp add plan-runner -- uv run --directory /path/to/mcp-plan-runner mcp-plan-runner config.json
```

## Tests

```bash
uv run pytest
```

## Benchmark your own servers

`bench/bench.py` runs the same task in headless Claude Code (`claude -p`) once per variant and
run, and saves every run as stream-json so you can trace each tool call. Copy
`bench/spec.example.json`, point each variant at an MCP config file (files named `*.local.json`
are ignored by git), then:

```bash
uv run python bench/bench.py bench/my-spec.local.json --runs 3
```

Each run is a real, paid model session.

## Limits of version 0.1

- Results are best when tools return structured output (`outputSchema`). For text results,
  the runner tries to parse JSON. Otherwise the step result is the text.
- Retries are opt-in per step (`retry`).
- Remote servers that need OAuth are not supported yet. Stdio servers and plain HTTP URLs work.
