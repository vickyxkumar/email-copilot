# Phase 1 — Ingestion Pipeline

## What this phase does

Takes a raw email thread (plain text) and stores it as searchable vector
chunks in ChromaDB. After Phase 1 completes, you can ask "which chunks are
most similar to this question?" and get back the right pieces of the right
emails.

**Input:** raw email text string + a thread_id  
**Output:** chunks stored in ChromaDB on disk, persisted across restarts

---

## Files built in this phase

```
storage/
├── vector_store.py     Abstract base class — the VectorStore contract
└── chroma_store.py     ChromaDB implementation of VectorStore

ingestion/
├── parser.py           Raw email text → ParsedThread / ParsedEmail
├── chunker.py          ParsedThread → list of EmailChunk (text split into pieces)
├── embedder.py         EmailChunk list → vectors filled in (via sentence-transformers)
└── pipeline.py         Orchestrates all four in order

tests/
├── fixtures/
│   ├── thread_01.txt   Q3 Report Review — 3 people, 3 emails
│   ├── thread_02.txt   Interview scheduling — 2 emails
│   ├── thread_03.txt   Teacher → 3 students (many-to-one, out-of-order)
│   └── thread_04.txt   Newsletter — single email, no replies
└── test_ingestion.py   10 end-to-end tests — all passing
```

---

## How it works — the 7 steps

Every call to `pipeline.ingest_thread(raw, thread_id)` runs these steps:

```
Step 1 — PARSE
  raw email text
       ↓ EmailParser.parse_thread()
  ParsedThread (list of ParsedEmail objects)
  Each ParsedEmail has: sender, subject, date, clean body, position

Step 2 — SORT
  Sort ParsedEmail list by date ascending
  Re-assign position values after sort
  WHY: many-to-one threads (teacher → students) arrive out of order

Step 3 — DETECT existing chunks
  Ask ChromaDB: which chunk_ids already exist for this thread_id?
  If none → full ingest
  If some → incremental (only process emails whose first chunk is missing)

Step 4 — FILTER emails to process
  Skip emails already ingested (their c000 chunk exists)
  Only process new emails

Step 5 — CHUNK
  EmailChunker.chunk_single_email() for each new email
  Strategy: paragraph split first, sentence window fallback for long paragraphs
  Each chunk carries: chunk_id, thread_id, text (with metadata prefix), metadata

Step 6 — EMBED
  Embedder.embed_chunks() fills chunk.embedding for all new chunks
  Model: all-MiniLM-L6-v2 (384 dimensions, runs locally, free)
  Batched in groups of 32 for efficiency

Step 7 — STORE
  ChromaStore.add_batch() writes all new chunks to ChromaDB
  upsert() used — always safe to re-run, no duplicate errors
```

---

## Key data structures

### EmailChunk (storage/vector_store.py)
The unit of storage. One chunk = one piece of one email.

```python
EmailChunk(
    chunk_id  = "thread_01_e002_c001",  # thread + email position + chunk index
    thread_id = "thread_01",
    text      = "From: Alice Smith | Subject: Q3 Report | The revenue figure...",
    embedding = [0.23, -0.11, ...],     # 384 floats — filled by embedder
    metadata  = {
        "email_position" : 2,           # which email in the thread (0 = oldest)
        "chunk_index"    : 1,           # which chunk within that email
        "sender"         : "alice@example.com",
        "sender_name"    : "Alice Smith",
        "subject"        : "Q3 Report Review",
        "date_iso"       : "2025-06-02T09:00:00+00:00",
        "raw_text"       : "The revenue figure on page 4 is wrong...",
        "thread_id"      : "thread_01",
    }
)
```

### IngestionResult (ingestion/pipeline.py)
Returned by every pipeline call.

```python
IngestionResult(
    thread_id        = "thread_01",
    emails_processed = 1,       # new emails chunked this run
    chunks_created   = 2,       # new chunks written to ChromaDB
    chunks_skipped   = 3,       # emails already in DB, skipped
    was_incremental  = True,    # True = update, False = first ingest
    elapsed_seconds  = 1.23,
    errors           = []       # empty = clean run
)
```

---

## Ingestion modes

### Full ingest — first time a thread is seen
```python
pipeline.ingest_thread(raw, thread_id="thread_01")
# → IngestionResult [full ingest] emails=3 chunks created=6 skipped=0
```

