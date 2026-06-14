"""
FILE:    retrieval/ranker.py
PURPOSE: Filter and rank raw retrieval results before they reach the AI layer.
WHY:     ChromaDB returns whatever is mathematically similar — it does not
         know that a score of 0.2 means the chunk is irrelevant, that two
         chunks from the same email are redundant, or that 20 chunks will
         blow Claude's token budget. The ranker applies email-specific
         business logic that does not belong inside the vector database.
THREE FILTERS (applied in this order):
         1. Score threshold  — drop chunks below min_score (noise)
         2. Deduplication    — keep only the best chunk per email
         3. Result cap       — never send more than max_results to Claude
WHY ORDER MATTERS:
         threshold first  — drops noise before dedup considers it
         dedup second     — among quality results, keeps best per email
         cap last         — limits the final set for the token budget
USED BY: ai/analyzer.py, ai/responder.py (Phase 3)
         api/routes.py (Phase 4)
DEPENDS: retrieval/retriever.py (RetrievalResult)
"""

from __future__ import annotations

from dataclasses import dataclass, field

from retrieval.retriever import RetrievalResult


# ─────────────────────────────────────────────
#  CONFIGURATION
# ─────────────────────────────────────────────

@dataclass
class RankerConfig:
    """
    Tunable parameters for the ranker.

    Fields
    ------
    min_score : float
        Minimum similarity score to keep a result.
        Results below this are considered too dissimilar to be useful.
        Range 0.0 – 1.0.  Default 0.35.

        Calibration guide (cosine similarity with all-MiniLM-L6-v2):
          >= 0.80  very strong match — almost certainly relevant
          >= 0.60  good match — likely relevant
          >= 0.40  moderate — possibly relevant, context-dependent
          >= 0.35  weak — borderline, include cautiously
          <  0.35  noise — probably irrelevant, drop

        Tip: lower this if Claude says "I don't have enough context".
             Raise it if Claude hallucinates from irrelevant chunks.

    max_results : int
        Maximum number of results to pass to the AI layer after all
        filters. Default 5.

        WHY 5?
        Each context block is roughly 50-150 tokens. Claude's context
        window is large but prompt engineering works best when context
        is focused. 5 well-chosen chunks beat 20 noisy ones.

        Raise to 8-10 for long complex threads.
        Lower to 3 for simple Q&A where precision matters more.

    deduplicate : bool
        If True, keep only the best-scoring chunk per email.
        Prevents the same email from flooding the context with multiple
        chunks all saying similar things.
        Default True — almost always what you want.
    """
    min_score   : float = 0.35
    max_results : int   = 5
    deduplicate : bool  = True


# ─────────────────────────────────────────────
#  OUTPUT OBJECT
# ─────────────────────────────────────────────

@dataclass
class RankedOutput:
    """
    The result of a ranking pass — what gets passed to the AI layer.

    Fields
    ------
    results            : final list of RetrievalResults after all filters,
                         sorted best-first. Pass this to build_context().
    total_retrieved    : how many results came in from the retriever
    filtered_low_score : how many were dropped by the score threshold
    filtered_duplicate : how many were dropped as duplicates
    final_count        : len(results) — how many survived all filters
    """
    results             : list[RetrievalResult]
    total_retrieved     : int
    filtered_low_score  : int
    filtered_duplicate  : int
    final_count         : int

    def __str__(self) -> str:
        return (
            f"RankedOutput: {self.final_count} results "
            f"(from {self.total_retrieved} retrieved — "
            f"{self.filtered_low_score} low-score, "
            f"{self.filtered_duplicate} duplicate dropped)"
        )

    @property
    def has_results(self) -> bool:
        """True if at least one result survived filtering."""
        return self.final_count > 0

    @property
    def top_result(self) -> RetrievalResult | None:
        """The single best result, or None if empty."""
        return self.results[0] if self.results else None


# ─────────────────────────────────────────────
#  RANKER CLASS
# ─────────────────────────────────────────────

