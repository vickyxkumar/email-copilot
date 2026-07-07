# Architecture decisions

This file logs every significant design decision made during the build —
what was chosen, what the alternatives were, and why.

---

## Decision 1 — Bottom-up build order

**Date:** Phase 0 (project setup)

**Decision:** Build in this order: storage → ingestion → retrieval → AI layer → API → extension.

**Alternatives considered:**
- Top-down (API first): rejected because you end up writing fake placeholder
  functions and then ripping them apart when the real logic doesn't fit.

**Reason:** Every layer wraps something that already works and is already
tested. No surprises when you connect layers together.

---

## Decision 2 — Repository Pattern for vector storage

**Date:** Phase 1 (storage layer)

**Decision:** Define an abstract `VectorStore` base class. All code talks to
the interface, never to ChromaDB or Pinecone directly.

**Alternatives considered:**
- Use ChromaDB directly everywhere: rejected because swapping to Pinecone
  later would require changing every file that touches the database.

**Reason:** When we deploy, we change ONE line in config.py to swap backends.
The ingestion and retrieval code never needs to change.

**Files:** `storage/vector_store.py`, `storage/chroma_store.py`

---

## Decision 3 — ChromaDB for local development, Pinecone for production

**Date:** Phase 1 (storage layer)

**Decision:** Use ChromaDB locally (free, runs on disk, no account needed).
Switch to Pinecone when deploying the extension publicly.

**Alternatives considered:**
- Pinecone from day one: rejected because the free tier deletes indexes after
  7 days of inactivity, which is painful during a learning project.
- FAISS: rejected because it is harder to set up and has no built-in
  persistence without extra work.

**Reason:** ChromaDB needs zero setup — `pip install chromadb` and it works.
Data persists to disk automatically in `storage/chroma_data/`.

---

## Decision 4 — One ChromaDB collection for all emails

**Date:** Phase 1 (storage layer)

**Decision:** Store all email chunks in a single ChromaDB collection called
"emails", filtered by `thread_id` metadata when needed.

**Alternatives considered:**
- One collection per thread: rejected because ChromaDB has overhead per
  collection and you would end up with hundreds of collections for a real
  inbox, making cleanup and cross-thread search harder.

**Reason:** A single collection with metadata filtering is simpler, faster,
and scales well. ChromaDB's `where` clause makes per-thread filtering cheap.

---

## Decision 5 — Cosine similarity over euclidean distance

**Date:** Phase 1 (storage layer)

**Decision:** Configure the ChromaDB collection with `hnsw:space = cosine`.

**Reason:** Cosine similarity measures the *angle* between two vectors, not
their raw distance. For text embeddings this is better because a short email
and a long email about the same topic will have similar angles but very
different vector lengths — euclidean distance would penalise the longer one
unfairly.

---

## Decision 6 — We provide our own embeddings (embedding_function=None)

**Date:** Phase 1 (storage layer)

**Decision:** Pass `embedding_function=None` to ChromaDB and generate
embeddings ourselves in `ingestion/embedder.py`.

**Reason:** Gives us full control over which embedding model we use.
In development we use `sentence-transformers` (free, local). In production
we can swap to OpenAI or Anthropic embeddings by changing one file without
touching ChromaDB at all.

---

## Decision 4 — upsert() instead of add() in ChromaDB

**Date:** Phase 1 (storage layer)

**Decision:** Use ChromaDB's `upsert()` instead of `add()` for writing chunks.

**Alternatives considered:**
- `add()`: raises a hard error if you try to store a chunk_id that already
  exists. That means re-ingesting an email (e.g. after editing the chunker)
  would crash unless you deleted everything first.

**Reason:** `upsert()` adds the chunk if it is new, and silently overwrites
it if it already exists. Re-ingestion is always safe — run the pipeline as
many times as you like.

**Files:** `storage/chroma_store.py` — `add()` and `add_batch()` methods.

---

## Decision 5 — cosine similarity over L2 distance

**Date:** Phase 1 (storage layer)

**Decision:** Configure the ChromaDB collection to use cosine similarity
(`hnsw:space = cosine`) instead of the default L2 (Euclidean) distance.

**Alternatives considered:**
- L2 (default): measures raw geometric distance between vectors. Penalises
  longer texts simply because their vectors have larger magnitudes, even if
  the meaning is identical.

**Reason:** Cosine similarity measures the *angle* between vectors, not the
length. A short email and a long email about the same topic score equally
well. This is the standard choice for text embedding search.

**Files:** `storage/chroma_store.py` — `__init__()` method.

---

## Decision 6 — stdlib email module over third-party parsers

**Date:** Phase 1 (ingestion — parser)

**Decision:** Use Python's built-in `email` stdlib with `policy.default`
instead of third-party libraries like `mail-parser` or `flanker`.

**Alternatives considered:**
- `mail-parser`: extra pip dependency, wraps the same stdlib underneath.
- `flanker` (Mailgun): powerful but unmaintained since 2019.

