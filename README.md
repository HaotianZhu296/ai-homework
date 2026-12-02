# Project 5: JobGPT, an LLM job referral system

JobGPT crawls job postings from [amazon.jobs](https://www.amazon.jobs) with Playwright, cleans the text, and asks an LLM to turn each posting into structured data: level, department, skills, work model and a short summary. Jobs and LLM results are stored with SQLAlchemy. A Streamlit app searches them by keyword or by meaning, and recommends jobs for a pasted resume or skill list.

```
crawl (Playwright) -> data/raw_jobs.json -> clean (preprocess) -> jobs table
                                                   |
                                     LLM classifier -> analyses table
                                                   |
                                          embedder -> embeddings table
                                                   |
                          keyword / semantic / hybrid search -> CLI and Streamlit
```

The LLM is reached through the OpenAI SDK, with key, base URL and model read from `.env`, so it works with OpenAI or any OpenAI-compatible endpoint. The runs shown here used DeepSeek (`deepseek-chat`).

| File | What it does |
|---|---|
| `crawler.py` | Playwright crawler: search pages -> job links -> job pages. `parse_search_page()` / `parse_job_page()` parse the HTML; delay, job limit, timeout and retries with backoff |
| `preprocess.py` | HTML -> clean text, removes legal boilerplate, pulls out the pay range, builds the text sent to the LLM |
| `classifier.py` | The prompt, `extract_json()` / `normalize()` for the reply, and `classify()` with retries |
| `llm.py` | `make_chat()` (chat model), `OpenAIEmbedder` and the offline `HashingEmbedder`, `make_embedder()`, the tokenizer |
| `db.py` | SQLAlchemy 2.0 models `Job`, `Analysis`, `Embedding`, upserts and `stats()` |
| `search.py` | BM25 keyword search, embedding cosine search, hybrid search, filters |
| `jobgpt.py` | CLI: `crawl`, `analyze`, `search`, `stats` |
| `app.py` | Streamlit UI |
| `data/raw_jobs.json` | The 18 jobs crawled for this report (raw fields and section HTML) |
| `docs/*.txt`, `docs/*.png` | Output of the real runs below and the UI screenshots |
| `tests/test_hw.py` | 71 tests with fake LLM/embedder and saved pages (no key, no network) |
| `tests/fixtures/` | A saved amazon.jobs job page, part of a search page, and 3 raw jobs |

## Setup and running

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/playwright install chromium     # browser for the crawler only
cp .env.example .env                      # then put your API key in .env

.venv/bin/python jobgpt.py crawl --query "software engineer" --query "data scientist" \
    --query "product manager" --limit 18
.venv/bin/python jobgpt.py analyze         # store jobs, classify with the LLM, embed
.venv/bin/python jobgpt.py search "python machine learning" --mode keyword
.venv/bin/python jobgpt.py search "recommendation models" --mode semantic --level mid
.venv/bin/python jobgpt.py stats
.venv/bin/streamlit run app.py

.venv/bin/python -m pytest
```

`crawl` options: `--limit` (total jobs, default 15), `--delay` (seconds after each page, default 2), `--timeout` (seconds per page, default 30), `--retries` (default 3), `--headed` to watch the browser. `analyze` options: `--limit` (jobs sent to the LLM), `--retries` (LLM attempts per job), `--skip-llm` (only load jobs and embeddings). `search` takes `--mode keyword|semantic|hybrid`, `-k`, and repeatable `--level`, `--work-model`, `--department` filters.

Every step can be run again. `crawl` merges into `data/raw_jobs.json` by job id, and `analyze` updates existing rows. It only sends jobs with no analysis yet (or a failed one) to the LLM, and only re-embeds jobs whose text changed. The database is `jobgpt.db` (SQLite) unless `JOBGPT_DB_URL` points elsewhere. Delete it to start over.

### Two embedding modes

| Mode | When | What similarity means |
|---|---|---|
| Model embeddings (`OpenAIEmbedder`) | `EMBEDDING_API_KEY` is set (plus `EMBEDDING_MODEL`, optional `EMBEDDING_BASE_URL`) | Cosine of vectors from an OpenAI-compatible `/embeddings` endpoint, e.g. `text-embedding-3-small`. Matches on meaning, so "mobile developer" finds "React Native" jobs |
| Offline (`HashingEmbedder`) | `EMBEDDING_API_KEY` is empty (default) | Words and word pairs hashed into 2048 dimensions, IDF-weighted at search time: TF-IDF cosine. No key, no network, deterministic. It matches words, not meaning |

DeepSeek has no embeddings endpoint, so with only a DeepSeek key the app runs in offline mode. Vectors are stored per `(job, embedder)`, so switching modes just adds new vectors next to the old ones. The sidebar and CLI show which embedder is active.

## Crawler

amazon.jobs renders its search results with JavaScript, so the crawler uses a real (headless) Chromium through Playwright. For each query it opens `/en/search?base_query=...&offset=N`, waits for `div.job-tile`, and collects job links until it has its share of `--limit`. Then it opens each job page, waits for `#job-detail-body`, and parses title, team ("Twitch Interactive, Inc. - D48"), locations, job category, and the Description / Basic / Preferred Qualifications sections. The section HTML is kept raw in `data/raw_jobs.json`, so cleaning can be changed later without crawling again.

Parsing works on the HTML string with BeautifulSoup, not live Playwright locators. The tests run the same parser on a saved page (`tests/fixtures/amazon_job.html`).

Being polite:
- `robots.txt` on amazon.jobs only disallows `/internal` pages, and the crawler only opens `/en/search` and `/en/jobs/...`;
- one page at a time, with a 2-second pause after each load;
- a hard limit on jobs (18 here: 3 search pages + 18 job pages);
- a timeout per page, and up to 3 tries with exponential backoff (2 s, 4 s). A page that still fails is logged and skipped;
- a user agent that names the crawler as coursework. No login, no CAPTCHA handling.

The spec mentions "internal" postings. Those need an Amazon login and are disallowed by robots.txt, so only public postings are crawled.

## Data preprocessing

`html_to_text()` turns `<br>`, `<p>` and `<li>` into line breaks ("- " for list items), removes tags and scripts, decodes entities (`&nbsp;`, `&amp;`), collapses spaces and blank lines. `drop_boilerplate()` removes paragraphs that hold the same legal text on many postings (EEO statement, "Los Angeles County applicants...", "Pursuant to the San Francisco Fair Chance Ordinance...", accommodation and pay-policy text). That text says nothing about the job, adds LLM tokens, and makes every job match words like "employment" in search. Before it is dropped, `extract_pay()` takes the salary line (`127,100 - 185,000 USD`) so the UI can show it. Locations listed twice in different case are merged. `job_text()` builds the LLM input: a header (title, team, location, category) plus the three sections, cut at 6,000 characters.

## LLM analysis

### The prompt

```
You analyse job postings and return structured data.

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
- department: the business area or org the role sits in, in 1-4 words (...). Not the job title.
- skills: 3-12 concrete skills, tools or technologies the posting asks for, short names (...)
- work_model: "remote" only if the posting says remote / virtual; "hybrid" if it mentions hybrid or
  a set number of office days; otherwise "onsite" (Amazon roles name an office location).
- summary: 1-2 plain sentences on what the person will do. No marketing language.
```

The prompt gives the exact keys and allowed values, and rules for the cases that would otherwise vary between calls: what makes a level (Amazon's "I / II / III" and years of experience), department versus title, how many skills, and when a job counts as remote or hybrid. JSON mode (`response_format={"type": "json_object"}`) is turned on, since OpenAI and DeepSeek both support it. Set `LLM_JSON_MODE=0` for an endpoint that does not.

### Clean JSON parsing and error handling

The reply is never used as-is:

1. **`extract_json()`** removes ```` ```json ```` fences, then tries `json.JSONDecoder.raw_decode` at each `{` until one gives a complete object. Text before or after the JSON ("Sure! Here is...") is ignored, braces inside strings are handled by the real JSON parser, and a cut-off object raises `ParseError("invalid or truncated JSON ...")`.
2. **`normalize()`** checks the fields. Key spelling is normalized (`Work-Model` -> `work_model`). A missing field or an empty summary raises `ParseError`. `level` and `work_model` go through a synonym table (`Junior` -> entry, `Principal` -> senior, `On-site` -> onsite, `Hybrid (3 days in office)` -> hybrid). Anything still not recognized becomes `"unknown"` and is not rejected. `skills` may arrive as a list or a comma string. It is split, stripped, de-duplicated, and capped at 15.
3. **`classify()`** tries up to `--retries` times (default 3). After a parse error it sends the bad reply and the error back to the model ("That reply could not be used: missing field(s): summary. Reply again with only the JSON object..."), so the model can fix that one problem. API errors (timeout, rate limit) are caught and retried too. After the last attempt `classify()` returns the error instead of raising. `analyze` stores it in `analyses.error` and moves on, and the next `analyze` run tries that job again.

## Database

SQLAlchemy 2.0 typed models (`Mapped[...]`, `mapped_column`) in `db.py`:

| Table | Key | Columns |
|---|---|---|
| `jobs` | `job_id` unique (the amazon.jobs id) | url, title, company/team, location, category, posted, pay_range, cleaned description and qualifications, the raw crawled JSON |
| `analyses` | `job_pk` unique (one per job) | level, department, skills (JSON list), work_model, summary, model name, attempts, error |
| `embeddings` | unique `(job_pk, embedder)` | vector (JSON), dim, hash of the embedded text |

Writes are upserts on those keys, so loading the same crawl twice changes nothing (tested). The text hash lets `analyze` re-embed only jobs whose text changed. SQLite is the default. Any SQLAlchemy URL works through `--db` or `JOBGPT_DB_URL`.

## Search

- **Keyword:** Okapi BM25 over each job's words, with field weights: title x3, LLM skills x3, department/category x2, summary and the posting text x1. A match in the title or skills counts for more than one buried in the description. Tokens are lowercased, stop words dropped, plurals folded (`models` -> `model`), and tech names kept whole (`c++`, `node.js`). Jobs with none of the query words are left out. Results show which words matched.
- **Similarity:** the query is embedded with the active embedder and compared by cosine with every stored job vector (numpy). The embedded text is the LLM fields (title, level, department, work model, skills, summary) plus the qualifications and the start of the description. The long team pitch is cut so it does not drown out the rest.
- **Hybrid:** each score list is scaled to 0-1, then `alpha * semantic + (1 - alpha) * keyword`. Search uses `alpha = 0.5`. "Recommend for me" uses `0.7`, because a resume is long and worded differently from a posting, but exact skill names still help.
- **Filters** (level, work model, department) apply before ranking in all modes.

## UI

`app.py` (Streamlit):
- **Sidebar:** job / analyzed / embedded / failed counts, level and work-model breakdown, top skills, the active embedder, the filters and the number of results.
- **Search jobs tab:** a search box and a Keyword / Semantic / Hybrid switch.
- **Recommend for me tab:** paste a resume or describe your skills, then click *Recommend jobs*.
- **Result cards:** the title links to the posting, then location, team, posted date, pay range and score, level / work model / department badges, the LLM summary and skills, and the matched words.

## Real run results

All runs on 2026-12-02. Crawler headless, LLM `deepseek-chat`, offline hashing embedder (no embeddings key).

**Crawl** ([docs/crawl_output.txt](docs/crawl_output.txt)): 3 queries, 18 job pages, all parsed. amazon.jobs did not block or challenge the headless browser.

```
query 'software engineer': 6 job links
query 'data scientist': 6 job links
query 'product manager': 6 job links
[1/18] 10573768 Software Engineer I
...
[18/18] 10501369 Senior Product Manager -Tech
crawled 18 jobs; data/raw_jobs.json now holds 18
```

**LLM analysis** ([docs/analyze_output.txt](docs/analyze_output.txt)): **18 of 18 classified, 0 failed, 0 needed a retry**, about 1.1 s per job.

```
[1/18] 10573768 Software Engineer I              1.2s attempts=1 entry/onsite/Twitch Community Growth
[2/18] 10583518 Principal Software Engineer      1.0s attempts=1 senior/onsite/AWS Agentic AI
[9/18] 10591731 Data Scientist III               0.9s attempts=1 senior/onsite/Data Science
[16/18] 10575315 Product Manager III, Technical  1.4s attempts=1 senior/onsite/Fulfillment by Amazon (FBA)
...
LLM analysis: 18 ok, 0 failed, 0 needed a retry (of 18 tried)
embeddings (hashing-1024): 18 jobs (re)embedded
"levels": {"mid": 8, "senior": 7, "entry": 3}, "work_models": {"onsite": 18}
```

This run used an earlier 1024-dimension hashing embedder. The vectors were then rebuilt with the final 2048-dimension one (`analyze --skip-llm`, no LLM calls), and the search output below uses those.

One stored result ([docs/analysis_samples.txt](docs/analysis_samples.txt) has two):

```json
{
  "level": "mid",
  "department": "Twitch Discovery & Recommendations",
  "skills": ["Statistics", "Causal inference", "A/B testing", "Recommender systems", "Machine learning",
             "SQL", "Python", "R", "Multi-objective optimization", "Survival analysis", "Uplift modeling",
             "Offline evaluation (NDCG)"],
  "work_model": "onsite",
  "summary": "Serves as the science partner for Twitch's discovery and recommendation systems, defining objective functions and success metrics for ranking across feeds, search and notifications. Designs and analyzes experiments and builds statistical/ML models to weigh short-term engagement against long-term retention and creator connections."
}
```

The levels match the titles: "I" -> entry, "II" -> mid, "Sr." / "Principal" -> senior. The two "Data Scientist III" jobs were split. `10591731` asks for "4+ years" and "5+ years" and was rated senior. `AMZ10563850` lists no years and was rated mid. The prompt puts 3-5 years at mid, so the first one is a borderline call. All 18 jobs are onsite: each names office locations and none says remote or hybrid.

**Search** ([docs/search_output.txt](docs/search_output.txt)):

```
$ python jobgpt.py search "python machine learning recommendations" --mode keyword
 1. [8.899] Data Scientist, Discovery & Recommendations  (USA, CA, SAN FRANCISCO)
      mid | onsite | Twitch Discovery & Recommendations | skills: Statistics, Causal inference, ...
      matched: python, machine, learning, recommendation
 2. [4.960] Data Scientist III - AMZ10563850  (USA, NY, New York)
 ...
$ python jobgpt.py search "product roadmap for cloud infrastructure" --mode keyword --level senior -k 3
 1. [3.842] Sr. Product Manager  (USA, WA, Seattle)            AWS EC2
 2. [3.348] Sr. Product Manager - Tech  (...)                  AWS Infrastructure Services
 3. [3.148] Senior Product Manager -Tech  (...)                AWS EC2
$ python jobgpt.py search "econometrics and causal inference" --mode semantic -k 3
 1. [0.132] Data Scientist, Discovery & Recommendations
 2. [0.095] Data Scientist  (USA, NJ, Newark)                  Audible Economics
 3. [0.010] Principal Software Engineer
$ python jobgpt.py search "distributed systems backend engineer AWS" --mode hybrid -k 3
 1. [0.833] Software Engineer, AppSTAR COMPASS
 2. [0.830] Principal Software Engineer                        skills: Distributed systems, ...
 3. [0.821] Software Engineer I
```

**Streamlit** ([docs/streamlit_run.txt](docs/streamlit_run.txt)): started headless on port 8599, driven by a headless Chrome over CDP, then both stopped.

| Keyword search | Semantic search | Recommend from a resume |
|---|---|---|
| ![keyword](docs/jobgpt_keyword_search_python_ml.png) | ![semantic](docs/jobgpt_semantic_search_backend_aws.png) | ![recommend](docs/jobgpt_recommend_from_resume_data_scientist.png) |

## Tests

`tests/test_hw.py` (71 tests) uses `FakeChat` (queued replies or exceptions), `FakeEmbedder` (3-d topic vectors whose order is obvious), the saved amazon.jobs pages, and in-memory or temp SQLite. No key, network or browser is needed. It checks:
- **crawler:** search-page and job-page parsing on the real saved HTML, missing parts, the search URL, retry with backoff (success after failures, and giving up), merging `raw_jobs.json` by job id;
- **preprocess:** tags, entities, `<br>` runs and lists; boilerplate removal; pay extraction; location de-duplication; cleaning the real page; the LLM text limit;
- **JSON parsing:** plain JSON, ```` ```json ```` and bare ```` ``` ```` fences, text before and after, a stray `{` before the object, braces inside strings, truncated JSON, no JSON, empty reply, a JSON array, missing fields, level and work-model synonyms and invalid values -> `unknown`, skills as a string, key spelling, junk skill items, the 15-skill cap;
- **retries:** success on the first try; success on the third try, with the bad reply and the error sent back; giving up without raising; API exceptions;
- **database:** loading the same jobs twice (no duplicates), upsert updates, a failed analysis replaced by a good one, one embedding per (job, embedder), re-embedding only changed text, stats;
- **pipeline/CLI:** `analyze_jobs` counts, a re-run that only retries the failed job, `analyze` + `search` through the CLI parser;
- **search:** tokenizer, BM25 ranking and title weight, all three filters, no-match queries, cosine order, filters and `k` in semantic search, the hashing embedder (normalized, deterministic, similar texts closer), hybrid, unknown mode, `make_embedder()` choosing offline vs. API mode;
- **Streamlit** (`streamlit.testing.v1.AppTest`): empty-database message, sidebar metrics, keyword results with badges and matched words, semantic mode with a level filter, resume recommendation, the no-results warning.

## Known limitations

- **No model embeddings in the real run.** Only a DeepSeek key was available, so similarity search ran on the offline TF-IDF hashing embedder. It matches words, not meaning: its scores are low (0.01-0.13) and a query must share words with the posting. `OpenAIEmbedder` is tested with fakes but was not run against a real `/embeddings` endpoint here (not evaluated).
- **Small sample.** 18 jobs from 3 queries. Search loads all jobs into memory, which is fine for thousands of jobs, not millions.
- **Work model is always "onsite" in this sample**, so that filter does not narrow these results. Amazon postings name office locations and rarely say remote.
- **Department is free text from the LLM** ("AWS EC2", "EC2 Nitro Dataplane"), so similar teams can show up as separate filter values.
- **The crawler depends on amazon.jobs markup** (`div.job-tile`, `#job-detail-body`, `.association-content`). If the site changes, the parser needs new selectors. The saved fixtures make that easy to see in the tests.
- The embedder name (`hashing-2048`) does not change when the tokenizer changes. After changing tokenization, delete the `embeddings` rows (or `jobgpt.db`) to rebuild them.
