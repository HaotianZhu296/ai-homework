"""Turn crawled job HTML into clean text for the LLM, the database and search."""

from __future__ import annotations

import html as html_lib
import re

from bs4 import BeautifulSoup

# Paragraphs that are the same legal text on many postings; they add nothing to the
# job itself and only cost tokens and add noise to search.
BOILERPLATE = (
    "is an equal opportunity employer",
    "equal opportunity employer and does not discriminate",
    "los angeles county applicants",
    "pursuant to the",
    "our inclusive culture empowers",
    "if you would like to request an accommodation",
    "our compensation reflects the cost of labor",
    "the base salary range for this position",
    "this position will remain posted until",
    "applicants should apply via our internal or external career site",
)
PAY_RE = re.compile(r"([A-Z][A-Za-z ,.]*?)\s*-\s*([\d,]+(?:\.\d+)?)\s*-\s*([\d,]+(?:\.\d+)?)\s*([A-Z]{3})\s+annually")
MAX_LLM_CHARS = 6000


def html_to_text(fragment: str) -> str:
    """HTML -> plain text: <br>/<p>/<li> become line breaks, tags and entities are
    removed, spaces are collapsed and runs of blank lines become one blank line."""
    if not fragment:
        return ""
    soup = BeautifulSoup(fragment, "html.parser")
    for tag in soup(["script", "style"]):
        tag.decompose()
    for br in soup.find_all("br"):
        br.replace_with("\n")
    for li in soup.find_all("li"):
        li.insert_before("\n- ")
    for block in soup.find_all(["p", "div", "ul", "ol", "h1", "h2", "h3", "h4"]):
        block.insert_after("\n")
    text = html_lib.unescape(soup.get_text())
    text = text.replace("\xa0", " ").replace("​", "")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    text = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def drop_boilerplate(text: str) -> str:
    """Remove paragraphs (blank-line separated) that contain a known legal phrase."""
    keep = [p for p in text.split("\n\n") if not any(b in p.lower() for b in BOILERPLATE)]
    return "\n\n".join(keep).strip()


def extract_pay(text: str) -> str:
    """'USA, CA, SAN FRANCISCO - 127,100.00 - 185,000.00 USD annually' -> '127,100 - 185,000 USD'."""
    match = PAY_RE.search(text)
    if not match:
        return ""
    low, high = (m.split(".")[0] for m in match.group(2, 3))
    return f"{low} - {high} {match.group(4)}"


def dedupe_locations(locations: list[str]) -> list[str]:
    """amazon.jobs often lists one city twice ('USA, CA, SAN FRANCISCO' and
    'USA, CA, San Francisco'); keep the first of each, ignoring case."""
    seen, out = set(), []
    for loc in locations:
        key = " ".join(loc.lower().split())
        if key and key not in seen:
            seen.add(key)
            out.append(" ".join(loc.split()))
    return out


def clean_job(raw: dict) -> dict:
    """Map a raw crawled job to the cleaned fields stored in the jobs table."""
    description = html_to_text(raw.get("description_html", ""))
    basic = html_to_text(raw.get("basic_qualifications_html", ""))
    preferred = html_to_text(raw.get("preferred_qualifications_html", ""))
    return {
        "job_id": str(raw["job_id"]),
        "url": raw.get("url", ""),
        "title": " ".join(raw.get("title", "").split()),
        "company": raw.get("company", ""),
        "location": "; ".join(dedupe_locations(raw.get("locations", []))),
        "category": raw.get("category", ""),
        "posted": raw.get("posted", ""),
        "pay_range": extract_pay(description + "\n" + preferred),
        "description": drop_boilerplate(description),
        "basic_qualifications": drop_boilerplate(basic),
        "preferred_qualifications": drop_boilerplate(preferred),
    }


def job_text(job: dict, max_chars: int = MAX_LLM_CHARS) -> str:
    """The text the LLM sees: header lines plus the three sections, cut to max_chars."""
    parts = [
        f"Title: {job['title']}",
        f"Company/team: {job.get('company', '')}",
        f"Location: {job.get('location', '')}",
        f"Category: {job.get('category', '')}",
        "",
        "Description:\n" + job.get("description", ""),
        "Basic qualifications:\n" + job.get("basic_qualifications", ""),
        "Preferred qualifications:\n" + job.get("preferred_qualifications", ""),
    ]
    text = "\n".join(parts)
    return text if len(text) <= max_chars else text[:max_chars].rsplit(" ", 1)[0] + " ..."
