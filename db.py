"""SQLAlchemy 2.0 models and the few queries the pipeline needs.

Three tables:
    jobs        one row per posting, keyed by the amazon.jobs job id (unique)
    analyses    the LLM result for a job (or the error if it failed), one per job
    embeddings  one vector per (job, embedder), so switching embedders keeps both

All writes are upserts on those unique keys, so running crawl/analyze again does
not create duplicates.
"""

from __future__ import annotations

import os
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import (JSON, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint,
                        create_engine, func, select)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship, sessionmaker

DEFAULT_URL = f"sqlite:///{Path(__file__).resolve().parent / 'jobgpt.db'}"


def now() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Job(Base):
    __tablename__ = "jobs"

    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    url: Mapped[str] = mapped_column(String(500))
    title: Mapped[str] = mapped_column(String(300))
    company: Mapped[str] = mapped_column(String(300), default="")
    location: Mapped[str] = mapped_column(String(500), default="")
    category: Mapped[str] = mapped_column(String(200), default="")
    posted: Mapped[str] = mapped_column(String(50), default="")
    pay_range: Mapped[str] = mapped_column(String(100), default="")
    description: Mapped[str] = mapped_column(Text, default="")
    basic_qualifications: Mapped[str] = mapped_column(Text, default="")
    preferred_qualifications: Mapped[str] = mapped_column(Text, default="")
    raw: Mapped[dict] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)

    analysis: Mapped["Analysis | None"] = relationship(back_populates="job", uselist=False,
                                                        cascade="all, delete-orphan")
    embeddings: Mapped[list["Embedding"]] = relationship(back_populates="job", cascade="all, delete-orphan")


class Analysis(Base):
    __tablename__ = "analyses"

    id: Mapped[int] = mapped_column(primary_key=True)
    job_pk: Mapped[int] = mapped_column(ForeignKey("jobs.id"), unique=True)
    level: Mapped[str] = mapped_column(String(20), default="unknown")
    department: Mapped[str] = mapped_column(String(100), default="unknown")
    skills: Mapped[list] = mapped_column(JSON, default=list)
    work_model: Mapped[str] = mapped_column(String(20), default="unknown")
    summary: Mapped[str] = mapped_column(Text, default="")
    model: Mapped[str] = mapped_column(String(100), default="")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)

    job: Mapped[Job] = relationship(back_populates="analysis")

    @property
    def ok(self) -> bool:
        return self.error is None


class Embedding(Base):
    __tablename__ = "embeddings"
    __table_args__ = (UniqueConstraint("job_pk", "embedder"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    job_pk: Mapped[int] = mapped_column(ForeignKey("jobs.id"), index=True)
    embedder: Mapped[str] = mapped_column(String(100))
    dim: Mapped[int] = mapped_column(Integer)
    vector: Mapped[list] = mapped_column(JSON)
    text_hash: Mapped[str] = mapped_column(String(64))  # re-embed only when the text changed

    job: Mapped[Job] = relationship(back_populates="embeddings")


def make_session_factory(url: str | None = None) -> sessionmaker[Session]:
    url = url or os.environ.get("JOBGPT_DB_URL") or DEFAULT_URL
    engine = create_engine(url)
    Base.metadata.create_all(engine)
    return sessionmaker(engine, expire_on_commit=False)


JOB_FIELDS = ("url", "title", "company", "location", "category", "posted", "pay_range",
              "description", "basic_qualifications", "preferred_qualifications")


def upsert_job(session: Session, cleaned: dict, raw: dict | None = None) -> tuple[Job, bool]:
    """Insert or update a job by job_id. Returns (job, created)."""
    job = session.scalar(select(Job).where(Job.job_id == cleaned["job_id"]))
    created = job is None
    if created:
        job = Job(job_id=cleaned["job_id"])
        session.add(job)
    for name in JOB_FIELDS:
        setattr(job, name, cleaned.get(name, "") or "")
    if raw is not None:
        job.raw = raw
    session.flush()
    return job, created


def save_analysis(session: Session, job: Job, analysis: dict | None, *, model: str,
                  attempts: int, error: str | None) -> Analysis:
    """Store the LLM result for a job, replacing an earlier one."""
    row = job.analysis or Analysis(job=job)
    session.add(row)
    row.model, row.attempts, row.error = model, attempts, error
    if analysis is not None:
        row.level = analysis["level"]
        row.department = analysis["department"]
        row.skills = list(analysis["skills"])
        row.work_model = analysis["work_model"]
        row.summary = analysis["summary"]
    session.flush()
    return row


def save_embedding(session: Session, job: Job, embedder: str, vector: list[float], text_hash: str) -> Embedding:
    row = session.scalar(select(Embedding).where(Embedding.job_pk == job.id, Embedding.embedder == embedder))
    if row is None:
        row = Embedding(job=job, embedder=embedder)
        session.add(row)
    row.vector, row.dim, row.text_hash = list(vector), len(vector), text_hash
    session.flush()
    return row


def jobs_needing_analysis(session: Session, retry_failed: bool = True) -> list[Job]:
    jobs = session.scalars(select(Job).order_by(Job.id)).all()
    return [j for j in jobs if j.analysis is None or (retry_failed and j.analysis.error)]


def stats(session: Session) -> dict:
    """Counts shown in the CLI and the Streamlit sidebar."""
    analyses = session.scalars(select(Analysis).where(Analysis.error.is_(None))).all()
    return {
        "jobs": session.scalar(select(func.count(Job.id))) or 0,
        "analyzed": len(analyses),
        "failed": session.scalar(select(func.count(Analysis.id)).where(Analysis.error.is_not(None))) or 0,
        "embedded": session.scalar(select(func.count(func.distinct(Embedding.job_pk)))) or 0,
        "levels": dict(Counter(a.level for a in analyses).most_common()),
        "work_models": dict(Counter(a.work_model for a in analyses).most_common()),
        "departments": dict(Counter(a.department for a in analyses).most_common()),
        "top_skills": dict(Counter(s for a in analyses for s in a.skills).most_common(10)),
    }
