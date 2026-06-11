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