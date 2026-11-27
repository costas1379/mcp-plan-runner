"""End-to-end: a fake MCP server behind the proxy, both in-process."""

from mcp import Client
from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations

from mcp_plan_runner.server import build_server

RO = ToolAnnotations(read_only_hint=True)
SENT: list[str] = []


def fake_mail() -> MCPServer:
    s = MCPServer("mail")

    @s.tool(annotations=RO)
    def search(q: str, page_token: str = "") -> dict:
        """Search messages. Returns one page and a next_page_token."""
        page = int(page_token or 0)
        msgs = [{"thread_id": f"t{page}{i}"} for i in range(2)]
        return {"messages": msgs, "next_page_token": str(page + 1) if page < 1 else None}

    @s.tool(annotations=RO)
    def get_thread(id: str) -> dict:
        """Read one thread."""
        if id == "t11":
            raise ValueError("gone")
        return {"id": id, "subject": f"subject {id}"}

    @s.tool()
    def send(to: str) -> str:
        """Send a message."""
        SENT.append(to)
        return "sent"

    return s


def proxy(allow=()):
    return build_server({"mail": fake_mail()}, list(allow))


async def test_list_tools_shows_plan_ok():
    async with Client(proxy()) as c:
        r = await c.call_tool("list_tools", {})
        rows = {row["name"]: row for row in r.structured_content["result"]}
        assert rows["mail.search"]["plan_ok"] is True
        assert rows["mail.send"]["plan_ok"] is False
        r = await c.call_tool("list_tools", {"query": "thread"})
        [row] = r.structured_content["result"]
        assert row["input_schema"]["properties"]["id"]


async def test_run_plan_end_to_end():
    plan = {"start": "find", "steps": {
        "find": {"paginate": "mail.search", "args": {"q": "x"}, "cursor_in": "page_token",
                 "cursor_out": "next_page_token", "collect": "messages", "next": "read"},
        "read": {"for_each": "find", "as": "m", "call": "mail.get_thread",
                 "args": {"id": "{{m.thread_id}}"}, "parallel": 3, "on_error": "skip", "next": "out"},
        "out": {"return": "read[?subject].subject"}}}
    async with Client(proxy()) as c:
        r = await c.call_tool("run_plan", {"plan": plan})
        out = r.structured_content
        assert out["ok"], out
        assert out["result"] == ["subject t00", "subject t01", "subject t10"]
        assert out["calls"] == 6


async def test_write_tool_is_blocked_unless_allowed():
    SENT.clear()
    plan = {"start": "s", "steps": {"s": {"call": "mail.send", "args": {"to": "a@b.c"}}}}
    async with Client(proxy()) as c:
        out = (await c.call_tool("run_plan", {"plan": plan})).structured_content
        assert out["ok"] is False and "allow_in_plans" in str(out["problems"])
        r = await c.call_tool("call", {"tool": "mail.send", "args": {"to": "a@b.c"}})
        assert r.is_error
    assert SENT == []
    async with Client(proxy(allow=["mail.send"])) as c:
        out = (await c.call_tool("run_plan", {"plan": plan})).structured_content
        assert out["ok"] and SENT == ["a@b.c"]


async def test_call_returns_data():
    async with Client(proxy()) as c:
        r = await c.call_tool("call", {"tool": "mail.get_thread", "args": {"id": "t1"}})
        assert not r.is_error
        assert "subject t1" in r.content[0].text


async def test_max_parallel_per_server():
    import asyncio
    state = {"now": 0, "peak": 0}
    s = MCPServer("slow")

    @s.tool(annotations=RO)
    async def work(n: int) -> int:
        state["now"] += 1
        state["peak"] = max(state["peak"], state["now"])
        await asyncio.sleep(0.02)
        state["now"] -= 1
        return n

    plan = {"start": "a", "input": [1, 2, 3, 4, 5, 6], "steps": {
        "a": {"for_each": "input", "as": "n", "call": "slow.work", "args": {"n": "{{n}}"}, "parallel": 6}}}
    async with Client(build_server({"slow": s}, [], max_parallel={"slow": 2})) as c:
        out = (await c.call_tool("run_plan", {"plan": plan})).structured_content
    assert out["ok"] and out["result"] == [{"result": n} for n in range(1, 7)]
    assert state["peak"] == 2
