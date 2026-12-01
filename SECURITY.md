# Security policy

## Supported versions

Only the latest release gets security fixes.

## Report a vulnerability

Do not open a public issue for a security problem.

Report it privately on GitHub: open the repository's **Security** tab and click
**Report a vulnerability**. Include:

- what an attacker can do, and what they need first (for example, control of a plan,
  of a tool result or of a connected server);
- the steps or a small plan that shows the problem;
- the version of mcp-plan-runner, Python and the MCP SDK.

You get an answer within 7 days. When a fix is ready, it is released first and the report
is made public after that, with credit to you if you want it.

## What counts as a vulnerability

Examples of problems we want to hear about:

- a plan that runs a tool that is not marked read-only and not in `allow_in_plans`;
- a plan that goes past the limits (steps, calls, loop items, time, result size) or makes the
  runner crash or hang;
- a tool result or tool description that makes the runner do something the plan did not ask for;
- values from tool results, or keys seen in fewer than 3 results, that end up in plain text
  in the learned schema cache.

Out of scope: problems in the MCP servers you connect. `readOnlyHint` is the server's own
claim, so a server that marks a write tool as read-only is a problem of that server.
Connect only servers you trust.

Known limits: a learned schema takes its field names from tool results. A source that puts
the same short key in 3 different results can get it into the schema that the model reads.
Stable names that a tool uses as keys in every result (users, categories) are stored like
field names. This is
documented in the README; `"schema_cache": false` turns learning off.
