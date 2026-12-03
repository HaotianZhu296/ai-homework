# HW Skill: a SKILL.md + MCP tools agent

An agent whose behavior comes from a skill file, [`skills/num-tools/SKILL.md`](skills/num-tools/SKILL.md), and whose only tools are two MCP tools: `SquareNumber` and `NumToWords`. Python code passes the skill and the tools to Claude, runs the tool calls, and checks every answer against a plain Python reference.

```
"Convert 4582 to words"                  -> Four thousand five hundred eighty two
"Square 12 and then convert it to words" -> One hundred forty four
"Word Square 8"                          -> Eight + 64
"Square Word 13"                         -> One hundred sixty nine
```

| File | What it does |
|---|---|
| `skills/num-tools/SKILL.md` | The skill: when to use each tool, the Word Square / Square Word steps, output format, invalid input |
| `tools.py` | `square_number(n)` and `num_to_words(n)`, plain functions (words written by hand, no library) |
| `server.py` | MCP server (official `mcp` SDK, FastMCP, stdio) exposing `SquareNumber` and `NumToWords` |
| `composite.py` | Reference `word_square(n)` / `square_word(n)`, and `expected_answer()` / `expected_tools()` for a request |
| `agent.py` | The agent, two backends: `claude` CLI (default) and Anthropic API tool-use loop |
| `run_examples.py` | Runs the example requests through the agent and prints PASS/FAIL for each |
| `claude_desktop_config.example.json` | MCP server entry for Claude Desktop (placeholder paths) |
| `docs/real_run_cli.txt` | Real run with the CLI backend (Claude Haiku): answers, tool calls, PASS/FAIL |
| `docs/real_run_cli_round1.txt` | The first real run (same result) |
| `docs/pytest.txt` | Test output |
| `tests/test_hw.py` | 101 offline tests (no network, no API key) |

## Setup

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r requirements.txt
# or: python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
```

The default backend needs the [Claude Code](https://claude.com/claude-code) CLI (`claude`) installed and logged in. The `api` backend needs `ANTHROPIC_API_KEY` instead: `cp .env.example .env` and fill it in.

`mcp` is pinned below 2.0 because FastMCP was renamed (`MCPServer`) in mcp 2.x.

## Running

```bash
.venv/bin/python agent.py "Word Square 8"                 # claude CLI backend, Claude Haiku
.venv/bin/python agent.py "Square Word 13" --backend api  # Anthropic API backend (needs a key)
.venv/bin/python run_examples.py                          # all examples, PASS/FAIL
.venv/bin/python -m pytest                                # offline tests
.venv/bin/python server.py                                # the MCP server alone (stdio; a client normally starts it)
```

`agent.py` prints the answer on stdout and the tools it called on stderr:

```
$ .venv/bin/python agent.py "Word Square 8"
[tools called: NumToWords, SquareNumber]
Eight + 64
```

## Design

### The tools

`num_to_words(n)` splits the number into groups of three digits, spells each group, and adds the scale word (thousand, million, billion, trillion, quadrillion). It works for |n| up to 10^18 - 1. Negative numbers start with "Minus".

Formatting: the spec's examples are written `Eight` and `One hundred Sixty Nine`. This project uses one consistent style: **first letter capitalized, the rest lowercase, no "and", and no hyphens** (`21 -> Twenty one`, `169 -> One hundred sixty nine`, `4582 -> Four thousand five hundred eighty two`). Tests and the agent's checks use this exact string.

`square_number(n)` returns `n * n` as an exact Python int. Both functions take only a real `int`. A float (even `12.0`), a string, `True`/`False` or `None` raises `TypeError`; a number above the limit raises `ValueError`.

### The MCP server

```python
mcp = FastMCP("numtools")
Number = Annotated[int, Field(description=..., strict=True)]

@mcp.tool(name="SquareNumber")
def square_number_tool(n: Number) -> int:
    """Compute the mathematical square of an integer (n * n). Example: 12 -> 144."""
```

FastMCP builds each tool's input schema (`{"n": integer}`, required) and output schema from the type hints, and uses the docstring as the description. `strict=True` means `2.5` or `"twelve"` is rejected instead of being converted. Any exception comes back to the client as a tool result with `isError: true` and a readable message (for example `10000000000000000000 is too large; the limit is +/-999,999,999,999,999,999`), so Claude can report it.

### The skill

`SKILL.md` has YAML frontmatter (`name: num-tools`, `description: ...`) and a short body with the rules:

- `SquareNumber` for squaring, `NumToWords` for words; never compute or spell a number without a tool.
- **Word Square n**: step 1 `NumToWords(n)`, step 2 `SquareNumber(n)`, answer `<words> + <square>` (`Eight + 64`).
- **Square Word n** (and "square n and then convert it to words"): step 1 `SquareNumber(n)`, step 2 `NumToWords(result of step 1)`, answer the words (`One hundred sixty nine`).
- Reply with the final answer only, one line, words copied exactly from the tool.
- Not a whole number: no tool call, answer `Error: please give a whole number (integer).` Negative numbers are fine. A tool error is reported as `Error: <message>`.

### The agent (`agent.py`)

Both backends put the skill body into the system prompt and give Claude only the two MCP tools.

**CLI backend (default).** Runs:

```bash
claude -p "<request>" --model haiku --max-turns 8 \
  --append-system-prompt "<SKILL.md body>" \
  --mcp-config '{"mcpServers": {"numtools": {"command": ".venv/bin/python", "args": [".../server.py"]}}}' \
  --strict-mcp-config --tools "" \
  --allowedTools "mcp__numtools__SquareNumber,mcp__numtools__NumToWords" \
  --output-format stream-json --verbose --no-session-persistence
