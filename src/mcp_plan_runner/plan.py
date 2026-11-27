"""Plan validation and execution.

A plan is a small graph of steps that a model writes in one tool call.
The runner executes it against MCP tools and returns only the final value.

This module has no MCP dependency: the caller passes `call_tool(name, args)`.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import jmespath
from jmespath.exceptions import JMESPathError

CallFn = Callable[[str, dict[str, Any]], Awaitable[Any]]

STEP_ID = re.compile(r"^[a-z_][a-z0-9_]*$")
TEMPLATE = re.compile(r"\{\{(.+?)\}\}")
KINDS = ("call", "do", "for_each", "paginate", "return")
RESERVED = {"input"}  # names a step or loop variable may not use
MAX_DEPTH = 2  # sub-plans (for_each + do) may nest this deep


class ToolError(Exception):
    """A downstream tool returned an error."""


class PlanStopped(Exception):
    """A limit was reached or a step failed with on_error=stop."""


PLAN_LIMITS = ("max_steps", "max_calls", "timeout_s")  # the limits a plan may lower


@dataclass
class Limits:
    max_steps: int = 1000
    max_calls: int = 200
    timeout_s: float = 120.0
    max_items: int = 500  # paginate pages per step; for_each items per step and per plan
    max_parallel: int = 8
    max_result_chars: int = 20_000
    retry_base_s: float = 1.0  # first wait before a retry; it doubles each time

    def capped_by(self, requested: dict[str, Any] | None) -> Limits:
        """A plan may lower these limits, never raise them. Other fields stay server-only."""
        if not requested:
            return self
        out = Limits(**self.__dict__)
        for k, v in requested.items():
            if k in PLAN_LIMITS and isinstance(v, int | float) and not isinstance(v, bool) and v > 0:
                setattr(out, k, min(getattr(out, k), v))
        return out


# ---------------------------------------------------------------- validation


def _compile(expr: Any, where: str, errors: list[str]) -> None:
    if not isinstance(expr, str):
        errors.append(f"{where}: expression must be a string")
        return
    try:
        jmespath.compile(expr)
    except JMESPathError as e:
        errors.append(f"{where}: bad JMESPath {expr!r}: {e}")


def _check_templates(value: Any, where: str, errors: list[str]) -> None:
    if isinstance(value, str):
        for m in TEMPLATE.finditer(value):
            _compile(m.group(1).strip(), where, errors)
    elif isinstance(value, dict):
        for k, v in value.items():
            _check_templates(v, f"{where}.{k}", errors)
    elif isinstance(value, list):
        for i, v in enumerate(value):
            _check_templates(v, f"{where}[{i}]", errors)


def _targets(next_: Any, where: str, errors: list[str]) -> list[str]:
    if next_ is None:
        return []
    if isinstance(next_, str):
        return [next_]
    if not isinstance(next_, list) or not next_:
        errors.append(f"{where}.next: must be a step id or a non-empty list of branches")
        return []
    out = []
    for i, b in enumerate(next_):
        w = f"{where}.next[{i}]"
        if not isinstance(b, dict):
            errors.append(f"{w}: branch must be an object")
            continue
        if "if" in b:
            _compile(b["if"], f"{w}.if", errors)
            target = b.get("goto")
        elif "else" in b:
            if i != len(next_) - 1:
                errors.append(f"{w}: 'else' must be the last branch")
            target = b["else"]
        else:
            errors.append(f"{w}: branch needs 'if'+'goto' or 'else'")
            continue
        if not isinstance(target, str):
            errors.append(f"{w}: the target must be a step id")
        else:
            out.append(target)
        if "wait_s" in b and not _is_num(b["wait_s"]):
            errors.append(f"{w}.wait_s: must be a number >= 0")
    return out


def validate(plan: Any, tool_allowed: Callable[[str], str | None] | None = None) -> list[str]:
    """Return a list of problems. An empty list means the plan can run.

    `tool_allowed(name)` returns None if a tool may be used, or a reason if not.
    """
    errors: list[str] = []
    if not isinstance(plan, dict):
        return ["plan must be an object"]
    _check_steps(plan, "plan.", "", set(), 0, tool_allowed, errors)
    return errors


def _check_steps(plan: dict[str, Any], top: str, prefix: str, outer: set[str], depth: int,
                 tool_allowed: Callable[[str], str | None] | None, errors: list[str]) -> None:
    """Check a plan or sub-plan. `outer` holds the names it can see from enclosing plans."""
    steps = plan.get("steps")
    if not isinstance(steps, dict) or not steps:
        errors.append(f"{top}steps must be a non-empty object")
        return
    start = plan.get("start")
    if not isinstance(start, str) or start not in steps:
        errors.append(f"{top}start {start!r} is not a step id")
    if not prefix and "limits" in plan and not isinstance(plan["limits"], dict):
        errors.append(f"{top}limits must be an object")

    for sid, step in steps.items():
        w = f"{prefix}steps.{sid}"
        if not STEP_ID.match(sid) or sid in RESERVED:
            errors.append(f"{w}: step id must match [a-z_][a-z0-9_]* and not be 'input'")
        if sid in outer:
            errors.append(f"{w}: step id is already used by an outer step or loop variable")
        if not isinstance(step, dict):
            errors.append(f"{w}: step must be an object")
            continue
        kind = step_kind(step)
        if kind is None:
            errors.append(f"{w}: needs exactly one of call, for_each (+call or do), paginate, return")
            continue

        if kind == "return":
            _check_templates_or_expr(step["return"], f"{w}.return", errors)
            if "next" in step:
                errors.append(f"{w}: a return step has no 'next'")
            continue

        sub = step.get("do")
        if sub is None:
            tool = step.get("paginate") if kind == "paginate" else step.get("call")
            if not isinstance(tool, str):
                errors.append(f"{w}: tool name must be a string")
            elif tool_allowed is not None and (why := tool_allowed(tool)):
                errors.append(f"{w}: tool {tool!r} {why}")
            args = step.get("args", {})
            if not isinstance(args, dict):
                errors.append(f"{w}.args: must be an object")
            _check_templates(args, f"{w}.args", errors)
        else:
            for key in ("args", "retry"):
                if key in step:
                    errors.append(f"{w}.{key}: not allowed with 'do'; put it on the sub-plan's steps")
        if step.get("on_error", "stop") not in ("stop", "skip"):
            errors.append(f"{w}.on_error: must be 'stop' or 'skip'")
        for key in ("parallel", "max_items", "max_pages"):
            if key in step and not (_is_num(step[key]) and isinstance(step[key], int) and step[key] > 0):
                errors.append(f"{w}.{key}: must be a whole number > 0")
        if "retry" in step and not (_is_num(step["retry"]) and isinstance(step["retry"], int)
                                    and step["retry"] <= 5):
            errors.append(f"{w}.retry: must be a whole number from 0 to 5")

        if kind == "for_each":
            _compile(step["for_each"], f"{w}.for_each", errors)
            var = step.get("as")
            if (not isinstance(var, str) or not STEP_ID.match(var) or var in RESERVED
                    or var in steps or var in outer):
                errors.append(f"{w}.as: needs a loop variable name; "
                              "it must not reuse a step id or outer name")
            if sub is not None:
                if depth >= MAX_DEPTH:
                    errors.append(f"{w}.do: sub-plans may nest at most {MAX_DEPTH} levels deep")
                elif not isinstance(sub, dict):
                    errors.append(f"{w}.do: must be an object with start and steps")
                else:
                    seen = outer | set(steps) | ({var} if isinstance(var, str) else set())
                    _check_steps(sub, f"{w}.do.", f"{w}.do.", seen, depth + 1, tool_allowed, errors)
        if kind == "paginate":
            for key in ("cursor_in", "cursor_out", "collect"):
                if not isinstance(step.get(key), str):
                    errors.append(f"{w}.{key}: required string")
            for key in ("cursor_out", "collect"):
                if isinstance(step.get(key), str):
                    _compile(step[key], f"{w}.{key}", errors)

        for t in _targets(step.get("next"), w, errors):
            if t not in steps:
                errors.append(f"{w}: next step {t!r} does not exist")


def _is_num(v: Any) -> bool:
    return isinstance(v, int | float) and not isinstance(v, bool) and v >= 0


def _check_templates_or_expr(value: Any, where: str, errors: list[str]) -> None:
    if isinstance(value, str) and not TEMPLATE.search(value):
        _compile(value, where, errors)
    else:
        _check_templates(value, where, errors)


def step_kind(step: dict[str, Any]) -> str | None:
    has = {k for k in KINDS if k in step}
    if has == {"return"}:
        return "return"
    if has == {"call"}:
        return "call"
    if has in ({"for_each", "call"}, {"for_each", "do"}):
        return "for_each"
    if has == {"paginate"}:
        return "paginate"
    return None


# ---------------------------------------------------------------- evaluation


def evaluate(expr: str, ctx: dict[str, Any]) -> Any:
    try:
        return jmespath.search(expr, ctx)
    except ValueError as e:  # JMESPath raises plain ValueError for some inputs, e.g. slice step 0
        raise PlanStopped(f"expression {expr!r} failed: {e}") from None


def render(value: Any, ctx: dict[str, Any]) -> Any:
    """Fill {{expr}} templates. A string that is exactly one template keeps the native type."""
    if isinstance(value, str):
        found = list(TEMPLATE.finditer(value.strip()))
        if len(found) == 1 and found[0].span() == (0, len(value.strip())):
            return evaluate(found[0].group(1).strip(), ctx)
        return TEMPLATE.sub(lambda m: _to_text(evaluate(m.group(1).strip(), ctx)), value)
    if isinstance(value, dict):
        return {k: render(v, ctx) for k, v in value.items()}
    if isinstance(value, list):
        return [render(v, ctx) for v in value]
    return value


def _to_text(v: Any) -> str:
    return v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)


def _truthy(v: Any) -> bool:
    # JMESPath truthiness: false, null, "", [], {} are false. 0 is true.
    return v not in (False, None, "", [], {})


# ---------------------------------------------------------------- execution


@dataclass
class _Run:
    call_tool: CallFn
    limits: Limits
    calls: int = 0
    steps: int = 0
    items: int = 0  # for_each items across the whole run, all levels
    trace: list[dict[str, Any]] = field(default_factory=list)
    gate: asyncio.Semaphore = field(init=False)  # calls in flight across the whole run

    def __post_init__(self) -> None:
        self.gate = asyncio.Semaphore(max(1, self.limits.max_parallel))

    async def call(self, tool: str, args: dict[str, Any]) -> Any:
        if self.calls >= self.limits.max_calls:
            raise PlanStopped(f"max_calls ({self.limits.max_calls}) reached")
        self.calls += 1
        async with self.gate:
            return await self.call_tool(tool, args)

    async def call_retry(self, step: dict[str, Any], tool: str, args: dict[str, Any],
                         entry: dict[str, Any]) -> Any:
        """Call a tool; on a ToolError, try again up to step["retry"] times with backoff."""
        retry = step.get("retry", 0)
        for attempt in range(retry + 1):
            try:
                return await self.call(tool, args)
            except ToolError:
                if attempt == retry:
                    raise
                entry["retries"] = entry.get("retries", 0) + 1
                await asyncio.sleep(self.limits.retry_base_s * 2 ** attempt)


async def run(plan: dict[str, Any], call_tool: CallFn, limits: Limits | None = None,
              tool_allowed: Callable[[str], str | None] | None = None) -> dict[str, Any]:
    """Validate and execute a plan. Never raises for plan problems: returns ok=False."""
    errors = validate(plan, tool_allowed)
    if errors:
        return {"ok": False, "error": "invalid plan", "problems": errors}

    lim = (limits or Limits()).capped_by(plan.get("limits"))
    r = _Run(call_tool, lim)
    ctx: dict[str, Any] = {"input": plan.get("input")}
    try:
        async with asyncio.timeout(lim.timeout_s):
            result = await _execute(plan["steps"], plan["start"], ctx, r, r.trace)
        out = {"ok": True, "result": result}
    except TimeoutError:
        out = {"ok": False, "error": f"timeout ({lim.timeout_s}s) reached"}
    except (PlanStopped, ToolError, JMESPathError) as e:
        out = {"ok": False, "error": str(e)}
    out["calls"] = r.calls
    out["trace"] = r.trace
    return _cap(out, lim.max_result_chars)


async def _execute(steps: dict[str, Any], sid: str | None, ctx: dict[str, Any], r: _Run,
                   trace: list[dict[str, Any]]) -> Any:
    """Run steps from `sid`. Each step's trace entry goes into `trace`."""
    last: Any = None
    while sid is not None:
        if r.steps >= r.limits.max_steps:
            raise PlanStopped(f"max_steps ({r.limits.max_steps}) reached at step {sid!r}")
        r.steps += 1
        step = steps[sid]
        kind = step_kind(step)
        t0 = time.monotonic()
        calls0 = r.calls
        entry: dict[str, Any] = {"step": sid}
        trace.append(entry)

        if kind == "return":
            v = step["return"]
            return evaluate(v, ctx) if isinstance(v, str) and not TEMPLATE.search(v) else render(v, ctx)

        try:
            if kind == "call":
                last = await _call_step(step, ctx, r, entry)
            elif kind == "for_each":
                last = await _for_each(sid, step, ctx, r, entry)
            else:
                last = await _paginate(sid, step, ctx, r, entry)
        except ToolError as e:
            if step.get("on_error", "stop") == "stop":
                raise ToolError(f"step {sid!r}: {e}") from None
            entry["error"] = str(e)
            last = None
        ctx[sid] = last
        entry["calls"] = r.calls - calls0
        entry["ms"] = int((time.monotonic() - t0) * 1000)

        sid, wait = _next(step.get("next"), ctx)
        if wait:
            await asyncio.sleep(wait)
    return last


