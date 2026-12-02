"""Keyword search (BM25), similarity search (embedding cosine) and a hybrid of both.

All three take the same filters (level / work_model / department) and return
SearchHit objects, best first, so the CLI and the UI treat them the same way.
"""

from __future__ import annotations

import hashlib
import math
from collections import Counter
from dataclasses import dataclass, field

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from db import Job, save_embedding
from llm import Embedder, tokenize

# How much a matching word counts in each part of a job. Title and skills are the
# strongest signal of what the job is; long description text is weakest.
FIELD_WEIGHTS = {"title": 3, "skills": 3, "department": 2, "summary": 1, "body": 1}
BM25_K1, BM25_B = 1.5, 0.75


@dataclass
class Filters:
    levels: list[str] = field(default_factory=list)
    work_models: list[str] = field(default_factory=list)
    departments: list[str] = field(default_factory=list)

    def match(self, job: Job) -> bool:
        a = job.analysis
        if not (self.levels or self.work_models or self.departments):
            return True
        if a is None or a.error:
            return False  # unanalyzed jobs have no level/work model to filter on
        if self.levels and a.level not in self.levels:
            return False
        if self.work_models and a.work_model not in self.work_models:
            return False
        if self.departments and not any(d.lower() in a.department.lower() for d in self.departments):
            return False
        return True


@dataclass
class SearchHit:
    job: Job
    score: float
    matched: list[str] = field(default_factory=list)  # query words found (keyword mode)


def load_jobs(session: Session, filters: Filters | None = None) -> list[Job]:
    jobs = session.scalars(
        select(Job).options(selectinload(Job.analysis), selectinload(Job.embeddings)).order_by(Job.id)
    ).all()
    return [j for j in jobs if (filters or Filters()).match(j)]


def job_fields(job: Job) -> dict[str, str]:
    a = job.analysis if job.analysis is not None and not job.analysis.error else None
    return {
        "title": job.title,
        "skills": " ".join(a.skills) if a else "",
        "department": f"{a.department} {job.category}" if a else job.category,
        "summary": a.summary if a else "",
        "body": "\n".join([job.description, job.basic_qualifications, job.preferred_qualifications]),
    }


def weighted_tokens(job: Job) -> list[str]:
    tokens: list[str] = []
    for name, text in job_fields(job).items():
        tokens.extend(tokenize(text) * FIELD_WEIGHTS[name])
    return tokens


def bm25_scores(query_tokens: list[str], docs: list[list[str]]) -> list[float]:
    """Okapi BM25 of each tokenised doc for the query tokens."""
    if not docs:
        return []
    n = len(docs)
    avg_len = sum(len(d) for d in docs) / n or 1.0
    counts = [Counter(d) for d in docs]
    df = Counter(t for c in counts for t in set(query_tokens) if t in c)
    scores = []
    for doc, tf in zip(docs, counts):
        score = 0.0
        for term in set(query_tokens):
            if term not in tf:
                continue
            idf = math.log(1 + (n - df[term] + 0.5) / (df[term] + 0.5))
            norm = tf[term] + BM25_K1 * (1 - BM25_B + BM25_B * len(doc) / avg_len)
            score += idf * tf[term] * (BM25_K1 + 1) / norm
        scores.append(score)
    return scores


def keyword_search(session: Session, query: str, filters: Filters | None = None, k: int = 10) -> list[SearchHit]:
    """BM25 over title, skills, department, summary and description, with field weights.
    Jobs that contain none of the query words are left out."""
    terms = tokenize(query)
    jobs = load_jobs(session, filters)
    if not terms or not jobs:
        return []
    docs = [weighted_tokens(j) for j in jobs]
    hits = [
        SearchHit(job, score, [t for t in dict.fromkeys(terms) if t in set(doc)])
        for job, doc, score in zip(jobs, docs, bm25_scores(terms, docs))
        if score > 0
    ]
    return sorted(hits, key=lambda h: (-h.score, h.job.id))[:k]


