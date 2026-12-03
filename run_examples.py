"""Run the assignment's example requests through the agent and check each answer
against the deterministic reference in composite.py. Prints PASS/FAIL per request.

Usage: ``.venv/bin/python run_examples.py [--backend cli|api] [--model haiku]``
"""
import argparse
import sys

from agent import ROOT as agent_root, check, clean_answer, make_backend

EXAMPLES = [
    "Convert 4582 to words",
    "Square 12 and then convert it to words",
    "Word Square 8",
    "Square Word 13",
    "Square 12",
    "Square Word 21",
]
INVALID = ["Word Square 2.5"]  # must be refused with "Error: ..." and no successful tool call


def check_invalid(result) -> tuple[bool, str]:
    ok_calls = [c.name for c in result.tool_calls if not c.is_error]
    if not clean_answer(result.answer).startswith("Error:"):
        return False, f"expected an 'Error: ...' answer, got {result.answer!r}"
    if ok_calls:
        return False, f"tools should not have run, but got {ok_calls}"
    return True, "ok"


def run(backend, examples=EXAMPLES, invalid=INVALID, out=None) -> int:
    """Run all requests; return the number of failures."""
    out = out or sys.stdout
    failures = 0
    for i, request in enumerate([*examples, *invalid], 1):
        try:
            result = backend.ask(request)
        except Exception as exc:  # report and keep going
            print(f"[{i}] {request}\n    ERROR: {exc}\n    FAIL\n", file=out)
            failures += 1
            continue
        if request in invalid:
            passed, reason = check_invalid(result)
            expected = "Error: ... (no tool call)"
        else:
            passed, expected, reason = check(result)
        failures += not passed
        print(f"[{i}] {request}", file=out)
        if i == 1 and result.info.get("tools") is not None:
            print(f"    session tools: {result.info['tools']}", file=out)
            print(f"    mcp servers:   {result.info.get('mcp_servers')}", file=out)
        for call in result.tool_calls:
            flag = " (error)" if call.is_error else ""
            print(f"    tool: {call.name}({call.input}) -> {call.output!r}{flag}", file=out)
        print(f"    answer:   {result.answer}", file=out)
        print(f"    expected: {expected}", file=out)
        extra = f"  turns={result.info.get('num_turns')}" if "num_turns" in result.info else ""
        print(f"    {'PASS' if passed else 'FAIL: ' + reason}{extra}\n", file=out)
    total = len(examples) + len(invalid)
    print(f"{total - failures}/{total} passed", file=out)
    return failures


def main(argv=None):
    from dotenv import load_dotenv
    load_dotenv(agent_root / ".env")
    parser = argparse.ArgumentParser(description="Run the example requests and check the answers.")
    parser.add_argument("--backend", choices=["cli", "api"], default="cli")
    parser.add_argument("--model", default=None)
    args = parser.parse_args(argv)
    backend = make_backend(args.backend, **({"model": args.model} if args.model else {}))
    print(f"backend: {args.backend}, model: {backend.model}\n")
    sys.exit(1 if run(backend) else 0)


if __name__ == "__main__":
    main()
