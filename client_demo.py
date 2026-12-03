"""Start server.py over stdio with the MCP client SDK, list its tools, and call both.

    .venv/bin/python client_demo.py               # LLM mode if .env has a key
    .venv/bin/python client_demo.py --extractive  # force the no-LLM mode
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import get_default_environment, stdio_client

HERE = Path(__file__).resolve().parent

QUESTIONS = [
    "How much will I get paid if my watch is stolen?",
    "What is my deductible for a theft claim?",
    "Is my engagement ring covered if I lose it?",
    "How long do I have to report a theft to the police?",
    "My laptop was stolen from my locked car. Is it covered?",
    "Does the policy cover flood damage?",
    "Will you pay my dog's vet bills?",
]


def text_of(result) -> str:
    return "\n".join(c.text for c in result.content if getattr(c, "type", "") == "text")


async def main(extractive: bool) -> None:
    env = get_default_environment()  # the server loads .env itself; no key is passed here
    if extractive:
        env["INSURANCE_QA_MODE"] = "extractive"
    params = StdioServerParameters(command=sys.executable, args=[str(HERE / "server.py")], env=env)

    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        init = await session.initialize()
        print(f"Connected to MCP server: {init.serverInfo.name} (protocol {init.protocolVersion})")

        tools = (await session.list_tools()).tools
        print(f"\nTools ({len(tools)}):")
        for t in tools:
            params_desc = ", ".join(
                f"{name}: {spec.get('type')}" + (f" = {spec['default']}" if "default" in spec else "")
                for name, spec in t.inputSchema["properties"].items()
            )
            print(f"- {t.name}({params_desc}): {t.description.strip().splitlines()[0]}")

        print("\n" + "=" * 78)
        print('call_tool SearchInsuranceContract(query="watch stolen", top_k=3)\n')
        result = await session.call_tool("SearchInsuranceContract", {"query": "watch stolen", "top_k": 3})
        print(text_of(result))

        for q in QUESTIONS:
            print("\n" + "=" * 78)
            print(f"call_tool InsuranceQA(question={q!r})\n")
            start = time.perf_counter()
            result = await session.call_tool("InsuranceQA", {"question": q})
            print(text_of(result))
            print(f"[{time.perf_counter() - start:.1f}s, isError={result.isError}]")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--extractive", action="store_true", help="answer without the LLM")
    asyncio.run(main(parser.parse_args().extractive))
