# Phase 2 — Retrieval Pipeline

## What this phase does

Takes a plain-text question and returns the most relevant email chunks
from ChromaDB, filtered and ranked for the AI layer.

**Input:** a question string + optional thread_id
**Output:** a ranked list of `RetrievalResult` objects + a context string
ready to inject into Claude's prompt

---

## Files built in this phase

```
retrieval/
├── retriever.py          Embeds query, searches ChromaDB, returns RetrievalResults
└── ranker.py             Filters by score, deduplicates, caps result count

tests/
└── test_retrieval.py     18 end-to-end tests — retriever, ranker, integration
```

---

## How it works — the retrieval chain

Every question goes through this chain:

```
User question (plain text)
        ↓
  Embedder.embed_query()
  same model as ingestion — critical
        ↓
  ChromaStore.search()
  optional thread_id scope
        ↓
  list[SearchResult]    ← raw, unfiltered
        ↓
  Retriever._to_retrieval_result()
  metadata unpacked into named fields
        ↓
  list[RetrievalResult]
        ↓
  Ranker.rank()
  threshold → dedup → cap
        ↓
  RankedOutput.results  ← clean, filtered
        ↓
  Retriever.build_context()
        ↓
  context string → Claude's prompt (Phase 3)
```

---

## Key data structures

### RetrievalQuery (retrieval/retriever.py)
Everything a search needs, in one object.

```python
RetrievalQuery(
    text      = "What are the revenue figures?",
    thread_id = "thread_01",   # None = search all threads
    top_k     = 10,            # retrieve before ranking
)
```

### RetrievalResult (retrieval/retriever.py)
One retrieved chunk with display-ready fields.

```python
RetrievalResult(
    chunk_id       = "thread_01_e000_c001",
    thread_id      = "thread_01",
    text           = "The revenue figure should be $2.4M not $2.04M.",
    score          = 0.87,
    sender         = "sarah@example.com",
    sender_name    = "Sarah Lee",
    subject        = "Re: Q3 Report Review",
    date           = datetime(2025, 6, 2, 14, 0, tzinfo=utc),
    email_position = 2,
    chunk_index    = 0,
)
```

Two computed properties:
- `display_sender` — returns name if available, email as fallback
- `date_display`   — formatted string e.g. "Jun 02 2025 14:00"

One key method:
- `to_context_block()` — formats result as a labelled block for Claude

```
[Email 3 | From: Sarah Lee | Jun 02 2025 14:00 | Subject: Re: Q3 Report Review]
The revenue figure should be $2.4M not $2.04M.
```

### RankedOutput (retrieval/ranker.py)
What the ranker returns — passed directly to the AI layer.

```python
RankedOutput(
    results            = [...],   # final RetrievalResults
    total_retrieved    = 10,      # came in from retriever
    filtered_low_score = 4,       # dropped by threshold
    filtered_duplicate = 2,       # dropped by dedup
    final_count        = 4,       # len(results)
)
# str(output) → "RankedOutput: 4 results (from 10 retrieved — 4 low-score, 2 duplicate dropped)"
```

---

## The three ranker filters

Applied in this exact order — order matters.

### 1. Score threshold (default 0.35)
Drops chunks too dissimilar to the query.

```
Score calibration guide (all-MiniLM-L6-v2 cosine similarity):
  >= 0.80  very strong match
  >= 0.60  good match
  >= 0.40  moderate
  >= 0.35  borderline — include cautiously
  <  0.35  noise — drop
```

Tuning tip:
- Claude says "not enough context" → lower min_score
- Claude uses irrelevant chunks → raise min_score

### 2. Deduplication
Keeps only the best-scoring chunk per email.

A long email chunked into 3 pieces may return all 3 from ChromaDB.
Sending all 3 to Claude wastes tokens and causes repetition. Dedup key
is `(thread_id, email_position)` — safe across threads (two emails at
position 0 from different threads are never merged).

### 3. Result cap (default 5)
Never sends more than `max_results` chunks to Claude.

