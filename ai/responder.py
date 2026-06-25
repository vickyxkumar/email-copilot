"""
FILE:    ai/responder.py
PURPOSE: Two AI features — draft reply generation and Q&A over email threads.
WHY:     Both features share the same pattern (retrieve → prompt → call → return)
         so they live together. Keeping them separate from analyzer.py means
         each file stays focused on its own output shape.
CHANGES FROM ORIGINAL:
         answer_question() now routes through query_router.py before retrieval:
           Mechanism B (DIRECT)      → thread_fetcher.fetch() — no embeddings
           Mechanism C (RECONSTRUCT) → thread_fetcher.fetch() — ordered chunks
           Mechanism A (SIMILARITY)  → existing retriever+ranker path, now using
                                       the correct retrieval_query from the router
                                       (broad/narrow/hybrid aware)
         A Approach 4 fallback is added: if ranked results are empty after
         similarity search, retry by fetching the full thread directly.
USED BY: api/routes.py (Phase 4), tests/test_ai.py
DEPENDS: ai/openai_client.py, ai/prompts.py, ai/query_router.py,
         ai/thread_fetcher.py, retrieval/retriever.py, retrieval/ranker.py
"""

from __future__ import annotations

from dataclasses import dataclass

from ai.openai_client   import AIResponse, OpenAIClient, OpenAIConfig
from ai.prompts         import answer_question_prompt, draft_reply_prompt
from ai.query_router    import Mechanism, QueryScope, route_question
from ai.thread_fetcher  import ThreadFetcher
from retrieval.ranker   import Ranker, RankerConfig
from retrieval.retriever import Retriever
from storage.vector_store import VectorStore


# ─────────────────────────────────────────────
#  RESULT OBJECTS  (unchanged from original)
# ─────────────────────────────────────────────

@dataclass
class ReplyResult:
    """
    Output of one draft_reply() call.

    Fields
    ------
    thread_id    : which thread the reply is for
    draft        : the generated reply text, ready to paste into email
    instructions : the user instructions that shaped the reply (for display)
    ai_response  : AIResponse for token/cost tracking
    success      : True if generation succeeded
    error        : error message if success=False
    """
    thread_id   : str
    draft       : str
    instructions: str
    ai_response : AIResponse | None
    success     : bool
    error       : str = ""

    def __str__(self) -> str:
        if not self.success:
            return f"ReplyResult [FAILED] error={self.error}"
        tokens = self.ai_response.total_tokens if self.ai_response else 0
        return (
            f"ReplyResult [OK] thread={self.thread_id} "
            f"words={len(self.draft.split())} "
            f"tokens={tokens}"
        )


@dataclass
class QAResult:
    """
    Output of one answer_question() call.

    Fields
    ------
    thread_id      : which thread was queried
    question       : the original question asked
    answer         : the model's answer, grounded in the email context
    sources        : display_sender values of emails that contributed context
    routing_used   : which mechanism was used ('similarity', 'direct', 'reconstruct')
    ai_response    : AIResponse for token/cost tracking
    success        : True if Q&A succeeded
    error          : error message if success=False
    """
    thread_id    : str
    question     : str
    answer       : str
    sources      : list[str]
    ai_response  : AIResponse | None
    success      : bool
    routing_used : str = "similarity"
    error        : str = ""

    @property
    def answer_with_sources(self) -> str:
        """
        Answer followed by a sources line — useful for display in the extension.

        Example
        -------
        Yes. According to Sarah Lee, the correct revenue figure is $2.4M.

        Sources: Alice Smith, Bob Jones, Sarah Lee
        """
        if not self.sources:
            return self.answer
        unique = list(dict.fromkeys(self.sources))  # dedupe, preserve order
        return f"{self.answer}\n\nSources: {', '.join(unique)}"

    def __str__(self) -> str:
        if not self.success:
            return f"QAResult [FAILED] error={self.error}"
        tokens = self.ai_response.total_tokens if self.ai_response else 0
        return (
            f"QAResult [OK] thread={self.thread_id} "
            f"routing={self.routing_used} "
            f"sources={len(self.sources)} "
            f"tokens={tokens}"
        )


# ─────────────────────────────────────────────
#  RESPONDER CLASS
# ─────────────────────────────────────────────