### Incremental — new reply arrives
```python
# Same thread_id, updated raw text with new reply appended
pipeline.ingest_thread(updated_raw, thread_id="thread_01")
# → IngestionResult [incremental update] emails=1 chunks created=2 skipped=6
```

The pipeline detects automatically which mode to use — you never pass a flag.

### Re-running the same thread — safe and free
```python
pipeline.ingest_thread(same_raw, thread_id="thread_01")
# → IngestionResult emails=0 chunks created=0 skipped=6
```

---

## The Repository Pattern

The ingestion pipeline never imports `chromadb` directly. It only talks to
the `VectorStore` abstract interface. This means swapping to Pinecone for
production is one change in `config.py` — nothing in ingestion, chunking,
embedding, or retrieval changes.

```
ingestion/pipeline.py
       ↓ calls
storage/vector_store.py   ← interface (abstract)
       ↑ implemented by
storage/chroma_store.py   ← ChromaDB (local dev)
storage/pinecone_store.py ← Pinecone (production, future)
```

---

## Chunking strategy

**Why not one chunk per email?**
One vector can't represent 5 different topics accurately. Search would
return the whole email for every query — too noisy.

**Why not fixed character splits?**
Cuts mid-sentence. "The deadline is Fri" / "day EOD" are meaningless chunks.

**What we do — hybrid:**
1. Split on blank lines (paragraphs) — respects the writer's own groupings
2. If a paragraph exceeds 400 chars — apply sentence sliding window with
   1-sentence overlap so no idea is cut mid-thought

**Metadata prefix:**
Each chunk's embedded text starts with `"From: Alice Smith | Subject: Q3 Report | "`.
This biases the vector toward sender + topic, improving queries like
"What did Alice say about the report?" even when the body text doesn't
mention Alice by name. The `raw_text` field in metadata keeps the clean
display text — users never see the prefix.

---

## Embedding model

**Model:** `all-MiniLM-L6-v2` from sentence-transformers  
**Dimensions:** 384  
**Size:** ~80MB (downloaded once, cached locally)  
**Runs:** on CPU, no GPU needed  
**Cost:** free, no API calls  

First run downloads the model. Every run after loads from local cache
in ~2 seconds.

To use a higher quality model (slower, larger):
```python
from ingestion.embedder import EmbedderConfig
config   = EmbedderConfig(model_name='all-mpnet-base-v2')  # 768 dims, 420MB
embedder = Embedder(config)
```

---

## Running the tests

```bash
# from project root
python -m tests.test_ingestion
```

**Expected output:**
```
============================================================
  Phase 1 — Ingestion Pipeline  End-to-End Tests
============================================================
[test_01_full_ingest_simple_thread]  PASS  6 chunks from 3 emails
[test_02_incremental_update]         PASS  +2 chunk(s), 3 skipped
[test_03_idempotent_reingest]        PASS  re-run stored 0 new chunks
[test_04_interview_thread]           PASS  4 chunks, dates captured
[test_05_many_to_one_thread_ordering] PASS  4 emails in date order
[test_06_single_email_no_replies]    PASS  single email → 2 chunk(s)
[test_07_multiple_threads_no_crossover] PASS  no overlap
[test_08_delete_thread]              PASS  thread_01 gone, thread_02 intact
[test_09_get_thread_stats]           PASS  3 emails, 6 chunks
[test_10_metadata_prefix_in_text]    PASS  prefix in text, clean in raw_text
============================================================
  Results:  10 passed   0 failed   (10 total)
============================================================
```

---

## Known limitations (addressed in future phases)

| Limitation | Phase it's addressed |
|---|---|
| Attachments (PDF, images) not parsed | Phase 5 |
| No Gmail / Outlook API connection yet | Phase 4 |
| Pinecone not wired up | Phase 4 (deployment) |
| No retrieval yet — chunks stored but not searched | Phase 2 |

---

## What comes next — Phase 2 (Retrieval)

Phase 2 builds on top of what Phase 1 stored. It adds:

- `retrieval/retriever.py` — embed a question, search ChromaDB, return
  the most relevant chunks
- `retrieval/ranker.py` — score and filter results so only high-confidence
  chunks reach the AI layer

The chunks stored in Phase 1 are the raw material. Phase 2 is the search
engine that finds the right ones.