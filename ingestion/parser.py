"""
FILE:    ingestion/parser.py
PURPOSE: Turn raw email text into clean, structured Python objects.
WHY:     Raw emails are messy — encoded subjects, HTML tags, quoted reply
         chains, inconsistent date formats.  Everything downstream (chunker,
         embedder, AI layer) should receive clean text, not raw email syntax.
         Isolating this mess in one file means the rest of the code stays simple.
USED BY: ingestion/pipeline.py
DEPENDS: Python stdlib only (email, re, dataclasses, datetime)
"""

import re
from dataclasses import dataclass, field
from datetime import datetime
from email import policy
from email.parser import Parser as StdlibParser
from email.utils import parseaddr, parsedate_to_datetime


# ─────────────────────────────────────────────
#  DATA CLASSES
# ─────────────────────────────────────────────

@dataclass
class ParsedEmail:
    """
    One individual email after parsing.

    WHY DATACLASS?
    @dataclass auto-generates __init__, __repr__, and __eq__ for us.
    We just declare the fields and their types — Python does the rest.

    Fields
    ------
    message_id  : unique id from the email headers (e.g. <abc123@mail.gmail.com>)
                  Falls back to a generated id if the header is missing.
    thread_id   : id of the thread this email belongs to (set by EmailParser)
    subject     : decoded subject line (handles =?utf-8?b?...?= encoded subjects)
    sender      : email address of the sender, e.g. "alice@example.com"
    sender_name : display name of sender, e.g. "Alice Smith" (empty string if absent)
    recipients  : list of recipient email addresses
    date        : parsed datetime object. None if date header is missing/invalid.
    body        : clean plain-text body — HTML stripped, quoted reply chains removed
    raw_body    : the original unprocessed body text, kept for debugging
    position    : index of this email in the thread (0 = oldest, 1 = next, etc.)
    """
    message_id  : str
    thread_id   : str
    subject     : str
    sender      : str
    sender_name : str
    recipients  : list[str]
    date        : datetime | None
    body        : str
    raw_body    : str
    position    : int = 0


@dataclass
class ParsedThread:
    """
    A complete email thread — one or more ParsedEmail objects in order.

    Fields
    ------
    thread_id          : unique id for this thread
    subject            : subject of the thread (taken from the first email)
    emails             : list of ParsedEmail, oldest first
    participant_emails : all unique email addresses in the thread
    participant_names  : all unique display names (empty strings filtered out)
    """
    thread_id          : str
    subject            : str
    emails             : list[ParsedEmail]
    participant_emails : list[str] = field(default_factory=list)
    participant_names  : list[str] = field(default_factory=list)

    @property
    def full_text(self) -> str:
        """
        Concatenate all email bodies into one string separated by dividers.
        Useful when you need to send the whole thread to Claude at once.
        """
        parts = []
        for em in self.emails:
            header = f"[Email {em.position + 1}] From: {em.sender_name or em.sender}"
            if em.date:
                header += f"  Date: {em.date.strftime('%b %d %Y %H:%M')}"
            parts.append(f"{header}\n{em.body}")
        return "\n\n---\n\n".join(parts)

    @property
    def email_count(self) -> int:
        """Number of emails in this thread."""
        return len(self.emails)


# ─────────────────────────────────────────────
#  QUOTE-STRIPPING PATTERNS
# ─────────────────────────────────────────────

# These regex patterns match the quoted reply chain that email clients
# add when you reply — e.g. "On Mon Jun 9 Alice wrote: > Hi Bob".
# We strip them so each email body contains only new content.

_QUOTE_PATTERNS = [
    # Gmail / Apple Mail — "On <date>, <name> <email> wrote:"
    r"On .{10,120} wrote:\s*\n([ \t]*>.*\n?)*",

    # Outlook — "-----Original Message-----"
    r"-{3,}\s*Original Message\s*-{3,}.*",

    # Outlook newer — "From: ... Sent: ... To: ... Subject: ..."
    r"From:\s+\S+.*\nSent:\s+.*\nTo:\s+.*\n(Subject:\s+.*\n)?",

    # Lines that start with > (standard quoted text marker)
    r"(^|\n)([ \t]*>[^\n]*\n)+",

    # Underline dividers — ________
    r"_{5,}.*",
]

_COMPILED_QUOTES = [
    re.compile(p, re.DOTALL | re.MULTILINE) for p in _QUOTE_PATTERNS
]


# ─────────────────────────────────────────────
#  MAIN PARSER CLASS
# ─────────────────────────────────────────────