```

`--strict-mcp-config` ignores any other MCP servers on the machine, `--tools ""` turns off the built-in tools (Bash, Read, ...), and `--allowedTools` lets the two MCP tools run without a permission prompt. It uses `stream-json` instead of `json` because the plain `json` output only has the final text; the stream has every `tool_use` and `tool_result` event, which is the proof that the tools really ran. `parse_stream()` reads the init event (available tools, MCP server status), the tool calls with their results, and the final `result` event. The CLI runs from a temp directory so no project `CLAUDE.md` is loaded.

**API backend.** Starts `server.py` with the MCP stdio client, turns `list_tools()` into Anthropic tool definitions, and runs a manual tool-use loop with `client.messages.create(...)`: on `stop_reason == "tool_use"` each call goes to `session.call_tool(...)`, all results return in one user message (errors with `is_error: true`), and the loop ends at the first text answer or after `max_turns`. The model is `claude-haiku-5-5` unless `ANTHROPIC_MODEL` is set. No key was available here, so this backend was only tested with a fake client against the real MCP server (in memory).

**Checking answers.** `check(result)` compares the cleaned answer (quotes and a trailing period removed) with `composite.expected_answer(request)`, and requires the expected tools in the right order among the successful tool calls (`NumToWords` then `SquareNumber` for Word Square; `SquareNumber` then `NumToWords` for Square Word). A correct answer without the tool calls is a FAIL.

## Results

### Real run, CLI backend, Claude Haiku

[docs/real_run_cli.txt](docs/real_run_cli.txt), 7/7 PASS:

| Request | Tools called (in order) | Answer | Result |
|---|---|---|---|
| Convert 4582 to words | NumToWords(4582) | Four thousand five hundred eighty two | PASS |
| Square 12 and then convert it to words | SquareNumber(12) -> 144, NumToWords(144) | One hundred forty four | PASS |
| Word Square 8 | NumToWords(8) -> Eight, SquareNumber(8) -> 64 | Eight + 64 | PASS |
| Square Word 13 | SquareNumber(13) -> 169, NumToWords(169) | One hundred sixty nine | PASS |
| Square 12 | SquareNumber(12) | 144 | PASS |
| Square Word 21 | SquareNumber(21) -> 441, NumToWords(441) | Four hundred forty one | PASS |
| Word Square 2.5 (invalid) | none | Error: please give a whole number (integer). | PASS |

Excerpt:

```
[1] Convert 4582 to words
    session tools: ['mcp__numtools__NumToWords', 'mcp__numtools__SquareNumber']
    mcp servers:   [{'name': 'numtools', 'status': 'connected', 'source': 'dynamic'}]
    tool: NumToWords({'n': 4582}) -> '{"result":"Four thousand five hundred eighty two"}'
    answer:   Four thousand five hundred eighty two
    expected: Four thousand five hundred eighty two
    PASS  turns=2

[4] Square Word 13
    tool: SquareNumber({'n': 13}) -> '{"result":169}'
    tool: NumToWords({'n': 169}) -> '{"result":"One hundred sixty nine"}'
    answer:   One hundred sixty nine
    expected: One hundred sixty nine
    PASS  turns=3
```

The session saw only the two MCP tools. Both real runs passed on the first try, so the skill did not need changes.

### Tests

`tests/test_hw.py` (101 tests, [docs/pytest.txt](docs/pytest.txt)) covers:

- `num_to_words`: 0-20, tens, hundreds, thousands, millions to quadrillions, the upper limit, negatives, style (no "and", no hyphen, one capital), rejected inputs.
- `square_number`: negatives, big exact values, rejected inputs.
- `word_square` / `square_word` and the request parser.
- The MCP server at protocol level: in memory (`list_tools` gives exactly two tools with integer schemas, `call_tool` results, clear errors for `2.5`, `"twelve"`, too large, missing `n`) and over real stdio.
- `SKILL.md` frontmatter and key rules.
- The CLI backend with a fake runner: the command line, stream-json parsing, PASS only when the tools ran in order, error results.
- The API loop with a fake Claude client and the real MCP server: tool results returned, errors marked, the turn limit.
- `run_examples.run()` with a reference backend.

## Using the skill in Claude Desktop / Claude Code

**MCP server in Claude Desktop.** Copy the `numtools` entry from `claude_desktop_config.example.json` into the `mcpServers` section of Claude Desktop's config file, with absolute paths to this folder, and restart Claude Desktop:

- macOS: `~/Library/Application Support/Claude/claude_desktop_config.json`
- Windows: `%APPDATA%\Claude\claude_desktop_config.json`

**The skill.** Either zip `skills/num-tools/` and upload it under Settings > Capabilities > Skills, or paste the body of `SKILL.md` into a Project's instructions. In Claude Code, copy the folder to `.claude/skills/num-tools/` (project) or `~/.claude/skills/num-tools/` (personal), and add the server with `claude mcp add numtools -- /ABS/PATH/.venv/bin/python /ABS/PATH/server.py`.

## Known limitations

- Words use the project's style (`One hundred sixty nine`), not the mixed capitals in the spec example (`One hundred Sixty Nine`).
- Only whole numbers with |n| <= 10^18 - 1. Square Word therefore works for |n| <= 999,999,999 (the square must still be spellable); larger inputs return a clear tool error.
- `expected_answer()` understands only the request shapes in the examples (Convert n to words, Square n, Square n and then convert it to words, Word Square n, Square Word n). The agent itself accepts any wording; only the automatic check is limited.
- The API backend was not run against the real API (no key); it is covered by fake-client tests only.
- The CLI backend depends on the installed `claude` version's flags (`--tools`, `--strict-mcp-config`, `stream-json` events). Tested with Claude Code 2.1.334.
- Model answers can vary from run to run; the two recorded runs passed 7/7 each.