**Reason:** Zero extra dependencies, ships with every Python installation,
handles RFC 2822 correctly.  `policy.default` gives the modern API
(`get_body()`, `get_content()`) which handles multipart and encoding cleanly.

**Files:** `ingestion/parser.py`

---

## Decision 7 — strip quoted reply lines during parsing

**Date:** Phase 1 (ingestion — parser)

**Decision:** Remove lines starting with ">" (quoted prior messages) from
each email body during parsing.

**Alternatives considered:**
- Keep quoted lines: they would be embedded twice in the vector store —
  once as the original email chunk, once quoted inside the reply.
  This inflates the index and confuses similarity search.

**Reason:** In a thread we already store every email as its own chunk.
Quoted text is pure duplication.  Removing it keeps chunks clean and
search results accurate.

**Files:** `ingestion/parser.py` — `_clean_body()` method.

---

## Decision 6 — stdlib email parser, no external library

**Date:** Phase 1 (ingestion)

**Decision:** Use Python's built-in `email` module with `policy.default`
instead of an external library like `mail-parser` or `flanker`.

**Alternatives considered:**
- `mail-parser` (pip): handles more edge cases but adds a dependency.
- `BeautifulSoup` for HTML: powerful but overkill — a small regex strip
  handles the common cases cleanly.

**Reason:** Python's modern email policy (introduced in 3.6) automatically
decodes base64/quoted-printable headers, handles MIME multipart, and manages
line endings. Zero extra dependencies for the most critical parsing work.

**Files:** `ingestion/parser.py`

---

## Decision 7 — strip reply chains in parser, not chunker

**Date:** Phase 1 (ingestion)

**Decision:** Remove quoted reply content ("> wrote:" chains) inside
`parser.py._clean_body()`, before the text reaches the chunker.

**Alternatives considered:**
- Strip in chunker: chunker would need to know about email-specific quote
  formats, mixing two concerns in one file.
- Keep quotes: each reply would embed the full history, causing duplicate
  content and inflated similarity scores.

**Reason:** The parser's job is to produce clean text. The chunker's job is
to split clean text. One concern per file.

**Files:** `ingestion/parser.py` — `_clean_body()`, `_QUOTE_PATTERNS`

---

## Decision 8 — Hybrid chunking: paragraph-first, sentence-window fallback

**Date:** Phase 1 (ingestion)

**Decision:** Split emails on blank lines (paragraphs) first. Only apply a
sliding sentence window when a paragraph exceeds max_chars (400).

**Alternatives considered:**
- One chunk per email: simple but one vector can't represent 5 topics well.
  Retrieval returns the whole email for every query — too noisy.
- Fixed character split: fast but cuts mid-sentence, destroying meaning.
  "The deadline is Fri" / "day EOD" are useless chunks.
- Sentence-window only: ignores the writer's own paragraph structure.

**Reason:** Email writers group one idea per paragraph naturally. Respecting
that structure produces semantically clean chunks without any ML.
The sentence-window fallback handles edge cases (one giant paragraph) cleanly.

**Files:** `ingestion/chunker.py` — `_split_into_segments()`, `_sentence_window()`

---

## Decision 9 — Metadata prefix in embedded text

**Date:** Phase 1 (ingestion)

**Decision:** Prepend "From: <name> | Subject: <subject> | " to the text
that gets embedded, while storing the clean segment separately in `raw_text`.

**Alternatives considered:**
- Embed raw segment only: simpler, but "Please confirm by Friday" has no
  context about who said it or what it's about in the vector space.

**Reason:** The prefix biases the vector toward sender + topic identity.
Queries like "What did Alice say about the report?" retrieve the right chunks
even when the body text doesn't mention Alice's name.
The raw_text field keeps the display text clean — users never see the prefix.

**Files:** `ingestion/chunker.py` — `_build_embed_text()`, `_build_metadata()`

---

## Decision 10 — ChunkerConfig dataclass for tunable parameters

**Date:** Phase 1 (ingestion)

**Decision:** Store max_chars, min_chars, sentence_overlap, and
include_metadata_prefix in a ChunkerConfig dataclass with sensible defaults.

**Reason:** Chunk size directly affects retrieval quality and will need tuning
as real email data is tested. Centralising parameters means one change flows
through the whole pipeline without hunting for magic numbers.

**Files:** `ingestion/chunker.py` — `ChunkerConfig`

---

## Decision 11 — sentence-transformers over OpenAI embeddings API

**Date:** Phase 1 (ingestion)

**Decision:** Use sentence-transformers (local model) for embeddings instead
of calling the OpenAI or Anthropic embeddings API.

**Alternatives considered:**
- OpenAI text-embedding-ada-002: high quality but costs money per chunk,
  requires internet on every ingest, adds latency.
- Anthropic embeddings: not available as a standalone API.

**Reason:** sentence-transformers runs entirely on your laptop — free, fast,
offline, no API key needed. For email data (short-to-medium text) the quality
difference vs a paid API is negligible. When deploying to production, you can
swap to a hosted embedding model by changing EmbedderConfig.model_name.

