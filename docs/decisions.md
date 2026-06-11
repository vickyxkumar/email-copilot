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