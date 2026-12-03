"""Offline tests: no network, no API key. The agent backends get fake runners/clients."""
import asyncio
import json
import subprocess
import sys
from types import SimpleNamespace

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.memory import create_connected_server_and_client_session

import agent
import server
from composite import expected_answer, expected_tools, square_word, word_square
from run_examples import EXAMPLES, INVALID, check_invalid, run
from tools import MAX_ABS, num_to_words, square_number


# ------------------------------------------------------------ num_to_words
@pytest.mark.parametrize("n, words", [
    (0, "Zero"), (1, "One"), (5, "Five"), (10, "Ten"), (11, "Eleven"), (12, "Twelve"),
    (13, "Thirteen"), (15, "Fifteen"), (19, "Nineteen"), (20, "Twenty"),
])
def test_words_zero_to_twenty(n, words):
    assert num_to_words(n) == words


@pytest.mark.parametrize("n, words", [
    (30, "Thirty"), (40, "Forty"), (50, "Fifty"), (80, "Eighty"), (90, "Ninety"),
    (21, "Twenty one"), (64, "Sixty four"), (99, "Ninety nine"),
])
def test_words_tens(n, words):
    assert num_to_words(n) == words


@pytest.mark.parametrize("n, words", [
    (100, "One hundred"), (101, "One hundred one"), (110, "One hundred ten"),
    (144, "One hundred forty four"), (169, "One hundred sixty nine"),
    (999, "Nine hundred ninety nine"),
])
def test_words_hundreds(n, words):
    assert num_to_words(n) == words


@pytest.mark.parametrize("n, words", [
    (1000, "One thousand"), (1001, "One thousand one"), (1010, "One thousand ten"),
    (4582, "Four thousand five hundred eighty two"),
    (90210, "Ninety thousand two hundred ten"),
    (100_000, "One hundred thousand"),
    (999_999, "Nine hundred ninety nine thousand nine hundred ninety nine"),
])
def test_words_thousands(n, words):
    assert num_to_words(n) == words


@pytest.mark.parametrize("n, words", [
    (1_000_000, "One million"), (1_000_001, "One million one"),
    (2_500_000, "Two million five hundred thousand"),
    (1_000_000_000, "One billion"), (3_000_000_042, "Three billion forty two"),
    (10**12, "One trillion"), (10**15, "One quadrillion"),
])
def test_words_large_scales(n, words):
    assert num_to_words(n) == words


def test_words_upper_limit():
    words = num_to_words(MAX_ABS)
    assert words.startswith("Nine hundred ninety nine quadrillion")
    assert words.endswith("thousand nine hundred ninety nine")


@pytest.mark.parametrize("n, words", [(-1, "Minus one"), (-15, "Minus fifteen"),
                                      (-169, "Minus one hundred sixty nine")])
def test_words_negative(n, words):
    assert num_to_words(n) == words


def test_words_style_no_and_no_hyphen_only_first_capital():
    for n in [21, 169, 4582, 123_456_789]:
        words = num_to_words(n)
        assert "-" not in words and " and " not in words
        assert words[0].isupper() and words[1:] == words[1:].lower()


@pytest.mark.parametrize("bad", [2.5, 12.0, "12", None, True])
def test_words_rejects_non_integers(bad):
    with pytest.raises(TypeError):
        num_to_words(bad)


@pytest.mark.parametrize("bad", [MAX_ABS + 1, -(MAX_ABS + 1), 10**30])
def test_words_rejects_too_large(bad):
    with pytest.raises(ValueError, match="too large"):
        num_to_words(bad)


# ------------------------------------------------------------ square_number
@pytest.mark.parametrize("n, sq", [(0, 0), (1, 1), (8, 64), (12, 144), (13, 169),
                                   (-5, 25), (-12, 144), (10**9, 10**18)])
def test_square(n, sq):
    assert square_number(n) == sq and isinstance(square_number(n), int)


def test_square_big_number_is_exact():
    assert square_number(123_456_789_012) == 123_456_789_012 ** 2


@pytest.mark.parametrize("bad", [2.5, "4", None, False, [3]])
def test_square_rejects_non_integers(bad):
    with pytest.raises(TypeError):
        square_number(bad)


def test_square_rejects_too_large():
    with pytest.raises(ValueError):
        square_number(MAX_ABS + 1)


# ------------------------------------------------------------ composite
def test_word_square_matches_spec():
    assert word_square(8) == "Eight + 64"