**Files:** `ingestion/embedder.py`

---

## Decision 12 — all-MiniLM-L6-v2 as default model

**Date:** Phase 1 (ingestion)

**Decision:** Use all-MiniLM-L6-v2 as the default embedding model.

**Model comparison:**
- all-MiniLM-L6-v2:   384 dims, 80MB,  256 tokens — best speed/quality for email
- all-MiniLM-L12-v2:  384 dims, 120MB, 256 tokens — slightly better, 50% slower
- all-mpnet-base-v2:  768 dims, 420MB, 384 tokens — best quality, 5x slower

**Reason:** Emails are short (50–400 chars per chunk). The quality gap between
L6 and mpnet is small for short text. L6 is 5x faster and 5x smaller — a
better trade-off for a laptop-based learning project.

**Files:** `ingestion/embedder.py` — DEFAULT_MODEL, MODEL_REGISTRY

---

## Decision 13 — lazy model loading

**Date:** Phase 1 (ingestion)

**Decision:** Load the sentence-transformers model on first use, not on import.

**Reason:** Loading takes ~2 seconds. If the model loaded on import, every
test file and every API server startup would wait 2 seconds even for tests
that mock the embedder. Lazy loading means import is instant and only the
first embed_chunks() / embed_query() call pays the load cost.

**Files:** `ingestion/embedder.py` — `_ensure_model_loaded()`

---

## Decision 14 — numpy → plain Python floats conversion

**Date:** Phase 1 (ingestion)

**Decision:** Convert numpy array output from model.encode() to plain Python
lists of floats before returning.

**Reason:** ChromaDB expects plain Python lists. numpy arrays cause silent
type errors in some versions. JSON serialisation (for the API layer later)
also requires plain floats, not numpy.float32. Converting once here means
no surprises anywhere downstream.

**Files:** `ingestion/embedder.py` — `_encode_in_batches()`

---

## Decision 15 — pipeline detects full vs incremental automatically

**Date:** Phase 1 (ingestion)

**Decision:** `ingest_thread()` checks whether chunks already exist for the
thread_id and automatically chooses full ingest or incremental update —
the caller never needs to pass a flag.

**Reason:** When the Chrome extension calls POST /ingest it shouldn't need
to know whether this is a new thread or an update. The pipeline handles it.
Simpler API surface, fewer bugs.

**Files:** `ingestion/pipeline.py` — `ingest_parsed_thread()`

---

## Decision 16 — predict first chunk_id to detect new emails

**Date:** Phase 1 (ingestion)

**Decision:** Use `_predict_first_chunk_id()` (thread_id_e{pos:03d}_c000)
to check whether an email was already ingested, without chunking it first.

**Alternatives considered:**
- Chunk everything then check which chunk_ids are new: wastes embedding
  calls on emails we already have.
- Store a separate list of processed email positions: extra state to manage.

**Reason:** Every email's first chunk always has index c000. If that ID
exists in the store, the email was already ingested — no need to re-chunk.
Zero overhead, no extra storage.

**Files:** `ingestion/pipeline.py` — `_predict_first_chunk_id()`

---

## Decision 17 — sort emails by date inside ingest_thread()

**Date:** Phase 1 (ingestion)

**Decision:** Sort ParsedEmail objects by date inside `ingest_thread()`
before chunking and re-assign position values after sorting.

**Reason:** For many-to-one threads (teacher → students), replies arrive
out of order. Sorting ensures chunk positions reflect true chronological
order so `get_thread_chunks()` returns the conversation in the right sequence.
datetime.min used as fallback for emails with missing dates.

**Files:** `ingestion/pipeline.py` — `ingest_thread()`

---

## Decision 18 — two-level sort in get_thread_chunks()

**Date:** Phase 1 (testing)

**Found during:** test_05_many_to_one_thread_ordering on Windows machine.

**Bug:** `get_thread_chunks()` sorted chunks by `chunk_index` alone.
When an email produced 2 chunks (chunk_index 0 and 1), the second chunk
had chunk_index=1 which sorted after email_position=3 chunk_index=0,
producing order [0, 1, 2, 3, 0] instead of [0, 0, 1, 2, 3].

**Fix:** Sort by `(email_position, chunk_index)` as a tuple — email
position is the primary sort key, chunk index is the tiebreaker within
one email.

```python
# before
chunks.sort(key=lambda c: c.metadata.get("chunk_index", 0))

# after
chunks.sort(key=lambda c: (
    c.metadata.get("email_position", 0),
    c.metadata.get("chunk_index", 0)
))
```

**Files:** `storage/chroma_store.py` — `get_thread_chunks()`

---

## Decision 19 — Windows CRLF line ending normalisation

**Date:** Phase 1 (testing)

**Found during:** test_05 on Windows — thread_03.txt was parsed as 1 email
instead of 4 because Windows saves files with \\r\\n line endings but the
parser split on \\n only.

**Fix:** Normalise line endings at the top of `parse_thread()` before
splitting on `\nFrom:`.

