"""
FILE:    gmail/gmail_normalizer.py
PURPOSE: Convert a GmailMessage object into raw email text that the
         ingestion pipeline (parser.py) already knows how to handle.
WHY:     The ingestion pipeline was built to accept standard RFC 2822
         email format ("From: ... To: ... Subject: ...\n\nbody").
         GmailMessage is a Python object from the Gmail API.
         This file bridges the two — no changes needed to Phase 1.
ANALOGY: Think of this as a translator. The ingestion pipeline speaks
         "raw email text". The Gmail API speaks "Python dicts".
         gmail_normalizer.py translates between them.
USED BY: gmail/gmail_webhook.py
DEPENDS: gmail/gmail_client.py (GmailMessage)
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from gmail.gmail_client import GmailClient, GmailMessage


# ─────────────────────────────────────────────
#  RESULT OBJECT
# ─────────────────────────────────────────────

@dataclass
class NormalizedThread:
    """
    A complete email thread ready for the ingestion pipeline.

    Fields
    ------
    thread_id    : Gmail threadId — used as our ChromaDB thread_id
    raw_text     : RFC 2822 formatted email text — fed directly to
                   IngestionPipeline.ingest_thread()
    message_count: how many emails are in this thread
    subject      : thread subject (from the first email)
    participants : all unique email addresses in the thread
    latest_history_id : highest historyId seen in this thread's messages
    """
    thread_id          : str
    raw_text           : str
    message_count      : int
    subject            : str
    participants       : list[str]
    latest_history_id  : str

    def __str__(self) -> str:
        return (
            f"NormalizedThread("
            f"thread_id={self.thread_id} "
            f"messages={self.message_count} "
            f"subject='{self.subject[:40]}' "
            f"participants={len(self.participants)})"
        )


# ─────────────────────────────────────────────
#  NORMALIZER CLASS
# ─────────────────────────────────────────────

class GmailNormalizer:
    """
    Converts Gmail API messages into raw email text for ingestion.

    TWO MODES
    ---------
    1. normalize_thread(thread_id)
       Fetches ALL messages in the thread from Gmail API then normalizes.
       Use when a new reply arrives — you need the full thread context
       for the ingestion pipeline to build correct chunk ordering.

    2. normalize_message(gmail_message)
       Normalizes a single GmailMessage you already have.
       Use when you want to process one message without a thread fetch.

    USAGE
    -----
        normalizer = GmailNormalizer()

        # normalize a full thread (most common — called from webhook)
        thread = normalizer.normalize_thread("gmail_thread_id_abc")
        pipeline.ingest_thread(thread.raw_text, thread_id=thread.thread_id)

        # normalize a single message you already fetched
        msg    = gmail_client.get_message("message_id_xyz")
        thread = normalizer.normalize_single_message(msg)
        pipeline.ingest_thread(thread.raw_text, thread_id=thread.thread_id)
    """

    def __init__(self, gmail_client: GmailClient | None = None):
        """
        Parameters
        ----------
        gmail_client : GmailClient | None
            Pass an existing client to reuse its auth session.
            Creates a new one if None.
        """
        self._client = gmail_client or GmailClient()

    # ──────────────────────────────────────────
    #  PUBLIC API
    # ──────────────────────────────────────────

    def normalize_thread(self, thread_id: str) -> NormalizedThread | None:
        """
        Fetch all messages in a thread and normalize to raw email text.

        This is the main method called by gmail_webhook.py.
        It fetches the complete thread so the ingestion pipeline
        has full context for correct chunk ordering and deduplication.

        Parameters
        ----------
        thread_id : str
            Gmail thread ID from a HistoryEvent.

        Returns
        -------
        NormalizedThread or None if the thread could not be fetched.
        """
        messages = self._client.get_thread_messages(thread_id)

        if not messages:
            print(f"[Normalizer] No messages found for thread {thread_id}")
            return None

        return self._build_normalized_thread(thread_id, messages)

    def normalize_single_message(
        self,
        message: GmailMessage,
    ) -> NormalizedThread:
        """
        Normalize a single GmailMessage into a NormalizedThread.

        Used when you already have a GmailMessage object and don't
        need to fetch the rest of the thread. The result is a
        NormalizedThread with message_count=1.

        Parameters
        ----------
        message : GmailMessage
            A message object from GmailClient.get_message().

        Returns
        -------
        NormalizedThread (single-message thread)
        """
        return self._build_normalized_thread(
            message.thread_id,
            [message],
        )

    # ──────────────────────────────────────────
    #  PRIVATE: BUILD NORMALIZED THREAD
    # ──────────────────────────────────────────

    def _build_normalized_thread(
        self,
        thread_id: str,
        messages : list[GmailMessage],
    ) -> NormalizedThread:
        """
        Convert a list of GmailMessages into a NormalizedThread.

        Steps
        -----
        1. Sort messages oldest-first by their position in the thread
        2. Convert each GmailMessage to RFC 2822 text block
        3. Join all blocks separated by blank line + From: (mbox format)
        4. Collect participants and metadata
        """
        # Step 1 — messages from get_thread_messages() are already
        # oldest-first but we sort explicitly to be safe
        sorted_messages = sorted(
            messages,
            key=lambda m: m.history_id or "0",
        )

        # Step 2 & 3 — convert each message and join
        raw_blocks       = []
        participants     = set()
        subject          = ""
        latest_history_id = "0"

        for msg in sorted_messages:
            block = self._message_to_raw_text(msg)
            raw_blocks.append(block)

            # collect participants
            if msg.sender:
                participants.add(msg.sender.lower())
            for r in msg.recipients:
                participants.add(r.lower())

            # subject from first message
            if not subject and msg.subject:
                subject = msg.subject

            # track highest historyId
            if msg.history_id and msg.history_id > latest_history_id:
                latest_history_id = msg.history_id

        # Join with the mbox separator our parser already handles:
        # blank line + "From:" on a new line
        raw_text = "\n\n".join(raw_blocks)

        return NormalizedThread(
            thread_id         = thread_id,
            raw_text          = raw_text,
            message_count     = len(sorted_messages),
            subject           = subject,
            participants      = sorted(participants),
            latest_history_id = latest_history_id,
        )

    def _message_to_raw_text(self, msg: GmailMessage) -> str:
        """
        Convert one GmailMessage to RFC 2822 format text.

        RFC 2822 is the standard email format our parser.py already
        handles — no changes needed to the ingestion pipeline.

        Output format
        -------------
        From: Alice Smith <alice@example.com>
        To: bob@example.com
        Subject: Q3 Report Review
        Date: Mon, 02 Jun 2025 09:00:00 +0000

        Hi Bob, the revenue figure on page 4 is wrong...

        WHY THIS FORMAT?
        parser.py was written to handle this exact format.
        By normalizing Gmail messages to it, the entire Phase 1
        pipeline works without a single change.
        """
        # ── Headers ─────────────────────────────────────────────────
        lines = []

        # From header — include display name if available
        if msg.sender_name:
            lines.append(f"From: {msg.sender_name} <{msg.sender}>")
        else:
            lines.append(f"From: {msg.sender}")

        # To header — join multiple recipients
        if msg.recipients:
            lines.append(f"To: {', '.join(msg.recipients)}")

        # Subject header
        subject = msg.subject or "(no subject)"
        lines.append(f"Subject: {subject}")

        # Date header
        if msg.date:
            lines.append(f"Date: {msg.date}")

        # Message-ID header — preserves Gmail's unique ID
        if msg.message_id:
            lines.append(f"Message-ID: <{msg.message_id}>")

        # ── Blank line between headers and body (RFC 2822 standard) ──
        lines.append("")

        # ── Body ─────────────────────────────────────────────────────
        body = self._get_best_body(msg)
        lines.append(body)

        return "\n".join(lines)

    def _get_best_body(self, msg: GmailMessage) -> str:
        """
        Return the best available body text for a message.

        Priority
        --------
        1. Plain text body — cleanest for embeddings
        2. HTML body stripped of tags — fallback
        3. Snippet — last resort if both bodies are empty
           (happens with some calendar invites and auto-replies)

        Applies light cleaning:
        - Normalise line endings
        - Collapse excessive blank lines
        - Strip trailing whitespace per line
        """
        # Priority 1 — plain text
        if msg.body_plain and msg.body_plain.strip():
            return self._clean_body(msg.body_plain)

        # Priority 2 — HTML stripped
        if msg.body_html and msg.body_html.strip():
            plain = self._strip_html(msg.body_html)
            if plain.strip():
                return self._clean_body(plain)

        # Priority 3 — snippet (Gmail's 100-char preview)
        if msg.snippet:
            return msg.snippet.strip()

        return "(no body)"

    def _clean_body(self, text: str) -> str:
        """
        Light cleaning of email body text.

        Steps
        -----
        1. Normalise Windows (CRLF) and old Mac (CR) line endings to LF
        2. Strip trailing whitespace from each line
        3. Collapse 3+ consecutive blank lines into 2
        4. Strip leading/trailing whitespace
        """
        # Step 1 — normalise line endings (important on Windows)
        text = text.replace("\r\n", "\n").replace("\r", "\n")

        # Step 2 — strip trailing whitespace per line
        lines = [line.rstrip() for line in text.split("\n")]
        text  = "\n".join(lines)

        # Step 3 — collapse excessive blank lines
        text = re.sub(r"\n{3,}", "\n\n", text)

        # Step 4 — strip overall
        return text.strip()

    def _strip_html(self, html: str) -> str:
        """
        Remove HTML tags and decode common entities.
        Same logic as parser.py._strip_html() — kept here to avoid
        importing from ingestion layer into gmail layer.

        Handles
        -------
        - Block tags (p, br, div, li, tr) → newlines
        - All other tags removed
        - Common HTML entities decoded
        """
        # Block tags → newlines so paragraphs survive
        html = re.sub(
            r"<(br|p|div|tr|li)[^>]*>",
            "\n",
            html,
            flags=re.IGNORECASE,
        )
        # Remove all remaining tags
        html = re.sub(r"<[^>]+>", "", html)

        # Decode common HTML entities
        entities = {
            "&amp;" : "&",
            "&lt;"  : "<",
            "&gt;"  : ">",
            "&nbsp;": " ",
            "&quot;": '"',
            "&#39;" : "'",
        }
        for entity, char in entities.items():
            html = html.replace(entity, char)

        return html