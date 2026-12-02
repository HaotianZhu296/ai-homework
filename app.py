"""JobGPT web UI.

    streamlit run app.py

Two tabs: search the stored jobs by keyword / semantic / hybrid match, or paste a
resume or a list of skills and get the closest jobs. The sidebar shows what is in
the database and holds the filters, which apply to both tabs.
"""

from __future__ import annotations

import os

import streamlit as st

import db
from classifier import LEVELS, WORK_MODELS
from llm import make_embedder
from search import MODES, Filters, SearchHit, hybrid_search, search


@st.cache_resource
def session_factory(url: str | None):
    return db.make_session_factory(url)


@st.cache_resource
def embedder():
    return make_embedder()


def render_hit(rank: int, hit: SearchHit) -> None:
    job, a = hit.job, hit.job.analysis
    with st.container(border=True):
        st.markdown(f"#### {rank}. [{job.title}]({job.url})")
        st.caption(" · ".join(x for x in (job.location, job.company, job.posted and f"posted {job.posted}",
                                          job.pay_range, f"score {hit.score:.3f}") if x))
        if a is not None and not a.error:
            st.markdown(f":blue-badge[{a.level}] :green-badge[{a.work_model}] :violet-badge[{a.department}]")
            st.write(a.summary)
            st.markdown("**Skills:** " + (", ".join(a.skills) or "—"))
        else:
            st.caption("Not analyzed by the LLM yet.")
        if hit.matched:
            st.caption("Matched words: " + ", ".join(hit.matched))


def render_hits(hits: list[SearchHit]) -> None:
    if not hits:
        st.warning("No matching jobs. Try other words, another mode, or fewer filters.")
    for rank, hit in enumerate(hits, 1):
        render_hit(rank, hit)


st.set_page_config(page_title="JobGPT", page_icon="💼", layout="wide")
session = session_factory(os.environ.get("JOBGPT_DB_URL"))()
emb = embedder()
counts = db.stats(session)

with st.sidebar:
    st.header("Database")
    c1, c2 = st.columns(2)
    c1.metric("Jobs", counts["jobs"])
    c2.metric("Analyzed", counts["analyzed"])
    c1.metric("Embedded", counts["embedded"])
    c2.metric("LLM failed", counts["failed"])
    if counts["levels"]:
        st.caption("Levels: " + ", ".join(f"{k} {v}" for k, v in counts["levels"].items()))
        st.caption("Work model: " + ", ".join(f"{k} {v}" for k, v in counts["work_models"].items()))
    if counts["top_skills"]:
        st.caption("Top skills: " + ", ".join(counts["top_skills"]))
    st.caption(f"Embedder: `{emb.name}`")

    st.header("Filters")
    filters = Filters(
        levels=st.multiselect("Level", list(LEVELS) + ["unknown"], key="levels"),
        work_models=st.multiselect("Work model", list(WORK_MODELS) + ["unknown"], key="work_models"),
        departments=st.multiselect("Department", list(counts["departments"]), key="departments"),
    )
    top_k = st.slider("Results", 1, 20, 5, key="top_k")

st.title("💼 JobGPT")
st.caption("Amazon job postings, classified by an LLM. Search by keyword or meaning, or get recommendations.")

if counts["jobs"] == 0:
    st.info("The database is empty. Run `python jobgpt.py crawl ...` and `python jobgpt.py analyze` first.")
else:
    search_tab, recommend_tab = st.tabs(["🔎 Search jobs", "🎯 Recommend for me"])
    with search_tab:
        query = st.text_input("Search", placeholder="e.g. python distributed systems", key="query")
        mode = st.radio("Mode", list(MODES), format_func=MODES.get, horizontal=True, key="mode")
        if query:
            render_hits(search(session, query, mode, emb, filters, top_k))
    with recommend_tab:
        profile = st.text_area("Paste your resume or describe your skills", height=180, key="profile",
                               placeholder="3 years of backend work in Java and AWS, some React ...")
        if st.button("Recommend jobs", type="primary", key="recommend") and profile.strip():
            # A resume is long and worded differently from a posting, so lean on the
            # semantic score and keep some keyword weight for exact skill names.
            render_hits(hybrid_search(session, profile, emb, filters, top_k, alpha=0.7))

session.close()