```python
raw = raw.replace('\r\n', '\n').replace('\r', '\n')
```

**Files:** `ingestion/parser.py` — `parse_thread()`

---

## Decision 20 — RetrievalResult separates display from storage

**Date:** Phase 2 (retrieval)

**Decision:** Introduce a `RetrievalResult` dataclass that flattens chunk
metadata into named fields, separate from the low-level `SearchResult`.

**Alternatives considered:**
- Use `SearchResult` directly everywhere: callers would need to know the
  metadata dict key names, causing tight coupling to the storage schema.

**Reason:** `RetrievalResult` gives the AI layer and API layer stable,
named attributes (`.sender`, `.date`, `.text`). If the metadata schema
changes in storage, only `_to_retrieval_result()` needs updating — nothing
else breaks. Also adds `to_context_block()` so prompt construction lives
next to the data it formats, not scattered through the AI layer.

**Files:** `retrieval/retriever.py` — `RetrievalResult`, `_to_retrieval_result()`

---

## Decision 21 — same Embedder instance for query and chunk embedding

**Date:** Phase 2 (retrieval)

**Decision:** `Retriever.__init__()` creates its own `Embedder` instance
using the same default config as the ingestion pipeline.

**Reason:** Query vectors and chunk vectors MUST come from the same model.
If you embed chunks with model A and queries with model B, the vectors live
in different spaces — similarity scores are meaningless.
Using the same `EmbedderConfig` defaults as `IngestionPipeline` guarantees
this automatically. If you ever switch models, change the default in one
place and both ingestion and retrieval update together.

**Files:** `retrieval/retriever.py` — `__init__()`, `retrieve()`

---

## Decision 22 — OpenAI SDK over Anthropic SDK

**Date:** Phase 3 (AI layer)

**Decision:** Use the OpenAI SDK (gpt-4o-mini) for all AI calls instead
of the Anthropic SDK (Claude).

**Reason:** User preference — wanted to use OpenAI. The Repository Pattern
means this is a one-file decision. If the project switches to Anthropic
later, only `ai/openai_client.py` changes. All prompts, analyzer, responder,
retrieval, and ingestion code stays identical.

**Files:** `ai/openai_client.py`

---

## Decision 23 — one API call for summary + action items

**Date:** Phase 3 (AI layer)

**Decision:** Use `analyze_full_prompt()` to get both summary and action
items in a single API call rather than two separate calls.

**Alternatives considered:**
- Two calls (one for summary, one for actions): doubles latency and cost.
  For a Chrome extension where the user is waiting, 2x latency is noticeable.

**Reason:** A structured prompt asking for both with a clear `SUMMARY:` /
`ACTION ITEMS:` format is reliable and fast. Simple string split on
`ACTION ITEMS:` parses the response cleanly.

**Files:** `ai/prompts.py` — `analyze_full_prompt()`
           `ai/analyzer.py` — `_parse_analysis_response()`

---

## Decision 24 — different temperatures per feature

**Date:** Phase 3 (AI layer)

**Decision:** Summary / actions / Q&A use temperature 0.2.
Draft reply uses temperature 0.5.

**Reason:** Analysis and Q&A need factual, consistent output — low
temperature keeps the model on-topic and prevents hallucination.
Draft replies need natural, varied phrasing — slightly higher temperature
prevents robotic-sounding output while staying grounded in the thread.

**Files:** `ai/analyzer.py` — `_run_analysis()`
           `ai/responder.py` — `_run_draft_reply()`, `_run_qa()`

---

## Decision 25 — never raise exceptions from AI methods

**Date:** Phase 3 (AI layer)

**Decision:** Every public method in analyzer.py and responder.py returns
a result object with success=True/False rather than raising exceptions.

**Reason:** The Chrome extension must never crash due to an OpenAI API
failure (network error, rate limit, invalid key). Returning a failed result
object lets the API layer (Phase 4) return a clean HTTP 503 response to
the extension instead of an unhandled 500 error.

**Files:** `ai/openai_client.py` — `chat()`
           `ai/analyzer.py` — `_failed_result()`
           `ai/responder.py` — `_failed_reply()`, `_failed_qa()`

---

## Decision 26 — Gmail push notifications over polling

**Date:** Phase 4 (Gmail integration)

**Decision:** Use Gmail's `watch()` API with Google Cloud Pub/Sub push
notifications instead of polling the Gmail API on a timer.

**Alternatives considered:**
- Poll every N seconds with `messages.list()`: wastes API quota checking
  for changes that usually aren't there, and introduces up to N seconds
  of latency before a new email is detected.

**Reason:** Push notifications arrive within seconds of a new email,
cost zero API calls when nothing happens, and scale naturally — Gmail
does the watching, our server just reacts.

**Files:** `gmail/gmail_auth.py` — `setup_gmail_watch()`
           `gmail/gmail_webhook.py`

---

## Decision 27 — historyId as the incremental sync cursor

**Date:** Phase 4 (Gmail integration)

