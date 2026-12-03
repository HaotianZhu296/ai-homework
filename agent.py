"""The agent: SKILL.md + the MCP tools wired into a Claude call.

Two backends:

* ``cli`` (default): runs the ``claude`` CLI in print mode with SKILL.md appended to
  the system prompt and only our MCP server enabled. The stream-json log is parsed
  for the final answer and for every tool call that actually ran.
* ``api``: the ``anthropic`` SDK with a manual tool-use loop. Tools are listed from
  and executed by the local MCP server through an MCP stdio client. Needs
  ``ANTHROPIC_API_KEY``.

Usage: ``.venv/bin/python agent.py "Word Square 8" [--backend cli|api]``
"""
import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from composite import expected_answer, expected_tools

ROOT = Path(__file__).resolve().parent
SKILL_PATH = ROOT / "skills" / "num-tools" / "SKILL.md"
SERVER_PATH = ROOT / "server.py"
SERVER_NAME = "numtools"
TOOL_NAMES = ("SquareNumber", "NumToWords")
CLI_TOOL_PREFIX = f"mcp__{SERVER_NAME}__"


@dataclass
class ToolCall:
    name: str
    input: dict
    output: str = ""
    is_error: bool = False


@dataclass
class AgentResult:
    request: str
    answer: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    backend: str = ""
    info: dict = field(default_factory=dict)  # e.g. tools/MCP servers the session saw

    @property
    def tool_names(self) -> list[str]:
        return [call.name for call in self.tool_calls]


def load_skill(path: Path = SKILL_PATH) -> tuple[dict, str]:
    """Split SKILL.md into (frontmatter dict, Markdown body)."""
    text = path.read_text(encoding="utf-8")
    if not text.startswith("---\n"):
        raise ValueError(f"{path} has no YAML frontmatter")
    header, body = text[4:].split("\n---\n", 1)
    meta = {}
    for line in header.splitlines():
        if ":" in line:
            key, value = line.split(":", 1)
            meta[key.strip()] = value.strip()
    return meta, body.strip()


def mcp_config(python: str = sys.executable) -> dict:
    """MCP config that starts our server over stdio (same shape Claude Desktop uses)."""
    return {"mcpServers": {SERVER_NAME: {"command": python, "args": [str(SERVER_PATH)]}}}


def clean_answer(text: str) -> str:
    """Strip whitespace, wrapping quotes/backticks and a trailing period."""
    text = text.strip().strip("`\"'").strip()
    return text[:-1] if text.endswith(".") else text


def check(result: AgentResult) -> tuple[bool, str, str]:
    """Compare an agent result with the deterministic answer and required tool calls.

    Returns ``(passed, expected_answer, reason)``.
    """
    expected = expected_answer(result.request)
    tools = list(expected_tools(result.request))
    if clean_answer(result.answer) != expected:
        return False, expected, f"answer {result.answer!r} != {expected!r}"
    ok_calls = [c.name for c in result.tool_calls if not c.is_error]
    it = iter(ok_calls)
    if not all(name in it for name in tools):  # required tools appear in order
        return False, expected, f"tool calls {ok_calls} do not include {tools} in order"
    return True, expected, "ok"


# ---------------------------------------------------------------- CLI backend
def _text_of(content) -> str:
    """Tool-result content is a string or a list of {type: text, text} blocks."""
    if isinstance(content, str):
        return content
    return "".join(part.get("text", "") for part in content or [] if isinstance(part, dict))


def parse_stream(stdout: str) -> tuple[str, list[ToolCall], dict]:
    """Parse ``claude -p --output-format stream-json`` output.

    Returns the final answer, the tool calls (with their results) in order, and
    session info (available tools, MCP server status, turns, cost).
    Raises RuntimeError if the run ended with an error or without a result.
    """
    calls: dict[str, ToolCall] = {}
    info: dict = {}
    answer = None
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        event = json.loads(line)
        kind = event.get("type")
        content = (event.get("message") or {}).get("content") or []
        if kind == "system" and event.get("subtype") == "init":
            info["tools"] = event.get("tools", [])
            info["mcp_servers"] = event.get("mcp_servers", [])
            info["model"] = event.get("model")
        elif kind == "assistant":
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    name = block["name"].removeprefix(CLI_TOOL_PREFIX)
                    calls[block["id"]] = ToolCall(name, block.get("input") or {})
        elif kind == "user" and isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    call = calls.get(block.get("tool_use_id"))
                    if call:
                        call.output = _text_of(block.get("content"))
                        call.is_error = bool(block.get("is_error"))
        elif kind == "result":
            if event.get("is_error") or event.get("subtype") != "success":
                raise RuntimeError(f"claude run failed: {event.get('subtype')}: {event.get('result')}")
            answer = event.get("result", "")
            info["num_turns"] = event.get("num_turns")
            info["cost_usd"] = event.get("total_cost_usd")
    if answer is None:
        raise RuntimeError("no result event in claude output")
    return answer, list(calls.values()), info


