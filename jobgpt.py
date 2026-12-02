"""JobGPT command line: crawl -> analyze -> search.

    python jobgpt.py crawl --query "software engineer" --query "data scientist" --limit 15
    python jobgpt.py analyze [--limit N] [--retries 3]
    python jobgpt.py search "python distributed systems" --mode keyword|semantic|hybrid
    python jobgpt.py stats
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Callable

from sqlalchemy.orm import Session

import classifier
import crawler
import db
import preprocess
import search
from llm import ChatFn, Embedder, chat_model_name, make_chat, make_embedder


def load_jobs_into_db(session: Session, raw_jobs: list[dict]) -> tuple[int, int]:
    """Clean every raw job and upsert it. Returns (new, updated)."""
    new = updated = 0
    for raw in raw_jobs:
        _, created = db.upsert_job(session, preprocess.clean_job(raw), raw)
        new, updated = new + created, updated + (not created)
    session.commit()
    return new, updated


def analyze_jobs(session: Session, chat: ChatFn, model: str, limit: int | None = None,
                 retries: int = 3, log: Callable[[str], None] = print) -> dict:
    """Classify jobs that have no analysis yet (or whose last one failed)."""
    todo = db.jobs_needing_analysis(session)[:limit]
    counts = {"tried": len(todo), "ok": 0, "failed": 0, "retried": 0}
    for i, job in enumerate(todo, 1):
        start = time.perf_counter()
        result = classifier.classify(preprocess.job_text(vars_of(job)), chat, retries=retries)
        db.save_analysis(session, job, result.analysis, model=model, attempts=result.attempts, error=result.error)
        session.commit()
        counts["ok" if result.ok else "failed"] += 1
        counts["retried"] += result.attempts > 1
        status = (f"{result.analysis['level']}/{result.analysis['work_model']}/{result.analysis['department']}"
                  if result.ok else f"FAILED: {result.error}")
        log(f"[{i}/{len(todo)}] {job.job_id} {job.title[:50]:<50} {time.perf_counter() - start:5.1f}s "
            f"attempts={result.attempts} {status}")
    return counts


def vars_of(job: db.Job) -> dict:
    return {name: getattr(job, name) for name in db.JOB_FIELDS}


def print_hits(hits: list[search.SearchHit], out=print) -> None:
    if not hits:
        out("  (no results)")
    for rank, hit in enumerate(hits, 1):
        job, a = hit.job, hit.job.analysis
        out(f"{rank:>2}. [{hit.score:.3f}] {job.title}  ({job.location})")
        if a is not None and not a.error:
            out(f"      {a.level} | {a.work_model} | {a.department} | skills: {', '.join(a.skills[:6])}")
        if hit.matched:
            out(f"      matched: {', '.join(hit.matched)}")
        out(f"      {job.url}")


def cmd_crawl(args) -> None:
    jobs = crawler.crawl(args.query, limit=args.limit, delay=args.delay, timeout=args.timeout,
                         retries=args.retries, headless=not args.headed)
    out = Path(args.out)
    all_jobs = crawler.save_raw(jobs, out)
    shown = out.relative_to(Path.cwd()) if out.is_relative_to(Path.cwd()) else out.name
    print(f"crawled {len(jobs)} jobs; {shown} now holds {len(all_jobs)}")


def cmd_analyze(args, chat: ChatFn | None = None, embedder: Embedder | None = None) -> None:
    session = db.make_session_factory(args.db)()
    raw_jobs = crawler.load_raw(Path(args.raw))
    new, updated = load_jobs_into_db(session, raw_jobs)
    print(f"jobs: {len(raw_jobs)} in {Path(args.raw).name} -> {new} new, {updated} updated")
    if not args.skip_llm:
        chat = chat or make_chat()
        counts = analyze_jobs(session, chat, chat_model_name(), args.limit, args.retries)
        print(f"LLM analysis: {counts['ok']} ok, {counts['failed']} failed, "
              f"{counts['retried']} needed a retry (of {counts['tried']} tried)")
    embedder = embedder or make_embedder()
    n = search.index_embeddings(session, embedder)
    print(f"embeddings ({embedder.name}): {n} jobs (re)embedded")
    print(json.dumps(db.stats(session), indent=2))


def cmd_search(args, embedder: Embedder | None = None) -> None:
    session = db.make_session_factory(args.db)()
    filters = search.Filters(levels=args.level, work_models=args.work_model, departments=args.department)
    embedder = embedder or make_embedder()
    print(f"query: {args.query!r}  mode: {args.mode}  embedder: {embedder.name}")
    print_hits(search.search(session, args.query, args.mode, embedder, filters, args.k))


def cmd_stats(args) -> None:
    print(json.dumps(db.stats(db.make_session_factory(args.db)()), indent=2))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="JobGPT: crawl, analyze and search Amazon job postings")
    parser.add_argument("--db", default=None, help="SQLAlchemy URL (default: sqlite jobgpt.db or $JOBGPT_DB_URL)")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("crawl", help="crawl amazon.jobs with Playwright into data/raw_jobs.json")
    p.add_argument("--query", action="append", required=True, help="search phrase (repeatable)")
    p.add_argument("--limit", type=int, default=15, help="max jobs in total")
    p.add_argument("--delay", type=float, default=2.0, help="seconds to wait after each page load")
    p.add_argument("--timeout", type=float, default=30.0, help="seconds per page load")
    p.add_argument("--retries", type=int, default=3)
    p.add_argument("--headed", action="store_true", help="show the browser (default: headless)")
    p.add_argument("--out", default=str(crawler.RAW_FILE))
    p.set_defaults(func=cmd_crawl)

    p = sub.add_parser("analyze", help="clean + store jobs, classify with the LLM, build embeddings")
    p.add_argument("--raw", default=str(crawler.RAW_FILE))
    p.add_argument("--limit", type=int, default=None, help="max jobs to send to the LLM")
    p.add_argument("--retries", type=int, default=3, help="LLM attempts per job")
    p.add_argument("--skip-llm", action="store_true", help="only load jobs and embeddings")
    p.set_defaults(func=cmd_analyze)

    p = sub.add_parser("search", help="keyword / semantic / hybrid search")
    p.add_argument("query")
    p.add_argument("--mode", choices=list(search.MODES), default="keyword")
    p.add_argument("-k", type=int, default=5)
    p.add_argument("--level", action="append", default=[], choices=classifier.LEVELS + ("unknown",))
    p.add_argument("--work-model", action="append", default=[], choices=classifier.WORK_MODELS + ("unknown",))
    p.add_argument("--department", action="append", default=[], help="substring of the department")
    p.set_defaults(func=cmd_search)

    p = sub.add_parser("stats", help="counts in the database")
    p.set_defaults(func=cmd_stats)
    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    try:
        args.func(args)
    except RuntimeError as exc:  # e.g. missing API key
        sys.exit(f"error: {exc}")


if __name__ == "__main__":
    main()