def test_square_word_matches_spec():
    assert square_word(13) == "One hundred sixty nine"


def test_composites_more():
    assert word_square(12) == "Twelve + 144"
    assert word_square(-3) == "Minus three + 9"
    assert square_word(21) == "Four hundred forty one"
    assert square_word(-13) == "One hundred sixty nine"


def test_square_word_too_large_to_spell():
    with pytest.raises(ValueError):
        square_word(10**10)  # square is 10**20, beyond the spelling limit


@pytest.mark.parametrize("request_, answer, tools", [
    ("Convert 4582 to words", "Four thousand five hundred eighty two", ("NumToWords",)),
    ("Square 12 and then convert it to words", "One hundred forty four", ("SquareNumber", "NumToWords")),
    ("Word Square 8", "Eight + 64", ("NumToWords", "SquareNumber")),
    ("Square Word 13", "One hundred sixty nine", ("SquareNumber", "NumToWords")),
    ("Square 12", "144", ("SquareNumber",)),
    ("word square 8.", "Eight + 64", ("NumToWords", "SquareNumber")),
])
def test_expected_answer_and_tools(request_, answer, tools):
    assert expected_answer(request_) == answer
    assert expected_tools(request_) == tools


def test_expected_answer_unsupported():
    with pytest.raises(ValueError):
        expected_answer("What is the weather?")


# ------------------------------------------------------------ MCP server (protocol level)
async def _with_memory_session(fn):
    async with create_connected_server_and_client_session(server.mcp._mcp_server) as session:
        return await fn(session)


def test_mcp_lists_exactly_two_tools_with_schemas():
    async def go(session):
        return (await session.list_tools()).tools
    tools = asyncio.run(_with_memory_session(go))
    assert sorted(t.name for t in tools) == ["NumToWords", "SquareNumber"]
    for t in tools:
        assert t.description and t.inputSchema["properties"]["n"]["type"] == "integer"
        assert t.inputSchema["required"] == ["n"]


def test_mcp_call_tools():
    async def go(session):
        sq = await session.call_tool("SquareNumber", {"n": 13})
        words = await session.call_tool("NumToWords", {"n": 169})
        return sq, words
    sq, words = asyncio.run(_with_memory_session(go))
    assert not sq.isError and sq.content[0].text == "169"
    assert sq.structuredContent == {"result": 169}
    assert not words.isError and words.content[0].text == "One hundred sixty nine"


@pytest.mark.parametrize("tool, args", [
    ("SquareNumber", {"n": 2.5}), ("NumToWords", {"n": "twelve"}),
    ("NumToWords", {"n": 10**19}), ("SquareNumber", {}),
])
def test_mcp_bad_input_is_a_clear_error(tool, args):
    async def go(session):
        return await session.call_tool(tool, args)
    result = asyncio.run(_with_memory_session(go))
    assert result.isError and result.content[0].text


def test_mcp_over_real_stdio():
    async def go():
        params = StdioServerParameters(command=sys.executable, args=[str(agent.SERVER_PATH)])
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                names = [t.name for t in (await session.list_tools()).tools]
                result = await session.call_tool("NumToWords", {"n": 4582})
                return names, result.content[0].text
    names, text = asyncio.run(go())
    assert sorted(names) == ["NumToWords", "SquareNumber"]
    assert text == "Four thousand five hundred eighty two"


# ------------------------------------------------------------ SKILL.md
def test_skill_frontmatter():
    meta, body = agent.load_skill()
    assert meta["name"] == "num-tools"
    assert "SquareNumber" in meta["description"] and "NumToWords" in meta["description"]
    assert body.startswith("# ")


def test_skill_has_key_rules():
    _, body = agent.load_skill()
    for needle in ["SquareNumber", "NumToWords", "Word Square", "Square Word",
                   "Eight + 64", "One hundred sixty nine", "never do the math",
                   "Invalid input", "Error:", "Minus five", "no hyphens"]:
        assert needle in body, needle


# ------------------------------------------------------------ agent: CLI backend
def _stream(*events) -> str:
    return "\n".join(json.dumps(e) for e in events) + "\n"


