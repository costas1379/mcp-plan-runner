"""Engine tests with a fake call function (no MCP)."""

import asyncio
import json
import re

from mcp_plan_runner.plan import Limits, ToolError, render, run, validate
from mcp_plan_runner.server import RUN_PLAN_DOC

ORDERS = {"items": [{"id": 1, "total": 50}, {"id": 2, "total": 150}, {"id": 3, "total": 300}]}


def fake(log=None, fail_ids=(), delay=0.0):
    async def call(tool, args):
        if log is not None:
            log.append((tool, args))
        if delay:
            await asyncio.sleep(delay)
        if tool == "shop.orders":
            return ORDERS
        if tool == "shop.order":
            if args["id"] in fail_ids:
                raise ToolError("not found")
            return {"id": args["id"], "lines": args["id"] * 2}
        if tool == "shop.status":
            n = len([x for x in log if x[0] == "shop.status"])
            return {"state": "done" if n >= 3 else "running"}
        if tool == "shop.pages":
            p = args.get("cursor") or 0
            return {"rows": [p * 10, p * 10 + 1], "next": p + 1 if p < 2 else None}
        raise AssertionError(tool)
    return call


async def test_branch_for_each_and_return():
    plan = {"start": "a", "steps": {
        "a": {"call": "shop.orders", "next": [
            {"if": "length(a.items) == `0`", "goto": "empty"}, {"else": "b"}]},
        "b": {"for_each": "a.items[?total > `100`]", "as": "o", "call": "shop.order",
              "args": {"id": "{{o.id}}"}, "parallel": 2, "next": "c"},
        "c": {"return": "b[].lines"},
        "empty": {"return": "'none'"}}}
    log = []
    out = await run(plan, fake(log))
    assert out["ok"], out
    assert out["result"] == [4, 6]
    assert out["calls"] == 3
    assert log[1] == ("shop.order", {"id": 2})  # whole-string template keeps the int type


async def test_paginate_collects_all_pages():
    plan = {"start": "p", "steps": {"p": {"paginate": "shop.pages", "cursor_in": "cursor",
                                          "cursor_out": "next", "collect": "rows"}}}
    out = await run(plan, fake([]))
    assert out["result"] == [0, 1, 10, 11, 20, 21]
    assert out["calls"] == 3


async def test_backward_goto_polls_until_done():
    plan = {"start": "s", "steps": {
        "s": {"call": "shop.status", "next": [
            {"if": "s.state == 'done'", "goto": "end"}, {"else": "s"}]},
        "end": {"return": "s.state"}}}
    out = await run(plan, fake([]))
    assert out == {"ok": True, "result": "done", "calls": 3, "trace": out["trace"]}


async def test_endless_loop_is_stopped_by_max_steps():
    plan = {"start": "s", "steps": {"s": {"call": "shop.orders", "next": "s"}}}
    out = await run(plan, fake(), Limits(max_steps=5))
    assert not out["ok"] and "max_steps" in out["error"]


async def test_max_calls_counts_loop_items():
    plan = {"start": "a", "steps": {
        "a": {"call": "shop.orders", "next": "b"},
        "b": {"for_each": "a.items", "as": "o", "call": "shop.order", "args": {"id": "{{o.id}}"}}}}
    out = await run(plan, fake(), Limits(max_calls=3))
    assert not out["ok"] and "max_calls" in out["error"]


async def test_plan_can_lower_but_not_raise_limits():
    plan = {"start": "s", "limits": {"max_steps": 1000}, "steps": {"s": {"call": "shop.orders", "next": "s"}}}
    out = await run(plan, fake(), Limits(max_steps=4))
    assert "max_steps (4)" in out["error"]


async def test_on_error_skip_and_stop():
    base = {"start": "a", "steps": {
        "a": {"call": "shop.orders", "next": "b"},
        "b": {"for_each": "a.items", "as": "o", "call": "shop.order", "args": {"id": "{{o.id}}"}}}}
    out = await run(base, fake(fail_ids=[2]))
    assert not out["ok"] and "not found" in out["error"]
    base["steps"]["b"]["on_error"] = "skip"
    out = await run(base, fake(fail_ids=[2]))
    assert out["ok"] and out["result"][1] == {"error": "not found"}


