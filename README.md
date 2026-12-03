# HW MCP: Insurance Contract QA Agent with an MCP Server

A user asks "How much will I get paid if my watch is stolen?". The agent finds the relevant clauses in an insurance contract and answers from them, citing clause numbers. The two tools the assignment asks for, `InsuranceQA` and `SearchInsuranceContract`, run in an MCP server (official `mcp` Python SDK, FastMCP, stdio transport). Claude Desktop, or any other MCP client, is the UI.

> **About the contract.** The assignment did not provide an insurance contract, so I wrote my own sample contract, [`data/sample_insurance_contract.md`](data/sample_insurance_contract.md). It is a renters personal property policy from a fictional insurer, about 5,000 words long, with 14 sections and 87 numbered clauses. **It is not a real insurance policy.** The company, the insured person and all the numbers are made up, and the numbers are consistent with each other, so a watch theft payout can be worked out from the clauses alone.

| File | What it does |
|---|---|
| `data/sample_insurance_contract.md` | The sample contract (written for this homework, not a real policy) |
| `insurance.py` | Loads the contract, splits it into numbered clauses, BM25 search, `answer_question()` (LLM or extractive) |
| `server.py` | The FastMCP server: registers `SearchInsuranceContract` and `InsuranceQA`, runs over stdio |
| `llm.py` | Optional LLM through any OpenAI-compatible endpoint configured in `.env` |
| `client_demo.py` | MCP stdio client: starts the server, lists the tools, calls both tools with 7 questions |
| `claude_desktop_config.example.json` | The `mcpServers` entry for Claude Desktop (fill in your paths) |
| `docs/*.txt` | Output of the real runs below |
| `tests/test_hw.py` | 54 pytest tests, no network or key needed |

## Setup

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r requirements.txt
cp .env.example .env        # optional: add an API key for LLM answers
```

(`python3 -m venv .venv && .venv/bin/pip install -r requirements.txt` works too.)

`requirements.txt` pins `mcp<2`: in mcp 2.x, FastMCP was renamed to `MCPServer`, and this project uses the FastMCP API.

The LLM is optional. `.env` takes `LLM_API_KEY`, `LLM_BASE_URL` and `LLM_MODEL`; the `OPENAI_*` names used in hw1-3 work too. The runs below used DeepSeek (`deepseek-chat`). Without a key, `InsuranceQA` runs in extractive mode (see below). `.env` is gitignored, and the key is never printed or logged.

## Running

```bash
.venv/bin/python server.py                       # the MCP server on stdio (an MCP client starts it for you)
.venv/bin/python client_demo.py                  # demo client: LLM mode if .env has a key
.venv/bin/python client_demo.py --extractive     # demo client: force extractive mode
.venv/bin/python -m pytest                       # tests
```

### Claude Desktop

1. Open Claude Desktop's config file. On macOS it is `~/Library/Application Support/Claude/claude_desktop_config.json`; on Windows it is `%APPDATA%\Claude\claude_desktop_config.json`. Claude Desktop → Settings → Developer → Edit Config opens it.
2. Copy the `insurance` entry from [`claude_desktop_config.example.json`](claude_desktop_config.example.json) into its `mcpServers` object, and replace both `/ABSOLUTE/PATH/TO/hw-mcp` with the real absolute path of this folder. `command` must be the venv's Python so the `mcp` package is found.
   ```json
   {
     "mcpServers": {
       "insurance": {
         "command": "/ABSOLUTE/PATH/TO/hw-mcp/.venv/bin/python",
         "args": ["/ABSOLUTE/PATH/TO/hw-mcp/server.py"]
       }
     }
   }
   ```
3. Quit and restart Claude Desktop. The `insurance` server and its two tools show up under the tools (search and tools) menu in the chat box. Ask "How much will I get paid if my watch is stolen?".

The server finds the contract and `.env` relative to `server.py`, so no working directory or environment variables are needed in the config. I did not edit my own Claude Desktop config file for this homework; the repo only ships the example.

## Design

### Splitting the contract

`split_clauses()` splits the Markdown on its headings: `## Section N — Title` starts a section and `### N.M Title` starts a clause. Each clause keeps its number, its title, its section and its text. Text before Section 1 becomes clause `0` (overview), and text under a section heading before its first clause becomes a clause numbered by the section (for example the intro to Section 8, Exclusions). The contract gives 87 clauses.

### SearchInsuranceContract: BM25 keyword search

```python
@mcp.tool()
def SearchInsuranceContract(
    query: Annotated[str, Field(description="Words to look for, e.g. 'watch theft limit' or 'police report deadline'.")],
    top_k: Annotated[int, Field(ge=1, le=20, description="How many clauses to return (1-20).")] = 5,
) -> str:
    """Search the insurance contract and return the clauses that best match the query. ..."""
```

The search is local and needs no key. It works like this:

