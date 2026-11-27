"""Property-based tests for the plan engine (Hypothesis, fake call function, no MCP)."""

import asyncio

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from mcp_plan_runner.plan import Limits, ToolError, run, validate

LIMITS = Limits(max_steps=30, max_calls=10, timeout_s=0.3, max_items=20, retry_base_s=0)
# derandomize: the same examples on every run, so a CI failure can be reproduced locally.
SETTINGS = settings(max_examples=150, deadline=None, database=None, derandomize=True,
                    suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much])
TOOLS = ["r.read", "r.list", "w.write", "w.delete"]
ERR = "__raise_tool_error__"

json_values = st.recursive(
    st.none() | st.booleans() | st.integers(-5, 5) | st.floats(allow_nan=False, allow_infinity=False)
    | st.text(max_size=6),
    lambda kids: st.lists(kids, max_size=4) | st.dictionaries(st.text(max_size=6), kids, max_size=4),
    max_leaves=12,
)

small = st.integers(-3, 3)
slices = st.builds(lambda a, b, c: f"input.xs[{a}:{b}:{c}]", small, small, small)
exprs = st.sampled_from([
    "input", "input.xs", "input.xs[0]", "length(input.xs)", "input.xs[?@ > `1`]",
    "a", "a.items", "b", "`[]`", "`1`", "'s'", "sort(input.xs)", "max(input.xs)",
    "input.n > `2`", "a.state == 'done'", "keys(input)", "@",
]) | slices


def allowed(name):
    return "writes are not allowed" if name.startswith("w.") else None


# ---------------------------------------------------------------- valid plans


@st.composite
def valid_plans(draw):
    tool = st.sampled_from(TOOLS)
    e = draw(exprs)
    kind = draw(st.integers(0, 4))
    if kind == 0:  # call, branch, return
        steps = {
            "a": {"call": draw(tool), "args": {"q": "{{" + draw(exprs) + "}}"}, "next": [
                {"if": draw(exprs), "goto": "end"}, {"else": "b"}]},
            "b": {"call": draw(tool), "on_error": "skip", "retry": draw(st.integers(0, 2)),
                  "next": "end"},
            "end": {"return": e},
        }
    elif kind == 1:  # for_each + call
        steps = {
            "a": {"for_each": draw(st.sampled_from(["input.xs", "`[1, 2]`"]) | slices), "as": "x",
                  "call": draw(tool), "args": {"v": "{{x}}", "t": "id {{x}}"},
                  "on_error": draw(st.sampled_from(["stop", "skip"])),
                  "parallel": draw(st.integers(1, 3)), "next": "end"},
            "end": {"return": e},
        }
    elif kind == 2:  # paginate
        steps = {
            "p": {"paginate": draw(tool), "cursor_in": "cursor", "cursor_out": draw(exprs),
                  "collect": draw(exprs), "max_pages": draw(st.integers(1, 5)), "next": "end"},
            "end": {"return": e},
        }
    elif kind == 3:  # for_each + do sub-plan, nested
        inner = {"start": "c", "steps": {
            "c": {"call": draw(tool), "args": {"v": "{{x}}"}, "next": "d"},
            "d": {"for_each": "`[1]`", "as": "y", "do": {"start": "e", "steps": {
                "e": {"call": draw(tool), "args": {"y": "{{y}}"}}}}},
        }}
        steps = {
            "a": {"for_each": "input.xs", "as": "x", "do": inner,
                  "on_error": draw(st.sampled_from(["stop", "skip"])), "next": "end"},
            "end": {"return": e},
        }
    else:  # loops back on itself
        steps = {
            "s": {"call": draw(tool), "next": [{"if": draw(exprs), "goto": "s"}, {"else": "s"}]},
        }
    plan = {"start": next(iter(steps)), "steps": steps,
            "input": {"xs": draw(st.lists(st.integers(-3, 3), max_size=4)), "n": draw(small)}}
    if draw(st.booleans()):
        plan["limits"] = {"max_steps": draw(st.integers(1, 50)), "max_calls": draw(st.integers(1, 20))}
    return plan


# ---------------------------------------------------------------- mutations


def _containers(value, out):
    """Every dict and list inside `value` (including itself)."""
    if isinstance(value, dict):
        out.append(value)
        for v in value.values():
            _containers(v, out)
    elif isinstance(value, list):
        out.append(value)
        for v in value:
            _containers(v, out)
    return out


@st.composite
def mutated_plans(draw):
    plan = draw(valid_plans())
    for _ in range(draw(st.integers(1, 3))):
        conts = _containers(plan, [])
        c = draw(st.sampled_from(conts) | st.just(plan))  # top level more often
        op = draw(st.sampled_from(["delete", "replace", "rename", "add", "next"]))
        if isinstance(c, list):
            if not c:
                c.append(draw(json_values))
                continue
            i = draw(st.integers(0, len(c) - 1))
            if op == "delete":
                del c[i]
            else:
                c[i] = draw(json_values)
            continue
        keys = list(c)
        if op == "add" or not keys:
            k = draw(st.sampled_from(["limits", "input", "wait_s", "next", "do", "retry", "parallel",
                                      "max_items", "start", "steps", "call", "else", "x_unknown"])
                     | st.text(max_size=4))
            c[k] = draw(json_values)
        elif op == "delete":
            del c[draw(st.sampled_from(keys))]
        elif op == "replace":
            c[draw(st.sampled_from(keys))] = draw(json_values)
        elif op == "rename":
            old = draw(st.sampled_from(keys))
            c[draw(st.sampled_from(["a", "b", "end", "input", "x", "Bad-id"]) | st.text(max_size=4))] = c.pop(old)
        else:  # change a next target
            ids = [k for s in _containers(plan, []) if isinstance(s, dict) and "steps" in s
                   and isinstance(s["steps"], dict) for k in s["steps"]]
            c["next"] = draw(st.sampled_from(ids + ["nowhere"]) | json_values)
    return plan


