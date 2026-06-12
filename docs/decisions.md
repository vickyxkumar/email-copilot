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