- **Tokens.** Text is lowercased and split into words. Stopwords and single letters are dropped, and a small suffix stripper turns `watches` into `watch` and `covered` into `cover`.
- **Synonyms.** A short table maps everyday words onto the contract's words: `stolen`, `burglary`, `robbed` → `theft`; `paid`, `payout`, `reimburse` → `pay`; `car` → `vehicle`; `misplaced`, `missing` → `lost`. Without it, "my watch is stolen" would not match a clause about "theft".
- **BM25** (k1 = 1.5, b = 0.75) over the clauses, with each clause title counted twice, since the title says what the clause is about.

The tool returns up to `top_k` clauses that have a positive score. Each one has its clause number, title, section, score and text (cut at 700 characters). The arguments are checked through the tool's schema: an empty query, or a `top_k` outside 1–20, comes back as an MCP error result. A query that matches nothing comes back as a "No contract clause matched" message.

For the watch question, the query terms are `pay`, `watch` and `theft`, and the top results are §9.7 (the watch theft illustration), §4.3 (the $1,500 theft limit for jewelry and watches) and §7.2 (theft from a vehicle).

### InsuranceQA: retrieve, then answer

`InsuranceQA(question)` runs the same search (top 6) and then answers in one of two ways:

- **LLM mode** (a key is set in `.env`). The model gets the 6 clauses, plus the Declarations (§1.3 limits, §1.4 deductibles, §1.5 scheduled items) and §6.3 (the order in which the deductible and the limits apply). Almost every "how much" question depends on those, even when it never says "deductible". The system prompt tells the model to use only those clauses, to cite a clause for each fact (`[§4.3]`), to show the calculation for amounts, to cover each case when the answer depends on facts the user didn't give, and to say "The contract does not say." when the clauses don't answer the question. The citations are read from the answer, so they list only the clauses the model actually cited.
- **Extractive mode** (no key, `INSURANCE_QA_MODE=extractive`, or the LLM call fails). The tool returns the 3 most relevant clauses, quoted verbatim and marked as such, with their numbers.

Both modes return the same structure:

```
Answer:
...
Citations:
- §4.3 Jewelry, Watches and Furs (Section 4 — Special Limits of Liability)
...
Mode: llm (deepseek-chat)    |    Mode: extractive
```

### What the contract says about a stolen watch

The numbers in the sample contract are chosen so that the answer can be worked out from the clauses:

| Case | Clauses | Payout |
|---|---|---|
| The scheduled watch (Item 1, agreed value $6,500) is stolen | §1.5, §5.3, §5.4 | $6,500: no deductible, no depreciation, the $1,500 limit does not apply |
| An unscheduled watch (replacement cost $2,600, 4 years old) is stolen and not yet replaced | §9.3, §6.3, §4.3 | ACV $2,080 − $500 deductible = $1,580, capped at the **$1,500** theft limit |
| An unscheduled $900 watch is stolen and replaced | §9.2, §6.1 | $900 − $500 = $400 |
| An unscheduled watch is lost (not stolen) | §7.4 | Nothing: mysterious disappearance is covered only for scheduled items |

A theft must be reported to the police within 72 hours (§7.5), and to the insurer within 30 days (§10.1).

## Results from real runs

### MCP stdio client, LLM mode

`client_demo.py` starts `server.py` as a subprocess through the SDK's stdio client, lists the tools, runs one search, and asks 7 questions. Full output: [docs/client_demo_llm.txt](docs/client_demo_llm.txt).

```
Connected to MCP server: insurance (protocol 2025-11-25)

Tools (2):
- SearchInsuranceContract(query: string, top_k: integer = 5): Search the insurance contract and return the clauses that best match the query.
- InsuranceQA(question: string): Answer a question about the insurance contract, citing the clauses used.

call_tool InsuranceQA(question='How much will I get paid if my watch is stolen?')

Answer:
It depends on which watch and how it was stolen:

**Scheduled watch (Item 1, §1.5):** We pay the agreed value of $6,500. No deductible and no depreciation apply, and the $1,500 special limit does not apply [§9.7(1); §1.4].

**Unscheduled watch, theft, not yet replaced:** Actual cash value minus $500 deductible, then capped at the $1,500 theft limit [§9.7(2); §4.3; §6.3]. Example: $2,600 replacement cost − 20% depreciation = $2,080; $2,080 − $500 = $1,580; capped at **$1,500**.

**Unscheduled watch, lower value, replaced with receipt:** Replacement cost − $500 deductible [§9.7(3)]. Example: $900 − $500 = **$400**.

**Unscheduled watch, lost or mysterious disappearance:** Nothing is paid [§7.4; §9.7(4)].
...
Mode: llm (deepseek-chat)
```

Short excerpts of the other answers:

| Question | Answer (excerpt) |
|---|---|
| What is my deductible for a theft claim? | $0 for the scheduled watch and ring, $500 per occurrence for unscheduled property, one deductible per occurrence [§1.4][§6.2] |
| Is my engagement ring covered if I lose it? | Yes, as scheduled Item 2 it is covered for loss and mysterious disappearance at its $4,200 agreed value with no deductible [§1.5][§7.4][§5.4]; an unscheduled ring would not be [§4.3] |
| How long do I have to report a theft to the police? | Within 72 hours after you discover it, and give the insurer the report number [§7.5] |
| My laptop was stolen from my locked car. Is it covered? | Only if there are also visible marks of forced entry [§7.2]; then the $1,500 vehicle-electronics limit and the $500 deductible apply [§4.5][§1.4] |
| Does the policy cover flood damage? | No, flood is excluded [§8.1] |
| Will you pay my dog's vet bills? | "The contract does not say." Citations: none cited |

