"""
FILE:    retrieval/retriever.py
PURPOSE: Search ChromaDB for chunks relevant to a user query.
         Takes a plain-text question, converts it to a vector, and
         returns the most similar chunks from the store.
WHY:     The retriever is the bridge between a user's question and the
         stored knowledge. Everything it returns goes to ranker.py for
         filtering, then to the AI layer for answer generation.
USED BY: retrieval/ranker.py (indirectly via RetrievalQuery)
         ai/responder.py (Phase 3)
         api/routes.py (Phase 4)
DEPENDS: ingestion/embedder.py, storage/vector_store.py
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from ingestion.embedder import Embedder, EmbedderConfig
from storage.vector_store import SearchResult, VectorStore


# ─────────────────────────────────────────────
#  DATA CLASSES
# ─────────────────────────────────────────────

@dataclass
class RetrievalQuery:
    """
    Everything the retriever needs to run a search.

    Keeping query parameters in a dataclass (rather than as function
    arguments) makes it easy to log, cache, and pass between layers
    without changing function signatures every time a new option is added.

    Fields
    ------
    text      : the user's question in plain English
    thread_id : if set, only search within this thread.
                If None, search across ALL stored threads.
                For the email copilot, this is almost always set —
                the user is looking at one thread and asks about it.
    top_k     : how many chunks to retrieve before ranking.
                Retrieve more than you need — the ranker will trim.
                Default 10: ranker will filter down to 3-5 for Claude.
    """
    text      : str
    thread_id : str | None = None
    top_k     : int        = 10


@dataclass
class RetrievalResult:
    """
    One retrieved chunk, enriched with display-ready fields.

    WHY NOT USE SearchResult DIRECTLY?
    SearchResult (from vector_store.py) is a low-level storage object.
    RetrievalResult is a higher-level object tailored for the AI layer —
    it flattens the nested metadata into named fields so the AI layer
    never has to know about chunk internals.

    Fields
    ------
    chunk_id       : unique id of this chunk
    thread_id      : which thread this chunk belongs to
    text           : clean display text (no metadata prefix)
    score          : similarity score 0.0-1.0 (1.0 = perfect match)
    sender         : email address of the sender
    sender_name    : display name (empty string if not available)
    subject        : email subject line
    date           : parsed datetime (None if date was missing in email)
    email_position : position of this email in the thread (0 = oldest)
    chunk_index    : index of this chunk within its email (0 = first)
    """
    chunk_id       : str
    thread_id      : str
    text           : str
    score          : float
    sender         : str
    sender_name    : str
    subject        : str
    date           : datetime | None
    email_position : int
    chunk_index    : int

    @property
    def display_sender(self) -> str:
        """
        Human-readable sender label.
        Returns "Alice Smith" if available, falls back to "alice@example.com".
        """
        return self.sender_name if self.sender_name else self.sender

    @property
    def date_display(self) -> str:
        """
        Formatted date string, e.g. "Jun 02 2025 09:00".
        Returns empty string if date is missing.
        """
        if self.date is None:
            return ""
        return self.date.strftime("%b %d %Y %H:%M")

    def to_context_block(self) -> str:
        """
        Format this result as a labelled context block for Claude's prompt.

        This is what the AI layer includes in its prompt so Claude knows
        who said what and when. Compact enough to fit within token budgets
        while giving Claude all the context it needs.

        Example output
        --------------
        [Email 1 | From: Alice Smith | Jun 02 2025 09:00 | Subject: Q3 Report]
        The revenue figure on page 4 is 2.4M not 2.04M.
        """
        parts = [f"Email {self.email_position + 1}"]
        parts.append(f"From: {self.display_sender}")
        if self.date_display:
            parts.append(self.date_display)
        if self.subject:
            parts.append(f"Subject: {self.subject}")
        header = " | ".join(parts)
        return f"[{header}]\n{self.text}"


# ─────────────────────────────────────────────
#  RETRIEVER CLASS
# ─────────────────────────────────────────────

class Retriever:
    """
    Searches the vector store for chunks relevant to a user query.

    USAGE
    -----
        store     = ChromaStore()
        retriever = Retriever(store)

        results = retriever.retrieve_text(
            "Did Alice confirm the revenue figures?",
            thread_id="thread_01",
        )
        # returns list[RetrievalResult], best match first

    WHY THE SAME EMBEDDER MODEL?
    The query must be embedded with the SAME model used to embed chunks
    during ingestion. Different models = different vector spaces = cosine
    similarity scores are meaningless. Retriever reuses the Embedder class
    from ingestion/ to guarantee the model is always consistent.
    """

    def __init__(
        self,
        store          : VectorStore,
        embedder_config: EmbedderConfig | None = None,
    ):
        """
        Parameters
        ----------
        store           : VectorStore
            The same store used during ingestion.
        embedder_config : EmbedderConfig | None
            MUST use the same model_name as ingestion.
            Defaults to all-MiniLM-L6-v2 — matches ingestion defaults.
        """
        self._store    = store
        self._embedder = Embedder(embedder_config)

    # ──────────────────────────────────────────
    #  PUBLIC API
    # ──────────────────────────────────────────

    def retrieve(self, query: RetrievalQuery) -> list[RetrievalResult]:
        """
        Run a semantic search and return results sorted best-first.

        Steps
        -----
        1. Embed the query text into a vector (same model as ingestion)
        2. Search ChromaDB for the top_k most similar chunks
        3. Convert raw SearchResults into display-ready RetrievalResults
        4. Return sorted best-first by score

        Parameters
        ----------
        query : RetrievalQuery

        Returns
        -------
        list[RetrievalResult]
            Sorted by score descending. Empty list if nothing stored
            or nothing matches.
        """
        if not query.text.strip():
            return []

        # Step 1 — embed the query
        # CRITICAL: same model as ingestion or scores are meaningless
        query_vector = self._embedder.embed_query(query.text)

        # Step 2 — search ChromaDB
        raw_results: list[SearchResult] = self._store.search(
            query_embedding = query_vector,
            top_k           = query.top_k,
            thread_id       = query.thread_id,
        )

        if not raw_results:
            return []

        # Step 3 — convert to RetrievalResult
        results = [self._to_retrieval_result(r) for r in raw_results]

        # Step 4 — sort best-first (ChromaDB already does this, but be explicit)
        results.sort(key=lambda r: r.score, reverse=True)

        return results

    def retrieve_text(
        self,
        text      : str,
        thread_id : str | None = None,
        top_k     : int        = 10,
    ) -> list[RetrievalResult]:
        """
        Convenience wrapper — pass arguments directly instead of a
        RetrievalQuery object. Useful for quick testing.

        Parameters
        ----------
        text      : the user's question
        thread_id : optional thread scope
        top_k     : how many results before ranking
        """
        return self.retrieve(RetrievalQuery(
            text      = text,
            thread_id = thread_id,
            top_k     = top_k,
        ))

    def build_context(
        self,
        results    : list[RetrievalResult],
        max_results: int = 5,
    ) -> str:
        """
        Format a list of RetrievalResults into a single context string
        ready to be injected into a Claude prompt.

        Each result becomes a labelled block separated by blank lines
        so Claude can clearly distinguish between different emails.

        Parameters
        ----------
        results     : list[RetrievalResult]
            Typically the output of ranker.py (already filtered).
        max_results : int
            Cap on blocks included. Default 5. Protects against
            accidentally flooding the prompt with too many chunks.

        Returns
        -------
        str
            Multi-block context string, or empty string if no results.

        Example output
        --------------
        [Email 1 | From: Alice Smith | Jun 02 2025 09:00 | Subject: Q3 Report]
        The revenue figure on page 4 is 2.4M not 2.04M.

        [Email 2 | From: Bob Jones | Jun 02 2025 11:00 | Subject: Re: Q3 Report]
        Got it Alice. I will check the figures and confirm by Wednesday EOD.
        """
        if not results:
            return ""
        blocks = [r.to_context_block() for r in results[:max_results]]
        return "\n\n".join(blocks)

    # ──────────────────────────────────────────
    #  PRIVATE HELPERS
    # ──────────────────────────────────────────

    def _to_retrieval_result(self, raw: SearchResult) -> RetrievalResult:
        """
        Convert a low-level SearchResult into a display-ready RetrievalResult.

        Extracts all metadata fields into named attributes so the AI layer
        never needs to know the metadata dict structure.
        Handles missing fields gracefully — real email data is messy and
        we never want a KeyError crashing a user query.
        """
        meta = raw.chunk.metadata
        date = self._parse_date(meta.get("date_iso", ""))

        return RetrievalResult(
            chunk_id       = raw.chunk.chunk_id,
            thread_id      = raw.chunk.thread_id,
            # raw_text is clean (no metadata prefix) — right for display + prompts
            text           = meta.get("raw_text", raw.chunk.text),
            score          = raw.score,
            sender         = meta.get("sender", ""),
            sender_name    = meta.get("sender_name", ""),
            subject        = meta.get("subject", ""),
            date           = date,
            email_position = int(meta.get("email_position", 0)),
            chunk_index    = int(meta.get("chunk_index", 0)),
        )

    def _parse_date(self, date_iso: str) -> datetime | None:
        """
        Parse ISO date string back into a datetime object.
        Returns None if the string is empty or malformed.
        """
        if not date_iso:
            return None
        try:
            return datetime.fromisoformat(date_iso)
        except (ValueError, TypeError):
            return None