async def _call_step(step: dict[str, Any], ctx: dict[str, Any], r: _Run,
                     entry: dict[str, Any]) -> Any:
    return await r.call_retry(step, step["call"], render(step.get("args", {}), ctx), entry)


async def _for_each(sid: str, step: dict[str, Any], ctx: dict[str, Any], r: _Run,
                    entry: dict[str, Any]) -> list[Any]:
    items = evaluate(step["for_each"], ctx)
    if not isinstance(items, list):
        # null usually means a wrong path; fail loudly instead of looping over nothing
        raise PlanStopped(f"step {sid!r}: for_each {step['for_each']!r} must give a list, "
                          f"got {type(items).__name__ if items is not None else 'null'}")
    entry["items"] = len(items)
    cap = min(step.get("max_items", r.limits.max_items), r.limits.max_items)
    if len(items) > cap:
        raise PlanStopped(f"step {sid!r}: {len(items)} items is more than max_items ({cap})")
    if r.items + len(items) > r.limits.max_items:
        raise PlanStopped(f"step {sid!r}: {len(items)} more items would pass the plan-wide limit of "
                          f"{r.limits.max_items} for_each items ({r.items} used so far)")
    r.items += len(items)
    sem = asyncio.Semaphore(max(1, min(step.get("parallel", 1), r.limits.max_parallel)))
    skip = step.get("on_error", "stop") == "skip"
    var = step["as"]
    sub = step.get("do")

    failed = False

    async def one(item: Any) -> Any:
        nonlocal failed
        async with sem:
            if failed:  # an item failed while this one waited for a slot
                raise asyncio.CancelledError
            local = {**ctx, var: item}
            try:
                if sub is None:
                    return await r.call_retry(step, step["call"], render(step.get("args", {}), local), entry)
                sub_trace: list[dict[str, Any]] = []  # kept out of the plan trace; only totals count
                try:
                    return await _execute(sub["steps"], sub["start"], local, r, sub_trace)
                finally:
                    _roll_up(sub_trace, entry)
            except ToolError as e:
                if skip:
                    _note_errors(entry, 1, str(e))
                    return {"error": str(e)}
                failed = True
                raise
            except BaseException:
                failed = True
                raise

    # A TaskGroup cancels the other items when one fails, so "stop" really stops.
    try:
        async with asyncio.TaskGroup() as tg:
            tasks = [tg.create_task(one(i)) for i in items]
    except BaseExceptionGroup as eg:
        raise eg.exceptions[0] from None
    return [t.result() for t in tasks]