class Ranker:
    """
    Filters and ranks raw retrieval results before they reach LLM.

    USAGE
    -----
        retriever = Retriever(store)
        ranker    = Ranker()

        raw     = retriever.retrieve_text("revenue figures", thread_id="t1")
        output  = ranker.rank(raw)

        print(output)
        # RankedOutput: 3 results (from 10 retrieved — 5 low-score, 2 duplicate dropped)

        context = retriever.build_context(output.results)
        # pass context to Claude

    CHAINING WITH RETRIEVER
    -----------------------
    The canonical usage is always retriever → ranker → AI.
    Never pass raw retriever output directly to Claude.
    """

    def __init__(self, config: RankerConfig | None = None):
        """
        Parameters
        ----------
        config : RankerConfig | None
            Custom filter settings. Uses defaults if None.
        """
        self.config = config or RankerConfig()

    # ──────────────────────────────────────────
    #  PUBLIC API
    # ──────────────────────────────────────────

    def rank(self, results: list[RetrievalResult]) -> RankedOutput:
        """
        Apply all three filters to a list of RetrievalResults.

        Filter order: threshold → deduplicate → cap
        See module docstring for why order matters.

        Parameters
        ----------
        results : list[RetrievalResult]
            Raw output from Retriever.retrieve() or retrieve_text().

        Returns
        -------
        RankedOutput
            Contains the filtered results plus stats about what was dropped.
        """
        total = len(results)

        if not results:
            return RankedOutput(
                results            = [],
                total_retrieved    = 0,
                filtered_low_score = 0,
                filtered_duplicate = 0,
                final_count        = 0,
            )

        # ── Filter 1: score threshold ──────────────────────────────
        # Drop anything below min_score — these chunks are too dissimilar
        # to the query to be useful. Sending them to Claude as context
        # risks polluting the answer with irrelevant information.
        after_threshold = [
            r for r in results if r.score >= self.config.min_score
        ]
        n_low_score = total - len(after_threshold)

        # ── Filter 2: deduplication ────────────────────────────────
        # Keep only the highest-scoring chunk per email.
        # WHY: A long email chunked into 3 pieces may have all 3 chunks
        # returned by ChromaDB. Sending all 3 to Claude wastes tokens
        # and causes repetition. The best chunk from that email is enough.
        if self.config.deduplicate:
            after_dedup = self._deduplicate(after_threshold)
        else:
            after_dedup = after_threshold

        n_duplicate = len(after_threshold) - len(after_dedup)

        # ── Filter 3: result cap ────────────────────────────────────
        # Never send more than max_results chunks to Claude.
        # Results are already sorted best-first — cap from the tail.
        final = after_dedup[: self.config.max_results]

        return RankedOutput(
            results            = final,
            total_retrieved    = total,
            filtered_low_score = n_low_score,
            filtered_duplicate = n_duplicate,
            final_count        = len(final),
        )

    def rank_and_explain(
        self, results: list[RetrievalResult]
    ) -> tuple[RankedOutput, str]:
        """
        Run rank() and return a human-readable explanation of every
        filtering decision. Useful for debugging why a query returned
        unexpected results.

        Returns
        -------
        tuple[RankedOutput, str]
            The ranked output and a multi-line explanation string.

        Example explanation
        -------------------
        Ranking 10 results with config min_score=0.35 max_results=5

        Score threshold (>= 0.35):
          KEEP  score=0.91  t1_e000_c000  "Revenue figure is wrong..."
          KEEP  score=0.75  t1_e001_c000  "Got it, will check by..."
          DROP  score=0.22  t1_e002_c001  "Hi, thanks for the update"

        Deduplication (best per email):
          KEEP  email_pos=0  t1_e000_c000  score=0.91
          DROP  email_pos=0  t1_e000_c001  score=0.72  (duplicate)

        Final: 3 results
        """
        output = self.rank(results)

        lines = [
            f"Ranking {len(results)} results with config "
            f"min_score={self.config.min_score} "
            f"max_results={self.config.max_results}",
            "",
            f"Score threshold (>= {self.config.min_score}):",
        ]

        # show threshold decisions
        for r in results:
            action = "KEEP" if r.score >= self.config.min_score else "DROP"
            preview = r.text[:40].replace('\n', ' ')
            lines.append(
                f"  {action}  score={r.score:.3f}  {r.chunk_id}  \"{preview}...\""
            )

        if self.config.deduplicate:
            lines.append("")
            lines.append("Deduplication (best chunk per email):")
            after_threshold = [
                r for r in results if r.score >= self.config.min_score
            ]
            best_per_email = self._best_per_email(after_threshold)
            for r in after_threshold:
                key = (r.thread_id, r.email_position)
                is_best = best_per_email.get(key) is r
                action  = "KEEP" if is_best else "DROP"
                suffix  = "" if is_best else "  (duplicate)"
                lines.append(
                    f"  {action}  email_pos={r.email_position}  "
                    f"{r.chunk_id}  score={r.score:.3f}{suffix}"
                )

        lines.append("")
        lines.append(f"Final: {output.final_count} results")

        return output, "\n".join(lines)

    # ──────────────────────────────────────────
    #  PRIVATE HELPERS
    # ──────────────────────────────────────────

    def _deduplicate(
        self, results: list[RetrievalResult]
    ) -> list[RetrievalResult]:
        """
        Keep only the highest-scoring chunk per email.

        Two chunks are considered duplicates if they share the same
        (thread_id, email_position) — i.e. they came from the same email.

        Returns results sorted best-first.
        """
        best = self._best_per_email(results)
        deduped = sorted(best.values(), key=lambda r: r.score, reverse=True)
        return deduped

    def _best_per_email(
        self, results: list[RetrievalResult]
    ) -> dict[tuple[str, int], RetrievalResult]:
        """
        Build a dict mapping (thread_id, email_position) → best result.
        Used by both _deduplicate() and rank_and_explain().
        """
        best: dict[tuple[str, int], RetrievalResult] = {}
        for r in results:
            key = (r.thread_id, r.email_position)
            if key not in best or r.score > best[key].score:
                best[key] = r
        return best