def embedding_text(job: Job) -> str:
    """The text that gets embedded for a job: the LLM fields first, then the posting."""
    a = job.analysis if job.analysis is not None and not job.analysis.error else None
    head = [job.title, job.category]
    if a:
        head += [f"{a.level} level", a.department, a.work_model, ", ".join(a.skills), a.summary]
    # Qualifications say what the job needs; the long description is mostly team
    # pitch, so only its start is kept to stop it from drowning out the rest.
    body = "\n".join([job.basic_qualifications, job.preferred_qualifications, job.description[:600]])
    return "\n".join(head) + "\n" + body


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def index_embeddings(session: Session, embedder: Embedder, batch: int = 32) -> int:
    """Embed every job whose text changed or that has no vector for this embedder yet."""
    todo = []
    for job in load_jobs(session):
        text = embedding_text(job)
        digest = text_hash(text)
        current = next((e for e in job.embeddings if e.embedder == embedder.name), None)
        if current is None or current.text_hash != digest:
            todo.append((job, text, digest))
    for start in range(0, len(todo), batch):
        chunk = todo[start:start + batch]
        for (job, _, digest), vector in zip(chunk, embedder.embed([t for _, t, _ in chunk])):
            save_embedding(session, job, embedder.name, vector, digest)
    session.commit()
    return len(todo)


def cosine_matrix(query: np.ndarray, matrix: np.ndarray) -> np.ndarray:
    q = query / (np.linalg.norm(query) or 1.0)
    norms = np.linalg.norm(matrix, axis=1)
    norms[norms == 0] = 1.0
    return matrix @ q / norms


def idf_weights(matrix: np.ndarray) -> np.ndarray:
    """IDF per dimension for sparse (hashing) vectors: a bucket used by every job,
    like the one "experience" lands in, gets a low weight. Computed from the stored
    vectors themselves, so the offline embedder needs no fitted vocabulary. Not used
    for dense model embeddings, where every dimension is non-zero."""
    df = np.count_nonzero(matrix, axis=0)
    return np.log((1 + len(matrix)) / (1 + df)) + 1.0


def semantic_search(session: Session, query: str, embedder: Embedder, filters: Filters | None = None,
                    k: int = 10) -> list[SearchHit]:
    """Cosine similarity between the query vector and each job's stored vector (top k).
    With the offline hashing embedder the vectors are IDF-weighted first (TF-IDF cosine)."""
    if not query.strip():
        return []
    pairs = [(job, e) for job in load_jobs(session, filters)
             for e in job.embeddings if e.embedder == embedder.name]
    if not pairs:
        return []
    matrix = np.array([e.vector for _, e in pairs], dtype=float)
    query_vec = np.array(embedder.embed([query])[0], dtype=float)
    if getattr(embedder, "sparse", False):
        weights = idf_weights(matrix)
        matrix, query_vec = matrix * weights, query_vec * weights
    scores = cosine_matrix(query_vec, matrix)
    hits = [SearchHit(job, float(s)) for (job, _), s in zip(pairs, scores)]
    return sorted(hits, key=lambda h: (-h.score, h.job.id))[:k]


def _minmax(hits: list[SearchHit]) -> dict[int, float]:
    if not hits:
        return {}
    low, high = min(h.score for h in hits), max(h.score for h in hits)
    return {h.job.id: (h.score - low) / (high - low) if high > low else 1.0 for h in hits}


def hybrid_search(session: Session, query: str, embedder: Embedder, filters: Filters | None = None,
                  k: int = 10, alpha: float = 0.5) -> list[SearchHit]:
    """alpha * semantic + (1 - alpha) * keyword, each min-max scaled to [0, 1] first."""
    pool = max(k * 3, 30)
    kw = keyword_search(session, query, filters, pool)
    sem = semantic_search(session, query, embedder, filters, pool)
    kw_norm, sem_norm = _minmax(kw), _minmax(sem)
    by_id = {h.job.id: h for h in sem + kw}
    matched = {h.job.id: h.matched for h in kw}
    hits = [
        SearchHit(job=h.job, score=alpha * sem_norm.get(i, 0.0) + (1 - alpha) * kw_norm.get(i, 0.0),
                  matched=matched.get(i, []))
        for i, h in by_id.items()
    ]
    return sorted(hits, key=lambda h: (-h.score, h.job.id))[:k]


MODES = {"keyword": "Keyword (BM25)", "semantic": "Semantic (embeddings)", "hybrid": "Hybrid"}


def search(session: Session, query: str, mode: str, embedder: Embedder, filters: Filters | None = None,
           k: int = 10) -> list[SearchHit]:
    if mode == "keyword":
        return keyword_search(session, query, filters, k)
    if mode == "semantic":
        return semantic_search(session, query, embedder, filters, k)
    if mode == "hybrid":
        return hybrid_search(session, query, embedder, filters, k)
    raise ValueError(f"unknown mode {mode!r}; use one of {', '.join(MODES)}")
