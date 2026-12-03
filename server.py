"""MCP server (stdio) exposing two tools over the sample insurance contract.

Run:  .venv/bin/python server.py
Claude Desktop (or any MCP client) starts this file and talks to it over stdin/stdout,
so nothing in this process may print to stdout.
"""

from __future__ import annotations

import logging
import os
from typing import Annotated

from mcp.server.fastmcp import FastMCP
from pydantic import Field

from insurance import CONTRACT_FILE, Contract, answer_question, format_hits
from llm import get_llm

CONTRACT = Contract.from_file(os.environ.get("INSURANCE_CONTRACT_PATH") or CONTRACT_FILE)

logging.getLogger("httpx").setLevel(logging.WARNING)  # no per-request HTTP log lines

mcp = FastMCP(
    "insurance",
    log_level="WARNING",
    instructions=(
        "Tools for one renters insurance contract (Harbor Mutual, sample policy HMR-2026-0417735). "
        "Use InsuranceQA to answer a policyholder's question with citations. Use "
        "SearchInsuranceContract to look up the exact clauses (limits, deductibles, exclusions, "
        "claim steps) and quote them. Cite clause numbers such as §4.3 in your reply."
    ),
)


@mcp.tool()
def SearchInsuranceContract(
    query: Annotated[str, Field(description="Words to look for, e.g. 'watch theft limit' or 'police report deadline'.")],
    top_k: Annotated[int, Field(ge=1, le=20, description="How many clauses to return (1-20).")] = 5,
) -> str:
    """Search the insurance contract and return the clauses that best match the query.

    Keyword search (BM25) over the contract's numbered clauses. Each result has the
    clause number (e.g. §4.3), its title and section, a relevance score, and the clause
    text. Use it to find the exact terms (limits, deductibles, exclusions, deadlines)
    needed to answer a question, or to check and quote a clause.
    """
    return format_hits(query, CONTRACT.search(query, top_k))


@mcp.tool()
def InsuranceQA(
    question: Annotated[str, Field(description="The policyholder's question in plain English, e.g. 'How much will I get paid if my watch is stolen?'")],
) -> str:
    """Answer a question about the insurance contract, citing the clauses used.

    Retrieves the most relevant clauses with the same search as SearchInsuranceContract.
    If an LLM is configured in .env it writes an answer from those clauses only, with
    clause citations, and says "The contract does not say." when the clauses don't cover
    it. Without an LLM it returns the most relevant clauses verbatim. The result has
    three parts: Answer, Citations and Mode.
    """
    return answer_question(CONTRACT, question, llm=get_llm())


if __name__ == "__main__":
    mcp.run()  # stdio transport
