"""
FILE:    ingestion/pipeline.py
PURPOSE: Orchestrate the full ingestion flow — raw email text in,
         searchable chunks stored in ChromaDB out.
WHY:     parser, chunker, embedder and chroma_store each do one job.
         pipeline.py is the only file that knows the order they run in.
         Nothing outside this file needs to understand how ingestion works
         internally — they just call pipeline.ingest_thread() and it's done.

TWO INGESTION MODES
-------------------
  Full ingest  — first time a thread is seen.
                 Parse → sort → chunk all emails → embed → store all chunks.

  Incremental  — a new reply arrives on an existing thread.
                 Parse the new email only → chunk → embed → store new chunks.
                 Old chunks are untouched. Cost = 1 email regardless of
                 how many emails are already in the thread.

USED BY: api/routes.py (Phase 4), tests/test_ingestion.py
DEPENDS: ingestion/parser.py, ingestion/chunker.py, ingestion/embedder.py
         storage/vector_store.py, storage/chroma_store.py (via config)
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

from ingestion.chunker import EmailChunker, ChunkerConfig
from ingestion.embedder import Embedder, EmbedderConfig
from ingestion.parser import EmailParser, ParsedThread
from storage.vector_store import EmailChunk, VectorStore


# ─────────────────────────────────────────────
#  RESULT OBJECT
# ─────────────────────────────────────────────

@dataclass
class IngestionResult:
    """
    Returned by every pipeline call so the caller knows what happened.

    Fields
    ------
    thread_id        : the thread that was ingested
    emails_processed : how many emails were parsed and chunked this run
    chunks_created   : how many new chunks were written to the store
    chunks_skipped   : how many chunks already existed (incremental runs)
    was_incremental  : True if this was an update, False if first ingest
    elapsed_seconds  : how long the whole pipeline took
    errors           : list of non-fatal warning messages (empty = clean run)
    """
    thread_id        : str
    emails_processed : int
    chunks_created   : int
    chunks_skipped   : int
    was_incremental  : bool
    elapsed_seconds  : float = 0.0
    errors           : list[str] = field(default_factory=list)

    def __str__(self) -> str:
        mode = "incremental update" if self.was_incremental else "full ingest"
        return (
            f"IngestionResult [{mode}] thread={self.thread_id} | "
            f"emails={self.emails_processed} | "
            f"chunks created={self.chunks_created} skipped={self.chunks_skipped} | "
            f"time={self.elapsed_seconds:.2f}s"
        )


# ─────────────────────────────────────────────
#  PIPELINE CLASS
# ─────────────────────────────────────────────

class IngestionPipeline:
    """
    Connects parser → chunker → embedder → vector store in the right order.

    USAGE — full ingest (first time)
    --------------------------------
        store    = ChromaStore()
        pipeline = IngestionPipeline(store)

        result = pipeline.ingest_thread(raw_email_text, thread_id='t_001')
        print(result)
        # IngestionResult [full ingest] thread=t_001 | emails=3 | chunks created=8 skipped=0

    USAGE — incremental update (new reply arrives)
    -----------------------------------------------
        result = pipeline.ingest_thread(updated_thread_text, thread_id='t_001')
        # Pipeline detects existing chunks, only processes the new reply
        # IngestionResult [incremental update] thread=t_001 | emails=1 | chunks created=2 skipped=8

    USAGE — ingest a pre-parsed ParsedThread
    -----------------------------------------
        thread = parser.parse_thread(raw, thread_id='t_001')
        result = pipeline.ingest_parsed_thread(thread)

    WHY ONE CLASS?
    If you later want to swap ChromaDB for Pinecone, you pass a different
    VectorStore to __init__ — the pipeline itself never changes.
    """

    def __init__(
        self,
        store          : VectorStore,
        chunker_config : ChunkerConfig  | None = None,
        embedder_config: EmbedderConfig | None = None,
    ):
        """
        Parameters
        ----------
        store           : VectorStore
            Where to write chunks. Pass ChromaStore() for local dev,
            PineconeStore() for production.
        chunker_config  : ChunkerConfig | None
            Custom chunking settings. Uses defaults if None.
        embedder_config : EmbedderConfig | None
            Custom embedding settings. Uses defaults if None.
        """
        self._store    = store
        self._parser   = EmailParser()
        self._chunker  = EmailChunker(chunker_config)
        self._embedder = Embedder(embedder_config)

    # ──────────────────────────────────────────
    #  PUBLIC API
    # ──────────────────────────────────────────

    def ingest_thread(self, raw: str, thread_id: str) -> IngestionResult:
        """
        Full pipeline entry point — accepts raw email text.

        Automatically detects whether this is a first ingest or an update:
        - If no chunks exist for thread_id → full ingest
        - If chunks already exist → incremental (only new emails processed)

        Parameters
        ----------
        raw       : str
            Raw email thread text. Can be one email or multiple separated
            by blank line + "From:" (standard mbox format).
        thread_id : str
            Unique identifier for this thread. Use a stable ID — the same
            thread must always use the same thread_id so incremental updates
            land on the right chunks.
            Good options: Gmail threadId, hash of subject+first-sender,
            or any UUID you assign.

        Returns
        -------
        IngestionResult
            Stats about what was processed and stored.
        """
        start = time.time()

        # Step 1 — parse raw text into structured thread
        thread = self._parser.parse_thread(raw, thread_id=thread_id)

        if not thread.emails:
            return IngestionResult(
                thread_id        = thread_id,
                emails_processed = 0,
                chunks_created   = 0,
                chunks_skipped   = 0,
                was_incremental  = False,
                elapsed_seconds  = time.time() - start,
                errors           = ["No emails could be parsed from the input."],
            )

        # Step 2 — sort emails oldest-first by date
        # WHY: parse_thread() preserves arrival order. For many-to-one
        # threads (e.g. teacher → 30 students) replies arrive out of order.
        # Sorting by date ensures chunk positions reflect true chronology.
        thread.emails.sort(
            key=lambda e: e.date or datetime.min.replace(tzinfo=timezone.utc)
        )
        # Re-assign positions after sort so chunk_ids stay consistent
        for i, email in enumerate(thread.emails):
            email.position = i

        result = self.ingest_parsed_thread(thread)
        result.elapsed_seconds = time.time() - start
        return result

    def ingest_parsed_thread(self, thread: ParsedThread) -> IngestionResult:
        """
        Pipeline entry point for pre-parsed threads.

        Use this when you already have a ParsedThread object — for example
        when the Gmail API gives you structured message objects and you
        parse them yourself before calling the pipeline.

        Parameters
        ----------
        thread : ParsedThread
            A fully parsed thread from EmailParser.

        Returns
        -------
        IngestionResult
        """
        start = time.time()

        # Step 3 — detect existing chunks to determine full vs incremental
        existing_ids = self._get_stored_chunk_ids(thread.thread_id)
        is_incremental = len(existing_ids) > 0

        # Step 4 — determine which emails need processing
        # An email needs processing if ANY of its chunk_ids don't exist yet.
        # We use the chunk_id formula from chunker.py to predict IDs
        # without actually chunking first.
        emails_to_process = []
        for email in thread.emails:
            predicted_id = self._predict_first_chunk_id(thread.thread_id, email.position)
            if predicted_id not in existing_ids:
                emails_to_process.append(email)

        chunks_skipped = len(thread.emails) - len(emails_to_process)

        if not emails_to_process:
            # Everything already stored — nothing to do
            return IngestionResult(
                thread_id        = thread.thread_id,
                emails_processed = 0,
                chunks_created   = 0,
                chunks_skipped   = chunks_skipped,
                was_incremental  = is_incremental,
                elapsed_seconds  = time.time() - start,
            )

        # Step 5 — chunk only the emails that need processing
        new_chunks: list[EmailChunk] = []
        for email in emails_to_process:
            email_chunks = self._chunker.chunk_single_email(email, thread)
            new_chunks.extend(email_chunks)

        if not new_chunks:
            return IngestionResult(
                thread_id        = thread.thread_id,
                emails_processed = len(emails_to_process),
                chunks_created   = 0,
                chunks_skipped   = chunks_skipped,
                was_incremental  = is_incremental,
                elapsed_seconds  = time.time() - start,
                errors           = ["Emails parsed but produced no chunks after filtering."],
            )

        # Step 6 — embed all new chunks in one batch
        self._embedder.embed_chunks(new_chunks)

        # Step 7 — store in ChromaDB
        # upsert() in chroma_store means this is safe to call multiple
        # times — duplicates are overwritten, not doubled
        self._store.add_batch(new_chunks)

        return IngestionResult(
            thread_id        = thread.thread_id,
            emails_processed = len(emails_to_process),
            chunks_created   = len(new_chunks),
            chunks_skipped   = chunks_skipped,
            was_incremental  = is_incremental,
            elapsed_seconds  = time.time() - start,
        )

    def delete_thread(self, thread_id: str) -> None:
        """
        Remove all chunks for a thread from the store.
        Use when the user deletes an email or you need to re-ingest from scratch.

        Parameters
        ----------
        thread_id : str
            All chunks with this thread_id are permanently deleted.
        """
        self._store.delete_thread(thread_id)

    def get_thread_stats(self, thread_id: str) -> dict:
        """
        Return a summary of what's stored for a thread.
        Useful for debugging and the API health check endpoint.

        Returns
        -------
        dict with keys: thread_id, chunk_count, email_positions, subjects
        """
        chunks = self._store.get_thread_chunks(thread_id)
        if not chunks:
            return {"thread_id": thread_id, "chunk_count": 0}

        positions = sorted({c.metadata.get("email_position", 0) for c in chunks})
        subjects  = list({c.metadata.get("subject", "") for c in chunks if c.metadata.get("subject")})

        return {
            "thread_id"      : thread_id,
            "chunk_count"    : len(chunks),
            "email_count"    : len(positions),
            "email_positions": positions,
            "subjects"       : subjects,
        }

    # ──────────────────────────────────────────
    #  PRIVATE HELPERS
    # ──────────────────────────────────────────

    def _get_stored_chunk_ids(self, thread_id: str) -> set[str]:
        """
        Return the set of chunk_ids already stored for a thread.
        Used to detect which emails need processing.
        """
        existing_chunks = self._store.get_thread_chunks(thread_id)
        return {c.chunk_id for c in existing_chunks}

    def _predict_first_chunk_id(self, thread_id: str, email_position: int) -> str:
        """
        Predict the chunk_id of the FIRST chunk of an email without chunking it.

        WHY:
        We use the chunker's ID format (thread_id_e{pos:03d}_c000) to check
        if an email's first chunk exists. If it does, the email was already
        ingested. This avoids chunking + embedding just to check existence.

        This works because chunk_index always starts at 0 for every email.
        If c000 doesn't exist, the email hasn't been ingested yet.
        """
        return f"{thread_id}_e{email_position:03d}_c000"