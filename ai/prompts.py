"""
FILE:    ai/prompts.py
PURPOSE: Every prompt template for the email copilot in one place.
WHY:     Prompts scattered across files are hard to tune, compare, and
         version. One file means you can improve all four features at once,
         see them side by side, and test prompt changes without touching
         business logic.
DESIGN:  Each function takes context (email text) + options and returns
         a ready-to-send messages list for OpenAIClient.chat().
         The caller never builds message dicts manually.
USED BY: ai/analyzer.py, ai/responder.py
DEPENDS: nothing — pure Python, no imports needed
"""

from __future__ import annotations


# ─────────────────────────────────────────────
#  SYSTEM PROMPTS
#  One per feature — sets the AI's persona and
#  rules for that specific task.
# ─────────────────────────────────────────────

_SYSTEM_ANALYZER = """
You are an expert email analyst. Your job is to read email threads and extract
the most important information clearly and concisely.

Rules:
- Be factual — only use information present in the emails provided.
- Be concise — busy professionals need brief, scannable output.
- Never invent details not present in the thread.
- If information is missing or unclear, say so explicitly.
""".strip()

_SYSTEM_ACTION_EXTRACTOR = """
You are an expert at identifying action items from email threads.
An action item is a concrete task that someone needs to do, with a clear owner
and ideally a deadline.

Rules:
- Only extract actions explicitly stated or strongly implied in the emails.
- Do not invent tasks that were not mentioned.
- Format each action item as: [OWNER] - [TASK] - [DEADLINE if mentioned]
- If no action items exist, say "No action items found."
""".strip()

_SYSTEM_REPLY_WRITER = """
You are an expert email writer helping a professional respond to their emails.
Your draft replies are clear, polite, and appropriately concise.

Rules:
- Match the tone of the thread (formal if formal, casual if casual).
- Only reference information present in the thread.
- Write in first person as if you are the person replying.
- Do not add a subject line — only write the email body.
- Do not add placeholder text like [Your Name] — end naturally.
""".strip()

_SYSTEM_QA = """
You are an intelligent email assistant that answers questions about email threads.
You have access to relevant excerpts from the email thread provided as context.

Rules:
- Answer only based on the context provided.
- If the answer is not in the context, say "I could not find that information
  in this email thread."
- Be direct — give the answer first, then explain if needed.
- Quote specific senders when relevant: e.g. "According to Alice..."
""".strip()


# ─────────────────────────────────────────────
#  PROMPT BUILDERS
#  Each returns a messages list ready for
#  OpenAIClient.chat(messages)
# ─────────────────────────────────────────────

def summarize_prompt(
    thread_context : str,
    max_sentences  : int = 3,
) -> list[dict]:
    """
    Build prompt for summarising an email thread.

    Parameters
    ----------
    thread_context : str
        Context string from retriever.build_context() — labelled email blocks.
    max_sentences  : int
        How many sentences the summary should be. Default 3.

    Returns
    -------
    list[dict]
        Ready-to-send messages list for OpenAIClient.chat().

    Example output from model
    -------------------------
    Alice flagged that the Q3 revenue figure on page 4 is incorrect ($2.4M not
    $2.04M). Bob confirmed he will review and send comments by Wednesday EOD.
    Sarah pushed a corrected version of the report.
    """
    user_message = f"""
Summarise the following email thread in {max_sentences} sentences or fewer.
Focus on: what was discussed, any decisions made, and the current status.

EMAIL THREAD:
{thread_context}

SUMMARY:
""".strip()

    return [
        {"role": "system", "content": _SYSTEM_ANALYZER},
        {"role": "user",   "content": user_message},
    ]


def extract_actions_prompt(thread_context: str) -> list[dict]:
    """
    Build prompt for extracting action items from an email thread.

    Parameters
    ----------
    thread_context : str
        Context string from retriever.build_context().

    Returns
    -------
    list[dict]

    Example output from model
    -------------------------
    - Bob Jones - Review Q3 report figures on page 4 - Wednesday EOD
    - Sarah Lee - Push corrected revenue figure ($2.4M) - Tonight
    - Alice Smith - Confirm figures before board meeting - Thursday EOD
    """
    user_message = f"""
Extract all action items from the following email thread.
For each action item include: who needs to do it, what they need to do,
and the deadline if one was mentioned.

EMAIL THREAD:
{thread_context}

ACTION ITEMS:
""".strip()

    return [
        {"role": "system", "content": _SYSTEM_ACTION_EXTRACTOR},
        {"role": "user",   "content": user_message},
    ]


