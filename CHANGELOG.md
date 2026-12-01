# Changelog

## 0.1.1 (unreleased)

- Listed in the official MCP Registry as `io.github.costas1379/mcp-plan-runner`: `server.json` and the ownership marker in the README. No code changes.

## 0.1.0 (2026-12-01)

First version.

- MCP proxy with three tools: `list_tools`, `call` and `run_plan`, in front of any number of
  stdio or HTTP MCP servers.
- Plans: `call`, `for_each` (one call or a `do` sub-plan per item), `paginate`, `return`,
  and `if`/`goto` branches. JMESPath expressions and `{{expr}}` templates.
- Safety: only tools marked read-only or listed in `allow_in_plans` may run in a plan;
  limits for steps, calls, loop items, calls in flight, time and result size.
- Per-step `retry` with backoff and `on_error` (`stop` or `skip`).
- Per-server `max_parallel` and stderr `log` file.
- Learned output schemas: for tools without an `outputSchema`, the runner learns the JSON types
  and the field names that were in at least 3 results (never values), keeps them in a local
  cache and shows them in `list_tools`. Config `schema_cache` (`true`, a path or `false`).
- `bench/bench.py` to compare a task with and without the proxy in headless Claude Code.