Each call took 0.8–3.1 seconds.

### MCP stdio client, extractive mode

`client_demo.py --extractive`, the same questions with no LLM ([docs/client_demo_extractive.txt](docs/client_demo_extractive.txt)). For the watch question, the quoted clauses are §9.7, §4.3 and §7.2. For "How long do I have to report a theft to the police?" the first one is §7.5, and for flood it is §8.1.

### Claude Code as the MCP client (in place of the Claude Desktop UI)

Claude Desktop is a GUI app, and it can't be driven automatically from a headless session. So I gave the config above for Claude Desktop, and checked the same MCP server end to end with Claude Code as the MCP client. The config is the same `mcpServers` entry, and the run allowed only the two insurance tools:

```bash
claude -p "How much will I get paid if my watch is stolen?" --model haiku --max-turns 6 \
  --mcp-config mcp_config.json --strict-mcp-config \
  --allowedTools "mcp__insurance__InsuranceQA,mcp__insurance__SearchInsuranceContract" --output-format text
```

Three questions; full output in [docs/claude_code_e2e.txt](docs/claude_code_e2e.txt). The answer to the watch question:

```
It depends on whether the watch is scheduled on your policy (Harbor Mutual, HMR-2026-0417735):

- Scheduled watch (listed as Item 1): You're paid the agreed value of $6,500. No deductible, no depreciation, and the $1,500 theft limit doesn't apply (§9.7(1)).
- Unscheduled watch, stolen and not yet replaced: Actual cash value minus the $500 deductible, capped at the $1,500 theft limit (§9.7(2), §4.3). ... $2,080, minus $500 is $1,580, capped at $1,500.
- Unscheduled watch, replaced with a receipt: Replacement cost minus $500. Their example: $900 − $500 = $400 (§9.7(3)).
- Unscheduled watch that is lost or disappears mysteriously: Nothing is paid (§4.3, §7.4).
```

The other two questions (engagement ring lost; flood damage to furniture) were answered correctly: the ring is covered with no deductible as scheduled Item 2, and flood is excluded under §8.1. Claude Code answered those two in Chinese, because the global Claude Code settings on my machine ask for Chinese replies. That doesn't change what the server did.

## Tests

`tests/test_hw.py` has 54 tests. None of them need a network or a key: the LLM is a fake that records its prompts, and the real `.env` is never read. They check:

- **Tokenizer.** Stopwords, synonyms (`stolen` → `theft`), stemming, numbers.
- **Splitting.** 87 unique clauses covering all 14 sections, the overview and section-intro clauses, no headings left in the clause text, plus an exact split of a small document.
- **The contract's numbers.** The premium table adds up to $428.80, and the watch payouts ($6,500 scheduled; $1,500 unscheduled) follow from §1.4, §1.5, §4.3 and §9.3.
- **Search ranking.** The watch question puts §9.7 or §4.3 first and §4.3 in the top 3. Six other questions each put the right clause first (police → §7.5, flood → §8.1, cancel → §13.4, car → §7.2, ...).
- **Search edge cases.** Empty and whitespace queries, `top_k` < 1, `top_k` larger than the number of matches, no match, stopword-only queries, case, sorted positive scores, output format.
- **InsuranceQA.** Extractive mode quotes clauses verbatim. A question with no match says the contract does not say. The LLM gets the system prompt, the retrieved clauses plus §1.3, §1.4, §1.5 and §6.3, and nothing else. Citations come from the answer. An LLM error falls back to extractive mode.
- **LLM settings.** No key means no LLM, `LLM_*` names win over `OPENAI_*`, the extractive switch works, and the client is built without calling the API.
- **The MCP protocol.** Through the SDK's in-memory client session: `list_tools` returns the two tools with their schemas (`query` required, `top_k` default 5, max 20), `call_tool` works for both tools, and bad arguments return `isError`. One test starts `server.py` as a real subprocess over stdio.

```
$ .venv/bin/python -m pytest -q
......................................................                   [100%]
54 passed in 0.47s
```

## Known limitations

- **Keyword search only.** A question that uses none of the contract's words, and no word in the synonym table, finds nothing or the wrong clause. Embeddings would handle paraphrases better, but they need a model or an API. The synonym table is small and written for this contract.
- **One contract.** The splitter expects this Markdown heading format (`## Section N — ...`, `### N.M ...`). Another contract would need its own splitter or a PDF-to-text step.
- **LLM answers are not checked against the clauses.** The prompt and the citations make the answers easy to verify, but the model can still misread a clause. In one early run, before §6.3 was always given to the model, it subtracted the deductible from the limit instead of from the loss.
- **The tools don't know about the user.** If the user doesn't say whether the watch is scheduled, the answer covers each case instead of picking one.
- **Claude Desktop was not run here.** The config is given and explained above. The same server was tested end to end with Claude Code and with the SDK's stdio client.
