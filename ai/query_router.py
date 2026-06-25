"""
FILE:    ai/query_router.py
PURPOSE: Decide HOW to answer a question by classifying it into one of three
         retrieval mechanisms, then (for similarity search) into broad/narrow.
WHY:     Not every question is a similarity-search problem. "Summarize message 4"
         is a direct lookup. "Explain from the start" needs ordered reconstruction.
         Only genuinely topical questions ("what's the revenue figure?") should
         hit the embedding-based retriever. Routing each question to the right
         mechanism is what makes answers correct instead of merely fluent.

THREE MECHANISMS (checked in priority order):
    B. DIRECT     — the user named exactly what they want (position/sender/relative).
                    Bypass embeddings entirely; filter metadata directly.
    C. RECONSTRUCT— the user wants the whole thread (or a range) in order.
                    Fetch ordered chunks and map-reduce; no similarity search.
    A. SIMILARITY — neither of the above; fall back to embedding search,
                    sub-classified as broad / narrow / hybrid.

PRECEDENCE MATTERS: "summarize message 4" contains "summarize" (a broad signal),
so DIRECT and RECONSTRUCT must be checked BEFORE the broad/narrow classifier,
or the positional intent gets misread as a broad similarity search.

USED BY: ai/responder.py — answer_question()
DEPENDS: re (stdlib only)
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum


# ─────────────────────────────────────────────
#  ENUMS
# ─────────────────────────────────────────────

class Mechanism(str, Enum):
    """Top-level retrieval mechanism for a question."""
    DIRECT      = "direct"       # Mechanism B — metadata lookup, no embeddings
    RECONSTRUCT = "reconstruct"  # Mechanism C — ordered multi-message
    SIMILARITY  = "similarity"   # Mechanism A — embedding search


class QueryScope(str, Enum):
    """Sub-classification used only when Mechanism is SIMILARITY."""
    BROAD  = "broad"
    NARROW = "narrow"
    HYBRID = "hybrid"


class DirectRefKind(str, Enum):
    """What kind of direct reference the user made (Mechanism B)."""
    POSITION     = "position"      # 'message 4', 'the 3rd email'  -> 1-indexed int
    RELATIVE     = "relative"      # 'the last message' / 'first reply' -> 'last'/'first'
    SENDER_EMAIL = "sender_email"  # 'from bob@x.com'
    SENDER_NAME  = "sender_name"   # 'what did alice say'


class ReconstructKind(str, Enum):
    """What kind of reconstruction (Mechanism C)."""
    FULL  = "full"   # entire thread, in order
    RANGE = "range"  # a contiguous slice, e.g. messages 1-5


# ─────────────────────────────────────────────
#  RESULT OBJECT
# ─────────────────────────────────────────────

@dataclass
class RoutingDecision:
    """
    The complete routing decision for one question.

    Fields
    ------
    mechanism      : which of the three mechanisms to use
    scope          : broad/narrow/hybrid — only meaningful if mechanism==SIMILARITY
    direct_kind    : kind of direct ref — only if mechanism==DIRECT
    direct_value   : the extracted value:
                       POSITION     -> int (1-indexed message number)
                       RELATIVE     -> 'last' or 'first'
                       SENDER_EMAIL -> the email address string
                       SENDER_NAME  -> the lowercase first name string
    reconstruct_kind : FULL or RANGE — only if mechanism==RECONSTRUCT
    range_start    : 1-indexed start (RANGE only), else None
    range_end      : 1-indexed end (RANGE only), else None
    retrieval_query: the text to embed — only used for SIMILARITY mechanism
    """
    mechanism       : Mechanism
    scope           : QueryScope | None      = None
    direct_kind     : DirectRefKind | None   = None
    direct_value    : object | None          = None
    reconstruct_kind: ReconstructKind | None = None
    range_start     : int | None             = None
    range_end       : int | None             = None
    retrieval_query : str                    = ""

    def __str__(self) -> str:
        if self.mechanism == Mechanism.DIRECT:
            return f"RoutingDecision(DIRECT {self.direct_kind.value}={self.direct_value})"
        if self.mechanism == Mechanism.RECONSTRUCT:
            if self.reconstruct_kind == ReconstructKind.RANGE:
                return (f"RoutingDecision(RECONSTRUCT range "
                        f"{self.range_start}-{self.range_end})")
            return "RoutingDecision(RECONSTRUCT full)"
        return f"RoutingDecision(SIMILARITY {self.scope.value})"


# ─────────────────────────────────────────────
#  PATTERN LIBRARIES
# ─────────────────────────────────────────────

# ---- Mechanism C: reconstruction signals (checked FIRST) ----
_RECONSTRUCT_PATTERNS = [
    r"\bfrom (the )?(start|beginning|top)\b",
    r"\bchronologically\b",
    r"\bin order\b",
    r"\bwalk me through\b",
    r"\bstep by step\b",
    r"\beverything (that )?(happened|was said|was discussed)\b",
    r"\bentire (thread|conversation|chain)\b",
    r"\bwhole (thread|conversation|chain)\b",
]
# range like 'messages 1 to 5', 'message 2 - 4', 'emails 3 through 6'
_RANGE_PATTERN = re.compile(
    r"\b(?:messages?|emails?|mails?)\s+(\d+)\s*(?:to|through|thru|-|–)\s*(\d+)\b",
    re.IGNORECASE,
)
_COMPILED_RECONSTRUCT = [re.compile(p, re.IGNORECASE) for p in _RECONSTRUCT_PATTERNS]

# ---- Mechanism B: direct reference signals (checked SECOND) ----
_ORDINALS = {
    "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5,
    "sixth": 6, "seventh": 7, "eighth": 8, "ninth": 9, "tenth": 10,
    "1st": 1, "2nd": 2, "3rd": 3, "4th": 4, "5th": 5,
    "6th": 6, "7th": 7, "8th": 8, "9th": 9, "10th": 10,
}
# words that look like names but aren't, after 'from'
_SENDER_STOPWORDS = {
    "start", "beginning", "top", "here", "there", "now", "then",
    "me", "us", "you", "him", "her", "them", "the",
}
_RELATIVE_LAST  = re.compile(r"\b(last|latest|most recent|newest)\b", re.IGNORECASE)
_RELATIVE_FIRST = re.compile(
    r"\b(first|earliest|oldest|initial|opening)\b.{0,20}\b(message|email|reply|mail)\b",
    re.IGNORECASE,
)
_NUM_LABELLED = re.compile(
    r"\b(?:message|email|mail|msg|reply)\s*(?:number|no\.?|#)?\s*(\d+)\b",
    re.IGNORECASE,
)
_NUM_BARE = re.compile(r"\b(?:number|no\.?|#)\s*(\d+)\b", re.IGNORECASE)
_SENDER_EMAIL = re.compile(r"\bfrom\s+([a-z0-9][a-z0-9.\-_]*@[a-z0-9.\-_]+)\b", re.IGNORECASE)
_SENDER_FROM  = re.compile(r"\b(?:email|message|mail|reply)\s+from\s+([a-z]+)\b", re.IGNORECASE)
_SENDER_SAID  = re.compile(r"\bwhat did\s+([a-z]+)\s+(?:say|write|mention|ask)\b", re.IGNORECASE)

# ---- Mechanism A: broad / narrow signals (checked LAST) ----
_BROAD_PATTERNS = [
    r"\bexplain\b", r"\bsummari[sz]e\b", r"\bsummary\b", r"\boverview\b",
    r"\bwhat.{0,15}(going on|happening|about)\b", r"\btell me about\b",
    r"\bwhat is this (email|thread|mail) about\b", r"\bbriefly\b",
    r"\brecap\b", r"\bcatch me up\b", r"\bwhat.{0,10}issue\b",
]
_NARROW_PATTERNS = [
    r"\bwhen\b", r"\bwho\b", r"\bwhat is the\b", r"\bdid \w+ confirm\b",
    r"\bhow much\b", r"\bdeadline\b", r"\bdate\b", r"\bconfirm(ed)?\b",
    r"\bnumber\b", r"\bamount\b",
]
_COMPILED_BROAD  = [re.compile(p, re.IGNORECASE) for p in _BROAD_PATTERNS]
_COMPILED_NARROW = [re.compile(p, re.IGNORECASE) for p in _NARROW_PATTERNS]

# the proven broad retrieval query (mirrors analyzer.py's analyze_thread)
BROAD_RETRIEVAL_QUERY = "summary key points decisions action items deadline"


# ─────────────────────────────────────────────
#  PUBLIC API
# ─────────────────────────────────────────────

def route_question(question: str) -> RoutingDecision:
    """
    Classify a question into a mechanism (and sub-type) and return the
    full routing decision.

    PRECEDENCE (critical):
      1. RECONSTRUCT signals  (so 'summarize from the start' isn't read as broad)
      2. DIRECT references     (so 'summarize message 4' isn't read as broad)
      3. SIMILARITY broad/narrow (the fallback for genuinely topical questions)

    Parameters
    ----------
    question : str

    Returns
    -------
    RoutingDecision
    """
    ql = question.lower().strip()

    # ── 1. Mechanism C — reconstruction ───────────────────────────
    range_match = _RANGE_PATTERN.search(ql)
    if range_match:
        start = int(range_match.group(1))
        end   = int(range_match.group(2))
        if start > end:
            start, end = end, start
        return RoutingDecision(
            mechanism        = Mechanism.RECONSTRUCT,
            reconstruct_kind = ReconstructKind.RANGE,
            range_start      = start,
            range_end        = end,
        )

    if any(p.search(ql) for p in _COMPILED_RECONSTRUCT):
        return RoutingDecision(
            mechanism        = Mechanism.RECONSTRUCT,
            reconstruct_kind = ReconstructKind.FULL,
        )

    # ── 2. Mechanism B — direct reference ─────────────────────────
    direct = _extract_direct_reference(ql)
    if direct is not None:
        kind, value = direct
        return RoutingDecision(
            mechanism    = Mechanism.DIRECT,
            direct_kind  = kind,
            direct_value = value,
        )

    # ── 3. Mechanism A — similarity (broad / narrow / hybrid) ─────
    scope = _classify_scope(ql)
    retrieval_query = (
        BROAD_RETRIEVAL_QUERY
        if scope in (QueryScope.BROAD, QueryScope.HYBRID)
        else question
    )
    return RoutingDecision(
        mechanism       = Mechanism.SIMILARITY,
        scope           = scope,
        retrieval_query = retrieval_query,
    )


# ─────────────────────────────────────────────
#  PRIVATE HELPERS
# ─────────────────────────────────────────────

def _extract_direct_reference(ql: str):
    """
    Return (DirectRefKind, value) if the question names a specific message,
    else None. Order within this function matters too: relative and explicit
    numbers before sender names, so 'message 4 from the report' reads as
    position 4, not a sender.
    """
    # relative position
    if _RELATIVE_LAST.search(ql):
        return (DirectRefKind.RELATIVE, "last")
    if _RELATIVE_FIRST.search(ql):
        return (DirectRefKind.RELATIVE, "first")

    # explicit number (labelled): 'message 4', 'email no 2'
    m = _NUM_LABELLED.search(ql)
    if m:
        return (DirectRefKind.POSITION, int(m.group(1)))

    # explicit number (bare): 'number 3', '#2'
    m = _NUM_BARE.search(ql)
    if m:
        return (DirectRefKind.POSITION, int(m.group(1)))

    # ordinal word near a message noun: 'the third reply'
    for word, num in _ORDINALS.items():
        if re.search(rf"\b{word}\b.{{0,20}}\b(message|email|reply|mail)\b", ql):
            return (DirectRefKind.POSITION, num)

    # sender by email address
    m = _SENDER_EMAIL.search(ql)
    if m:
        return (DirectRefKind.SENDER_EMAIL, m.group(1).lower())

    # sender by name: 'message from bob' (guard against stopwords like 'from start')
    m = _SENDER_FROM.search(ql)
    if m and m.group(1) not in _SENDER_STOPWORDS:
        return (DirectRefKind.SENDER_NAME, m.group(1))

    # sender by name: 'what did alice say'
    m = _SENDER_SAID.search(ql)
    if m and m.group(1) not in _SENDER_STOPWORDS:
        return (DirectRefKind.SENDER_NAME, m.group(1))

    return None


def _classify_scope(ql: str) -> QueryScope:
    """Broad / narrow / hybrid classification for the SIMILARITY mechanism."""
    broad_hits  = sum(1 for p in _COMPILED_BROAD  if p.search(ql))
    narrow_hits = sum(1 for p in _COMPILED_NARROW if p.search(ql))

    if broad_hits > 0 and narrow_hits == 0:
        return QueryScope.BROAD
    if broad_hits > 0 and narrow_hits > 0:
        return QueryScope.HYBRID
    return QueryScope.NARROW