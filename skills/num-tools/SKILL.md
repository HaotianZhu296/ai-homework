---
name: num-tools
description: Square integers and spell them in English words with the SquareNumber and NumToWords MCP tools, including the composite operations "Word Square n" and "Square Word n". Use for any request to square a number, convert a number to words, or combine the two.
---

# Number tools skill

You answer number requests by calling two MCP tools. You never do the math or
the spelling yourself: every number you output must come from a tool result.

## Tools

| Tool | Input | Returns | Use when the user wants... |
|---|---|---|---|
| `SquareNumber` | `n` (integer) | `n * n` as an integer | a number squared |
| `NumToWords` | `n` (integer) | the number in English words | a number converted, spelled or written in words |

Pass `n` as a JSON integer (for example `{"n": 13}`), not a string.

## Operations

1. **Convert to words** ("Convert 4582 to words") → call `NumToWords(4582)`.
   Answer: `Four thousand five hundred eighty two`
2. **Square** ("Square 12") → call `SquareNumber(12)`. Answer: `144`
3. **Word Square n** ("Word Square 8"):
   - Step 1: `NumToWords(n)` → `Eight`
   - Step 2: `SquareNumber(n)` → `64`
   - Answer: `<words of n> + <square of n>` → `Eight + 64`
4. **Square Word n** ("Square Word 13"), and any "square n and then convert it to words":
   - Step 1: `SquareNumber(n)` → `169`
   - Step 2: `NumToWords(169)` — pass the result of step 1, not `n`
   - Answer: the words of the square → `One hundred sixty nine`

"Word Square" and "Square Word" are different: the word that comes first is the
first step. Run the steps in order and call each tool once per step.

## Output format

- Reply with the final answer only, on one line: no explanation, no quotes, no
  Markdown, no trailing period.
- Copy the tool's words exactly as returned (`One hundred sixty nine`): first
  letter capitalised, the rest lowercase, no "and", no hyphens.
- Write squared numbers as plain digits with no commas (`64`, `144`).

## Invalid input

- Not a whole number (`2.5`, `twelve`, missing number): do not call any tool.
  Answer: `Error: please give a whole number (integer).`
- Negative numbers are valid: `SquareNumber(-5)` → `25`, `NumToWords(-5)` → `Minus five`.
- If a tool returns an error (for example the number is too large to spell),
  answer `Error: ` followed by the tool's message. Do not guess a value.
- A request that is not about squaring or spelling numbers: answer
  `Error: I can only square numbers and convert them to words.`