**Decision:** Use Gmail's `historyId` (a strictly increasing cursor in
Gmail's event log) to fetch exactly what changed since the last successful
sync, via `history.list(startHistoryId=...)`.

**Reason:** A Pub/Sub notification only tells you "something changed" plus
the new historyId — not what changed. `history.list()` returns every event
between the last saved id and now in one call, so even hours of downtime
catch up correctly without missing or duplicating emails.

**Files:** `gmail/gmail_client.py` — `get_new_messages()`
           `gmail/history_store.py`

---

## Decision 28 — save historyId only after successful ingestion

**Date:** Phase 4 (Gmail integration)

**Decision:** `HistoryStore.set_history_id()` is called at the END of
`_process_new_messages()`, after every thread has been normalized and
ingested — never before.

**Reason:** If the server crashes mid-ingestion, the old historyId is
still on disk. The next webhook call re-fetches the same range and
re-ingests. Because `ChromaStore.add()` uses `upsert()` (Decision 4),
re-ingesting is always safe — no duplicate chunks, no data loss.

**Files:** `gmail/gmail_webhook.py` — `_process_new_messages()`

---

## Decision 29 — deduplicate webhook events by thread_id

**Date:** Phase 4 (Gmail integration)

**Decision:** Before normalizing and ingesting, the webhook collapses
multiple history events that share the same `thread_id` into one.

**Reason:** A burst of replies to one thread produces one history event
per message, but `normalize_thread()` always fetches the full thread
anyway. Processing the same thread 3 times for 3 replies would triple
the embedding cost for no benefit — one ingest captures all of them.

**Files:** `gmail/gmail_webhook.py` — `_process_new_messages()`

---

## Decision 30 — background task for webhook response

**Date:** Phase 4 (Gmail integration)

**Decision:** The `/gmail/webhook` endpoint returns HTTP 200 immediately
and performs ingestion in a FastAPI `BackgroundTask`.

**Alternatives considered:**
- Ingest synchronously before responding: risks exceeding Pub/Sub's
  10-second response window on large threads, causing Google to retry
  the same notification.

**Reason:** Pub/Sub requires a fast 200 response. Decoupling the response
from the actual ingestion work guarantees we never time out, regardless
of thread size or embedding latency.

**Files:** `gmail/gmail_webhook.py` — `gmail_webhook()`

---

## Decision 31 — always return HTTP 200 from the webhook

**Date:** Phase 4 (Gmail integration)

**Decision:** Every code path in `/gmail/webhook` — malformed JSON,
invalid token, decode failure, or processing error — returns HTTP 200.
Errors are logged server-side, never surfaced as a non-2xx response.

**Reason:** Pub/Sub treats any non-2xx response as a delivery failure and
retries indefinitely. A permanently malformed message (e.g. from a
misconfigured subscription) would retry forever and spam the logs.
Returning 200 with an internal error log breaks that retry loop while
still preserving visibility into the failure.

**Files:** `gmail/gmail_webhook.py` — `gmail_webhook()`

---

## Decision 32 — singleton dependencies via lru_cache

**Date:** Phase 4 (API layer)

**Decision:** Every shared resource (ChromaStore, IngestionPipeline,
Retriever, Ranker, EmailAnalyzer, EmailResponder, GmailClient,
HistoryStore) is created via a `@lru_cache(maxsize=None)` function and
injected into routes through FastAPI's `Depends()`.

**Alternatives considered:**
- Create instances per-request inside each route: would open a new
  ChromaDB connection on every API call, causing file-lock conflicts
  and reloading the embedding model repeatedly.

**Reason:** `lru_cache` is the simplest correct singleton pattern in
Python — each function runs exactly once, every subsequent call returns
the cached object. Combined with FastAPI's dependency injection, routes
stay decoupled from how instances are constructed.

**Files:** `api/dependencies.py`

---

## Decision 33 — warm singletons during FastAPI lifespan startup

**Date:** Phase 4 (API layer)

**Decision:** Every `get_*()` dependency function is called once inside
the `lifespan()` startup block, before the server accepts requests.

**Reason:** Without this, the first request to any endpoint would pay
the full initialization cost — opening ChromaDB, loading the
sentence-transformers model (~2s), and validating the OpenAI key — all
inline with the user's first request. Warming everything at startup
moves that cost to boot time, where it's expected.

**Files:** `api/main.py` — `lifespan()`

---

## Decision 34 — two-mode request schemas (raw_text vs thread_id)

**Date:** Phase 4 (API layer)

**Decision:** `/analyze`, `/reply`, and `/ask` all accept an optional
`raw_text` and an optional `thread_id` in the same request schema,
choosing direct mode or retrieval mode based on which is present.

**Reason:** This mirrors the two-mode methods already built into
`analyzer.py` and `responder.py` in Phase 3 (Decision-equivalent design
from that phase). The API layer stays a thin pass-through rather than
introducing new branching logic — `routes.py` only decides which
existing method to call.