def _note_errors(entry: dict[str, Any], n: int, msg: str | None) -> None:
    entry["errors"] = entry.get("errors", 0) + n
    if msg and "first_error" not in entry:
        entry["first_error"] = msg[:200]


def _roll_up(sub_trace: list[dict[str, Any]], entry: dict[str, Any]) -> None:
    """Add the retries and skipped errors of one sub-plan run to its for_each entry."""
    for e in sub_trace:
        if e.get("retries"):
            entry["retries"] = entry.get("retries", 0) + e["retries"]
        if "error" in e:  # a skipped step
            _note_errors(entry, 1, e["error"])
        if e.get("errors"):  # a nested for_each
            _note_errors(entry, e["errors"], e.get("first_error"))


async def _paginate(sid: str, step: dict[str, Any], ctx: dict[str, Any], r: _Run,
                    entry: dict[str, Any]) -> list[Any]:
    cap = min(step.get("max_pages", 20), r.limits.max_items)
    args = render(step.get("args", {}), ctx)
    out: list[Any] = []
    pages = 0
    cursor = None
    while pages < cap:
        page = await r.call_retry(step, step["paginate"], args, entry)
        pages += 1
        got = evaluate(step["collect"], page)
        if isinstance(got, list):
            out.extend(got)
        elif got is not None:
            out.append(got)
        cursor = evaluate(step["cursor_out"], page)
        if not cursor:
            break
        args = {**args, step["cursor_in"]: cursor}
    entry["pages"] = pages
    if cursor:
        entry["truncated"] = f"stopped at max_pages ({cap}); more pages exist"
    return out


def _next(next_: Any, ctx: dict[str, Any]) -> tuple[str | None, float]:
    if next_ is None or isinstance(next_, str):
        return next_, 0
    for b in next_:
        if "if" in b:
            if _truthy(evaluate(b["if"], ctx)):
                return b["goto"], float(b.get("wait_s", 0))
        else:
            return b["else"], float(b.get("wait_s", 0))
    return None, 0  # no branch matched: the plan ends with the last value


def _cap(out: dict[str, Any], max_chars: int) -> dict[str, Any]:
    try:
        text = json.dumps(out.get("result"), ensure_ascii=False, default=str)
    except (ValueError, TypeError, RecursionError) as e:  # e.g. an int with more than 4300 digits
        out.update(ok=False, result=None, error=f"result cannot be encoded as JSON: {type(e).__name__}")
        return out
    if len(text) > max_chars:
        out["result"] = text[:max_chars]
        out["truncated"] = f"result was {len(text)} chars, cut to {max_chars}; filter more in 'return'"
    return out
