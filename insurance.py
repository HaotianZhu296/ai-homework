"""Load the insurance contract, split it into numbered clauses, and search them with BM25.

Everything here is local: no network, no API key. The same search is used by both
MCP tools, so the clauses the QA tool answers from are the ones a user can look up.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

HERE = Path(__file__).resolve().parent
CONTRACT_FILE = HERE / "data" / "sample_insurance_contract.md"

# Always given to the LLM: the Declarations (limits, deductibles, scheduled items) and the
# clause on the order in which deductible and limits apply. Almost every "how much"
# question depends on them, even when the question never says "deductible".
ALWAYS_INCLUDE = ("1.3", "1.4", "1.5", "6.3")

STOPWORDS = frozenset(
    """a about above after again all am an and any are as at be because been before being
    below between both but by can could did do does doing down during each few for from
    further get gets got had has have having he her here hers him his how i if in into is
    it its itself just me more most much my myself no nor not now of off on once only or
    other our out over own same she should so some such than that the their them then
    there these they this those through to too under until up very was we were what when
    where which while who whom why will with would you your yours""".split()
)

# Map everyday words onto the words the contract uses, so "stolen" finds "theft".
SYNONYMS = {
    **dict.fromkeys(
        "stolen steal steals stealing stole thief thieves theft thefts burglary burglar "
        "burglarized robbed robbery rob".split(), "theft"),
    **dict.fromkeys(
        "paid pay pays paying payment payments payout reimburse reimbursed "
        "reimbursement compensate compensation".split(), "pay"),
    **dict.fromkeys("lost lose loses losing misplace misplaced missing".split(), "lost"),
    **dict.fromkeys("broken break breaks broke breakage dropped".split(), "break"),
    **dict.fromkeys("cancel cancels cancelled canceled cancellation".split(), "cancel"),
    **dict.fromkeys("car cars auto automobile".split(), "vehicle"),
    **dict.fromkeys("cost costs price".split(), "cost"),
    "premiums": "premium", "deductibles": "deductible",
}


def _stem(word: str) -> str:
    """A very small suffix stripper: watches -> watch, limits -> limit, covered -> cover."""
    for suffix, keep in (("ies", "y"), ("ches", "ch"), ("shes", "sh"), ("sses", "ss"),
                         ("xes", "x"), ("ing", ""), ("ed", ""), ("s", "")):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3 and not word.endswith("ss"):
            return word[: len(word) - len(suffix)] + keep
    return word


def tokenize(text: str) -> list[str]:
    """Lowercase, split into words, drop stopwords, map synonyms, then stem."""
    tokens = []
    for word in re.findall(r"[a-z0-9]+", text.lower()):
        if word in STOPWORDS or (len(word) == 1 and not word.isdigit()):
            continue
        word = SYNONYMS.get(word, word)
        tokens.append(SYNONYMS.get(_stem(word), _stem(word)))
    return tokens


@dataclass(frozen=True)
class Clause:
    """One numbered clause of the contract, e.g. id "4.3", title "Jewelry, Watches and Furs"."""

    id: str
    title: str
    section: str
    text: str

    @property
    def label(self) -> str:
        return f"§{self.id} {self.title}"


@dataclass(frozen=True)
class Hit:
    clause: Clause
    score: float


def split_clauses(markdown: str) -> list[Clause]:
    """Split the contract on "## Section N — ..." and "### N.M ..." headings.

    Text before the first section becomes clause "0" (the overview). Text that sits
    directly under a section heading, before its first numbered clause, becomes a
    clause whose id is the section number.
    """
    clauses: list[Clause] = []
    section, cid, title, body = "Overview", "0", "Policy overview", []

    def flush() -> None:
        text = "\n".join(body).strip()
        if text:
            clauses.append(Clause(cid, title, section, text))

    for line in markdown.splitlines():
        sec = re.match(r"^##\s+Section\s+(\d+)\s*[—–-]\s*(.+?)\s*$", line)
        sub = re.match(r"^###\s+(\d+\.\d+)\s+(.+?)\s*$", line)
        if sec:
            flush()
            section = f"Section {sec.group(1)} — {sec.group(2)}"
            cid, title, body = sec.group(1), sec.group(2), []
        elif sub:
            flush()
            cid, title, body = sub.group(1), sub.group(2), []
        elif line.startswith("# "):
            continue  # document title
        else:
            body.append(line)
    flush()
    return clauses


class Contract:
    """The contract's clauses plus a BM25 index over them."""

    def __init__(self, clauses: list[Clause], k1: float = 1.5, b: float = 0.75) -> None:
        if not clauses:
            raise ValueError("the contract has no clauses")
        self.clauses = clauses
        self.by_id = {c.id: c for c in clauses}
        self.k1, self.b = k1, b
        # Titles are counted twice: a clause called "Theft From a Vehicle" is about that.
        self.docs = [Counter(tokenize(f"{c.title} {c.title} {c.text}")) for c in clauses]
        self.lengths = [sum(d.values()) for d in self.docs]
        self.avg_len = sum(self.lengths) / len(self.lengths)
        df = Counter(term for d in self.docs for term in d)
        n = len(clauses)
        self.idf = {t: math.log(1 + (n - f + 0.5) / (f + 0.5)) for t, f in df.items()}

    @classmethod
    def from_file(cls, path: Path | str = CONTRACT_FILE) -> "Contract":
        return cls(split_clauses(Path(path).read_text(encoding="utf-8")))

    def search(self, query: str, top_k: int = 5) -> list[Hit]:
        """Return up to top_k clauses with a positive BM25 score, best first.

        Raises ValueError for an empty query or top_k < 1. A query whose words are all
        stopwords or absent from the contract returns an empty list.
        """
        if not query or not query.strip():
            raise ValueError("query is empty")
        if top_k < 1:
            raise ValueError("top_k must be at least 1")
        terms = [t for t in set(tokenize(query)) if t in self.idf]
        hits = []
        for clause, doc, length in zip(self.clauses, self.docs, self.lengths):
            score = 0.0
            for t in terms:
                tf = doc.get(t, 0)
                if tf:
                    norm = tf + self.k1 * (1 - self.b + self.b * length / self.avg_len)
                    score += self.idf[t] * tf * (self.k1 + 1) / norm
            if score > 0:
                hits.append(Hit(clause, round(score, 3)))
        hits.sort(key=lambda h: -h.score)
        return hits[:top_k]