**Files:** `api/models.py`, `api/routes.py`

---

## Decision 35 — three-mechanism query router replaces broad/narrow-only classifier

**Date:** Post-Phase 3 improvement (RAG hardening)

**Problem discovered:** Asking "briefly explain the mail and the issue"
returned "I could not find that information in this email thread" because
the question embeds far from any specific fact chunk — it describes an
action on the thread, not a fact within it. The original broad/narrow
classifier was also susceptible to false-positives: "summarize message 4"
contains "summarize" (a broad signal) and would have been misrouted to
broad similarity search instead of a direct positional lookup.

**Decision:** Replace the broad/narrow-only classifier with a three-mechanism
router (`ai/query_router.py`) that checks mechanisms in strict priority order:
  1. RECONSTRUCT — "from the start", "walk me through", "messages 1 to 5"
  2. DIRECT       — "message 4", "the last email", "what did alice say"
  3. SIMILARITY   — everything else, then sub-classified broad/narrow/hybrid

**Why priority order matters:** "summarize message 4" contains "summarize"
(a broad signal). If SIMILARITY were checked first it would misfire. DIRECT
must be checked before SIMILARITY, and RECONSTRUCT before both, so positional
and structural intent is never overridden by topical similarity matching.

**Files:** `ai/query_router.py` (new unified router)

---

## Decision 36 — ThreadFetcher executes Mechanisms B and C without embeddings

**Date:** Post-Phase 3 improvement (RAG hardening)

**Decision:** Introduce `ai/thread_fetcher.py` as a pure metadata-lookup
executor for DIRECT and RECONSTRUCT decisions. It calls
`ChromaStore.get_thread_chunks()` (which already returns position-sorted
chunks from Phase 1) and filters by `email_position`, relative position,
sender name/email, or a positional range — no embedding calls, no ranker.

**Key behaviours verified:**
- Multi-chunk messages: "the 3rd message" returns ALL chunks at position 2,
  not just the first one.
- Multi-message senders: "what did bob say" returns chunks from every email
  Bob sent in the thread.
- Out-of-range: "message 99" on a 4-message thread returns a clean,
  honest "this thread only has 4 messages" answer — not a crash or silence.
- Range clamping: "messages 3 to 99" clamps to what actually exists.
- 1-indexed translation: user says "message 4", internal position is 3.

**Files:** `ai/thread_fetcher.py` (new)

---

## Decision 37 — Approach 4 fallback: full thread fetch when similarity returns empty

**Date:** Post-Phase 3 improvement (RAG hardening)

**Decision:** After the SIMILARITY path runs, if `ranked.has_results` is
False (all chunks scored below min_score threshold or top_k returned
nothing), automatically retry by fetching the full thread in position order
via ThreadFetcher — the same path as RECONSTRUCT FULL.

**Alternatives considered:**
- Return "I could not find that information": correct but unhelpful when
  the information genuinely exists in the thread.
- Lower min_score globally: would degrade precision for narrow questions.

**Reason:** A broad question that genuinely has an answer should never
return an empty non-answer. The fallback is triggered only when similarity
already failed, so precision on narrow questions is completely unaffected.
The cost is a slightly longer response time on fallback hits (one extra
get_thread_chunks call), which is acceptable.

**Files:** `ai/responder.py` — `_answer_via_similarity()`

---

## Decision 38 — routing_used field on QAResult for observability

**Date:** Post-Phase 3 improvement (RAG hardening)

**Decision:** Add a `routing_used` string field to `QAResult` that records
which mechanism was actually used: "direct", "reconstruct",
"similarity_narrow", "similarity_broad", "similarity_hybrid", "direct_text".

**Reason:** Without this, there is no way to know after the fact why a
particular question was answered the way it was. During development and
debugging this is essential — "why did this question go through similarity
when it should have been direct?" The field is also surfaced in the API
response so the Chrome extension can optionally show it in developer mode.

**Files:** `ai/responder.py` — `QAResult`, `_run_qa()`

---

## Decision 39 — prefill path in _run_qa() for out-of-range messages

**Date:** Post-Phase 3 improvement (RAG hardening)

