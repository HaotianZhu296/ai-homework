"""Tests for the contract search, the QA tool, and the MCP server. No network, no key."""

import asyncio
import re
import sys
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import get_default_environment, stdio_client
from mcp.shared.memory import create_connected_server_and_client_session

import llm
import server
from insurance import (CONTRACT_FILE, SYSTEM_PROMPT, Contract, answer_question, format_hits,
                       snippet, split_clauses, tokenize)

ROOT = Path(__file__).resolve().parents[1]
WATCH_Q = "How much will I get paid if my watch is stolen?"
LLM_VARS = ("LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL", "OPENAI_API_KEY", "OPENAI_BASE_URL",
            "OPENAI_MODEL", "INSURANCE_QA_MODE")


@pytest.fixture(autouse=True)
def no_real_llm(monkeypatch):
    """Never read the real .env or call a real model from a test."""
    for var in LLM_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(server, "get_llm", lambda: None)


@pytest.fixture(scope="module")
def contract():
    return Contract.from_file()


class FakeLLM:
    """Records the prompts it gets and returns a canned answer."""

    model = "fake-model"

    def __init__(self, answer="", error=None):
        self.answer, self.error, self.calls = answer, error, []

    def __call__(self, system, user):
        self.calls.append((system, user))
        if self.error:
            raise self.error
        return self.answer


def run(coro):
    return asyncio.run(coro)


def text_of(result):
    return "\n".join(c.text for c in result.content)


# --- Tokenizer ----------------------------------------------------------------

def test_tokenize_lowercases_and_drops_stopwords_and_single_letters():
    assert tokenize("How much will I get paid if MY dog's WATCH is stolen?") == ["pay", "dog", "watch", "theft"]


@pytest.mark.parametrize("word, token", [
    ("stolen", "theft"), ("burglary", "theft"), ("paid", "pay"), ("reimbursement", "pay"),
    ("car", "vehicle"), ("misplaced", "lost"), ("watches", "watch"), ("limits", "limit"),
    ("covered", "cover"), ("cancellation", "cancel"),
])
def test_tokenize_maps_synonyms_and_stems(word, token):
    assert tokenize(word) == [token]


def test_tokenize_keeps_numbers_and_short_words_intact():
    assert tokenize("72 hours, $1,500 limit") == ["72", "hour", "1", "500", "limit"]
    assert tokenize("business") == ["business"]  # no stripping of the "ss" ending


# --- Splitting the contract -----------------------------------------------------

def test_contract_splits_into_unique_numbered_clauses(contract):
    ids = [c.id for c in contract.clauses]
    assert len(ids) > 60 and len(ids) == len(set(ids))
    for cid in ["1.3", "1.4", "1.5", "4.3", "5.3", "5.4", "6.3", "7.4", "7.5", "9.2", "9.7", "10.5", "13.2"]:
        assert cid in contract.by_id
    assert {c.section.split(" —")[0] for c in contract.clauses if c.id != "0"} == {f"Section {n}" for n in range(1, 15)}


def test_overview_and_section_intro_become_their_own_clauses(contract):
    assert contract.clauses[0].id == "0" and "SAMPLE DOCUMENT" in contract.clauses[0].text
    intro = contract.by_id["8"]  # text under "Section 8 — Exclusions" before 8.1
    assert intro.title == "Exclusions" and "We do not cover loss" in intro.text


def test_clause_text_has_no_headings_and_keeps_its_title(contract):
    c = contract.by_id["4.3"]
    assert c.title == "Jewelry, Watches and Furs"
    assert c.section == "Section 4 — Special Limits of Liability"
    assert "#" not in c.text and c.text.startswith("$1,500 in total for loss by theft")
    assert c.label == "§4.3 Jewelry, Watches and Furs"


