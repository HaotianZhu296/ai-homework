"""Crawl public job postings from amazon.jobs with Playwright.

Search result pages give the job links; each job page is then opened and parsed.
Parsing is done on the HTML string with BeautifulSoup (parse_search_page and
parse_job_page), so it can be tested on saved pages without a browser.

The crawler is deliberately small and polite: a delay between page loads, a hard
cap on the number of jobs, a timeout per page and a few retries with backoff.
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from urllib.parse import urlencode, urljoin

from bs4 import BeautifulSoup

BASE_URL = "https://www.amazon.jobs"
SEARCH_URL = f"{BASE_URL}/en/search"
PAGE_SIZE = 10
RAW_FILE = Path(__file__).resolve().parent / "data" / "raw_jobs.json"
USER_AGENT = "JobGPT-coursework-crawler/1.0 (small sample, 1 request per ~2s)"


def search_url(query: str, offset: int = 0, country: str = "USA") -> str:
    params = {"base_query": query, "country": country, "offset": offset,
              "result_limit": PAGE_SIZE, "sort": "relevant"}
    return f"{SEARCH_URL}?{urlencode(params)}"


def job_id_from_url(url: str) -> str | None:
    match = re.search(r"/jobs/(\d+)", url)
    return match.group(1) if match else None


def parse_search_page(html: str) -> list[dict]:
    """Return one {job_id, url, title, posted} per job tile, in page order, no duplicates."""
    soup = BeautifulSoup(html, "html.parser")
    jobs, seen = [], set()
    for link in soup.select("a.job-link, h3.job-title a, a[href*='/en/jobs/']"):
        url = urljoin(BASE_URL, link.get("href", ""))
        job_id = job_id_from_url(url)
        if not job_id or job_id in seen:
            continue
        seen.add(job_id)
        tile = link.find_parent(class_="job-tile")
        posted = tile.select_one(".posting-date") if tile else None
        jobs.append({
            "job_id": job_id,
            "url": url.split("?")[0],
            "title": link.get_text(strip=True),
            "posted": " ".join(posted.get_text(" ", strip=True).removeprefix("Posted ").split()) if posted else "",
        })
    return jobs


def parse_job_page(html: str, url: str) -> dict:
    """Pull the fields of one job page into a dict. Section bodies stay as raw HTML;
    preprocess.py turns them into clean text later."""
    soup = BeautifulSoup(html, "html.parser")
    title = soup.select_one("h1.title")
    meta = soup.select_one(".details-line .meta") or soup.select_one("p.meta")
    meta_text = meta.get_text(" ", strip=True) if meta else ""
    # "Job ID: 10573768 | Twitch Interactive, Inc. - D48"
    company = meta_text.split("|", 1)[1].strip() if "|" in meta_text else ""

    sections = {}
    for section in soup.select("#job-detail-body div.section"):
        heading = section.find("h2")
        if heading is None:
            continue
        name = heading.get_text(strip=True).lower()
        heading.extract()
        sections[name] = section.decode_contents().strip()

    locations = [li.get_text(" ", strip=True)
                 for li in soup.select(".association.location-icon .association-content li")]
    category = soup.select_one(".association.job-category-icon .association-content")
    return {
        "job_id": job_id_from_url(url) or re.sub(r"\D", "", meta_text)[:12],
        "url": url,
        "title": title.get_text(strip=True) if title else "",
        "company": company,
        "locations": locations,
        "category": category.get_text(" ", strip=True) if category else "",
        "description_html": sections.get("description", ""),
        "basic_qualifications_html": sections.get("basic qualifications", ""),
        "preferred_qualifications_html": sections.get("preferred qualifications", ""),
    }


def with_retries(action: Callable[[], str], retries: int = 3, backoff: float = 2.0,
                 sleep: Callable[[float], None] = time.sleep) -> str:
    """Run action(); on an exception wait backoff, 2*backoff, ... and try again.
    After `retries` failed attempts the last exception is raised."""
    for attempt in range(1, retries + 1):
        try:
            return action()
        except Exception:
            if attempt == retries:
                raise
            sleep(backoff * 2 ** (attempt - 1))
    raise ValueError("retries must be >= 1")


def load_raw(path: Path = RAW_FILE) -> list[dict]:
    return json.loads(path.read_text()) if path.exists() else []


def save_raw(jobs: list[dict], path: Path = RAW_FILE) -> list[dict]:
    """Merge with what is already in the file (keyed by job_id) and write it back."""
    merged = {job["job_id"]: job for job in load_raw(path)}
    merged.update({job["job_id"]: job for job in jobs})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(list(merged.values()), indent=2, ensure_ascii=False))
    return list(merged.values())


def crawl(queries: list[str], limit: int = 15, delay: float = 2.0, timeout: float = 30.0,
          retries: int = 3, headless: bool = True, log: Callable[[str], None] = print) -> list[dict]:
    """Crawl up to `limit` jobs in total, split evenly over `queries`.

    Returns the parsed jobs; failed pages are logged and skipped.
    """
    from playwright.sync_api import sync_playwright

    per_query = max(1, -(-limit // len(queries)))  # ceil
    jobs: list[dict] = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=headless)
        page = browser.new_page(user_agent=USER_AGENT)
        page.set_default_timeout(timeout * 1000)

        def load(url: str, wait_for: str) -> str:
            def attempt() -> str:
                page.goto(url, wait_until="domcontentloaded")
                page.wait_for_selector(wait_for)
                return page.content()
            html = with_retries(attempt, retries=retries)
            time.sleep(delay)  # be polite between page loads
            return html

        listings: list[dict] = []
        seen: set[str] = set()
        for query in queries:
            found, offset = 0, 0
            while found < per_query and len(listings) < limit and offset < 10 * PAGE_SIZE:
                url = search_url(query, offset)
                try:
                    tiles = parse_search_page(load(url, "div.job-tile"))
                except Exception as exc:
                    log(f"search failed: {url}: {type(exc).__name__}: {exc}")
                    break
                if not tiles:
                    break
                for tile in tiles:
                    if tile["job_id"] in seen or found >= per_query or len(listings) >= limit:
                        continue
                    seen.add(tile["job_id"])
                    listings.append({**tile, "query": query})
                    found += 1
                offset += PAGE_SIZE
            log(f"query {query!r}: {found} job links")

        for i, listing in enumerate(listings, 1):
            try:
                job = parse_job_page(load(listing["url"], "#job-detail-body"), listing["url"])
            except Exception as exc:
                log(f"[{i}/{len(listings)}] failed {listing['url']}: {type(exc).__name__}: {exc}")
                continue
            job.update(posted=listing["posted"], query=listing["query"],
                       crawled_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
            jobs.append(job)
            log(f"[{i}/{len(listings)}] {job['job_id']} {job['title']}")
        browser.close()
    return jobs
