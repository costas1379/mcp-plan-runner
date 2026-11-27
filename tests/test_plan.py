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


# ---------------------------------------------------------------- sub-plans (for_each + do)

def mail(log=None, fail=()):
    async def call(tool, args):
        if log is not None:
            log.append((tool, args))
        if tool == "mail.search":
            if args["q"] in fail:
                raise ToolError("search down")
            return [{"id": f"{args['q']}-1"}, {"id": f"{args['q']}-2"}]
        if tool == "mail.get_thread":
            return {"id": args["id"], "subject": f"re {args['id']}", "tag": args.get("tag")}
        raise AssertionError(tool)
    return call


def per_customer(sub_steps, start="f", **extra):
    return {"start": "a", "input": {"tag": "T", "customers": ["ann", "bob"]}, "steps": {
        "a": {"for_each": "input.customers", "as": "c", "do": {"start": start, "steps": sub_steps},
              "parallel": 2, **extra}}}


SEARCH_THEN_READ = {
    "f": {"call": "mail.search", "args": {"q": "{{c}}"}, "next": "g"},
    "g": {"call": "mail.get_thread", "args": {"id": "{{f[0].id}}", "tag": "{{input.tag}}"}, "next": "r"},
    "r": {"return": "g.subject"}}


async def test_sub_plan_runs_steps_per_item():
    log = []
    out = await run(per_customer(SEARCH_THEN_READ), mail(log))
    assert out["ok"], out
    assert out["result"] == ["re ann-1", "re bob-1"]
    assert out["calls"] == 4
    assert ("mail.get_thread", {"id": "ann-1", "tag": "T"}) in log
    assert len(out["trace"]) == 1 and out["trace"][0]["step"] == "a"
    assert out["trace"][0]["items"] == 2 and out["trace"][0]["calls"] == 4


async def test_sub_plan_sees_outer_step_results():
    plan = {"start": "o", "steps": {
        "o": {"call": "mail.search", "args": {"q": "top"}, "next": "a"},
        "a": {"for_each": "o", "as": "m", "do": {"start": "g", "steps": {
            "g": {"call": "mail.get_thread", "args": {"id": "{{m.id}}", "tag": "{{o[0].id}}"}}}}}}}
    out = await run(plan, mail())
    assert out["ok"], out
    assert [x["tag"] for x in out["result"]] == ["top-1", "top-1"]


def test_sub_plan_id_clash_is_rejected():
    for clash in ("a", "c"):  # an outer step id, the loop variable
        steps = {clash: {"call": "mail.search", "args": {"q": "x"}}}
        errs = validate(per_customer(steps, start=clash))
        assert any("already used" in e for e in errs), (clash, errs)


def test_sub_plan_depth_limit():
    def nest(levels):
        inner = {"x0": {"call": "mail.search", "args": {"q": "x"}}}
        start = "x0"
        for n in range(1, levels):
            inner = {f"x{n}": {"for_each": "input.customers", "as": f"v{n}",
                               "do": {"start": start, "steps": inner}}}
            start = f"x{n}"
        return per_customer(inner, start=start)
    assert validate(nest(2)) == []
    assert any("nest at most" in e for e in validate(nest(3)))


def test_retry_with_do_is_rejected():
    errs = validate(per_customer(SEARCH_THEN_READ, retry=2))
    assert any("steps.a.retry" in e and "do" in e for e in errs), errs


def test_tool_not_allowed_inside_sub_plan_is_rejected():
    errs = validate(per_customer(SEARCH_THEN_READ),
                    lambda t: "blocked" if t == "mail.get_thread" else None)
    assert any("steps.a.do.steps.g" in e and "blocked" in e for e in errs), errs


async def test_max_calls_counts_sub_plan_calls():
    out = await run(per_customer(SEARCH_THEN_READ), mail(), Limits(max_calls=3))
    assert not out["ok"] and "max_calls" in out["error"]
    assert out["calls"] == 3


async def test_sub_plan_on_error_skip_gives_error_per_item():
    out = await run(per_customer(SEARCH_THEN_READ, on_error="skip"), mail(fail=("bob",)))
    assert out["ok"], out
    assert out["result"][0] == "re ann-1"
    assert "search down" in out["result"][1]["error"]
    assert out["trace"][0]["errors"] == 1
    out = await run(per_customer(SEARCH_THEN_READ), mail(fail=("bob",)))
    assert not out["ok"] and "search down" in out["error"]


def test_goto_from_sub_plan_to_outer_step_is_rejected():
    steps = {"f": {"call": "mail.search", "args": {"q": "{{c}}"}, "next": "a"}}
    errs = validate(per_customer(steps))
    assert any("steps.a.do.steps.f" in e and "'a' does not exist" in e for e in errs), errs


async def test_sub_plan_stop_cancels_other_items():
    log = []
    plan = per_customer(SEARCH_THEN_READ)
    plan["input"]["customers"] = ["ann", "bob", "cy"]
    plan["steps"]["a"]["parallel"] = 1
    out = await run(plan, mail(log, fail=("ann",)))
    await asyncio.sleep(0.05)
    assert not out["ok"] and "search down" in out["error"]
    assert log == [("mail.search", {"q": "ann"})]


async def test_sub_plan_retries_reach_the_for_each_entry():
    plan = {"start": "a", "input": [1, 2], "steps": {"a": {"for_each": "input", "as": "i", "do": {
        "start": "x", "steps": {"x": {"call": "x.y", "args": {"id": "{{i}}"}, "retry": 2}}}}}}
    out = await run(plan, flaky({2: 2}), FAST)
    assert out["ok"], out
    assert out["trace"][0]["retries"] == 2 and len(out["trace"]) == 1


async def test_sub_step_errors_are_counted_with_first_error():
    steps = {"f": {"call": "mail.search", "args": {"q": "{{c}}"}, "on_error": "skip", "next": "r"},
             "r": {"return": "f"}}
    out = await run(per_customer(steps), mail(fail=("ann", "bob")))
    assert out["ok"] and out["result"] == [None, None]
    assert out["trace"][0]["errors"] == 2 and "search down" in out["trace"][0]["first_error"]


async def test_plan_wide_item_budget_stops_nested_loops():
    plan = {"start": "a", "input": list(range(5)), "steps": {"a": {
        "for_each": "input", "as": "i", "do": {"start": "b", "steps": {"b": {
            "for_each": "input", "as": "j", "call": "x.y", "args": {"id": "{{j}}"}}}}}}}
    out = await run(plan, flaky({}), Limits(max_items=20))
    assert not out["ok"] and "plan-wide" in out["error"]
    out = await run(plan, flaky({}), Limits(max_items=30))
    assert out["ok"], out


async def test_shared_gate_caps_calls_across_nested_loops():
    now = peak = 0

    async def call(tool, args):
        nonlocal now, peak
        now += 1
        peak = max(peak, now)
        await asyncio.sleep(0.01)
        now -= 1
        return args

    plan = {"start": "a", "input": list(range(4)), "steps": {"a": {
        "for_each": "input", "as": "i", "parallel": 4, "do": {"start": "b", "steps": {"b": {
            "for_each": "input", "as": "j", "parallel": 4, "call": "x.y", "args": {"id": "{{j}}"}}}}}}}
    out = await run(plan, call, Limits(max_parallel=3))
    assert out["ok"], out
    assert peak == 3
