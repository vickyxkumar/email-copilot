"""
FILE:    ai/analyzer.py
PURPOSE: Analyse an email thread — produce a summary and extract action items.
WHY:     Separating analysis logic from the OpenAI client and prompts means
         each file has one job. analyzer.py only knows about orchestration:
         get context → call prompt → call client → parse response → return result.
USED BY: api/routes.py (Phase 4), tests/test_ai.py
DEPENDS: ai/openai_client.py, ai/prompts.py
         retrieval/retriever.py (Retriever, RetrievalResult)
         retrieval/ranker.py (Ranker)
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ai.openai_client import AIResponse, OpenAIClient, OpenAIConfig
from ai.prompts import analyze_full_prompt, extract_actions_prompt, summarize_prompt
from retrieval.ranker import Ranker, RankerConfig
from retrieval.retriever import Retriever
from storage.vector_store import VectorStore


# ─────────────────────────────────────────────
#  RESULT OBJECTS
# ─────────────────────────────────────────────

@dataclass
class ActionItem:
    """
    One extracted action item from the email thread.

    Fields
    ------
    owner    : who needs to do it  e.g. "Bob Jones"
    task     : what they need to do
    deadline : when it is due, or empty string if not mentioned
    raw      : the original unparsed line from the model response
    """
    owner   : str
    task    : str
    deadline: str
    raw     : str

    def __str__(self) -> str:
        parts = [f"{self.owner} — {self.task}"]
        if self.deadline and self.deadline.lower() not in (
            "no deadline mentioned", "none", ""
        ):
            parts.append(f"(due: {self.deadline})")
        return " ".join(parts)


@dataclass
class AnalysisResult:
    """
    The complete output of one analyzer.py run.

    Fields
    ------
    thread_id    : which thread was analysed
    summary      : 2-3 sentence summary of the thread
    action_items : list of ActionItem objects extracted
    raw_response : the full text response from the model (for debugging)
    ai_response  : the AIResponse object (for token/cost tracking)
    success      : True if analysis succeeded
    error        : error message if success=False
    """
    thread_id    : str
    summary      : str
    action_items : list[ActionItem]
    raw_response : str
    ai_response  : AIResponse | None
    success      : bool
    error        : str = ""

    @property
    def has_action_items(self) -> bool:
        return len(self.action_items) > 0

    @property
    def action_items_text(self) -> str:
        """All action items as a plain bulleted string."""
        if not self.action_items:
            return "No action items found."
        return "\n".join(f"• {item}" for item in self.action_items)

    def __str__(self) -> str:
        if not self.success:
            return f"AnalysisResult [FAILED] error={self.error}"
        return (
            f"AnalysisResult [OK] thread={self.thread_id} "
            f"actions={len(self.action_items)} "
            f"tokens={self.ai_response.total_tokens if self.ai_response else 0}"
        )


# ─────────────────────────────────────────────
#  ANALYZER CLASS
# ─────────────────────────────────────────────

class EmailAnalyzer:
    """
    Produces a summary and action items for an email thread.

    TWO MODES
    ---------
    1. analyze_thread(thread_id)
       Uses the retrieval pipeline to fetch relevant chunks first.
       Best for Q&A-style analysis — finds the most relevant parts.
       Use this when you don't have the full thread text handy.

    2. analyze_text(raw_text, thread_id)
       Skips retrieval — sends the raw text directly to the model.
       Best for full-thread analysis where you want nothing missed.
       Use this when the Chrome extension sends the whole email body.

    USAGE
    -----
        store    = ChromaStore()
        analyzer = EmailAnalyzer(store)

        # mode 1 — retrieval-based
        result = analyzer.analyze_thread("thread_01")

        # mode 2 — direct text
        result = analyzer.analyze_text(email_body, thread_id="thread_01")

        print(result.summary)
        print(result.action_items_text)
        print(result)  # AnalysisResult [OK] thread=thread_01 actions=3 tokens=412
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
            The ChromaDB store. Required for analyze_thread().
            Optional if you only use analyze_text().
        openai_config : OpenAIConfig | None
            Custom model settings. Uses defaults if None.
        ranker_config : RankerConfig | None
            Custom ranker settings. Uses defaults if None.
        """
        self._store    = store
        self._client   = OpenAIClient(openai_config)
        self._ranker   = Ranker(ranker_config)
        self._retriever = Retriever(store) if store else None

    # ──────────────────────────────────────────
    #  PUBLIC API
    # ──────────────────────────────────────────

    def analyze_thread(
        self,
        thread_id  : str,
        top_k      : int = 10,
    ) -> AnalysisResult:
        """
        Retrieve relevant chunks from the store then analyse them.

        WHY RETRIEVAL FIRST?
        For a 30-email thread, sending all text to the model is expensive.
        Retrieval fetches the most informative chunks — usually 5-8 emails
        worth of content — keeping costs low while retaining quality.

        Parameters
        ----------
        thread_id : str
            The thread to analyse. Must have been ingested already.
        top_k     : int
            How many chunks to retrieve before ranking. Default 10.

        Returns
        -------
        AnalysisResult
        """
        if not self._retriever:
            return self._failed_result(
                thread_id, "No vector store provided — use analyze_text() instead."
            )

        # Use a broad query to retrieve the most informative chunks
        # "summary key points action items" pulls topic-covering chunks
        raw = self._retriever.retrieve_text(
            text      = "summary key points decisions action items deadline",
            thread_id = thread_id,
            top_k     = top_k,
        )

        if not raw:
            return self._failed_result(
                thread_id,
                f"No chunks found for thread '{thread_id}'. "
                "Has this thread been ingested?"
            )

        ranked  = self._ranker.rank(raw)
        context = self._retriever.build_context(
            ranked.results, max_results=8
        )

        return self._run_analysis(thread_id, context)

    def analyze_text(
        self,
        text      : str,
        thread_id : str = "unknown",
    ) -> AnalysisResult:
        """
        Analyse raw email text directly — no retrieval step.

        Best when the Chrome extension sends the full visible email body.
        The text is used as-is as the context for the model.

        Parameters
        ----------
        text      : str
            The email or thread text to analyse.
            Can be a single email or a multi-email thread.
        thread_id : str
            ID for tracking/logging. Does not need to match a stored thread.

        Returns
        -------
        AnalysisResult
        """
        if not text.strip():
            return self._failed_result(thread_id, "Empty text provided.")

        if not self._client.is_within_budget(text, max_tokens=6000):
            # Text is very long — truncate with a warning rather than crash
            text = text[:24000]  # ~6000 tokens

        return self._run_analysis(thread_id, text)

    # ──────────────────────────────────────────
    #  PRIVATE: CORE ANALYSIS
    # ──────────────────────────────────────────

    def _run_analysis(
        self,
        thread_id: str,
        context  : str,
    ) -> AnalysisResult:
        """
        Call the model with analyze_full_prompt and parse the response.

        Uses analyze_full_prompt() which returns BOTH summary and action
        items in one API call — faster and cheaper than two separate calls.

        Parameters
        ----------
        thread_id : str
        context   : str  — the email text or context blocks to analyse
        """
        messages = analyze_full_prompt(context)

        # Analysis needs low temperature — factual, not creative
        ai_resp = self._client.chat(messages, temperature=0.2)

        if not ai_resp.success:
            return self._failed_result(
                thread_id,
                f"OpenAI API call failed: {ai_resp.error}"
            )

        summary, action_items = self._parse_analysis_response(ai_resp.content)

        return AnalysisResult(
            thread_id    = thread_id,
            summary      = summary,
            action_items = action_items,
            raw_response = ai_resp.content,
            ai_response  = ai_resp,
            success      = True,
        )

    def _parse_analysis_response(
        self,
        response_text: str,
    ) -> tuple[str, list[ActionItem]]:
        """
        Parse the model's structured response into summary + action items.

        Expected format from analyze_full_prompt():
        -------------------------------------------
        SUMMARY:
        Alice flagged a revenue error...

        ACTION ITEMS:
        - Bob Jones - Review figures - Wednesday EOD
        - Sarah Lee - Push report - Tonight

        Parsing strategy
        ----------------
        Split on "ACTION ITEMS:" to separate the two sections.
        Parse each "- owner - task - deadline" line into an ActionItem.
        Gracefully handle malformed lines — real model output isn't perfect.
        """
        text = response_text.strip()

        # ── Split into summary and actions sections ──────────────────
        summary_text = ""
        actions_text = ""

        if "ACTION ITEMS:" in text:
            parts = text.split("ACTION ITEMS:", 1)
            summary_part = parts[0]
            actions_text = parts[1].strip()
        else:
            # Model didn't follow the format — treat whole response as summary
            summary_part = text
            actions_text = ""

        # Clean up the summary section
        if "SUMMARY:" in summary_part:
            summary_text = summary_part.split("SUMMARY:", 1)[1].strip()
        else:
            summary_text = summary_part.strip()

        # ── Parse action items ────────────────────────────────────────
        action_items = []

        for line in actions_text.splitlines():
            line = line.strip()
            if not line:
                continue
            # Lines starting with - or • are action items
            if line.startswith(("-", "•", "*")):
                item = self._parse_action_line(line)
                if item:
                    action_items.append(item)

        return summary_text, action_items

    def _parse_action_line(self, line: str) -> ActionItem | None:
        """
        Parse one action item line into an ActionItem object.

        Expected format: "- Owner - Task - Deadline"
        The model uses " - " as separator between the three parts.

        Handles
        -------
        - "- Bob Jones - Review figures on page 4 - Wednesday EOD"
        - "• Alice Smith - Confirm before board meeting - No deadline mentioned"
        - "- Sarah Lee - Push corrected version - Tonight"
        - Malformed lines with only 1 or 2 parts → stored as raw text

        Returns None only if the line is completely empty after stripping.
        """
        # Strip the leading bullet character
        cleaned = line.lstrip("-•* ").strip()
        if not cleaned:
            return None

        # Split on " - " (space-dash-space) which the model uses as separator
        parts = [p.strip() for p in cleaned.split(" - ")]

        if len(parts) >= 3:
            return ActionItem(
                owner    = parts[0],
                task     = parts[1],
                deadline = parts[2],
                raw      = line,
            )
        elif len(parts) == 2:
            # Owner and task but no deadline
            return ActionItem(
                owner    = parts[0],
                task     = parts[1],
                deadline = "",
                raw      = line,
            )
        else:
            # Malformed — store the whole line as the task
            return ActionItem(
                owner    = "Unknown",
                task     = cleaned,
                deadline = "",
                raw      = line,
            )

    def _failed_result(self, thread_id: str, error: str) -> AnalysisResult:
        """Return a clean failed AnalysisResult with an error message."""
        return AnalysisResult(
            thread_id    = thread_id,
            summary      = "",
            action_items = [],
            raw_response = "",
            ai_response  = None,
            success      = False,
            error        = error,
        )