def test_split_clauses_on_a_small_document():
    md = "# Title\nIntro text.\n## Section 1 — Basics\nSection intro.\n### 1.1 First\nOne.\n### 1.2 Second\nTwo.\n## Section 2 – Other\n### 2.1 Third\nThree."
    got = [(c.id, c.title, c.section, c.text) for c in split_clauses(md)]
    assert got == [
        ("0", "Policy overview", "Overview", "Intro text."),
        ("1", "Basics", "Section 1 — Basics", "Section intro."),
        ("1.1", "First", "Section 1 — Basics", "One."),
        ("1.2", "Second", "Section 1 — Basics", "Two."),
        ("2.1", "Third", "Section 2 — Other", "Three."),
    ]


def test_empty_contract_is_rejected():
    with pytest.raises(ValueError):
        Contract(split_clauses("# Only a title\n"))


# --- The sample contract's numbers are consistent --------------------------------

def money(text):
    return [float(m.replace(",", "")) for m in re.findall(r"\$([\d,]+(?:\.\d\d)?)", text)]


def test_premium_table_adds_up(contract):
    rows = [line for line in contract.by_id["1.6"].text.splitlines() if line.startswith("| ") and "$" in line]
    base, watch, ring, fee, total = (money(row)[-1] for row in rows)  # last column of each row
    assert watch == 6500 * 1.40 / 100 and ring == 4200 * 1.40 / 100
    assert round(base + watch + ring + fee, 2) == total == 428.80
    assert "four quarterly installments of $107.20" in contract.by_id["13.2"].text and 4 * 107.20 == pytest.approx(total)


def test_watch_theft_payout_follows_from_the_clauses(contract):
    deductible = money(contract.by_id["1.4"].text)[0]
    theft_limit = money(contract.by_id["4.3"].text)[0]
    scheduled_watch = money(contract.by_id["1.5"].text.split("| 1 |")[1])[0]
    assert (deductible, theft_limit, scheduled_watch) == (500, 1500, 6500)
    acv = 2600 * (1 - 0.05 * 4)  # 4 years at the 5% watch rate in 9.3
    assert "| Jewelry and watches (unscheduled) | 5% | 50% |" in contract.by_id["9.3"].text
    example = contract.by_id["9.7"].text
    assert min(acv - deductible, theft_limit) == 1500 and "$2,080" in example and "we pay $1,500" in example
    assert "We pay the agreed value of $6,500" in example and "No deductible applies" in contract.by_id["5.4"].title + example


# --- Search ---------------------------------------------------------------------

def test_watch_question_finds_the_theft_limit_and_payout_clauses(contract):
    ids = [h.clause.id for h in contract.search(WATCH_Q, top_k=5)]
    assert ids[0] in {"9.7", "4.3"} and "4.3" in ids[:3]


@pytest.mark.parametrize("question, expected", [
    ("What is my deductible for a theft claim?", {"6.1", "6.2", "1.4"}),
    ("How long do I have to report a theft to the police?", {"7.5"}),
    ("Does the policy cover flood damage?", {"8.1"}),
    ("How do I cancel and get a refund?", {"13.4"}),
    ("My laptop was stolen from my locked car", {"7.2"}),
    ("Is my engagement ring covered if I lose it?", {"7.4", "1.5"}),
])
def test_search_ranks_the_right_clause_first(contract, question, expected):
    assert contract.search(question, top_k=1)[0].clause.id in expected


def test_scores_are_positive_and_sorted(contract):
    scores = [h.score for h in contract.search("theft of jewelry and watches", top_k=10)]
    assert len(scores) == 10 and all(s > 0 for s in scores) and scores == sorted(scores, reverse=True)


def test_top_k_limits_the_number_of_results(contract):
    assert len(contract.search("theft", top_k=1)) == 1
    assert len(contract.search("theft", top_k=3)) == 3
    assert len(contract.search("refund", top_k=20)) < 20  # only clauses that match are returned


def test_search_is_case_insensitive(contract):
    a = [h.clause.id for h in contract.search("POLICE REPORT")]
    assert a == [h.clause.id for h in contract.search("police report")]


@pytest.mark.parametrize("query", ["", "   ", "\n"])
def test_empty_query_is_rejected(contract, query):
    with pytest.raises(ValueError, match="empty"):
        contract.search(query)


