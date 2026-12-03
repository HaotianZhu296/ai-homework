"""Deterministic versions of the composite operations, plus a reference answer
for a request. The agent's answers are checked against these.
"""
import re

from tools import num_to_words, square_number


def word_square(n: int) -> str:
    """Word Square: NumToWords(n), then SquareNumber(n). ``8 -> "Eight + 64"``."""
    return f"{num_to_words(n)} + {square_number(n)}"


def square_word(n: int) -> str:
    """Square Word: SquareNumber(n), then NumToWords(result). ``13 -> "One hundred sixty nine"``."""
    return num_to_words(square_number(n))


_NUM = r"(-?\d+)"
_BOTH = ("NumToWords", "SquareNumber")
# (request pattern, reference function, tools the agent must call in this order)
_PATTERNS = [
    (rf"^word\s*square\s+{_NUM}$", word_square, _BOTH),
    (rf"^square\s*word\s+{_NUM}$", square_word, _BOTH[::-1]),
    (rf"^square\s+{_NUM}\s*(?:,\s*)?(?:and\s+)?then\s+convert\s+(?:it\s+)?to\s+words$",
     square_word, _BOTH[::-1]),
    (rf"^(?:convert|spell|write)\s+{_NUM}\s+(?:to|in|into)\s+(?:english\s+)?words$",
     num_to_words, ("NumToWords",)),
    (rf"^square\s+{_NUM}$", lambda n: str(square_number(n)), ("SquareNumber",)),
]


def _match(request: str):
    text = request.strip().rstrip(".!?").strip().lower()
    for pattern, func, tools in _PATTERNS:
        match = re.match(pattern, text)
        if match:
            return int(match.group(1)), func, tools
    raise ValueError(f"unsupported request: {request!r}")


def expected_answer(request: str) -> str:
    """Return the correct answer for one of the supported request shapes.

    >>> expected_answer("Word Square 8")
    'Eight + 64'
    """
    n, func, _ = _match(request)
    return func(n)


def expected_tools(request: str) -> tuple[str, ...]:
    """Tools the agent has to call for this request, in order."""
    return _match(request)[2]