def _fake_cli_output(answer, calls):
    """Build stream-json like the claude CLI prints: init, tool_use/tool_result pairs, result."""
    events = [{"type": "system", "subtype": "init", "model": "claude-haiku",
               "tools": ["mcp__numtools__SquareNumber", "mcp__numtools__NumToWords"],
               "mcp_servers": [{"name": "numtools", "status": "connected"}]}]
    for i, (name, n, out) in enumerate(calls):
        events.append({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": f"t{i}", "name": f"mcp__numtools__{name}", "input": {"n": n}}]}})
        events.append({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": f"t{i}", "content": [{"type": "text", "text": out}]}]}})
    events.append({"type": "assistant", "message": {"content": [{"type": "text", "text": answer}]}})
    events.append({"type": "result", "subtype": "success", "is_error": False,
                   "result": answer, "num_turns": len(calls) + 1, "total_cost_usd": 0.001})
    return _stream(*events)


class FakeRunner:
    def __init__(self, stdout, returncode=0):
        self.stdout, self.returncode, self.cmd = stdout, returncode, None

    def __call__(self, cmd, **kwargs):
        self.cmd, self.kwargs = cmd, kwargs
        return subprocess.CompletedProcess(cmd, self.returncode, self.stdout, "")


def test_cli_command_has_skill_mcp_and_tool_restrictions():
    cmd = agent.ClaudeCLIBackend(claude_bin="claude").command("Word Square 8")
    assert cmd[:3] == ["claude", "-p", "Word Square 8"]
    assert cmd[cmd.index("--model") + 1] == "haiku"
    assert cmd[cmd.index("--append-system-prompt") + 1] == agent.load_skill()[1]
    config = json.loads(cmd[cmd.index("--mcp-config") + 1])
    assert config["mcpServers"]["numtools"]["args"] == [str(agent.SERVER_PATH)]
    assert "--strict-mcp-config" in cmd
    assert cmd[cmd.index("--allowedTools") + 1] == "mcp__numtools__SquareNumber,mcp__numtools__NumToWords"
    assert cmd[cmd.index("--tools") + 1] == ""
    assert cmd[cmd.index("--output-format") + 1] == "stream-json"


def test_cli_parses_answer_tool_calls_and_passes_check():
    out = _fake_cli_output("Eight + 64", [("NumToWords", 8, "Eight"), ("SquareNumber", 8, "64")])
    runner = FakeRunner(out)
    result = agent.ClaudeCLIBackend(runner=runner).ask("Word Square 8")
    assert result.answer == "Eight + 64"
    assert result.tool_names == ["NumToWords", "SquareNumber"]
    assert result.tool_calls[1].output == "64" and result.info["num_turns"] == 3
    assert result.info["mcp_servers"][0]["status"] == "connected"
    assert agent.check(result)[0]


def test_check_fails_when_tools_were_skipped():
    out = _fake_cli_output("One hundred sixty nine", [])  # right answer, but done "by heart"
    result = agent.ClaudeCLIBackend(runner=FakeRunner(out)).ask("Square Word 13")
    passed, _, reason = agent.check(result)
    assert not passed and "tool calls" in reason


def test_check_fails_on_wrong_order_or_wrong_answer():
    wrong_order = agent.AgentResult("Square Word 13", "One hundred sixty nine",
                                    [agent.ToolCall("NumToWords", {"n": 13}), agent.ToolCall("SquareNumber", {"n": 13})])
    assert not agent.check(wrong_order)[0]
    wrong_answer = agent.AgentResult("Word Square 8", "Eight + 65",
                                     [agent.ToolCall("NumToWords", {"n": 8}), agent.ToolCall("SquareNumber", {"n": 8})])
    assert not agent.check(wrong_answer)[0]


def test_check_tolerates_quotes_and_period():
    result = agent.AgentResult("Convert 4582 to words", '"Four thousand five hundred eighty two."',
                               [agent.ToolCall("NumToWords", {"n": 4582})])
    assert agent.check(result)[0]


def test_cli_error_result_raises():
    out = _stream({"type": "result", "subtype": "error_max_turns", "is_error": True, "result": ""})
    with pytest.raises(RuntimeError, match="error_max_turns"):
        agent.ClaudeCLIBackend(runner=FakeRunner(out, returncode=1)).ask("Word Square 8")


def test_cli_missing_result_raises():
    with pytest.raises(RuntimeError):
        agent.parse_stream("not json\n")


# ------------------------------------------------------------ agent: API backend
class FakeClient:
    """Scripted stand-in for anthropic.Anthropic: replays responses, records requests."""

    def __init__(self, responses):
        self.responses, self.requests = list(responses), []
        self.messages = self

    def create(self, **kwargs):
        self.requests.append({**kwargs, "messages": list(kwargs["messages"])})  # snapshot
        return self.responses.pop(0)


def _tool_use(id_, name, n):
    return SimpleNamespace(type="tool_use", id=id_, name=name, input={"n": n})


def _resp(stop, *blocks):
    return SimpleNamespace(stop_reason=stop, content=list(blocks))


def test_api_loop_runs_real_mcp_tools_in_order():
    client = FakeClient([
        _resp("tool_use", _tool_use("a", "SquareNumber", 13)),
        _resp("tool_use", _tool_use("b", "NumToWords", 169)),
        _resp("end_turn", SimpleNamespace(type="text", text="One hundred sixty nine")),
    ])
    skill = agent.load_skill()[1]

    async def go(session):
        return await agent.run_tool_loop(client, session, "Square Word 13", skill, "claude-haiku-5-5")
    result = asyncio.run(_with_memory_session(go))
    assert result.answer == "One hundred sixty nine"
    assert [(c.name, c.output) for c in result.tool_calls] == [("SquareNumber", "169"),
                                                              ("NumToWords", "One hundred sixty nine")]
    assert agent.check(result)[0]
    first = client.requests[0]
    assert first["system"] == skill and first["model"] == "claude-haiku-5-5"
    assert sorted(t["name"] for t in first["tools"]) == ["NumToWords", "SquareNumber"]
    tool_result = client.requests[1]["messages"][-1]["content"][0]
    assert tool_result == {"type": "tool_result", "tool_use_id": "a", "content": "169", "is_error": False}


def test_api_loop_reports_tool_errors_back_to_claude():
    client = FakeClient([
        _resp("tool_use", _tool_use("a", "NumToWords", 10**20)),
        _resp("end_turn", SimpleNamespace(type="text", text="Error: too large")),
    ])

    async def go(session):
        return await agent.run_tool_loop(client, session, "Convert 1 to words", "", "m")
    result = asyncio.run(_with_memory_session(go))
    assert result.tool_calls[0].is_error
    assert client.requests[1]["messages"][-1]["content"][0]["is_error"] is True


def test_api_loop_gives_up_after_max_turns():
    client = FakeClient([_resp("tool_use", _tool_use(str(i), "SquareNumber", 2)) for i in range(3)])

    async def go(session):
        with pytest.raises(RuntimeError, match="3 turns"):  # raise inside: the session wraps errors
            await agent.run_tool_loop(client, session, "Square 2", "", "m", max_turns=3)
    asyncio.run(_with_memory_session(go))
    assert len(client.requests) == 3


def test_api_backend_model_default_and_env(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_MODEL", raising=False)
    assert agent.AnthropicAPIBackend(client=object()).model == "claude-haiku-5-5"
    monkeypatch.setenv("ANTHROPIC_MODEL", "claude-sonnet-5-5")
    assert agent.AnthropicAPIBackend(client=object()).model == "claude-sonnet-5-5"


# ------------------------------------------------------------ run_examples
class ReferenceBackend:
    """Answers with composite.py and fakes the tool calls; used to test run()."""

    def ask(self, request):
        if request in INVALID:
            return agent.AgentResult(request, "Error: please give a whole number (integer).")
        calls = [agent.ToolCall(name, {}) for name in expected_tools(request)]
        return agent.AgentResult(request, expected_answer(request), calls)


def test_run_examples_all_pass_with_reference_backend(capsys):
    assert run(ReferenceBackend()) == 0
    out = capsys.readouterr().out
    assert out.count("PASS") == len(EXAMPLES) + len(INVALID)


def test_run_examples_counts_failures():
    class Wrong(ReferenceBackend):
        def ask(self, request):
            return agent.AgentResult(request, "nope")
    assert run(Wrong(), out=open("/dev/null", "w")) == len(EXAMPLES) + len(INVALID)


def test_check_invalid():
    assert check_invalid(agent.AgentResult("x", "Error: please give a whole number (integer)."))[0]
    assert not check_invalid(agent.AgentResult("x", "Error: x", [agent.ToolCall("SquareNumber", {})]))[0]
    assert not check_invalid(agent.AgentResult("x", "6.25"))[0]


def test_desktop_config_example_points_at_server():
    config = json.loads((agent.ROOT / "claude_desktop_config.example.json").read_text())
    entry = config["mcpServers"]["numtools"]
    assert entry["args"][0].endswith("server.py") and entry["command"].endswith("python")
    assert agent.mcp_config()["mcpServers"]["numtools"]["args"][0].endswith("server.py")