class EmailResponder:
    """
    Generates draft replies and answers questions about email threads.

    USAGE
    -----
        store     = ChromaStore()
        responder = EmailResponder(store)

        # Draft a reply
        reply = responder.draft_reply(
            thread_id    = "thread_01",
            instructions = "Keep it under 3 sentences and confirm the figures",
        )
        print(reply.draft)

        # Answer a question — routing happens automatically
        answer = responder.answer_question(
            question  = "Did Alice confirm the revenue figures?",
            thread_id = "thread_01",
        )
        print(answer.answer_with_sources)
        print("routing used:", answer.routing_used)

    ANSWER ROUTING (new)
    --------------------
    answer_question() now classifies every question before retrieval:
        "summarize message 4"      → DIRECT    → fetch by position, no embeddings
        "explain from the start"   → RECONSTRUCT → ordered full-thread fetch
        "what is the figure?"      → SIMILARITY  → your existing RAG path
        "briefly explain the mail" → SIMILARITY (broad) → wider retrieval query
    """

    def __init__(
        self,
        store         : VectorStore | None = None,
        openai_config : OpenAIConfig | None = None,
        ranker_config : RankerConfig | None = None,
    ):
        """
        Parameters
        ----------
        store         : VectorStore
            Required for retrieval-based methods.
            Optional if you only use the *_from_text() methods.
        openai_config : OpenAIConfig | None
        ranker_config : RankerConfig | None
        """
        self._store         = store
        self._client        = OpenAIClient(openai_config)
        self._ranker        = Ranker(ranker_config)
        self._retriever     = Retriever(store) if store else None
        self._thread_fetcher = ThreadFetcher(store) if store else None

    # ──────────────────────────────────────────
    #  DRAFT REPLY — unchanged from original
    # ──────────────────────────────────────────

    def draft_reply(
        self,
        thread_id   : str,
        instructions: str = "",
        sender_name : str = "",
        top_k       : int = 10,
    ) -> ReplyResult:
        """
        Generate a draft reply using the retrieval pipeline for context.

        Parameters
        ----------
        thread_id    : str — the thread to reply to. Must have been ingested.
        instructions : str — optional shaping e.g. "Be formal and brief"
        sender_name  : str — name of the person sending the reply
        top_k        : int — chunks to retrieve before ranking
        """
        if not self._retriever:
            return self._failed_reply(
                thread_id, instructions,
                "No vector store provided — use draft_reply_from_text() instead."
            )

        raw = self._retriever.retrieve_text(
            text      = "recent messages context reply thread",
            thread_id = thread_id,
            top_k     = top_k,
        )

        if not raw:
            return self._failed_reply(
                thread_id, instructions,
                f"No chunks found for thread '{thread_id}'. "
                "Has this thread been ingested?"
            )

        ranked  = self._ranker.rank(raw)
        context = self._retriever.build_context(ranked.results, max_results=6)
        return self._run_draft_reply(thread_id, context, instructions, sender_name)

    def draft_reply_from_text(
        self,
        text        : str,
        instructions: str = "",
        sender_name : str = "",
        thread_id   : str = "unknown",
    ) -> ReplyResult:
        """
        Generate a draft reply from raw email text — no retrieval step.
        Use when the Chrome extension sends the full visible email body.
        """
        if not text.strip():
            return self._failed_reply(thread_id, instructions, "Empty text provided.")
        if not self._client.is_within_budget(text, max_tokens=6000):
            text = text[:24000]
        return self._run_draft_reply(thread_id, text, instructions, sender_name)

    # ──────────────────────────────────────────
    #  Q&A — retrieval-based (UPDATED)
    # ──────────────────────────────────────────

    def answer_question(
        self,
        question  : str,
        thread_id : str,
        top_k     : int = 10,
    ) -> QAResult:
        """
        Answer a question about an email thread using the three-mechanism router.

        ROUTING ORDER (see query_router.py):
          1. Mechanism B DIRECT      — 'summarize message 4', 'what did bob say'
          2. Mechanism C RECONSTRUCT — 'explain from the start', 'messages 1 to 5'
          3. Mechanism A SIMILARITY  — everything else, broad/narrow aware

        Parameters
        ----------
        question  : str — plain-English question about the thread
        thread_id : str — must have been ingested
        top_k     : int — chunks for similarity search (not used for B/C)
        """
        if not question.strip():
            return self._failed_qa(thread_id, question, "Empty question provided.")

        if not self._retriever or not self._thread_fetcher:
            return self._failed_qa(
                thread_id, question,
                "No vector store provided — use answer_from_text() instead."
            )

        # ── Step 1: classify the question ─────────────────────────
        decision = route_question(question)
        print(f"[Responder] Q&A routing: {decision}")

        # ── Step 2: Mechanisms B and C — direct metadata fetch ────
        if decision.mechanism in (Mechanism.DIRECT, Mechanism.RECONSTRUCT):
            return self._answer_via_fetch(
                question  = question,
                thread_id = thread_id,
                decision  = decision,
            )

        # ── Step 3: Mechanism A — similarity search ───────────────
        return self._answer_via_similarity(
            question  = question,
            thread_id = thread_id,
            decision  = decision,
            top_k     = top_k,
        )

    def answer_from_text(
        self,
        question  : str,
        text      : str,
        thread_id : str = "unknown",
    ) -> QAResult:
        """
        Answer a question from raw email text — no retrieval step.
        Use when the Chrome extension sends the full email body directly.
        """
        if not question.strip():
            return self._failed_qa(thread_id, question, "Empty question provided.")
        if not text.strip():
            return self._failed_qa(thread_id, question, "Empty text provided.")
        if not self._client.is_within_budget(text, max_tokens=6000):
            text = text[:24000]
        return self._run_qa(
            thread_id    = thread_id,
            question     = question,
            context      = text,
            sources      = [],
            routing_used = "direct_text",
        )

    # ──────────────────────────────────────────
    #  PRIVATE: MECHANISM B + C
    # ──────────────────────────────────────────

    def _answer_via_fetch(
        self,
        question  : str,
        thread_id : str,
        decision,
    ) -> QAResult:
        """
        Mechanism B (DIRECT) and C (RECONSTRUCT) — fetch ordered chunks,
        build context, call model.  No embedding/similarity involved.
        """
        fetch = self._thread_fetcher.fetch(decision, thread_id)

        if not fetch.ok:
            # e.g. "You asked for message 9 but this thread only has 5 messages"
            # Return this as a clean, honest answer rather than a failed QAResult —
            # the pipeline worked correctly, the request was just out of range.
            return self._run_qa(
                thread_id    = thread_id,
                question     = question,
                context      = "",
                sources      = [],
                routing_used = decision.mechanism.value,
                prefill      = fetch.error,  # send the error as the answer directly
            )

        context = self._build_context_from_chunks(fetch.chunks)
        sources = self._sources_from_chunks(fetch.chunks)

        return self._run_qa(
            thread_id    = thread_id,
            question     = question,
            context      = context,
            sources      = sources,
            routing_used = decision.mechanism.value,
        )

    # ──────────────────────────────────────────
    #  PRIVATE: MECHANISM A (SIMILARITY)
    # ──────────────────────────────────────────

    def _answer_via_similarity(
        self,
        question  : str,
        thread_id : str,
        decision,
        top_k     : int,
    ) -> QAResult:
        """
        Mechanism A — embed the (possibly rewritten) retrieval query,
        rank results, build context.

        For broad/hybrid questions the router has already substituted
        decision.retrieval_query with the proven broad query string.

        Approach 4 fallback: if ranked results come back empty, retry by
        fetching the full thread directly (same as Mechanism C FULL) so the
        user never sees 'I could not find that information' when the data exists.
        """
        is_broad = decision.scope in (QueryScope.BROAD, QueryScope.HYBRID)

        raw = self._retriever.retrieve_text(
            text      = decision.retrieval_query,
            thread_id = thread_id,
            top_k     = max(top_k, 15) if is_broad else top_k,
        )

        ranked  = self._ranker.rank(raw)
        context = self._retriever.build_context(
            ranked.results,
            max_results = 8 if is_broad else 5,
        )
        sources = [r.display_sender for r in ranked.results]

        # ── Approach 4 fallback ───────────────────────────────────
        # If similarity search returned nothing (empty context), fall back to
        # the full ordered thread instead of returning an unhelpful non-answer.
        if not ranked.has_results and self._thread_fetcher:
            print(f"[Responder] Similarity returned empty — falling back to full thread fetch")
            from ai.query_router import Mechanism, ReconstructKind, RoutingDecision
            fallback_decision = RoutingDecision(
                mechanism        = Mechanism.RECONSTRUCT,
                reconstruct_kind = ReconstructKind.FULL,
            )
            fetch = self._thread_fetcher.fetch(fallback_decision, thread_id)
            if fetch.ok:
                context = self._build_context_from_chunks(fetch.chunks)
                sources = self._sources_from_chunks(fetch.chunks)

        return self._run_qa(
            thread_id    = thread_id,
            question     = question,
            context      = context,
            sources      = sources,
            routing_used = f"similarity_{decision.scope.value if decision.scope else 'narrow'}",
        )

    # ──────────────────────────────────────────
    #  PRIVATE: SHARED CORE
    # ──────────────────────────────────────────

    def _run_draft_reply(
        self,
        thread_id   : str,
        context     : str,
        instructions: str,
        sender_name : str,
    ) -> ReplyResult:
        """Call the model and return a ReplyResult."""
        messages = draft_reply_prompt(
            thread_context = context,
            sender_name    = sender_name,
            instructions   = instructions,
        )
        ai_resp = self._client.chat(messages, temperature=0.5)

        if not ai_resp.success:
            return self._failed_reply(
                thread_id, instructions,
                f"OpenAI API call failed: {ai_resp.error}"
            )
        return ReplyResult(
            thread_id    = thread_id,
            draft        = ai_resp.content,
            instructions = instructions,
            ai_response  = ai_resp,
            success      = True,
        )

    def _run_qa(
        self,
        thread_id   : str,
        question    : str,
        context     : str,
        sources     : list[str],
        routing_used: str = "similarity",
        prefill     : str = "",
    ) -> QAResult:
        """
        Call the model and return a QAResult.

        prefill: if set, skip the model call and use this string as the answer
                 directly. Used when thread_fetcher returns an out-of-range
                 error that should be shown as a clean user-facing message.
        """
        if prefill:
            return QAResult(
                thread_id    = thread_id,
                question     = question,
                answer       = prefill,
                sources      = sources,
                ai_response  = None,
                success      = True,
                routing_used = routing_used,
            )

        messages = answer_question_prompt(
            question       = question,
            thread_context = context,
        )
        ai_resp = self._client.chat(messages, temperature=0.2)

        if not ai_resp.success:
            return self._failed_qa(
                thread_id, question,
                f"OpenAI API call failed: {ai_resp.error}"
            )
        return QAResult(
            thread_id    = thread_id,
            question     = question,
            answer       = ai_resp.content,
            sources      = sources,
            ai_response  = ai_resp,
            success      = True,
            routing_used = routing_used,
        )

    # ──────────────────────────────────────────
    #  PRIVATE: CHUNK UTILITIES
    # ──────────────────────────────────────────

    def _build_context_from_chunks(self, chunks) -> str:
        """
        Build a context string from a list of EmailChunks.
        Used by Mechanism B and C where chunks come from get_thread_chunks()
        rather than the retriever, so we build the context manually.

        Format mirrors retriever.build_context() so the prompt template
        receives identically structured context regardless of which path
        produced it.
        """
        if not chunks:
            return ""

        blocks = []
        for chunk in chunks:
            meta    = chunk.metadata
            pos     = meta.get("email_position", 0)
            sender  = meta.get("sender_name") or meta.get("sender", "Unknown")
            subject = meta.get("subject", "")
            date    = meta.get("date_iso", "")[:10]  # just YYYY-MM-DD
            text    = meta.get("raw_text", chunk.text)

            header_parts = [f"Email {pos + 1}", f"From: {sender}"]
            if date:
                header_parts.append(date)
            if subject:
                header_parts.append(f"Subject: {subject}")
            header = " | ".join(header_parts)
            blocks.append(f"[{header}]\n{text}")

        return "\n\n".join(blocks)

    def _sources_from_chunks(self, chunks) -> list[str]:
        """
        Extract unique sender display names from a list of EmailChunks,
        in the order they appear (deduped, first-seen wins).
        """
        seen = []
        for chunk in chunks:
            meta   = chunk.metadata
            sender = meta.get("sender_name") or meta.get("sender", "")
            if sender and sender not in seen:
                seen.append(sender)
        return seen

    # ──────────────────────────────────────────
    #  PRIVATE: FAILURE HELPERS (unchanged)
    # ──────────────────────────────────────────

    def _failed_reply(
        self, thread_id: str, instructions: str, error: str
    ) -> ReplyResult:
        return ReplyResult(
            thread_id    = thread_id,
            draft        = "",
            instructions = instructions,
            ai_response  = None,
            success      = False,
            error        = error,
        )

    def _failed_qa(
        self, thread_id: str, question: str, error: str
    ) -> QAResult:
        return QAResult(
            thread_id   = thread_id,
            question    = question,
            answer      = "",
            sources     = [],
            ai_response = None,
            success     = False,
            error       = error,
        )