async def test_timeout():
    plan = {"start": "a", "steps": {"a": {"call": "shop.orders"}}}
    out = await run(plan, fake(delay=1), Limits(timeout_s=0.05))
    assert not out["ok"] and "timeout" in out["error"]


async def test_large_result_is_cut():
    plan = {"start": "a", "steps": {"a": {"call": "shop.orders"}}}
    out = await run(plan, fake(), Limits(max_result_chars=20))
    assert "truncated" in out and len(out["result"]) == 20


def test_validation_reports_all_problems():
    plan = {"start": "x", "steps": {
        "Bad-Id": {"call": "a.b"},
        "a": {"call": "a.b", "for_each": "[", "next": "missing"},
        "b": {"for_each": "a", "call": "a.b"},
        "c": {"call": "secret.send"}}}
    errs = validate(plan, lambda t: "blocked" if t == "secret.send" else None)
    text = "\n".join(errs)
    for needle in ["plan.start", "Bad-Id", "bad JMESPath", "missing", "steps.b.as", "secret.send"]:
        assert needle in text, (needle, text)


async def test_invalid_plan_is_not_run():
    log = []
    out = await run({"start": "a", "steps": {"a": {"call": "x.y", "next": "nope"}}}, fake(log))
    assert out["ok"] is False and out["problems"] and log == []


def test_render_mixed_template_makes_text():
    assert render("order {{o.id}} of {{n}}", {"o": {"id": 7}, "n": 9}) == "order 7 of 9"
    assert render({"ids": ["{{o.id}}"]}, {"o": {"id": 7}}) == {"ids": [7]}


def test_example_in_tool_description_is_valid():
    m = re.search(r"Example:\n(\{.*\})\s*$", RUN_PLAN_DOC, re.S)
    assert m, "no example in the run_plan description"
    assert validate(json.loads(m.group(1))) == []


def test_render_two_templates_in_one_string():
    assert render("{{o.first}} {{o.last}}", {"o": {"first": "A", "last": "B"}}) == "A B"


async def test_for_each_on_null_is_an_error_not_an_empty_list():
    plan = {"start": "a", "steps": {
        "a": {"call": "shop.orders", "next": "b"},
        "b": {"for_each": "a.itemz", "as": "o", "call": "shop.order", "args": {"id": "{{o.id}}"}}}}
    out = await run(plan, fake())
    assert not out["ok"] and "a.itemz" in out["error"]


async def test_paginate_reports_truncation():
    plan = {"start": "p", "steps": {"p": {"paginate": "shop.pages", "cursor_in": "cursor",
                                          "cursor_out": "next", "collect": "rows", "max_pages": 2}}}
    out = await run(plan, fake([]))
    assert out["result"] == [0, 1, 10, 11]
    assert out["trace"][0]["pages"] == 2 and "max_pages" in out["trace"][0]["truncated"]


async def test_stop_cancels_remaining_items():
    log = []
    plan = {"start": "a", "steps": {
        "a": {"call": "shop.orders", "next": "b"},
        "b": {"for_each": "a.items", "as": "o", "call": "shop.order", "args": {"id": "{{o.id}}"}, "parallel": 1}}}
    out = await run(plan, fake(log, fail_ids=[1]))
    await asyncio.sleep(0.05)
    assert not out["ok"]
    assert [a["id"] for t, a in log if t == "shop.order"] == [1]


async def test_wrong_types_are_rejected_not_raised():
    plan = {"start": "a", "steps": {
        "a": {"call": "shop.orders", "next": [{"if": "a", "goto": 5, "wait_s": "x"}, {"else": "b"}]},
        "b": {"for_each": "a.items", "as": "o", "call": "shop.order", "parallel": "4"}}}
    out = await run(plan, fake())
    text = "\n".join(out["problems"])
    assert "target must be a step id" in text and "wait_s" in text and "parallel" in text


