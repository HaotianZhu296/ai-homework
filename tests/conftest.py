"""Shared fixtures: an in-memory or temp-file database, fake chat models and a fake embedder.
Nothing here needs a key or the network."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import db

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def offline_env(monkeypatch):
    """No test may pick up real keys from .env (load_dotenv never overrides a set variable)."""
    for name in ("OPENAI_API_KEY", "EMBEDDING_API_KEY", "OPENAI_BASE_URL", "EMBEDDING_BASE_URL"):
        monkeypatch.setenv(name, "")


class FakeChat:
    """Returns queued replies in order; an Exception in the queue is raised instead."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls: list[list[dict]] = []

    def __call__(self, messages):
        self.calls.append(messages)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


class FakeEmbedder:
    """3-d vectors from topic words: [software, data, product]. Lets tests check
    similarity ranking with vectors whose order is obvious."""

    name = "fake-3"
    TOPICS = (("software", "backend", "engineer", "java", "distributed"),
              ("data", "statistics", "machine", "learning", "sql"),
              ("product", "roadmap", "customer", "stakeholder", "launch"))

    def embed(self, texts):
        out = []
        for text in texts:
            low = text.lower()
            out.append([float(sum(low.count(w) for w in words)) for words in self.TOPICS])
        return out


def analysis(level="mid", department="AWS", skills=("Python",), work_model="onsite",
             summary="Builds things."):
    return {"level": level, "department": department, "skills": list(skills),
            "work_model": work_model, "summary": summary}


SAMPLE_JOBS = [
    ("1", "Software Engineer II, EC2", "Build distributed backend services in Java on AWS EC2.",
     analysis("mid", "AWS EC2", ["Java", "Distributed systems", "AWS"], "onsite",
              "Builds distributed backend services for EC2.")),
    ("2", "Data Scientist, Ads", "Use statistics, SQL and machine learning to measure ad campaigns.",
     analysis("senior", "Amazon Ads", ["Python", "SQL", "Machine learning", "Statistics"], "hybrid",
              "Builds machine learning models that measure ad performance.")),
    ("3", "Product Manager - Tech, Alexa", "Own the product roadmap and launch features with customer focus.",
     analysis("senior", "Alexa", ["Roadmapping", "Stakeholder management", "SQL"], "onsite",
              "Owns the roadmap and launches for Alexa features.")),
    ("4", "Software Development Engineer I", "Entry level software engineer writing Python and Java services.",
     analysis("entry", "Amazon Stores", ["Python", "Java"], "remote",
              "Writes and ships backend services as a new graduate engineer.")),
]


def seed(session, jobs=SAMPLE_JOBS):
    """Insert the sample jobs with their analyses."""
    for job_id, title, description, result in jobs:
        job, _ = db.upsert_job(session, {"job_id": job_id, "url": f"https://www.amazon.jobs/en/jobs/{job_id}/x",
                                         "title": title, "location": "USA, WA, Seattle",
                                         "category": "Software Development", "description": description})
        if result is not None:
            db.save_analysis(session, job, result, model="fake", attempts=1, error=None)
    session.commit()


@pytest.fixture
def session():
    s = db.make_session_factory("sqlite://")()
    yield s
    s.close()


@pytest.fixture
def seeded(session):
    seed(session)
    return session


@pytest.fixture
def job_html():
    return (FIXTURES / "amazon_job.html").read_text()


@pytest.fixture
def search_html():
    return (FIXTURES / "amazon_search.html").read_text()


@pytest.fixture
def raw_jobs():
    return json.loads((FIXTURES / "raw_jobs_sample.json").read_text())
