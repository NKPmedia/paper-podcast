"""AgentSDKRunner offers custom tools to Claude over an in-process MCP server."""
import claude_agent_sdk
import pytest
from claude_agent_sdk import AssistantMessage, ResultMessage, ToolUseBlock

from app.claude import AgentSDKRunner, ClaudeCall, ToolError, ToolSpec, build_sdk_tools


def result_message(**kw):
    values = dict(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1,
                  session_id="s", total_cost_usd=0.0, usage={}, result="ok", structured_output=None)
    values.update(kw)
    return ResultMessage(**values)


def specs():
    async def ok(args):
        return f"hello {args['who']}"

    def boom(args):
        raise ToolError("nope, try again")

    def bug(args):
        raise KeyError("x")

    schema = {"type": "object", "properties": {"who": {"type": "string"}}}
    return [ToolSpec("greet", "Greets", schema, ok), ToolSpec("boom", "Fails", schema, boom),
            ToolSpec("bug", "Crashes", schema, bug)]


async def test_runner_passes_mcp_server_and_allows_tool_names(monkeypatch, tmp_path):
    seen = {}

    async def fake_query(*, prompt, options):
        seen["options"] = options
        yield AssistantMessage(content=[ToolUseBlock(id="1", name="mcp__podcast__greet", input={"who": "x"}),
                                        ToolUseBlock(id="2", name="mcp__podcast__greet", input={}),
                                        ToolUseBlock(id="3", name="mcp__podcast__boom", input={}),
                                        ToolUseBlock(id="4", name="Read", input={})], model="m")
        yield result_message()

    monkeypatch.setattr(claude_agent_sdk, "query", fake_query)
    result = await AgentSDKRunner().run(ClaudeCall(prompt="p", cwd=tmp_path, tools=["Read"], custom_tools=specs()))
    options = seen["options"]
    assert options.tools == ["Read"]  # built-ins only; MCP tools are not governed by it
    assert set(options.mcp_servers) == {"podcast"} and options.mcp_servers["podcast"]["type"] == "sdk"
    assert options.allowed_tools == ["Read", "mcp__podcast__greet", "mcp__podcast__boom", "mcp__podcast__bug"]
    assert options.permission_mode == "dontAsk"
    assert result.tools_used == ["greet", "boom"]


async def test_runner_without_custom_tools_has_no_server(monkeypatch, tmp_path):
    seen = {}

    async def fake_query(*, prompt, options):
        seen["options"] = options
        yield result_message()

    monkeypatch.setattr(claude_agent_sdk, "query", fake_query)
    result = await AgentSDKRunner().run(ClaudeCall(prompt="p", cwd=tmp_path, tools=["Read"]))
    assert not seen["options"].mcp_servers and seen["options"].allowed_tools == ["Read"]
    assert result.tools_used == []


async def test_handler_errors_become_error_results():
    greet, boom, bug = build_sdk_tools(specs())
    assert await greet.handler({"who": "you"}) == {"content": [{"type": "text", "text": "hello you"}]}
    failed = await boom.handler({})
    assert failed["is_error"] is True and failed["content"][0]["text"] == "nope, try again"
    crashed = await bug.handler({})
    assert crashed["is_error"] is True and "KeyError" in crashed["content"][0]["text"]


async def test_max_parallel_caps_calls_across_runners(monkeypatch, tmp_path):
    """Both worker lanes share one cap on running Claude Code processes."""
    import asyncio

    running, peak = 0, 0

    async def fake_run_once(self, call):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1
        return "done"

    monkeypatch.setattr(AgentSDKRunner, "_run_once", fake_run_once)
    call = ClaudeCall(prompt="p", cwd=tmp_path, tools=[])
    runners = [AgentSDKRunner(max_parallel=2), AgentSDKRunner(max_parallel=2), AgentSDKRunner(max_parallel=2)]
    assert await asyncio.gather(*(r.run(call) for r in runners for _ in range(3))) == ["done"] * 9
    assert peak == 2

    peak = 0
    await asyncio.gather(*(AgentSDKRunner().run(call) for _ in range(4)))
    assert peak == 4  # no limit given: the connection check and tests run unthrottled
