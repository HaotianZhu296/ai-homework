"""MCP server (stdio) exposing the two tools: SquareNumber and NumToWords.

Run: ``.venv/bin/python server.py`` (a client such as Claude starts it for you).
"""
from typing import Annotated

from mcp.server.fastmcp import FastMCP
from pydantic import Field

from tools import MAX_ABS, num_to_words, square_number

mcp = FastMCP("numtools")

Number = Annotated[int, Field(description=f"A whole number, |n| <= {MAX_ABS}", strict=True)]


@mcp.tool(name="SquareNumber")
def square_number_tool(n: Number) -> int:
    """Compute the mathematical square of an integer (n * n). Example: 12 -> 144."""
    return square_number(n)


@mcp.tool(name="NumToWords")
def num_to_words_tool(n: Number) -> str:
    """Convert an integer into English words. Example: 169 -> "One hundred sixty nine".
    First letter capitalised, no "and", no hyphens; negatives start with "Minus"."""
    return num_to_words(n)


if __name__ == "__main__":
    mcp.run()  # stdio transport