Each context block is ~50-150 tokens. 5 focused chunks beat 20 noisy ones.
Raise to 8-10 for complex multi-topic threads.

---

## Thread scoping

The retriever accepts an optional `thread_id` parameter that narrows
the search to one thread. This is the answer to "how do we prevent
cross-thread answer mixing":

```python
# scoped — only searches thread_01
results = retriever.retrieve_text("confirm figures", thread_id="thread_01")

# unscoped — searches all stored threads
results = retriever.retrieve_text("confirm figures")
```

For the email copilot, the Chrome extension always passes the `thread_id`
of the email the user is currently viewing. The user never sees answers
blending emails from different conversations.

---

## Canonical usage

```python
from storage.chroma_store  import ChromaStore
from retrieval.retriever   import Retriever
from retrieval.ranker      import Ranker

store     = ChromaStore()
retriever = Retriever(store)
ranker    = Ranker()

# retrieve
raw = retriever.retrieve_text(
    "What are the revenue figures and when is the board meeting?",
    thread_id = "thread_01",
    top_k     = 10,
)

# rank
output = ranker.rank(raw)
print(output)
# RankedOutput: 3 results (from 10 retrieved — 5 low-score, 2 duplicate dropped)

# build context for Claude
context = retriever.build_context(output.results)
# pass context to ai/analyzer.py or ai/responder.py in Phase 3
```

---

## Debugging a bad query

If results look wrong, use `rank_and_explain()`:

```python
output, explanation = ranker.rank_and_explain(raw)
print(explanation)
```

Output:
```
Ranking 10 results with config min_score=0.35 max_results=5

Score threshold (>= 0.35):
  KEEP  score=0.910  thread_01_e002_c000  "The revenue figure should be $2.4M..."
  KEEP  score=0.756  thread_01_e001_c000  "I will check the figures by Wednesday..."
  DROP  score=0.201  thread_01_e000_c002  "Hi team, thanks for the update..."

Deduplication (best chunk per email):
  KEEP  email_pos=2  thread_01_e002_c000  score=0.910
  DROP  email_pos=2  thread_01_e002_c001  score=0.720  (duplicate)

Final: 2 results
```

---

## Running the tests

```bash
# from project root
python -m tests.test_retrieval
```

**18 tests across three groups:**

```
Retriever (8 tests)
  test_01  basic semantic search returns relevant results
  test_02  thread scoping — no cross-thread mixing
  test_03  results sorted best-first
  test_04  all metadata fields populated
  test_05  to_context_block() format correct
  test_06  build_context() joins blocks with cap
  test_07  empty query returns [] without crash
  test_08  cross-thread search (no thread_id)

Ranker (7 tests)
  test_09  score threshold drops noise
  test_10  dedup keeps best chunk per email
  test_11  result cap respected
  test_12  rank_and_explain() shows all decisions
  test_13  empty input handled gracefully
  test_14  custom RankerConfig respected
  test_15  cross-thread dedup does not merge threads

Integration (3 tests)
  test_16  full chain: ingest → retrieve → rank → context
  test_17  teacher/student thread: confirmations found
  test_18  incremental update changes retrieval results
           (proves RAG answers update as new emails arrive)
```

---

## Known limitations (addressed in future phases)

| Limitation | Phase |
|---|---|
| No AI answer generation yet — context built but not sent to Claude | Phase 3 |
| No re-ranking by recency (newer emails not prioritised) | Future |
| Single query per call — no multi-query aggregation | Future |
| No hybrid search (keyword + semantic) | Future |

---

## What comes next — Phase 3 (AI layer)

Phase 3 takes the context string built here and passes it to Claude.
It adds four AI-powered features:

- `ai/analyzer.py`  — summary + action item extraction
- `ai/responder.py` — draft reply generation + Q&A
- `ai/prompts.py`   — all prompt templates in one place
- `ai/claude_client.py` — Anthropic SDK wrapper

The retrieval chain (Phase 2) feeds directly into every one of these.