**Decision:** When ThreadFetcher returns `ok=False` (e.g. "message 99
doesn't exist"), `_run_qa()` accepts an optional `prefill` string. If
set, the model is not called at all — the prefill string becomes the
answer directly and `success=True` is returned.

**Alternatives considered:**
- Return success=False with the error message: misleading — the system
  worked correctly, the request was simply out of range.
- Call the model with an empty context: wastes an API call and produces
  a hallucinated or confusing answer.

**Reason:** "You asked for message 99, but this thread only has 4 messages"
is a correct, complete, useful answer. It should be presented to the user
as a successful response with a clear explanation, not as a pipeline error.

**Files:** `ai/responder.py` — `_run_qa()`, `_answer_via_fetch()`

---
 
## Decision 40 — Fly.io over Hugging Face / Railway / Heroku
 
**Date:** Phase 5 (CI/CD and deployment)
 
**Decision:** Deploy to Fly.io with a persistent volume at /data.
 
**Alternatives considered:**
- Hugging Face Spaces: rejected — free tier sleeps after inactivity.
  A sleeping server misses Pub/Sub webhook deliveries, breaking the
  core Gmail ingestion feature silently.
- Railway: good option but Fly.io free tier stays awake without
  configuration and has better volume support.
- Heroku: paid-only for always-on dynos, no persistent filesystem.
**Reason:** `auto_stop_machines = false` in fly.toml guarantees the
server never sleeps. Native volume support solves the persistence
problem with one config line. Tokyo (nrt) region minimises latency.
 
**Files:** `fly.toml`
 
---
 
## Decision 41 — persistent volume for ChromaDB, gmail_history, token.json
 
**Date:** Phase 5 (CI/CD and deployment)
 
**Decision:** Mount a Fly.io persistent volume at /data and point all
three stateful files there via environment variables:
  CHROMA_DB_PATH       = /data/chroma_data
  GMAIL_HISTORY_FILE   = /data/gmail_history.json
  GOOGLE_TOKEN_FILE    = /data/token.json
 
**Alternatives considered:**
- External ChromaDB (Pinecone): correct long-term plan but premature
  for single-user deployment. Planned for Phase 6 (multi-user).
- Rebuild data after each deploy: means every deployment loses all
  ingested email chunks — unacceptable for a useful product.
**Reason:** All three files already read their paths from environment
variables (set during Phase 1-4). Zero code changes needed. The volume
survives container restarts and deployments.
 
**Files:** `fly.toml`, `Dockerfile`
 
---
 
## Decision 42 — file secrets via base64 environment variables
 
**Date:** Phase 5 (CI/CD and deployment)
 
**Decision:** Store token.json and credentials.json as base64-encoded
Fly.io secrets (GOOGLE_TOKEN_B64, GOOGLE_CREDS_B64). startup.sh decodes
them to files on the persistent volume at container start.
 
**Alternatives considered:**
- Bake into Docker image: critical security risk — anyone with image
  access has your Gmail OAuth tokens.
- Store as plain env vars: not possible — they are JSON files containing
  newlines and special characters.
- Manual copy to volume via fly ssh: fragile — breaks on every new
  volume or machine replacement.
**Reason:** Base64 encoding is the standard 12-factor approach for
file-based secrets. The decode happens at startup before the app runs,
so all downstream code sees a normal file path with no changes needed.
 
**Files:** `startup.sh`
 
---
 
## Decision 43 — multi-stage Dockerfile
 
**Date:** Phase 5 (CI/CD and deployment)
 
**Decision:** Two-stage build: Stage 1 installs all dependencies
(including sentence-transformers + PyTorch, ~800MB) into /opt/venv
using build tools. Stage 2 copies only /opt/venv into a clean
python:3.13-slim image — no gcc, no pip, no build artifacts.
 
**Reason:** Smaller runtime image = faster deploys, smaller attack
surface, less RAM used by the container at runtime. Build tools that
are only needed during pip install have no reason to be in production.
 
**Files:** `Dockerfile`
 
---
 
## Decision 44 — --remote-only for Fly.io deploys in CD
 
**Date:** Phase 5 (CI/CD and deployment)
 
**Decision:** Use `flyctl deploy --remote-only` in the CD pipeline
rather than building locally in the GitHub Actions runner.
 
**Reason:** sentence-transformers + PyTorch produces a ~1.5GB
uncompressed image. GitHub Actions free runners have 7GB RAM —
sufficient but slow for a large image build. Remote builds run on
Fly.io's own build infrastructure which is optimised for this and
keeps build cache between deploys, making subsequent deploys faster.
 
**Files:** `.github/workflows/cd.yml`
 
---
 
## Decision 45 — test_ai excluded from CI
 
**Date:** Phase 5 (CI/CD and deployment)
 
**Decision:** `test_ai.py` is NOT run in the CI pipeline. Only
test_ingestion, test_retrieval, and router classification tests run
on every push.
 
**Reason:** test_ai makes real OpenAI API calls — it costs money,
requires network access, and is non-deterministic (model wording
varies between runs). CI should be fast, free, and deterministic.
test_ai is run manually before any release: `python -m tests.test_ai`.
 
**Files:** `.github/workflows/ci.yml`

---
 
## Decision 46 — PostgreSQL on Neon over SQLite
 
**Date:** Phase 6 (multi-user)
 
**Decision:** Use Neon serverless PostgreSQL for the user database
instead of SQLite on the persistent volume.
 
**Alternatives considered:**
- SQLite on Fly.io volume: zero setup, good up to ~100 users, but
  no concurrent writes, no hosted dashboard, harder to inspect in
  production.
**Reason:** Neon's free tier gives a hosted PostgreSQL with a web
dashboard, connection string ready in 2 minutes, and scales to zero
when idle (no charges). SQLAlchemy abstracts the difference so the
ORM code works identically against both.
 
**Files:** `db/database.py`, `db/models.py`
 
---
 
## Decision 47 — NullPool for Neon serverless connection
 
**Date:** Phase 6 (multi-user)
 
**Decision:** Use SQLAlchemy's `NullPool` — creates a fresh connection
per request and closes it immediately, no persistent pool.
 
**Reason:** Neon is serverless — the compute pauses between uses. A
standard connection pool holds connections open permanently and silently
breaks when Neon's compute wakes from a cold start. NullPool matches
how serverless databases are designed to be used.
 
**Files:** `db/database.py` — `_build_engine()`
 
---
 
## Decision 48 — Strip sslmode from asyncpg URL
 
**Date:** Phase 6 (multi-user) — bug fix during testing
 
**Problem:** asyncpg raises `connect() got an unexpected keyword
argument 'sslmode'` when `sslmode=require` is present in the URL.
 
**Fix:** Strip `sslmode=...` from the URL entirely and pass
`ssl=True` via `connect_args` instead. asyncpg accepts `ssl=True`
but not the URL parameter form.
 
**Files:** `db/database.py` — `_make_async_url()`
 
---
 
## Decision 49 — per-user ChromaDB collections
 
**Date:** Phase 6 (multi-user)
 
**Decision:** Each user gets their own ChromaDB collection named
`email_chunks_{user_id_no_dashes}` rather than sharing one collection.
 
**Alternatives considered:**
- Shared collection with user_id metadata filter: requires a WHERE
  clause on every query, and a bug that omits the filter would expose
  all users' emails to each other.
**Reason:** Collection-level isolation is a hard boundary — no filter
logic, no cross-user leakage possible. The `collection_name` property
on the `User` model makes this automatic.
 
**Files:** `db/models.py` — `User.collection_name`
 
---
 
## Decision 50 — Gmail OAuth as the only auth method (no passwords)
 
**Date:** Phase 6 (multi-user)
 
**Decision:** Users authenticate exclusively via Google OAuth.
No password storage, no password reset flow.
 
**Reason:** The system already needs Gmail OAuth to access the user's
inbox. Using the same flow for identity means one approval covers both
authentication and Gmail access. No password means no password breach
risk, no reset emails, and no credential management.
 
**Files:** `auth/oauth_flow.py`
 
---
 
## Decision 51 — Session token over JWT
 
**Date:** Phase 6 (multi-user)
 
**Decision:** Issue opaque session tokens (random 256-bit strings)
stored in the `sessions` table rather than self-contained JWTs.
 
**Alternatives considered:**
- JWT: self-contained, no database lookup needed. But cannot be
  revoked without a blocklist. If a token leaks, it's valid until
  expiry with no way to invalidate it.
**Reason:** Opaque tokens can be revoked instantly by setting
`is_active=False`. The database lookup on every request is one indexed
query — negligible overhead. Security tradeoff strongly favours
revocable tokens for an email system.
 
**Files:** `db/models.py` — `Session`, `db/user_store.py` — `create_session()`
 
---
 
## Decision 52 — Depends() over BaseHTTPMiddleware for auth
 
**Date:** Phase 6 (multi-user)
 
**Decision:** Authentication uses FastAPI's `Depends(get_current_user)`
on a per-route basis rather than a global `BaseHTTPMiddleware`.
 
**Reason:** `BaseHTTPMiddleware` runs on every request including
`/auth/callback`, `/health`, and `/gmail/webhook` which each have
their own auth logic. `Depends()` is opt-in — only protected routes
pay the auth cost. This is the standard FastAPI pattern for
mixed-auth APIs.
 
**Files:** `auth/middleware.py`
 
---
 
## Decision 53 — PKCE required for Web Application OAuth client
 
**Date:** Phase 6 (multi-user) — bug fix during testing
 
**Problem:** "Missing code verifier" error from Google after switching
from Desktop app client to Web application client. Google enables
PKCE by default on newer Web application clients.
 
**Fix:** Set `flow.code_challenge_method = "S256"` on the Flow object.
Store `flow.code_verifier` in the server-side session during `/auth/login`
and send it back during token exchange in `/auth/callback`.
 
**Files:** `auth/oauth_flow.py` — `_build_flow()`, `login()`, `callback()`
 
---
 
## Decision 54 — Return JSON from callback instead of URL fragment redirect
 
**Date:** Phase 6 (multi-user) — bug fix during testing
 
**Problem:** Redirecting to `/docs#token=...` produced a malformed URL
(`/docs#/token%3D...`) because Swagger UI internally redirects `/docs`
to `/docs/` and the `=` sign in the fragment got URL-encoded.
 
**Fix:** Return a JSON response directly from the callback with the
session token instead of a redirect with a URL fragment.
 
**Reason:** The URL fragment pattern (`#token=`) is a browser-only
technique. For the Chrome extension, receiving a clean JSON response
is simpler. For a web app, a proper OAuth library would handle the
redirect. Returning JSON is the cleanest approach for an API backend.
 
**Files:** `auth/oauth_flow.py` — `callback()`