# ---------------------------------------------------------------- fake tool


class Fake:
    """A fake call_tool. Outcomes are drawn by Hypothesis, so failures shrink and replay."""

    def __init__(self, outcomes):
        self.outcomes = outcomes
        self.names = []

    async def __call__(self, name, args):
        self.names.append(name)
        out = self.outcomes[(len(self.names) - 1) % len(self.outcomes)]
        if out == ERR:
            raise ToolError("fake failure")
        return out


outcomes = st.lists(json_values | st.just(ERR), min_size=1, max_size=6)


def run_sync(plan, fake, tool_allowed=None):
    return asyncio.run(run(plan, fake, LIMITS, tool_allowed))


# ---------------------------------------------------------------- 1. validate never raises


@SETTINGS
@given(json_values)
def test_validate_any_json_returns_list_of_str(plan):
    errors = validate(plan)
    assert isinstance(errors, list) and all(isinstance(e, str) for e in errors)


@SETTINGS
@given(mutated_plans())
def test_validate_mutated_plan_returns_list_of_str(plan):
    for ta in (None, allowed):
        errors = validate(plan, ta)
        assert isinstance(errors, list) and all(isinstance(e, str) for e in errors)


@SETTINGS
@given(valid_plans())
def test_generated_valid_plans_are_valid(plan):
    assert validate(plan) == []  # guard: the generator really makes valid plans


# ---------------------------------------------------------------- 2. run never raises


@SETTINGS
@given(json_values, outcomes)
def test_run_any_json_never_raises(plan, outs):
    out = run_sync(plan, Fake(outs))
    assert isinstance(out, dict) and out["ok"] is False


@SETTINGS
@given(st.one_of(mutated_plans(), valid_plans()), outcomes)
def test_run_never_raises_and_respects_max_calls(plan, outs):
    fake = Fake(outs)
    valid = validate(plan) == []
    out = run_sync(plan, fake)
    assert isinstance(out, dict) and "ok" in out
    if valid:
        assert "calls" in out and out["calls"] <= LIMITS.max_calls
    assert len(fake.names) <= LIMITS.max_calls


# ---------------------------------------------------------------- 3. limits hold


@SETTINGS
@given(valid_plans(), outcomes)
def test_valid_plan_calls_stay_within_max_calls(plan, outs):
    fake = Fake(outs)
    out = run_sync(plan, fake)
    assert len(fake.names) <= LIMITS.max_calls
    assert out["calls"] == len(fake.names)


@settings(max_examples=40, deadline=None, database=None, derandomize=True)
@given(st.sampled_from(TOOLS), outcomes, st.sampled_from(["s", [{"if": "`true`", "goto": "s"}]]))
def test_endless_call_loop_stops(tool, outs, nxt):
    plan = {"start": "s", "steps": {"s": {"call": tool, "on_error": "skip", "next": nxt}}}
    out = run_sync(plan, Fake([o for o in outs]))
    assert out["ok"] is False
    assert "max_steps" in out["error"] or "max_calls" in out["error"]


def test_endless_loop_without_calls_stops_at_max_steps():
    plan = {"start": "s", "steps": {"s": {"for_each": "`[]`", "as": "x", "call": "r.read",
                                          "next": "s"}}}
    out = run_sync(plan, Fake([1]))
    assert out["ok"] is False and "max_steps" in out["error"]


# ---------------------------------------------------------------- 4. tool_allowed holds


@SETTINGS
@given(st.one_of(mutated_plans(), valid_plans()), outcomes)
def test_rejected_tools_are_never_called(plan, outs):
    fake = Fake(outs)
    out = run_sync(plan, fake, allowed)
    assert isinstance(out, dict)
    assert not any(n.startswith("w.") for n in fake.names), (fake.names, plan)


# Crashes the properties found once. Pinned so they never come back.
CRASHES = [
    {"start": [], "steps": {"a": {"return": "input"}}},                       # unhashable start
    {"start": "a", "input": {"xs": [1]}, "steps": {"a": {"return": "input.xs[0:0:0]"}}},  # slice step 0
    {"start": "a", "limits": 1, "steps": {"a": {"return": "input"}}},         # limits not an object
    {"start": "a", "input": 10**5000, "steps": {"a": {"return": "input"}}},   # result too big to encode
]


def test_pinned_crash_inputs_give_ok_false():
    async def never(tool, args):
        raise AssertionError("no tool calls expected")
    for plan in CRASHES:
        out = asyncio.run(run(plan, never, LIMITS))
        assert out["ok"] is False, plan["steps"]
