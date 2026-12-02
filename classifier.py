"""LLM job classifier: prompt, call, and strict parsing of the JSON reply.

The model is asked for one JSON object. Its reply is never trusted as-is:

1. extract_json() strips ``` fences and any text around the object, and pulls out
   the first complete {...}. A cut-off object raises ParseError.
2. normalize() checks every field. Enum values are mapped through a synonym table
   ("Junior" -> entry, "on-site" -> onsite); anything else becomes "unknown".
   A missing field raises ParseError.
3. classify() retries on ParseError or an API error, sending the error back to the
   model so it can fix its answer. After the last attempt it returns the error
   instead of raising, so one bad job never stops a batch.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from llm import ChatFn

LEVELS = ("entry", "mid", "senior")
WORK_MODELS = ("onsite", "hybrid", "remote")
UNKNOWN = "unknown"
REQUIRED = ("level", "department", "skills", "work_model", "summary")
MAX_SKILLS = 15

SYSTEM_PROMPT = """You analyse job postings and return structured data.

Reply with ONE JSON object and nothing else (no markdown, no comments), with exactly these keys:
{
  "level": "entry" | "mid" | "senior",
  "department": string,
  "skills": [string, ...],
  "work_model": "onsite" | "hybrid" | "remote",
  "summary": string
}

Rules:
- level: entry = new grad, intern, "I", 0-2 years required; mid = "II", 3-5 years; senior = senior,
  staff, principal, lead, manager of managers, or 6+ years. Use "unknown" only if there is no signal.
- department: the business area or org the role sits in, in 1-4 words (for example "AWS EC2",
  "Twitch Community Growth", "Ads Science", "Operations"). Not the job title.
- skills: 3-12 concrete skills, tools or technologies the posting asks for, short names
  ("Python", "React", "Distributed systems", "SQL"). No soft skills unless nothing else is listed.
- work_model: "remote" only if the posting says remote / virtual; "hybrid" if it mentions hybrid or
  a set number of office days; otherwise "onsite" (Amazon roles name an office location).
- summary: 1-2 plain sentences on what the person will do. No marketing language.
"""

LEVEL_SYNONYMS = {
    "entry": "entry", "entry-level": "entry", "entry level": "entry", "junior": "entry",
    "intern": "entry", "internship": "entry", "new grad": "entry", "graduate": "entry", "associate": "entry",
    "mid": "mid", "mid-level": "mid", "mid level": "mid", "middle": "mid", "intermediate": "mid",
    "senior": "senior", "sr": "senior", "staff": "senior", "principal": "senior", "lead": "senior",
    "manager": "senior", "director": "senior", "executive": "senior",
}
WORK_MODEL_SYNONYMS = {
    "onsite": "onsite", "on-site": "onsite", "on site": "onsite", "in-office": "onsite",
    "in office": "onsite", "office": "onsite",
    "hybrid": "hybrid",
    "remote": "remote", "fully remote": "remote", "remote-first": "remote", "virtual": "remote",
    "work from home": "remote", "wfh": "remote",
}


class ParseError(ValueError):
    """The reply cannot be turned into a valid analysis."""


@dataclass
class ClassifyResult:
    analysis: dict | None
    error: str | None = None
    attempts: int = 0
    raw_replies: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.analysis is not None


def build_messages(job_text: str) -> list[dict]:
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": f"Job posting:\n\n{job_text}"},
    ]


def extract_json(text: str) -> dict:
    """Return the first complete JSON object in `text`.

    Handles ```json fences, text before or after the object, and braces inside
    strings (json.JSONDecoder.raw_decode does the real parsing). Raises ParseError
    if there is no object or it is cut off.
    """
    if not text or not text.strip():
        raise ParseError("empty reply")
    text = re.sub(r"```(?:json|JSON)?", "", text)
    decoder = json.JSONDecoder()
    start = text.find("{")
    last_error = "no JSON object found in reply"
    while start != -1:
        try:
            value, _ = decoder.raw_decode(text, start)
        except json.JSONDecodeError as exc:
            last_error = f"invalid or truncated JSON: {exc.msg} at char {exc.pos}"
        else:
            if isinstance(value, dict):
                return value
        start = text.find("{", start + 1)
    raise ParseError(last_error)


def _enum(value, synonyms: dict[str, str], priority: tuple[str, ...]) -> str:
    """Exact synonym first, then a whole-word search in `priority` order, so
    "Hybrid (3 days in office)" is hybrid and "Senior (L6)" is senior."""
    if not isinstance(value, str):
        return UNKNOWN
    key = re.sub(r"\s+", " ", value.strip().lower().replace("_", " "))
    if key in synonyms:
        return synonyms[key]
    for target in priority:
        for word, mapped in synonyms.items():
            if mapped == target and re.search(rf"\b{re.escape(word)}\b", key):
                return mapped
    return UNKNOWN


def _skills(value) -> list[str]:
    if isinstance(value, str):
        value = re.split(r"[,;\n]", value)
    if not isinstance(value, list):
        return []
    skills, seen = [], set()
    for item in value:
        if not isinstance(item, (str, int, float)):
            continue
        name = " ".join(str(item).strip(" -•*\t").split())
        if name and name.lower() not in seen:
            seen.add(name.lower())
            skills.append(name[:60])
    return skills[:MAX_SKILLS]


def normalize(data: dict) -> dict:
    """Validate the parsed object and return the five fields in canonical form."""
    keys = {k.strip().lower().replace(" ", "_").replace("-", "_"): v for k, v in data.items()}
    keys.setdefault("work_model", keys.get("workmodel", keys.get("work_mode")))
    missing = [k for k in REQUIRED if keys.get(k) is None]
    if missing:
        raise ParseError(f"missing field(s): {', '.join(missing)}")
    summary = " ".join(str(keys["summary"]).split())
    if not summary:
        raise ParseError("summary is empty")
    department = " ".join(str(keys["department"]).split()) or UNKNOWN
    return {
        "level": _enum(keys["level"], LEVEL_SYNONYMS, ("senior", "mid", "entry")),
        "department": department[:80],
        "skills": _skills(keys["skills"]),
        "work_model": _enum(keys["work_model"], WORK_MODEL_SYNONYMS, ("hybrid", "remote", "onsite")),
        "summary": summary[:600],
    }


def parse_reply(text: str) -> dict:
    return normalize(extract_json(text))


def classify(job_text: str, chat: ChatFn, retries: int = 3) -> ClassifyResult:
    """Ask the model up to `retries` times. A failed attempt adds the bad reply and
    the error to the conversation so the next attempt can correct it."""
    messages = build_messages(job_text)
    result = ClassifyResult(analysis=None)
    for attempt in range(1, retries + 1):
        result.attempts = attempt
        try:
            reply = chat(messages)
        except Exception as exc:  # network, auth, rate limit ...
            result.error = f"API error: {type(exc).__name__}: {exc}"
            continue
        result.raw_replies.append(reply)
        try:
            result.analysis = parse_reply(reply)
            result.error = None
            return result
        except ParseError as exc:
            result.error = str(exc)
            messages = messages + [
                {"role": "assistant", "content": reply},
                {"role": "user", "content": f"That reply could not be used: {exc}. "
                                            "Reply again with only the JSON object and all five keys."},
            ]
    return result
