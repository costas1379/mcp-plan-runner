# Changelog

## 0.1.0 (unreleased)

First version.

- MCP proxy with three tools: `list_tools`, `call` and `run_plan`, in front of any number of
  stdio or HTTP MCP servers.
- Plans: `call`, `for_each` (one call or a `do` sub-plan per item), `paginate`, `return`,
  and `if`/`goto` branches. JMESPath expressions and `{{expr}}` templates.
- Safety: only tools marked read-only or listed in `allow_in_plans` may run in a plan;
  limits for steps, calls, loop items, calls in flight, time and result size.
- Per-step `retry` with backoff and `on_error` (`stop` or `skip`).
- Per-server `max_parallel` and stderr `log` file.
- `bench/bench.py` to compare a task with and without the proxy in headless Claude Code.