def test_top_k_below_one_is_rejected(contract):
    with pytest.raises(ValueError, match="top_k"):
        contract.search("theft", top_k=0)


def test_no_match_and_stopword_only_queries_return_nothing(contract):
    assert contract.search("zebra quantum spaceship") == []
    assert contract.search("what is the") == []


def test_format_hits_shows_number_title_section_score_and_text(contract):
    out = format_hits("police", contract.search("police report", top_k=2))
    assert out.startswith('Top 2 contract clauses for "police"')
    assert "[1] §7.5 Police Report Requirement  (Section 7 — Theft, Loss and Damage Conditions; score" in out
    assert "within 72 hours after you discover it" in out
    assert "No contract clause matched" in format_hits("zebra", [])


def test_snippet_cuts_long_text_at_a_word_boundary():
    assert snippet("short text") == "short text"
    cut = snippet("word " * 300, max_chars=50)
    assert cut.endswith(" …") and len(cut) <= 52 and "wor …" not in cut


# --- InsuranceQA ----------------------------------------------------------------

def test_extractive_answer_quotes_the_top_clauses(contract):
    out = answer_question(contract, WATCH_Q, llm=None)
    assert out.startswith("Answer:\nNo LLM answer is available")
    assert contract.by_id["4.3"].text in out  # verbatim
    assert out.endswith("Mode: extractive")
    citations = out.split("Citations:\n")[1]
    assert citations.count("- §") == 3 and "§4.3 Jewelry, Watches and Furs" in citations


def test_question_with_no_matching_clause_says_the_contract_does_not_say(contract):
    out = answer_question(contract, "zebra quantum spaceship", llm=FakeLLM("should not be called"))
    assert "The contract does not say" in out and "Citations:\n(none)" in out


def test_llm_gets_only_retrieved_clauses_plus_declarations(contract):
    fake = FakeLLM("A scheduled watch pays $6,500 [§5.3][§1.5]; an unscheduled one at most $1,500 [§4.3].")
    out = answer_question(contract, WATCH_Q, llm=fake)
    system, user = fake.calls[0]
    assert system == SYSTEM_PROMPT and "ONLY" in system and "The contract does not say." in system
    for cid in ["4.3", "9.7", "1.3", "1.4", "1.5", "6.3"]:
        assert f"[§{cid}]" in user
    assert "[§13.4]" not in user and user.endswith(f"Question: {WATCH_Q}")
    assert out.startswith("Answer:\nA scheduled watch pays $6,500")
    assert out.endswith("Mode: llm (fake-model)")


def test_llm_citations_list_only_the_clauses_the_answer_cites(contract):
    fake = FakeLLM("You must report it within 72 hours [§7.5].")
    citations = answer_question(contract, "police report deadline", llm=fake).split("Citations:\n")[1]
    assert citations.startswith("- §7.5 Police Report Requirement") and citations.count("- §") == 1


def test_llm_answer_without_citations_says_none_were_cited(contract):
    out = answer_question(contract, WATCH_Q, llm=FakeLLM("The contract does not say."))
    assert "Answer:\nThe contract does not say." in out
    citations = out.split("Citations:\n")[1]
    assert citations.startswith("(none cited; clauses searched: §") and "- §" not in citations


def test_llm_failure_falls_back_to_extractive(contract):
    out = answer_question(contract, WATCH_Q, llm=FakeLLM(error=TimeoutError("boom")))
    assert "LLM call failed (TimeoutError)" in out and out.endswith("Mode: extractive")


def test_empty_question_is_rejected(contract):
    with pytest.raises(ValueError):
        answer_question(contract, "  ")


# --- LLM settings ----------------------------------------------------------------

def test_no_key_means_no_llm(tmp_path):
    assert llm.load_settings(tmp_path / "missing.env") is None
    assert llm.get_llm(None) is None


def test_llm_names_win_over_openai_names(tmp_path):
    env = tmp_path / ".env"
    env.write_text("LLM_API_KEY=sk-llm\nOPENAI_API_KEY=sk-openai\nOPENAI_BASE_URL=https://example.test/v1\n")
    s = llm.load_settings(env)
    assert s == {"api_key": "sk-llm", "base_url": "https://example.test/v1", "model": "gpt-4o-mini"}