class ClaudeCLIBackend:
    """Ask the ``claude`` CLI, with SKILL.md as extra system prompt and our MCP tools."""

    name = "cli"

    def __init__(self, model="haiku", max_turns=8, claude_bin=None, runner=subprocess.run, timeout=180):
        self.model = model
        self.max_turns = max_turns
        self.claude_bin = claude_bin or shutil.which("claude") or str(Path.home() / ".local/bin/claude")
        self.runner = runner
        self.timeout = timeout
        self.skill = load_skill()[1]

    def command(self, request: str) -> list[str]:
        allowed = ",".join(CLI_TOOL_PREFIX + t for t in TOOL_NAMES)
        return [
            self.claude_bin, "-p", request,
            "--model", self.model,
            "--max-turns", str(self.max_turns),
            "--append-system-prompt", self.skill,
            "--mcp-config", json.dumps(mcp_config()),
            "--strict-mcp-config",
            "--tools", "",              # no built-in tools: only the two MCP tools exist
            "--allowedTools", allowed,  # and they run without a permission prompt
            "--output-format", "stream-json", "--verbose",  # stream-json logs every tool call
            "--no-session-persistence",
        ]

    def ask(self, request: str) -> AgentResult:
        # Run from a temp dir so no project CLAUDE.md is picked up.
        proc = self.runner(self.command(request), capture_output=True, text=True,
                           timeout=self.timeout, cwd=tempfile.gettempdir(), stdin=subprocess.DEVNULL)
        try:
            answer, calls, info = parse_stream(proc.stdout)
        except RuntimeError as exc:
            if proc.returncode != 0 and "no result event" in str(exc):
                raise RuntimeError(f"claude exited {proc.returncode}: {proc.stderr.strip()[:500]}") from exc
            raise
        return AgentResult(request, answer.strip(), calls, self.name, info)


# ---------------------------------------------------------------- API backend
def mcp_tools_to_anthropic(tools) -> list[dict]:
    """Turn MCP ``list_tools`` entries into Anthropic tool definitions."""
    return [{"name": t.name, "description": t.description or "", "input_schema": t.inputSchema}
            for t in tools]


def _mcp_text(result) -> str:
    return "".join(getattr(part, "text", "") for part in result.content)


async def run_tool_loop(client, session, request: str, system: str, model: str, max_turns: int = 8) -> AgentResult:
    """Manual Anthropic tool-use loop; each tool call goes to the MCP ``session``."""
    tools = mcp_tools_to_anthropic((await session.list_tools()).tools)
    messages = [{"role": "user", "content": request}]
    calls: list[ToolCall] = []
    for _ in range(max_turns):
        response = client.messages.create(model=model, max_tokens=1024, system=system,
                                          tools=tools, messages=messages)
        if response.stop_reason != "tool_use":
            text = "".join(b.text for b in response.content if b.type == "text")
            return AgentResult(request, text.strip(), calls, "api")
        messages.append({"role": "assistant", "content": response.content})
        results = []
        for block in response.content:
            if block.type != "tool_use":
                continue
            out = await session.call_tool(block.name, block.input)
            call = ToolCall(block.name, dict(block.input), _mcp_text(out), bool(out.isError))
            calls.append(call)
            results.append({"type": "tool_result", "tool_use_id": block.id,
                            "content": call.output, "is_error": call.is_error})
        messages.append({"role": "user", "content": results})  # all results in one message
    raise RuntimeError(f"no final answer after {max_turns} turns")


class AnthropicAPIBackend:
    """Ask Claude through the Messages API; tools run in the local MCP server."""

    name = "api"

    def __init__(self, model=None, max_turns=8, client=None):
        self.model = model or os.getenv("ANTHROPIC_MODEL", "claude-haiku-5-5")
        self.max_turns = max_turns
        self.client = client
        self.skill = load_skill()[1]

    async def ask_async(self, request: str) -> AgentResult:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        if self.client is None:
            import anthropic
            self.client = anthropic.Anthropic()
        params = StdioServerParameters(command=sys.executable, args=[str(SERVER_PATH)])
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                return await run_tool_loop(self.client, session, request, self.skill,
                                           self.model, self.max_turns)

    def ask(self, request: str) -> AgentResult:
        return asyncio.run(self.ask_async(request))


def make_backend(name: str = "cli", **kwargs):
    if name == "cli":
        return ClaudeCLIBackend(**kwargs)
    if name == "api":
        return AnthropicAPIBackend(**kwargs)
    raise ValueError(f"unknown backend {name!r}")


def main(argv=None):
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")  # ANTHROPIC_API_KEY / ANTHROPIC_MODEL for the api backend
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("request", help='e.g. "Word Square 8"')
    parser.add_argument("--backend", choices=["cli", "api"], default="cli")
    parser.add_argument("--model", default=None, help="cli: haiku (default); api: claude-haiku-5-5")
    args = parser.parse_args(argv)
    kwargs = {"model": args.model} if args.model else {}
    result = make_backend(args.backend, **kwargs).ask(args.request)
    print(result.answer)
    print(f"[tools called: {', '.join(result.tool_names) or 'none'}]", file=sys.stderr)


if __name__ == "__main__":
    main()
