"""
FILE:    ai/thread_fetcher.py
PURPOSE: Execute Mechanism B (direct lookup) and Mechanism C (ordered
         reconstruction) by fetching chunks directly from the store —
         no embeddings, no similarity ranking.
WHY:     route_question() decides WHICH message(s) the user wants. This
         module actually fetches them, using the position-sorted chunks
         that ChromaStore.get_thread_chunks() already returns (Phase 1).
         Mechanism A (similarity) does NOT come here — it stays on the
         existing retriever+ranker path.
USED BY: ai/responder.py — answer_question()
DEPENDS: storage/vector_store.py (VectorStore, EmailChunk)
         ai/query_router.py (RoutingDecision and enums)
"""

from __future__ import annotations

from dataclasses import dataclass

from ai.query_router import (
    DirectRefKind,
    Mechanism,
    ReconstructKind,
    RoutingDecision,
)
from storage.vector_store import EmailChunk, VectorStore


@dataclass
class FetchResult:
    """
    What thread_fetcher returns to the responder.

    Fields
    ------
    chunks    : the EmailChunks to build context from, in the right order.
                For DIRECT: chunks of the one referenced message.
                For RECONSTRUCT: chunks across the requested messages, ordered.
    ok        : True if something was found
    error     : human-readable reason when ok is False (e.g. out of range)
    positions : the email_positions actually included (for logging/sources)
    """
    chunks    : list[EmailChunk]
    ok        : bool
    error     : str = ""
    positions : list[int] = None

    def __post_init__(self):
        if self.positions is None:
            self.positions = []


class ThreadFetcher:
    """
    Resolves DIRECT and RECONSTRUCT routing decisions into ordered chunks.

    USAGE
    -----
        fetcher = ThreadFetcher(store)
        decision = route_question("summarize message 4")
        result   = fetcher.fetch(decision, thread_id="t1")
        if result.ok:
            context = build_context_from(result.chunks)
    """

    def __init__(self, store: VectorStore):
        self._store = store

    def fetch(self, decision: RoutingDecision, thread_id: str) -> FetchResult:
        """
        Fetch chunks for a DIRECT or RECONSTRUCT decision.
        SIMILARITY decisions should never reach here.
        """
        if decision.mechanism == Mechanism.DIRECT:
            return self._fetch_direct(decision, thread_id)
        if decision.mechanism == Mechanism.RECONSTRUCT:
            return self._fetch_reconstruct(decision, thread_id)
        return FetchResult(
            chunks=[], ok=False,
            error="ThreadFetcher only handles DIRECT and RECONSTRUCT.",
        )

    # ──────────────────────────────────────────
    #  MECHANISM B — DIRECT
    # ──────────────────────────────────────────

    def _fetch_direct(self, decision: RoutingDecision, thread_id: str) -> FetchResult:
        all_chunks = self._store.get_thread_chunks(thread_id)
        if not all_chunks:
            return FetchResult([], False, f"Thread '{thread_id}' has no stored messages.")

        # group chunks by email_position, preserving the store's order
        positions = self._distinct_positions(all_chunks)
        message_count = len(positions)

        kind  = decision.direct_kind
        value = decision.direct_value

        # resolve the target email_position(s)
        if kind == DirectRefKind.POSITION:
            # user is 1-indexed; our email_position is 0-indexed
            target = value - 1
            if target < 0 or target >= message_count:
                return FetchResult(
                    [], False,
                    f"You asked for message {value}, but this thread only "
                    f"has {message_count} message(s).",
                )
            return self._chunks_for_positions(all_chunks, [positions[target]])

        if kind == DirectRefKind.RELATIVE:
            target = positions[-1] if value == "last" else positions[0]
            return self._chunks_for_positions(all_chunks, [target])

        if kind == DirectRefKind.SENDER_EMAIL:
            matched = self._positions_by_sender(all_chunks, email=value)
            if not matched:
                return FetchResult([], False, f"No message from {value} in this thread.")
            # if sender sent multiple, include all their messages, ordered
            return self._chunks_for_positions(all_chunks, matched)

        if kind == DirectRefKind.SENDER_NAME:
            matched = self._positions_by_sender(all_chunks, name=value)
            if not matched:
                return FetchResult([], False, f"No message from '{value}' in this thread.")
            return self._chunks_for_positions(all_chunks, matched)

        return FetchResult([], False, "Unrecognised direct reference.")

    # ──────────────────────────────────────────
    #  MECHANISM C — RECONSTRUCT
    # ──────────────────────────────────────────

    def _fetch_reconstruct(self, decision: RoutingDecision, thread_id: str) -> FetchResult:
        all_chunks = self._store.get_thread_chunks(thread_id)
        if not all_chunks:
            return FetchResult([], False, f"Thread '{thread_id}' has no stored messages.")

        positions = self._distinct_positions(all_chunks)
        message_count = len(positions)

        if decision.reconstruct_kind == ReconstructKind.FULL:
            # every message, already position-ordered
            return self._chunks_for_positions(all_chunks, positions)

        # RANGE — clamp to what actually exists, 1-indexed user input
        start = max(1, decision.range_start) - 1
        end   = min(message_count, decision.range_end) - 1
        if start > end or start >= message_count:
            return FetchResult(
                [], False,
                f"Requested range is outside this thread's "
                f"{message_count} message(s).",
            )
        target_positions = positions[start : end + 1]
        return self._chunks_for_positions(all_chunks, target_positions)

    # ──────────────────────────────────────────
    #  HELPERS
    # ──────────────────────────────────────────

    def _distinct_positions(self, chunks: list[EmailChunk]) -> list[int]:
        """Distinct email_positions in ascending order."""
        seen = []
        for c in chunks:
            pos = c.metadata.get("email_position", 0)
            if pos not in seen:
                seen.append(pos)
        return sorted(seen)

    def _chunks_for_positions(
        self, chunks: list[EmailChunk], positions: list[int]
    ) -> FetchResult:
        """All chunks whose email_position is in `positions`, kept in store order."""
        wanted = set(positions)
        selected = [c for c in chunks if c.metadata.get("email_position", 0) in wanted]
        # store already returns (email_position, chunk_index) sorted
        return FetchResult(
            chunks=selected,
            ok=bool(selected),
            error="" if selected else "No chunks matched the requested messages.",
            positions=sorted(wanted),
        )

    def _positions_by_sender(
        self, chunks: list[EmailChunk], email: str = "", name: str = ""
    ) -> list[int]:
        """email_positions whose sender matches the given email or first name."""
        matched = []
        for c in chunks:
            sender      = (c.metadata.get("sender", "") or "").lower()
            sender_name = (c.metadata.get("sender_name", "") or "").lower()
            pos         = c.metadata.get("email_position", 0)
            if email and sender == email and pos not in matched:
                matched.append(pos)
            elif name and name in sender_name.split() and pos not in matched:
                matched.append(pos)
        return sorted(matched)