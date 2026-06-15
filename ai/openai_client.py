"""
FILE:    ai/openai_client.py
PURPOSE: OpenAI SDK wrapper — the only file in the project that imports openai.
WHY:     Centralising all OpenAI calls here means:
         - Switching models = change one line in config.py
         - Switching providers (e.g. back to Anthropic) = rewrite this file only
         - Every other file stays unchanged
USED BY: ai/analyzer.py, ai/responder.py
DEPENDS: openai  (pip install openai)
         config.py (OPENAI_API_KEY, OPENAI_MODEL)
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from openai import OpenAI
from dotenv import load_dotenv

load_dotenv()


# ─────────────────────────────────────────────
#  CONFIGURATION
# ─────────────────────────────────────────────

@dataclass
class OpenAIConfig:
    """
    Tunable parameters for every OpenAI call.

    Fields
    ------
    model       : which OpenAI model to use.
                  Default: gpt-4o-mini — fast, cheap, great for email tasks.
                  Swap to gpt-4o for higher reasoning quality.

    temperature : controls randomness in the output.
                  0.0 = deterministic, always the same answer.
                  0.7 = more creative, varied phrasing.
                  For summarisation and Q&A → use 0.2 (focused, factual).
                  For reply generation → use 0.5 (natural, not robotic).

    max_tokens  : maximum tokens in the response.
                  1000 is enough for a summary or reply.
                  Raise to 2000 for very long threads.

    timeout     : seconds before giving up on an API call.
                  30s is generous — most calls finish in 2-5s.
    """
    model      : str   = "gpt-4o-mini"
    temperature: float = 0.2
    max_tokens : int   = 1000
    timeout    : int   = 30


# ─────────────────────────────────────────────
#  RESPONSE OBJECT
# ─────────────────────────────────────────────

@dataclass
class AIResponse:
    """
    Returned by every call to OpenAIClient.chat().

    Fields
    ------
    content       : the text response from the model
    model         : which model was actually used
    input_tokens  : how many tokens were in your prompt
    output_tokens : how many tokens the model generated
    total_tokens  : input + output (for cost tracking)
    success       : True if the call succeeded, False if it failed
    error         : error message if success=False, empty string otherwise
    """
    content      : str
    model        : str
    input_tokens : int
    output_tokens: int
    total_tokens : int
    success      : bool
    error        : str = ""

    @property
    def cost_estimate_usd(self) -> float:
        """
        Rough cost estimate in USD for this call.

        Prices as of 2025 (gpt-4o-mini):
          input:  $0.00015 per 1K tokens
          output: $0.00060 per 1K tokens

        WHY TRACK THIS?
        Over thousands of emails the cost adds up.
        Logging this helps you decide if you need to reduce max_tokens
        or switch to a cheaper model.
        """
        # gpt-4o-mini pricing
        if "gpt-4o-mini" in self.model:
            input_cost  = (self.input_tokens  / 1000) * 0.00015
            output_cost = (self.output_tokens / 1000) * 0.00060
        # gpt-4o pricing
        elif "gpt-4o" in self.model:
            input_cost  = (self.input_tokens  / 1000) * 0.0025
            output_cost = (self.output_tokens / 1000) * 0.0100
        else:
            # unknown model — return 0
            return 0.0
        return round(input_cost + output_cost, 6)

    def __str__(self) -> str:
        if not self.success:
            return f"AIResponse [FAILED] error={self.error}"
        return (
            f"AIResponse [OK] model={self.model} "
            f"tokens={self.total_tokens} "
            f"cost=${self.cost_estimate_usd:.6f}"
        )


# ─────────────────────────────────────────────
#  CLIENT CLASS
# ─────────────────────────────────────────────

class OpenAIClient:
    """
    Thin wrapper around the OpenAI SDK.

    USAGE
    -----
        client = OpenAIClient()

        messages = [
            {"role": "system", "content": "You are an email assistant."},
            {"role": "user",   "content": "Summarise this email: ..."},
        ]
        response = client.chat(messages)

        print(response.content)
        print(response)   # AIResponse [OK] model=gpt-4o-mini tokens=312 cost=$0.000089

    HOW MESSAGES WORK
    -----------------
    OpenAI uses a list of message dicts, each with a role and content:

      "system" — sets the AI's behaviour and persona.
                 Always the first message.
                 Example: "You are a helpful email assistant..."

      "user"   — what you're asking the AI to do.
                 Contains the email content and the instruction.

      "assistant" — previous AI responses (for multi-turn conversation).
                    Not used in Phase 3 — each call is independent.

    WHY LAZY CLIENT INITIALISATION?
    The OpenAI client is created on first use, not on import.
    This means importing this file is instant — the API key is
    only validated when you actually make a call.
    """

    def __init__(self, config: OpenAIConfig | None = None):
        """
        Parameters
        ----------
        config : OpenAIConfig | None
            Custom settings. Uses defaults if None.
        """
        self.config = config or OpenAIConfig()
        self._client: OpenAI | None = None

    def chat(
        self,
        messages   : list[dict],
        temperature: float | None = None,
        max_tokens : int   | None = None,
    ) -> AIResponse:
        """
        Send a list of messages to the OpenAI API and return the response.

        Parameters
        ----------
        messages    : list of dicts with 'role' and 'content' keys.
                      Built by prompts.py — you never construct these manually.
        temperature : override config temperature for this call only.
                      Useful when analyzer needs 0.2 but responder needs 0.5.
        max_tokens  : override config max_tokens for this call only.

        Returns
        -------
        AIResponse
            Always returns an AIResponse — never raises an exception.
            Check response.success before using response.content.

        WHY NEVER RAISE?
        If the API call fails (network error, invalid key, rate limit),
        returning a failed AIResponse lets the caller decide how to handle it
        gracefully rather than crashing the whole pipeline.
        """
        self._ensure_client()

        temp   = temperature if temperature is not None else self.config.temperature
        tokens = max_tokens  if max_tokens  is not None else self.config.max_tokens

        try:
            completion = self._client.chat.completions.create(
                model       = self.config.model,
                messages    = messages,
                temperature = temp,
                max_tokens  = tokens,
                timeout     = self.config.timeout,
            )

            content = completion.choices[0].message.content or ""
            usage   = completion.usage

            return AIResponse(
                content       = content.strip(),
                model         = completion.model,
                input_tokens  = usage.prompt_tokens,
                output_tokens = usage.completion_tokens,
                total_tokens  = usage.total_tokens,
                success       = True,
            )

        except Exception as e:
            return AIResponse(
                content       = "",
                model         = self.config.model,
                input_tokens  = 0,
                output_tokens = 0,
                total_tokens  = 0,
                success       = False,
                error         = str(e),
            )

    def count_tokens_estimate(self, text: str) -> int:
        """
        Rough token count estimate for a string.
        Rule of thumb: 1 token ≈ 4 characters in English.
        Use this to check if a context string is too large before sending.

        Parameters
        ----------
        text : str
            Any string — email body, context block, prompt, etc.

        Returns
        -------
        int
            Estimated token count. Slightly over-estimates, which is safe.
        """
        return max(1, len(text) // 4)

    def is_within_budget(
        self,
        context    : str,
        max_tokens : int = 3000,
    ) -> bool:
        """
        Check whether a context string fits within a token budget.

        WHY THIS MATTERS
        ----------------
        gpt-4o-mini has a 128K context window — you will never hit the
        model limit. But sending 50K tokens costs money and slows the
        response. This guard keeps prompts lean.

        Default budget: 3000 tokens for context.
        The prompt template itself adds ~200 tokens on top of this.
        Total prompt is ~3200 tokens, well within any model's window.

        Parameters
        ----------
        context   : the context string built by retriever.build_context()
        max_tokens: token budget for the context portion only
        """
        estimated = self.count_tokens_estimate(context)
        return estimated <= max_tokens

    # ──────────────────────────────────────────
    #  PRIVATE HELPERS
    # ──────────────────────────────────────────

    def _ensure_client(self) -> None:
        """
        Initialise the OpenAI client on first use (lazy loading).

        WHY LAZY?
        The OpenAI client validates the API key on creation.
        If loading happened on import, every test file importing this
        module would need a valid API key even when mocking the client.
        Lazy loading means the key is only needed when chat() is called.

        RAISES
        ------
        EnvironmentError if OPENAI_API_KEY is not set.
        """
        if self._client is not None:
            return

        api_key = os.getenv("OPENAI_API_KEY")
        if not api_key:
            raise EnvironmentError(
                "OPENAI_API_KEY not found.\n"
                "Add it to your .env file:\n"
                "  OPENAI_API_KEY=sk-..."
            )

        self._client = OpenAI(
            api_key = api_key,
            timeout = self.config.timeout,
        )