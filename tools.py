"""The two tool functions: SquareNumber and NumToWords, as plain Python.

Both take a whole number (``int``) and reject anything else, so the MCP server
and the tests can rely on the same strict rules.
"""

MAX_ABS = 10**18 - 1  # largest magnitude we can spell (999 quadrillion ...)

_ONES = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine",
         "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen",
         "seventeen", "eighteen", "nineteen"]
_TENS = ["", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]
_SCALES = ["", "thousand", "million", "billion", "trillion", "quadrillion"]


def _check_int(n) -> int:
    """Return ``n`` if it is a real int (not bool) within range, else raise."""
    if isinstance(n, bool) or not isinstance(n, int):
        raise TypeError(f"expected a whole number (int), got {type(n).__name__}: {n!r}")
    if abs(n) > MAX_ABS:
        raise ValueError(f"{n} is too large; the limit is +/-{MAX_ABS:,}")
    return n


def square_number(n: int) -> int:
    """Return n * n, e.g. ``square_number(12) == 144``."""
    n = _check_int(n)
    return n * n


def _three_digits(n: int) -> list[str]:
    """Spell 1..999 as a list of lowercase words (no "and", no hyphens)."""
    words = []
    hundreds, rest = divmod(n, 100)
    if hundreds:
        words += [_ONES[hundreds], "hundred"]
    if rest >= 20:
        tens, ones = divmod(rest, 10)
        words.append(_TENS[tens])
        if ones:
            words.append(_ONES[ones])
    elif rest:
        words.append(_ONES[rest])
    return words


def num_to_words(n: int) -> str:
    """Spell an integer in English: ``169 -> "One hundred sixty nine"``.

    Style: first letter capitalised, the rest lowercase, no "and", and no
    hyphens (``21 -> "Twenty one"``). Negative numbers start with "Minus".
    """
    n = _check_int(n)
    if n == 0:
        return "Zero"
    words = ["minus"] if n < 0 else []
    groups = []  # three-digit groups, lowest first
    rest = abs(n)
    while rest:
        rest, group = divmod(rest, 1000)
        groups.append(group)
    for scale in range(len(groups) - 1, -1, -1):
        if groups[scale]:
            words += _three_digits(groups[scale])
            if _SCALES[scale]:
                words.append(_SCALES[scale])
    text = " ".join(words)
    return text[0].upper() + text[1:]