class EmailParser:
    """
    Parses raw email text into clean ParsedThread / ParsedEmail objects.

    USAGE — single email
    --------------------
        parser = EmailParser()
        parsed = parser.parse_single(raw_email_text, thread_id="thread_001")

    USAGE — thread (multiple emails joined by blank line + "From:")
    ---------------------------------------------------------------
        parser = EmailParser()
        thread = parser.parse_thread(raw_thread_text, thread_id="thread_001")

    WHY TWO METHODS?
    ----------------
    When you connect to the Gmail API later you get individual email objects
    — use parse_single() on each one.
    For now (testing with plain text) parse_thread() lets you paste a whole
    conversation in one string.
    """

    def parse_single(self, raw: str, thread_id: str, position: int = 0) -> ParsedEmail:
        """
        Parse one raw email string into a ParsedEmail.

        Parameters
        ----------
        raw       : raw email text including headers and body
        thread_id : the thread this email belongs to
        position  : index in the thread (0 = first/oldest)
        """
        msg = StdlibParser(policy=policy.default).parsestr(raw)

        message_id  = self._get_message_id(msg)
        subject     = self._get_header(msg, "subject")
        sender_name, sender = parseaddr(self._get_header(msg, "from"))
        recipients  = self._parse_recipients(msg)
        date        = self._parse_date(msg)
        raw_body    = self._extract_body(msg)
        clean_body  = self._clean_body(raw_body)

        return ParsedEmail(
            message_id  = message_id,
            thread_id   = thread_id,
            subject     = subject,
            sender      = sender.lower().strip(),
            sender_name = sender_name.strip(),
            recipients  = recipients,
            date        = date,
            body        = clean_body,
            raw_body    = raw_body,
            position    = position,
        )

    def parse_thread(self, raw: str, thread_id: str) -> ParsedThread:
        """
        Parse a multi-email thread from a single string.
        Splits on blank-line + "From:" which is the standard mbox format.

        Parameters
        ----------
        raw       : full thread text — multiple emails separated by newlines
        thread_id : unique id for this thread
        """
        raw_parts = re.split(r"\n(?=From: )", raw.strip())

        emails = []
        for position, part in enumerate(raw_parts):
            part = part.strip()
            if not part:
                continue
            parsed = self.parse_single(part, thread_id=thread_id, position=position)
            emails.append(parsed)

        if not emails:
            return ParsedThread(thread_id=thread_id, subject="", emails=[])

        subject = emails[0].subject

        seen_emails = set()
        seen_names  = set()
        for em in emails:
            seen_emails.add(em.sender)
            for r in em.recipients:
                seen_emails.add(r)
            if em.sender_name:
                seen_names.add(em.sender_name)

        return ParsedThread(
            thread_id          = thread_id,
            subject            = subject,
            emails             = emails,
            participant_emails = sorted(seen_emails),
            participant_names  = sorted(seen_names),
        )

    # ──────────────────────────────────────────
    #  PRIVATE HELPERS
    # ──────────────────────────────────────────

    def _get_header(self, msg, header_name: str) -> str:
        """
        Safely retrieve a decoded header value.
        Returns empty string if the header is missing.
        Python's modern email policy auto-decodes base64/quoted-printable headers.
        """
        value = msg[header_name]
        if value is None:
            return ""
        return str(value).strip()

    def _get_message_id(self, msg) -> str:
        """
        Get the Message-ID header, or generate a fallback if absent.
        Strips surrounding angle brackets (<id@host> becomes id@host).
        """
        mid = self._get_header(msg, "message-id")
        if not mid:
            subject = self._get_header(msg, "subject")
            date    = self._get_header(msg, "date")
            mid     = f"generated_{hash(subject + date)}"
        return mid.strip("<>")

    def _parse_recipients(self, msg) -> list[str]:
        """
        Extract all recipient email addresses from To and Cc headers.

        Example: "Alice <alice@x.com>, Bob <bob@y.com>" -> ["alice@x.com", "bob@y.com"]
        """
        recipients = []
        for header in ("to", "cc"):
            value = self._get_header(msg, header)
            if not value:
                continue
            for part in value.split(","):
                _, addr = parseaddr(part.strip())
                if addr:
                    recipients.append(addr.lower().strip())
        return recipients

    def _parse_date(self, msg) -> datetime | None:
        """
        Parse the Date header into a timezone-aware datetime.
        Returns None if date is missing or unparseable — malformed dates
        are common in real email data, so we never raise here.
        """
        date_str = self._get_header(msg, "date")
        if not date_str:
            return None
        try:
            return parsedate_to_datetime(date_str)
        except Exception:
            return None

    def _extract_body(self, msg) -> str:
        """
        Extract plain text body from the email.

        Strategy:
        1. Use plain text part if available (cleanest)
        2. Fall back to HTML and strip tags
        3. Last resort: decode raw payload

        WHY PREFER PLAIN TEXT?
        HTML bodies contain nav links, footers, and image noise that
        confuses embeddings. Plain text is much cleaner for AI.
        """
        plain_part = msg.get_body(preferencelist=("plain",))
        if plain_part:
            try:
                return plain_part.get_content()
            except Exception:
                pass

        html_part = msg.get_body(preferencelist=("html",))
        if html_part:
            try:
                return self._strip_html(html_part.get_content())
            except Exception:
                pass

        payload = msg.get_payload(decode=True)
        if payload:
            return payload.decode("utf-8", errors="replace")

        return ""

    def _clean_body(self, raw_body: str) -> str:
        """
        Clean the raw body:
          1. Strip quoted reply chains (Gmail / Outlook / > style)
          2. Collapse 3+ consecutive blank lines into 2
          3. Strip leading/trailing whitespace
        """
        text = raw_body
        for pattern in _COMPILED_QUOTES:
            text = pattern.sub("", text)
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()

    def _strip_html(self, html: str) -> str:
        """
        Remove HTML tags and decode common entities to get readable text.
        Intentionally simple — handles common cases without BeautifulSoup.
        """
        # Block tags → newlines so paragraphs survive
        html = re.sub(r"<(br|p|div|tr|li)[^>]*>", "\n", html, flags=re.IGNORECASE)
        # Remove all remaining tags
        html = re.sub(r"<[^>]+>", "", html)
        # Decode common HTML entities
        for entity, char in [("&amp;","&"),("&lt;","<"),("&gt;",">"),
                               ("&nbsp;"," "),("&quot;",'"'),("&#39;","'")]:
            html = html.replace(entity, char)
        return html