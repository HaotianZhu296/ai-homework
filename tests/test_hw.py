"""Unit tests. Fake chat models, a fake embedder and saved amazon.jobs pages only:
no key, no network, no browser."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy import func, select

import classifier
import crawler
import db
import jobgpt
import preprocess
import search
from conftest import SAMPLE_JOBS, FakeChat, FakeEmbedder, analysis, seed
from llm import HashingEmbedder, OpenAIEmbedder, make_embedder, tokenize

GOOD = json.dumps({"level": "mid", "department": "AWS EC2", "skills": ["Java", "AWS"],
                   "work_model": "hybrid", "summary": "Builds EC2 services."})
JOB_URL = "https://www.amazon.jobs/en/jobs/10573768/software-engineer-i"


# ---------------------------------------------------------------- crawler parsing

def test_parse_search_page_lists_jobs_in_order_without_duplicates(search_html):
    jobs = crawler.parse_search_page(search_html)
    assert [j["job_id"] for j in jobs] == ["10573768", "10583518", "10608848"]
    assert jobs[0]["url"] == JOB_URL
    assert jobs[1]["title"] == "Principal Software Engineer"
    assert jobs[0]["posted"] == "October 8, 2026"  # double space in the page collapsed


def test_parse_job_page_fields(job_html):
    job = crawler.parse_job_page(job_html, JOB_URL)
    assert job["job_id"] == "10573768"
    assert job["title"] == "Software Engineer I"
    assert job["company"] == "Twitch Interactive, Inc. - D48"
    assert job["locations"] == ["USA, CA, San Francisco"]
    assert job["category"] == "Software Development"
    assert "Twitch" in job["description_html"]
    assert "React Native" in job["preferred_qualifications_html"]
    assert job["basic_qualifications_html"]


def test_parse_job_page_missing_parts_gives_empty_strings():
    job = crawler.parse_job_page("<html><body><h1 class='title'>X</h1></body></html>",
                                 "https://www.amazon.jobs/en/jobs/42/x")
    assert job["job_id"] == "42" and job["title"] == "X"
    assert job["description_html"] == "" and job["locations"] == [] and job["company"] == ""


def test_search_url_has_query_and_offset():
    url = crawler.search_url("data scientist", offset=20)
    assert url.startswith(crawler.SEARCH_URL) and "base_query=data+scientist" in url and "offset=20" in url


def test_with_retries_succeeds_after_failures():
    calls, waits = [], []

    def flaky():
        calls.append(1)
        if len(calls) < 3:
            raise TimeoutError("slow page")
        return "<html>ok</html>"

    assert crawler.with_retries(flaky, retries=3, backoff=1, sleep=waits.append) == "<html>ok</html>"
    assert len(calls) == 3 and waits == [1, 2]  # exponential backoff


def test_with_retries_raises_after_last_attempt():
    waits = []
    with pytest.raises(TimeoutError):
        crawler.with_retries(lambda: (_ for _ in ()).throw(TimeoutError("down")), retries=2,
                             backoff=0.5, sleep=waits.append)
    assert waits == [0.5]


def test_save_raw_merges_by_job_id(tmp_path):
    path = tmp_path / "raw.json"
    crawler.save_raw([{"job_id": "1", "title": "old"}, {"job_id": "2", "title": "b"}], path)
    merged = crawler.save_raw([{"job_id": "1", "title": "new"}], path)
    assert {j["job_id"]: j["title"] for j in merged} == {"1": "new", "2": "b"}
    assert len(crawler.load_raw(path)) == 2


# ---------------------------------------------------------------- preprocessing

def test_html_to_text_breaks_entities_and_whitespace():
    html = "<p>Hello&nbsp;&amp; welcome</p><br><br><br><br>Line&nbsp;two<script>x=1</script>"
    assert preprocess.html_to_text(html) == "Hello & welcome\n\nLine two"


def test_html_to_text_lists_become_dashes():
    text = preprocess.html_to_text("<ul><li>Python</li><li> SQL </li></ul>")
    assert text.splitlines() == ["- Python", "- SQL"]


def test_html_to_text_empty():
    assert preprocess.html_to_text("") == ""


def test_drop_boilerplate_removes_legal_paragraphs():
    text = "Build things.\n\nAmazon is an equal opportunity employer and ...\n\nUse Java."
    assert preprocess.drop_boilerplate(text) == "Build things.\n\nUse Java."


def test_extract_pay():
    text = "USA, CA, SAN FRANCISCO - 127,100.00 - 185,000.00 USD annually"
    assert preprocess.extract_pay(text) == "127,100 - 185,000 USD"
    assert preprocess.extract_pay("no salary here") == ""


def test_dedupe_locations_ignores_case():
    assert preprocess.dedupe_locations(["USA, CA, SAN FRANCISCO", "USA, CA, San Francisco", "USA, WA, Seattle"]) \
        == ["USA, CA, SAN FRANCISCO", "USA, WA, Seattle"]


def test_clean_job_on_real_page(job_html):
    cleaned = preprocess.clean_job(crawler.parse_job_page(job_html, JOB_URL))
    assert cleaned["pay_range"] == "127,100 - 185,000 USD"
    assert "<" not in cleaned["description"] and "&nbsp;" not in cleaned["description"]
    assert "Los Angeles County applicants" not in cleaned["preferred_qualifications"]
    assert "React Native experience" in cleaned["preferred_qualifications"]


def test_job_text_is_capped():
    job = {"title": "T", "description": "word " * 5000}
    text = preprocess.job_text(job, max_chars=500)
    assert len(text) <= 504 and text.startswith("Title: T") and text.endswith("...")


# ---------------------------------------------------------------- JSON parsing

@pytest.mark.parametrize("reply", [
    GOOD,
    f"```json\n{GOOD}\n```",
    f"```\n{GOOD}\n```",
    f"Sure! Here is the analysis:\n{GOOD}\nLet me know if you need anything else.",
    f"Note {{this}} is not JSON. {GOOD}",
])
def test_extract_json_handles_dirty_replies(reply):
    assert classifier.parse_reply(reply)["department"] == "AWS EC2"


def test_extract_json_braces_inside_strings():
    data = classifier.extract_json('{"summary": "uses {templates} and } braces", "x": 1} trailing')
    assert data["summary"] == "uses {templates} and } braces"


@pytest.mark.parametrize("reply, message", [
    ('{"level": "mid", "department": "AWS", "skills": ["Ja', "truncated"),
    ("I cannot help with that.", "no JSON object"),
    ("", "empty"),
    ("[1, 2, 3]", "no JSON object"),
])
def test_extract_json_errors(reply, message):
    with pytest.raises(classifier.ParseError, match=message):
        classifier.extract_json(reply)


def test_normalize_missing_field_is_an_error():
    with pytest.raises(classifier.ParseError, match="missing field.*summary"):
        classifier.normalize({"level": "mid", "department": "x", "skills": [], "work_model": "remote"})


@pytest.mark.parametrize("level, expected", [
    ("Senior", "senior"), ("junior", "entry"), ("Entry-Level", "entry"), ("Principal", "senior"),
    ("Senior (L6)", "senior"), ("intermediate", "mid"), ("expert-ish", "unknown"), (5, "unknown"),
])
def test_normalize_level(level, expected):
    data = json.loads(GOOD) | {"level": level}
    assert classifier.normalize(data)["level"] == expected


@pytest.mark.parametrize("work_model, expected", [
    ("On-site", "onsite"), ("REMOTE", "remote"), ("Hybrid (3 days in office)", "hybrid"),
    ("in office", "onsite"), ("flexible", "unknown"),
])
def test_normalize_work_model(work_model, expected):
    data = json.loads(GOOD) | {"work_model": work_model}
    assert classifier.normalize(data)["work_model"] == expected


def test_normalize_skills_and_key_spelling():
    data = {"Level": "mid", "Department": "  AWS   EC2 ", "skills": "Python, SQL; python\n- Java",
            "work-model": "remote", "summary": "  Does   things. "}
    out = classifier.normalize(data)
    assert out["skills"] == ["Python", "SQL", "Java"]  # split, stripped, de-duplicated
    assert out["department"] == "AWS EC2" and out["summary"] == "Does things."
    assert out["work_model"] == "remote"


def test_normalize_drops_non_string_skills_and_caps_length():
    out = classifier.normalize(json.loads(GOOD) | {"skills": ["Go", None, {"x": 1}, *[f"s{i}" for i in range(30)]]})
    assert out["skills"][0] == "Go" and len(out["skills"]) == classifier.MAX_SKILLS


# ---------------------------------------------------------------- classify + retries

def test_classify_first_try():
    chat = FakeChat(GOOD)
    result = classifier.classify("job text", chat)
    assert result.ok and result.attempts == 1 and result.error is None
    assert chat.calls[0][0]["role"] == "system" and "job text" in chat.calls[0][1]["content"]


def test_classify_retries_with_error_message():
    chat = FakeChat("not json at all", '{"level": "mid"}', GOOD)
    result = classifier.classify("job", chat, retries=3)
    assert result.ok and result.attempts == 3
    second, third = chat.calls[1], chat.calls[2]
    assert second[-2] == {"role": "assistant", "content": "not json at all"}
    assert "no JSON object" in second[-1]["content"]
    assert "missing field" in third[-1]["content"]


def test_classify_gives_up_without_raising():
    result = classifier.classify("job", FakeChat("nope", "still nope"), retries=2)
    assert not result.ok and result.attempts == 2 and "no JSON object" in result.error
    assert result.raw_replies == ["nope", "still nope"]


def test_classify_survives_api_errors():
    result = classifier.classify("job", FakeChat(ConnectionError("timeout"), GOOD), retries=2)
    assert result.ok and result.attempts == 2
    failed = classifier.classify("job", FakeChat(ConnectionError("timeout")), retries=1)
    assert not failed.ok and "API error: ConnectionError" in failed.error


# ---------------------------------------------------------------- database

def test_upsert_job_is_idempotent(session, raw_jobs):
    for _ in range(2):
        new, updated = jobgpt.load_jobs_into_db(session, raw_jobs)
    assert (new, updated) == (0, len(raw_jobs))
    assert session.scalar(select(func.count(db.Job.id))) == len(raw_jobs)


def test_upsert_job_updates_fields(session):
    db.upsert_job(session, {"job_id": "9", "url": "u", "title": "Old"})
    job, created = db.upsert_job(session, {"job_id": "9", "url": "u", "title": "New"})
    assert not created and job.title == "New"


def test_save_analysis_replaces_and_records_errors(session):
    job, _ = db.upsert_job(session, {"job_id": "7", "url": "u", "title": "T"})
    db.save_analysis(session, job, None, model="m", attempts=3, error="bad json")
    assert db.stats(session)["failed"] == 1 and db.jobs_needing_analysis(session) == [job]
    db.save_analysis(session, job, analysis("senior"), model="m", attempts=1, error=None)
    session.commit()
    assert session.scalar(select(func.count(db.Analysis.id))) == 1
    assert job.analysis.level == "senior" and db.jobs_needing_analysis(session) == []


def test_embeddings_unique_per_job_and_embedder(seeded):
    assert search.index_embeddings(seeded, FakeEmbedder()) == len(SAMPLE_JOBS)
    assert search.index_embeddings(seeded, FakeEmbedder()) == 0  # unchanged text: nothing to do
    search.index_embeddings(seeded, HashingEmbedder(dim=64))  # a second embedder adds its own rows
    assert seeded.scalar(select(func.count(db.Embedding.id))) == 2 * len(SAMPLE_JOBS)


def test_changed_job_text_is_reembedded(seeded):
    search.index_embeddings(seeded, FakeEmbedder())
    job = seeded.scalar(select(db.Job).where(db.Job.job_id == "1"))
    job.title = "Data Engineer"
    seeded.commit()
    assert search.index_embeddings(seeded, FakeEmbedder()) == 1


def test_stats(seeded):
    s = db.stats(seeded)
    assert s["jobs"] == 4 and s["analyzed"] == 4 and s["failed"] == 0
    assert s["levels"] == {"senior": 2, "mid": 1, "entry": 1}
    assert s["top_skills"]["SQL"] == 2


# ---------------------------------------------------------------- pipeline

def test_analyze_jobs_counts_and_is_rerunnable(session, raw_jobs):
    jobgpt.load_jobs_into_db(session, raw_jobs)
    chat = FakeChat(GOOD, "garbage", "garbage", f"```json\n{GOOD}\n```")
    counts = jobgpt.analyze_jobs(session, chat, "fake", retries=2, log=lambda _: None)
    assert counts == {"tried": 3, "ok": 2, "failed": 1, "retried": 1}
    # Second run only retries the failed job.
    counts = jobgpt.analyze_jobs(session, FakeChat(GOOD), "fake", retries=2, log=lambda _: None)
    assert counts["tried"] == 1 and db.stats(session)["analyzed"] == 3


def test_cli_analyze_and_search(tmp_path, capsys):
    url = f"sqlite:///{tmp_path / 'cli.db'}"
    raw = str(Path(__file__).parent / "fixtures" / "raw_jobs_sample.json")
    args = jobgpt.build_parser().parse_args(["--db", url, "analyze", "--raw", raw])
    jobgpt.cmd_analyze(args, chat=FakeChat(GOOD, GOOD, GOOD), embedder=FakeEmbedder())
    out = capsys.readouterr().out
    assert "3 ok, 0 failed" in out and "fake-3" in out
    args = jobgpt.build_parser().parse_args(["--db", url, "search", "data scientist", "-k", "1"])
    args.func(args)
    assert "Data Scientist III" in capsys.readouterr().out


# ---------------------------------------------------------------- search

def test_tokenize_keeps_tech_names_and_folds_plurals():
    assert tokenize("C++ and Node.js engineers, models; policies") == ["c++", "node.js", "engineer", "model", "policy"]


def test_keyword_search_ranks_title_and_skill_matches(seeded):
    hits = search.keyword_search(seeded, "machine learning statistics")
    assert hits[0].job.job_id == "2" and set(hits[0].matched) == {"machine", "learning", "statistic"}
    assert all(h.score > 0 for h in hits) and "3" not in [h.job.job_id for h in hits]


def test_keyword_search_title_beats_body(session):
    seed(session, [
        ("a", "Android Engineer", "Build the shopping app with Kotlin.", None),
        ("b", "Kotlin Engineer", "Build the shopping app for Android.", None),
    ])
    assert [h.job.job_id for h in search.keyword_search(session, "kotlin")] == ["b", "a"]


def test_keyword_search_filters(seeded):
    f = search.Filters(levels=["senior"])
    assert {h.job.job_id for h in search.keyword_search(seeded, "sql", f)} == {"2", "3"}
    f = search.Filters(levels=["senior"], work_models=["hybrid"])
    assert [h.job.job_id for h in search.keyword_search(seeded, "sql", f)] == ["2"]
    f = search.Filters(departments=["alexa"])
    assert [h.job.job_id for h in search.keyword_search(seeded, "sql", f)] == ["3"]


def test_keyword_search_no_terms_or_no_match(seeded):
    assert search.keyword_search(seeded, "the and of") == []
    assert search.keyword_search(seeded, "zebra") == []


def test_semantic_search_orders_by_cosine(seeded):
    emb = FakeEmbedder()
    search.index_embeddings(seeded, emb)
    assert search.semantic_search(seeded, "product roadmap launch", emb)[0].job.job_id == "3"
    hits = search.semantic_search(seeded, "statistics and machine learning with sql", emb)
    assert hits[0].job.job_id == "2"
    assert [h.score for h in hits] == sorted((h.score for h in hits), reverse=True)


def test_semantic_search_respects_filters_and_k(seeded):
    emb = FakeEmbedder()
    search.index_embeddings(seeded, emb)
    hits = search.semantic_search(seeded, "backend software engineer", emb, search.Filters(levels=["entry"]))
    assert [h.job.job_id for h in hits] == ["4"]
    assert len(search.semantic_search(seeded, "software", emb, k=2)) == 2


def test_semantic_search_without_embeddings_is_empty(seeded):
    assert search.semantic_search(seeded, "anything", FakeEmbedder()) == []


def test_hashing_embedder_similarity():
    emb = HashingEmbedder(dim=512)
    a, b, c = emb.embed(["python machine learning", "machine learning in python", "warehouse forklift"])
    dot = lambda x, y: sum(i * j for i, j in zip(x, y))
    assert abs(dot(a, a) - 1) < 1e-9 and dot(a, b) > 0.5 > abs(dot(a, c))
    assert emb.embed(["python machine learning"])[0] == a  # deterministic


def test_hashing_semantic_search_end_to_end(seeded):
    emb = HashingEmbedder()
    search.index_embeddings(seeded, emb)
    assert search.semantic_search(seeded, "product roadmap stakeholder", emb)[0].job.job_id == "3"


def test_hybrid_combines_both(seeded):
    emb = FakeEmbedder()
    search.index_embeddings(seeded, emb)
    hits = search.hybrid_search(seeded, "java distributed backend", emb, k=4)
    assert hits[0].job.job_id == "1" and hits[0].matched and 0 <= hits[-1].score <= hits[0].score <= 1


def test_search_dispatch_rejects_unknown_mode(seeded):
    with pytest.raises(ValueError):
        search.search(seeded, "x", "fuzzy", FakeEmbedder())


def test_make_embedder_offline_and_configured(monkeypatch):
    assert isinstance(make_embedder(), HashingEmbedder)
    monkeypatch.setenv("EMBEDDING_API_KEY", "test-key")
    monkeypatch.setenv("EMBEDDING_MODEL", "text-embedding-3-small")
    emb = make_embedder()
    assert isinstance(emb, OpenAIEmbedder) and emb.name == "openai:text-embedding-3-small"


# ---------------------------------------------------------------- Streamlit UI

@pytest.fixture
def app_db(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'app.db'}"
    monkeypatch.setenv("JOBGPT_DB_URL", url)
    return url


def run_app():
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_file(str(Path(__file__).parent.parent / "app.py"), default_timeout=30)
    return at.run()


def seeded_app_db(url):
    session = db.make_session_factory(url)()
    seed(session)
    search.index_embeddings(session, HashingEmbedder())
    session.close()


def test_app_empty_database(app_db):
    at = run_app()
    assert not at.exception
    assert "database is empty" in at.info[0].value


def test_app_sidebar_stats_and_keyword_search(app_db):
    seeded_app_db(app_db)
    at = run_app()
    assert not at.exception
    metrics = {m.label: m.value for m in at.sidebar.metric}
    assert metrics["Jobs"] == "4" and metrics["Analyzed"] == "4" and metrics["Embedded"] == "4"
    at.text_input(key="query").input("machine learning").run()
    titles = [md.value for md in at.markdown if md.value.startswith("####")]
    assert titles and "Data Scientist, Ads" in titles[0]
    assert any("Matched words" in c.value for c in at.caption)
    assert any(":blue-badge[senior]" in md.value for md in at.markdown)


def test_app_semantic_mode_and_filter(app_db):
    seeded_app_db(app_db)
    at = run_app()
    at.radio(key="mode").set_value("semantic")
    at.multiselect(key="levels").set_value(["entry"])
    at.text_input(key="query").input("software engineer python").run()
    assert not at.exception
    titles = [md.value for md in at.markdown if md.value.startswith("####")]
    assert len(titles) == 1 and "Software Development Engineer I" in titles[0]


def test_app_recommend_from_resume(app_db):
    seeded_app_db(app_db)
    at = run_app()
    at.text_area(key="profile").input("I own product roadmaps, work with stakeholders and launch features.")
    at.button(key="recommend").click().run()
    assert not at.exception
    titles = [md.value for md in at.markdown if md.value.startswith("####")]
    assert titles and "Product Manager" in titles[0]


def test_app_no_results_warning(app_db):
    seeded_app_db(app_db)
    at = run_app()
    at.text_input(key="query").input("zebra").run()
    assert "No matching jobs" in at.warning[0].value