def test_extractive_mode_switch_disables_the_llm(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "sk-test")
    monkeypatch.setenv("INSURANCE_QA_MODE", "extractive")
    assert llm.get_llm(None) is None


def test_get_llm_builds_a_client_without_calling_it(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("OPENAI_MODEL", "deepseek-chat")
    complete = llm.get_llm(None)
    assert callable(complete) and complete.model == "deepseek-chat"


# --- MCP server, over the real protocol --------------------------------------------

async def _session_call(*calls):
    async with create_connected_server_and_client_session(server.mcp._mcp_server) as session:
        return [await session.call_tool(name, args) for name, args in calls]


def test_server_lists_the_two_tools_with_schemas():
    async def go():
        async with create_connected_server_and_client_session(server.mcp._mcp_server) as s:
            return (await s.list_tools()).tools
    tools = {t.name: t for t in run(go())}
    assert set(tools) == {"InsuranceQA", "SearchInsuranceContract"}
    search = tools["SearchInsuranceContract"].inputSchema
    assert search["required"] == ["query"]
    assert search["properties"]["top_k"]["default"] == 5 and search["properties"]["top_k"]["maximum"] == 20
    assert tools["InsuranceQA"].inputSchema["required"] == ["question"]
    assert all(len(t.description) > 100 for t in tools.values())


def test_call_search_tool_over_mcp():
    (r1, r2) = run(_session_call(("SearchInsuranceContract", {"query": "watch stolen"}),
                                 ("SearchInsuranceContract", {"query": "watch stolen", "top_k": 1})))
    assert not r1.isError and "§4.3 Jewelry, Watches and Furs" in text_of(r1) and "[5]" in text_of(r1)
    assert "[1]" in text_of(r2) and "[2]" not in text_of(r2)


def test_search_tool_reports_bad_arguments_as_errors():
    bad_k, empty = run(_session_call(("SearchInsuranceContract", {"query": "theft", "top_k": 50}),
                                     ("SearchInsuranceContract", {"query": ""})))
    assert bad_k.isError and "top_k" in text_of(bad_k)
    assert empty.isError and "empty" in text_of(empty)


def test_call_qa_tool_over_mcp_extractive():
    (r,) = run(_session_call(("InsuranceQA", {"question": WATCH_Q})))
    assert not r.isError and "Mode: extractive" in text_of(r) and "§4.3" in text_of(r)


def test_call_qa_tool_over_mcp_with_llm(monkeypatch):
    fake = FakeLLM("Up to $1,500 after the $500 deductible [§4.3][§1.4].")
    monkeypatch.setattr(server, "get_llm", lambda: fake)
    (r,) = run(_session_call(("InsuranceQA", {"question": WATCH_Q})))
    out = text_of(r)
    assert "Up to $1,500" in out and "- §4.3" in out and "- §1.4" in out and "Mode: llm (fake-model)" in out


def test_server_runs_over_stdio_as_a_subprocess():
    env = get_default_environment()
    env["INSURANCE_QA_MODE"] = "extractive"  # the subprocess must not call a real model
    params = StdioServerParameters(command=sys.executable, args=[str(ROOT / "server.py")], env=env)

    async def go():
        async with stdio_client(params) as (read, write), ClientSession(read, write) as s:
            info = await s.initialize()
            names = sorted(t.name for t in (await s.list_tools()).tools)
            r = await s.call_tool("InsuranceQA", {"question": "Does the policy cover flood damage?"})
            return info.serverInfo.name, names, text_of(r)

    name, names, out = run(go())
    assert name == "insurance" and names == ["InsuranceQA", "SearchInsuranceContract"]
    assert "§8.1 Flood and Surface Water" in out


def test_contract_file_ships_with_the_project():
    assert CONTRACT_FILE == ROOT / "data" / "sample_insurance_contract.md" and CONTRACT_FILE.exists()
