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
        assert r.is_error and "allow_in_plans" in r.content[0].text  # the reason reaches the model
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


async def test_stdio_server_stderr_goes_to_log_file(tmp_path):
    import json
    import sys
    from contextlib import AsyncExitStack
    from pathlib import Path

    from mcp_plan_runner.hub import Hub, load_config

    log = tmp_path / "logs" / "echo.log"
    log.parent.mkdir()
    log.write_text("old line\n")
    log.chmod(0o644)  # an existing, too-open log file must be tightened
    script = Path(__file__).with_name("stderr_server.py")
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"servers": {"echo": {
        "command": sys.executable, "args": [str(script)], "log": str(log)}}}))
    targets, _, _, logs, _ = load_config(str(cfg))
    hub = Hub()
    async with AsyncExitStack() as stack:
        await hub.connect(stack, "echo", targets["echo"], log_path=logs["echo"])
        assert "echo.echo" in hub.tools
        assert await hub.call("echo.echo", {"text": "hi"}) == {"result": "hi"}
    assert "stderr-server started" in log.read_text()
    assert log.stat().st_mode & 0o777 == 0o600


def test_log_must_be_a_string(tmp_path):
    import json

    import pytest

    from mcp_plan_runner.hub import load_config

    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"servers": {"echo": {"command": "x", "log": 5}}}))
    with pytest.raises(ValueError, match="log"):
        load_config(str(cfg))


async def test_call_error_text_reaches_the_model(monkeypatch):
    async with Client(proxy()) as c:
        r = await c.call_tool("call", {"tool": "mail.get_thread", "args": {"id": "t11"}})
        # the fake server's own SDK hides "gone"; the runner passes on what the server said
        assert r.is_error and "Error executing tool get_thread" in r.content[0].text

    from mcp_plan_runner import hub

    async def broken(self, full_name, args):
        raise ConnectionError("server closed the pipe")
    monkeypatch.setattr(hub.Hub, "call", broken)
    async with Client(proxy()) as c:
        r = await c.call_tool("call", {"tool": "mail.get_thread", "args": {"id": "t1"}})
        assert r.is_error and "ConnectionError: server closed the pipe" in r.content[0].text


async def test_list_tools_with_many_tools():
    s = MCPServer("big")
    for i in range(70):
        s.add_tool(lambda: "x", name=f"tool_{i}", description=f"Does job {i}.", annotations=RO)
    s.add_tool(lambda: "x", name="export_invoice_pdf", description="Export one invoice as a PDF file.")
    async with Client(build_server({"big": s, "mail": fake_mail()}, [])) as c:
        rows = (await c.call_tool("list_tools", {})).structured_content["result"]
        assert {r["server"] for r in rows} == {"big", "mail"}  # names only, grouped by server
        assert "export_invoice_pdf" in next(r["tools"] for r in rows if r["server"] == "big")
        # no tool has every word: the best partial match comes first, with its schema
        rows = (await c.call_tool("list_tools", {"query": "invoice pdf download"})).structured_content["result"]
        assert rows[0]["name"] == "big.export_invoice_pdf" and "input_schema" in rows[0]
        assert rows[0]["matched"] == "2 of 3 words"
        rows = (await c.call_tool("list_tools", {"query": "job"})).structured_content["result"]
        assert len(rows) == 16 and "matched" not in rows[0]  # 15 tools, then a note
        assert rows[-1] == {"note": "55 more tools match; use more words to narrow the search"}
        rows = (await c.call_tool("list_tools", {"server": "mail"})).structured_content["result"]
        assert len(rows) == 3 and "description" in rows[0]  # one server: under the cap, full list


async def test_call_has_the_run_plan_time_and_size_limits():
    import asyncio

    from mcp_plan_runner.plan import Limits

    s = MCPServer("big")

    @s.tool(annotations=RO)
    def huge() -> dict:
        """A big result."""
        return {"text": "x" * 5000}

    @s.tool(annotations=RO)
    async def slow() -> dict:
        """Never answers in time."""
        await asyncio.sleep(5)
        return {}

    lim = Limits(timeout_s=0.2, max_result_chars=1000)
    async with Client(build_server({"big": s}, [], limits=lim)) as c:
        r = await c.call_tool("call", {"tool": "big.huge"})
        assert not r.is_error and "cut to 1000" in r.content[0].text
        r = await c.call_tool("call", {"tool": "big.slow"})
        assert r.is_error and "no result after 0.2 s" in r.content[0].text