def snippet(text: str, max_chars: int = 700) -> str:
    """The clause text, cut at a word boundary if it is longer than max_chars."""
    text = text.strip()
    if len(text) <= max_chars:
        return text
    return text[:max_chars].rsplit(" ", 1)[0] + " …"


def format_hits(query: str, hits: list[Hit], max_chars: int = 700) -> str:
    """Render search results as plain text for the MCP client."""
    if not hits:
        return f'No contract clause matched "{query}". Try other words (e.g. "theft", "deductible").'
    lines = [f'Top {len(hits)} contract clauses for "{query}":', ""]
    for rank, h in enumerate(hits, 1):
        lines.append(f"[{rank}] §{h.clause.id} {h.clause.title}  ({h.clause.section}; score {h.score})")
        lines.append(snippet(h.clause.text, max_chars))
        lines.append("")
    return "\n".join(lines).rstrip()


# --- Question answering ----------------------------------------------------------

LLM = Callable[[str, str], str]  # (system prompt, user prompt) -> answer text

SYSTEM_PROMPT = """You answer questions about one insurance contract, using ONLY the contract clauses given to you.

Rules:
- Base every statement on the clauses. Do not use outside knowledge about insurance.
- Cite the clause for each fact in square brackets, e.g. [§4.3] or [§1.4].
- When the question asks for an amount, give the dollar figure and show the short calculation
  (loss, deductible, limit), as the clauses describe it.
- If the answer depends on facts the user did not give (for example, whether an item is scheduled),
  give the answer for each case.
- If the clauses do not answer the question, say "The contract does not say." and stop.
- Be clear and brief: at most about 150 words."""


def build_context(contract: Contract, hits: list[Hit]) -> list[Clause]:
    """The clauses given to the LLM: the search hits, then the ALWAYS_INCLUDE clauses."""
    chosen = [h.clause for h in hits]
    for cid in ALWAYS_INCLUDE:
        c = contract.by_id.get(cid)
        if c and c not in chosen:
            chosen.append(c)
    return chosen


def answer_question(contract: Contract, question: str, llm: LLM | None = None,
                    top_k: int = 6) -> str:
    """Answer a question from the contract and return "Answer / Citations / Mode" text.

    With an llm, the model answers only from the retrieved clauses and cites them.
    Without one (or if the call fails), the most relevant clauses are quoted verbatim.
    """
    hits = contract.search(question, top_k=top_k)
    if not hits:
        return ("Answer:\nThe contract does not say. No clause matched this question.\n\n"
                "Citations:\n(none)\n\nMode: retrieval found nothing")

    note = ""
    if llm is not None:
        clauses = build_context(contract, hits)
        context = "\n\n".join(f"[§{c.id}] {c.title} ({c.section})\n{c.text}" for c in clauses)
        user = f"Contract clauses:\n\n{context}\n\nQuestion: {question}"
        try:
            answer = llm(SYSTEM_PROMPT, user).strip()
        except Exception as exc:  # network or API error: fall back, do not crash the tool
            note = f"LLM call failed ({type(exc).__name__}); showing the clauses instead.\n\n"
        else:
            cited = set(re.findall(r"§(\d+(?:\.\d+)?)", answer))
            used = [c for c in clauses if c.id in cited]
            if used:
                citations = "\n".join(f"- {c.label} ({c.section})" for c in used)
            else:
                citations = "(none cited; clauses searched: " + ", ".join(f"§{c.id}" for c in clauses) + ")"
            model = getattr(llm, "model", "llm")
            return f"Answer:\n{answer}\n\nCitations:\n{citations}\n\nMode: llm ({model})"

    top = hits[:3]
    quoted = "\n\n".join(f"[§{h.clause.id}] {h.clause.title}\n{h.clause.text}" for h in top)
    citations = "\n".join(f"- {h.clause.label} ({h.clause.section}; score {h.score})" for h in top)
    return (f"Answer:\n{note}No LLM answer is available, so these are the contract clauses most "
            f"relevant to the question, quoted verbatim. Read them to work out the answer.\n\n"
            f"{quoted}\n\nCitations:\n{citations}\n\nMode: extractive")