FAST = Limits(retry_base_s=0)


def flaky(fails, log=None, error=ToolError):
    """A tool that fails `fails` times for each id, then succeeds."""
    seen = {}

    async def call(tool, args):
        if log is not None:
            log.append((tool, args))
        key = args.get("id")
        seen[key] = seen.get(key, 0) + 1
        if seen[key] <= fails.get(key, 0):
            raise error("busy")
        return {"id": key}
    return call


async def test_retry_succeeds_after_two_failures():
    plan = {"start": "a", "steps": {"a": {"call": "x.y", "args": {"id": 1}, "retry": 2}}}
    out = await run(plan, flaky({1: 2}), FAST)
    assert out["ok"], out
    assert out["calls"] == 3 and out["trace"][0]["retries"] == 2


async def test_too_few_retries_fail_with_stop():
    plan = {"start": "a", "steps": {"a": {"call": "x.y", "args": {"id": 1}, "retry": 1}}}
    out = await run(plan, flaky({1: 2}), FAST)
    assert not out["ok"] and "busy" in out["error"]
    assert out["calls"] == 2


async def test_retries_count_toward_max_calls():
    plan = {"start": "a", "steps": {"a": {"call": "x.y", "args": {"id": 1}, "retry": 5}}}
    out = await run(plan, flaky({1: 5}), Limits(retry_base_s=0, max_calls=3))
    assert not out["ok"] and "max_calls" in out["error"]
    assert out["calls"] == 3


async def test_for_each_retries_only_the_failing_item():
    log = []
    plan = {"start": "a", "steps": {"a": {"for_each": "input", "as": "i", "call": "x.y",
                                          "args": {"id": "{{i}}"}, "retry": 2}},
            "input": [1, 2, 3]}
    out = await run(plan, flaky({2: 1}, log), FAST)
    assert out["ok"], out
    assert [a["id"] for _, a in log].count(2) == 2
    assert [a["id"] for _, a in log].count(1) == 1 and [a["id"] for _, a in log].count(3) == 1
    assert out["trace"][0]["retries"] == 1


async def test_plan_stopped_is_not_retried():
    from mcp_plan_runner.plan import PlanStopped
    log = []
    plan = {"start": "a", "steps": {"a": {"call": "x.y", "args": {"id": 1}, "retry": 3}}}
    out = await run(plan, flaky({1: 1}, log, error=PlanStopped), FAST)
    assert not out["ok"] and len(log) == 1
    assert "retries" not in out["trace"][0]


def test_retry_must_be_a_small_whole_number():
    for bad in (9, "2", -1, 1.5, True):
        plan = {"start": "a", "steps": {"a": {"call": "x.y", "retry": bad}}}
        assert any("retry" in e for e in validate(plan)), bad
    assert validate({"start": "a", "steps": {"a": {"call": "x.y", "retry": 0}}}) == []


async def test_paginate_retries_a_failed_page():
    state = {"fails": 1}
    base = fake([])

    async def flaky(tool, args):
        if tool == "shop.pages" and args.get("cursor") == 1 and state["fails"]:
            state["fails"] -= 1
            raise ToolError("busy")
        return await base(tool, args)

    plan = {"start": "p", "steps": {"p": {"paginate": "shop.pages", "cursor_in": "cursor",
                                          "cursor_out": "next", "collect": "rows", "retry": 1}}}
    out = await run(plan, flaky, Limits(retry_base_s=0))
    assert out["ok"] and out["result"] == [0, 1, 10, 11, 20, 21]
    assert out["trace"][0]["retries"] == 1


def test_plan_cannot_change_server_only_limits():
    lim = Limits().capped_by({"retry_base_s": 1e-9, "max_parallel": 1, "max_steps": 5, "max_calls": True})
    assert lim.retry_base_s == Limits().retry_base_s and lim.max_parallel == Limits().max_parallel
    assert lim.max_steps == 5 and lim.max_calls == Limits().max_calls