def draft_reply_prompt(
    thread_context : str,
    sender_name    : str  = "",
    instructions   : str  = "",
) -> list[dict]:
    """
    Build prompt for generating a draft reply to an email thread.

    Parameters
    ----------
    thread_context : str
        Context string from retriever.build_context().
    sender_name    : str
        Name of the person sending the reply (the user).
        Used to personalise the closing if provided.
    instructions   : str
        Optional user instructions to shape the reply.
        Examples:
          "Keep it under 3 sentences"
          "Be formal and apologise for the delay"
          "Confirm attendance and ask for the agenda"

    Returns
    -------
    list[dict]

    Example output from model
    -------------------------
    Hi Alice and Bob,

    Thanks for the update on the Q3 figures. I have reviewed page 4 and can
    confirm the correct number is $2.4M. Please proceed with the board
    presentation on Friday.
    """
    instruction_block = ""
    if instructions:
        instruction_block = f"\nSPECIAL INSTRUCTIONS FROM THE USER:\n{instructions}\n"

    sender_block = ""
    if sender_name:
        sender_block = f"\nThe reply is being sent by: {sender_name}\n"

    user_message = f"""
Write a professional reply to the following email thread.
{sender_block}{instruction_block}
EMAIL THREAD:
{thread_context}

DRAFT REPLY:
""".strip()

    return [
        {"role": "system", "content": _SYSTEM_REPLY_WRITER},
        {"role": "user",   "content": user_message},
    ]


def answer_question_prompt(
    question       : str,
    thread_context : str,
) -> list[dict]:
    """
    Build prompt for answering a specific question about an email thread.

    Parameters
    ----------
    question       : str
        The user's question in plain English.
        Examples:
          "Did Alice confirm the revenue figures?"
          "What is the deadline for the report?"
          "Has everyone submitted their assignment?"
    thread_context : str
        Relevant context from retriever.build_context() — already filtered
        and ranked by the retrieval pipeline so only relevant chunks are here.

    Returns
    -------
    list[dict]

    Example output from model
    -------------------------
    Yes. According to Sarah Lee (Email 3), the correct revenue figure is $2.4M,
    not $2.04M. She confirmed she would push a corrected version of the report.
    """
    user_message = f"""
Answer the following question based only on the email thread excerpts below.

QUESTION:
{question}

RELEVANT EMAIL EXCERPTS:
{thread_context}

ANSWER:
""".strip()

    return [
        {"role": "system", "content": _SYSTEM_QA},
        {"role": "user",   "content": user_message},
    ]


def analyze_full_prompt(thread_context: str) -> list[dict]:
    """
    Build prompt that returns BOTH summary AND action items in one API call.

    WHY ONE CALL?
    Calling the API twice (once for summary, once for actions) doubles
    latency and cost. For the Chrome extension where speed matters,
    getting both in one structured response is better.

    The model is asked to return a specific format so analyzer.py
    can parse summary and actions reliably without fragile string splitting.

    Parameters
    ----------
    thread_context : str
        Context string from retriever.build_context().

    Returns
    -------
    list[dict]

    Expected model output format
    ----------------------------
    SUMMARY:
    Alice flagged a revenue error in the Q3 report. Bob and Sarah confirmed
    they are fixing it before Friday's board meeting.

    ACTION ITEMS:
    - Bob Jones - Review figures on page 4 - Wednesday EOD
    - Sarah Lee - Push corrected report - Tonight
    - Alice Smith - Confirm before board meeting - Thursday EOD
    """
    user_message = f"""
Analyse the following email thread and provide two things:

1. A concise summary (2-3 sentences): what was discussed, decisions made,
   current status.

2. A list of action items: concrete tasks with owners and deadlines.
   Format each as: - [Owner] - [Task] - [Deadline or "No deadline mentioned"]

Use EXACTLY this format in your response:

SUMMARY:
[your summary here]

ACTION ITEMS:
[your action items here, one per line starting with -]

EMAIL THREAD:
{thread_context}
""".strip()

    return [
        {"role": "system", "content": _SYSTEM_ANALYZER},
        {"role": "user",   "content": user_message},
    ]