"""
FILE:    ai/responder.py
PURPOSE: Two AI features — draft reply generation and Q&A over email threads.
WHY:     Both features share the same pattern (retrieve → prompt → call → return)
         so they live together. Keeping them separate from analyzer.py means
         each file stays focused on its own output shape.
USED BY: api/routes.py (Phase 4), tests/test_ai.py
DEPENDS: ai/openai_client.py, ai/prompts.py
         retrieval/retriever.py, retrieval/ranker.py
"""

from __future__ import annotations

from dataclasses import dataclass

from ai.openai_client import AIResponse, OpenAIClient, OpenAIConfig
from ai.prompts import answer_question_prompt, draft_reply_prompt
from retrieval.ranker import Ranker, RankerConfig
from retrieval.retriever import Retriever
from storage.vector_store import VectorStore


# ─────────────────────────────────────────────
#  RESULT OBJECTS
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
    thread_id    : which thread was queried
    question     : the original question asked
    answer       : the model's answer, grounded in the email context
    sources      : display_sender values of emails that contributed context
    ai_response  : AIResponse for token/cost tracking
    success      : True if Q&A succeeded
    error        : error message if success=False
    """
    thread_id  : str
    question   : str
    answer     : str
    sources    : list[str]
    ai_response: AIResponse | None
    success    : bool
    error      : str = ""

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

        # Answer a question
        answer = responder.answer_question(
            question  = "Did Alice confirm the revenue figures?",
            thread_id = "thread_01",
        )
        print(answer.answer_with_sources)

    BOTH METHODS ALSO ACCEPT RAW TEXT
    ----------------------------------
        reply  = responder.draft_reply_from_text(email_body, instructions="Be brief")
        answer = responder.answer_from_text("What is the deadline?", email_body)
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
        self._store     = store
        self._client    = OpenAIClient(openai_config)
        self._ranker    = Ranker(ranker_config)
        self._retriever = Retriever(store) if store else None

    # ──────────────────────────────────────────
    #  DRAFT REPLY — retrieval-based
    # ──────────────────────────────────────────

    def draft_reply(
        self,
        thread_id   : str,
        instructions: str  = "",
        sender_name : str  = "",
        top_k       : int  = 10,
    ) -> ReplyResult:
        """
        Generate a draft reply using the retrieval pipeline for context.

        Retrieves the most recent and relevant chunks so the reply is
        grounded in the actual thread content, not a hallucination.

        Parameters
        ----------
        thread_id    : str
            The thread to reply to. Must have been ingested.
        instructions : str
            Optional shaping instructions from the user.
            Examples:
              "Keep it under 3 sentences"
              "Be formal and apologise for the delay"
              "Confirm attendance and ask for the Zoom link"
        sender_name  : str
            Name of the person sending the reply (the logged-in user).
            Passed to the prompt so the closing feels personalised.
        top_k        : int
            Chunks to retrieve before ranking. Default 10.
        """
        if not self._retriever:
            return self._failed_reply(
                thread_id, instructions,
                "No vector store provided — use draft_reply_from_text() instead."
            )

        # Retrieve the most recent and relevant chunks
        # "reply context thread" biases toward recent conversational content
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

        # Use a slightly higher max_results for replies — more context
        # helps the model write a more complete and relevant reply
        ranked  = self._ranker.rank(raw)
        context = self._retriever.build_context(
            ranked.results, max_results=6
        )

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

        Parameters
        ----------
        text         : str  — the email or thread text
        instructions : str  — optional shaping instructions
        sender_name  : str  — name of the person sending the reply
        thread_id    : str  — for tracking/logging only
        """
        if not text.strip():
            return self._failed_reply(thread_id, instructions, "Empty text provided.")

        if not self._client.is_within_budget(text, max_tokens=6000):
            text = text[:24000]

        return self._run_draft_reply(thread_id, text, instructions, sender_name)

    # ──────────────────────────────────────────
    #  Q&A — retrieval-based
    # ──────────────────────────────────────────

    def answer_question(
        self,
        question  : str,
        thread_id : str,
        top_k     : int = 10,
    ) -> QAResult:
        """
        Answer a specific question about an email thread.

        This is the most RAG-native feature — the question itself is the
        retrieval query. Only chunks relevant to the question are sent
        to the model, so the answer is precise and grounded.

        Parameters
        ----------
        question  : str
            Plain-English question about the thread.
            Examples:
              "Did Alice confirm the revenue figures?"
              "What is the deadline for the board presentation?"
              "Has everyone submitted their assignment?"
        thread_id : str
            The thread to search. Must have been ingested.
        top_k     : int
            Chunks to retrieve. Default 10 — Q&A benefits from
            casting a wide net before the ranker trims.
        """
        if not question.strip():
            return self._failed_qa(thread_id, question, "Empty question provided.")

        if not self._retriever:
            return self._failed_qa(
                thread_id, question,
                "No vector store provided — use answer_from_text() instead."
            )

        # Use the question itself as the retrieval query
        # This is the core RAG pattern — question → similar chunks → answer
        raw = self._retriever.retrieve_text(
            text      = question,
            thread_id = thread_id,
            top_k     = top_k,
        )

        if not raw:
            return self._failed_qa(
                thread_id, question,
                f"No chunks found for thread '{thread_id}'. "
                "Has this thread been ingested?"
            )

        ranked  = self._ranker.rank(raw)
        context = self._retriever.build_context(
            ranked.results, max_results=5
        )

        # Collect source senders for attribution
        sources = [r.display_sender for r in ranked.results]

        return self._run_qa(thread_id, question, context, sources)

    def answer_from_text(
        self,
        question  : str,
        text      : str,
        thread_id : str = "unknown",
    ) -> QAResult:
        """
        Answer a question from raw email text — no retrieval step.

        Use when the Chrome extension sends the full visible email body
        and you want to answer a question about it without ingesting first.

        Parameters
        ----------
        question  : str  — the question to answer
        text      : str  — the email or thread text
        thread_id : str  — for tracking/logging only
        """
        if not question.strip():
            return self._failed_qa(thread_id, question, "Empty question provided.")
        if not text.strip():
            return self._failed_qa(thread_id, question, "Empty text provided.")

        if not self._client.is_within_budget(text, max_tokens=6000):
            text = text[:24000]

        return self._run_qa(thread_id, question, text, sources=[])

    # ──────────────────────────────────────────
    #  PRIVATE: CORE LOGIC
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

        # Higher temperature for reply — more natural, less robotic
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
        thread_id: str,
        question : str,
        context  : str,
        sources  : list[str],
    ) -> QAResult:
        """Call the model and return a QAResult."""
        messages = answer_question_prompt(
            question       = question,
            thread_context = context,
        )

        # Low temperature for Q&A — factual, grounded answers
        ai_resp = self._client.chat(messages, temperature=0.2)

        if not ai_resp.success:
            return self._failed_qa(
                thread_id, question,
                f"OpenAI API call failed: {ai_resp.error}"
            )

        return QAResult(
            thread_id   = thread_id,
            question    = question,
            answer      = ai_resp.content,
            sources     = sources,
            ai_response = ai_resp,
            success     = True,
        )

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