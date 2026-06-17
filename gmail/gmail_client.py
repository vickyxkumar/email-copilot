"""
FILE:    gmail/gmail_client.py
PURPOSE: Gmail API wrapper — fetch messages, list history, decode content.
WHY:     The raw Gmail API returns deeply nested dicts with base64-encoded
         bodies and complex MIME structures. This file handles all that
         complexity so every other file works with clean Python objects.
USED BY: gmail/gmail_webhook.py, gmail/gmail_normalizer.py
DEPENDS: gmail/gmail_auth.py
"""

from __future__ import annotations

import base64
import os
from dataclasses import dataclass, field
from typing import Iterator

from dotenv import load_dotenv
from googleapiclient.errors import HttpError

from gmail.gmail_auth import get_gmail_service

load_dotenv()

GMAIL_USER_ID = os.getenv("GMAIL_USER_ID", "me")


# ─────────────────────────────────────────────
#  DATA CLASSES
# ─────────────────────────────────────────────

@dataclass
class GmailMessage:
    """
    A cleaned-up Gmail message ready for the normalizer.

    Fields
    ------
    message_id  : Gmail's unique message ID  e.g. "18f3a2b1c4d5e6f7"
    thread_id   : Gmail's thread ID — our thread_id for ingestion
    subject     : decoded subject line
    sender      : sender email address  e.g. "alice@example.com"
    sender_name : sender display name   e.g. "Alice Smith"
    recipients  : list of To + Cc addresses
    date        : raw date string from headers
    body_plain  : plain text body (preferred)
    body_html   : HTML body (fallback if no plain text)
    snippet     : Gmail's 100-char preview of the message
    label_ids   : list of Gmail labels  e.g. ["INBOX", "UNREAD"]
    history_id  : the historyId when this message was received
    """
    message_id  : str
    thread_id   : str
    subject     : str
    sender      : str
    sender_name : str
    recipients  : list[str]
    date        : str
    body_plain  : str
    body_html   : str
    snippet     : str
    label_ids   : list[str]
    history_id  : str  = ""


@dataclass
class HistoryEvent:
    """
    One event from Gmail's history list.

    Fields
    ------
    history_id : the historyId of this event
    message_id : the message that was added
    thread_id  : the thread this message belongs to
    """
    history_id : str
    message_id : str
    thread_id  : str


# ─────────────────────────────────────────────
#  GMAIL CLIENT CLASS
# ─────────────────────────────────────────────

class GmailClient:
    """
    Wrapper around the Gmail API v1.

    USAGE
    -----
        client = GmailClient()

        # fetch one message
        msg = client.get_message("18f3a2b1c4d5e6f7")
        print(msg.subject, msg.body_plain)

        # get new messages since historyId 12345
        for event in client.get_new_messages(since_history_id="12345"):
            print(event.message_id, event.thread_id)
    """

    def __init__(self):
        # Service is lazy-loaded on first use
        self._service = None

    # ──────────────────────────────────────────
    #  PUBLIC API
    # ──────────────────────────────────────────

    def get_message(self, message_id: str) -> GmailMessage | None:
        """
        Fetch a single message by ID and return a clean GmailMessage.

        Parameters
        ----------
        message_id : str
            Gmail message ID from a history event or Pub/Sub notification.

        Returns
        -------
        GmailMessage or None if the message was not found / deleted.
        """
        try:
            raw = self._service_call().users().messages().get(
                userId  = GMAIL_USER_ID,
                id      = message_id,
                format  = "full",   # full = headers + body, not just metadata
            ).execute()

            return self._parse_message(raw)

        except HttpError as e:
            if e.resp.status == 404:
                # Message was deleted before we could fetch it — not an error
                print(f"[GmailClient] Message {message_id} not found (deleted?)")
                return None
            print(f"[GmailClient] Error fetching message {message_id}: {e}")
            return None

    def get_thread_messages(self, thread_id: str) -> list[GmailMessage]:
        """
        Fetch all messages in a thread, oldest first.

        Used for ingesting a full thread on first encounter —
        when a new reply arrives we need the full conversation
        context, not just the new reply.

        Parameters
        ----------
        thread_id : str
            Gmail thread ID.

        Returns
        -------
        list[GmailMessage] oldest first, empty list if thread not found.
        """
        try:
            raw = self._service_call().users().threads().get(
                userId = GMAIL_USER_ID,
                id     = thread_id,
                format = "full",
            ).execute()

            messages = raw.get("messages", [])
            parsed   = [self._parse_message(m) for m in messages]

            # Filter out None (deleted messages)
            return [m for m in parsed if m is not None]

        except HttpError as e:
            print(f"[GmailClient] Error fetching thread {thread_id}: {e}")
            return []

    def get_new_messages(
        self,
        since_history_id: str,
    ) -> Iterator[HistoryEvent]:
        """
        Yield HistoryEvents for every new message since since_history_id.

        This is the core of the incremental ingestion flow:
          1. Pub/Sub webhook fires with a new historyId
          2. We call this method with our last saved historyId
          3. It yields one HistoryEvent per new message
          4. We fetch and ingest each one

        WHY ITERATOR?
        A busy inbox could have 50+ new messages. Yielding one at a time
        means we start ingesting the first message while still fetching
        the rest — faster perceived response time.

        Parameters
        ----------
        since_history_id : str
            The last historyId your server processed.
            Stored in history_store.py between runs.

        Yields
        ------
        HistoryEvent  one per new message added to INBOX.
        """
        try:
            # Gmail history.list returns pages of history records
            # Each record has a historyId and a list of changes
            page_token = None

            while True:
                kwargs = {
                    "userId"          : GMAIL_USER_ID,
                    "startHistoryId"  : since_history_id,
                    "historyTypes"    : ["messageAdded"],
                    "labelId"         : "INBOX",
                }
                if page_token:
                    kwargs["pageToken"] = page_token

                response = self._service_call().users().history().list(
                    **kwargs
                ).execute()

                history_records = response.get("history", [])

                for record in history_records:
                    record_history_id = str(record.get("id", ""))
                    messages_added    = record.get("messagesAdded", [])

                    for msg_added in messages_added:
                        msg       = msg_added.get("message", {})
                        label_ids = msg.get("labelIds", [])

                        # Only yield INBOX messages — skip Sent, Drafts etc.
                        if "INBOX" not in label_ids:
                            continue

                        yield HistoryEvent(
                            history_id = record_history_id,
                            message_id = msg.get("id", ""),
                            thread_id  = msg.get("threadId", ""),
                        )

                # Handle pagination — Gmail returns max 100 records per page
                page_token = response.get("nextPageToken")
                if not page_token:
                    break

        except HttpError as e:
            if e.resp.status == 404:
                # historyId too old — Gmail only keeps ~30 days of history
                print(
                    f"[GmailClient] historyId {since_history_id} expired. "
                    "Gmail only keeps ~30 days of history. "
                    "Full re-sync needed."
                )
            else:
                print(f"[GmailClient] Error listing history: {e}")

    def get_profile(self) -> dict:
        """
        Return the authenticated user's Gmail profile.

        Returns dict with keys: emailAddress, messagesTotal,
        threadsTotal, historyId.
        """
        try:
            return self._service_call().users().getProfile(
                userId=GMAIL_USER_ID
            ).execute()
        except HttpError as e:
            print(f"[GmailClient] Error fetching profile: {e}")
            return {}

    # ──────────────────────────────────────────
    #  PRIVATE: MESSAGE PARSING
    # ──────────────────────────────────────────

    def _parse_message(self, raw: dict) -> GmailMessage | None:
        """
        Parse a raw Gmail API message dict into a GmailMessage.

        Gmail message structure
        -----------------------
        {
          "id": "18f3...",
          "threadId": "18f3...",
          "labelIds": ["INBOX", "UNREAD"],
          "snippet": "Hi Bob, the revenue figure...",
          "historyId": "12345",
          "payload": {
            "headers": [{"name": "Subject", "value": "Q3 Report"}, ...],
            "mimeType": "multipart/alternative",
            "parts": [
              {"mimeType": "text/plain", "body": {"data": "base64..."}},
              {"mimeType": "text/html",  "body": {"data": "base64..."}}
            ]
          }
        }
        """
        if not raw:
            return None

        payload    = raw.get("payload", {})
        headers    = self._extract_headers(payload.get("headers", []))
        sender_name, sender_email = self._parse_sender(
            headers.get("from", "")
        )

        body_plain, body_html = self._extract_body(payload)

        return GmailMessage(
            message_id  = raw.get("id", ""),
            thread_id   = raw.get("threadId", ""),
            subject     = headers.get("subject", "(no subject)"),
            sender      = sender_email,
            sender_name = sender_name,
            recipients  = self._parse_recipients(
                headers.get("to", ""),
                headers.get("cc", ""),
            ),
            date        = headers.get("date", ""),
            body_plain  = body_plain,
            body_html   = body_html,
            snippet     = raw.get("snippet", ""),
            label_ids   = raw.get("labelIds", []),
            history_id  = str(raw.get("historyId", "")),
        )

    def _extract_headers(self, headers: list[dict]) -> dict[str, str]:
        """
        Convert Gmail's header list into a flat dict.

        Gmail returns headers as:
          [{"name": "Subject", "value": "Q3 Report"}, ...]

        We convert to:
          {"subject": "Q3 Report", "from": "Alice <alice@x.com>", ...}

        Keys are lowercased for consistent access.
        """
        result = {}
        for header in headers:
            name  = header.get("name",  "").lower()
            value = header.get("value", "")
            result[name] = value
        return result

    def _parse_sender(self, from_header: str) -> tuple[str, str]:
        """
        Split "Alice Smith <alice@example.com>" into (name, email).

        Handles formats:
          "Alice Smith <alice@example.com>" → ("Alice Smith", "alice@example.com")
          "alice@example.com"               → ("",            "alice@example.com")
          "<alice@example.com>"             → ("",            "alice@example.com")
        """
        from_header = from_header.strip()

        if "<" in from_header and ">" in from_header:
            name  = from_header[:from_header.index("<")].strip().strip('"')
            email = from_header[
                from_header.index("<") + 1 : from_header.index(">")
            ].strip().lower()
            return name, email

        # No angle brackets — whole string is the email
        return "", from_header.lower().strip()

    def _parse_recipients(self, to: str, cc: str) -> list[str]:
        """
        Extract all recipient email addresses from To and Cc headers.

        Handles comma-separated lists:
          "Alice <alice@x.com>, Bob <bob@y.com>"
          → ["alice@x.com", "bob@y.com"]
        """
        recipients = []
        for header_value in [to, cc]:
            if not header_value:
                continue
            for part in header_value.split(","):
                part = part.strip()
                if not part:
                    continue
                _, email = self._parse_sender(part)
                if email:
                    recipients.append(email)
        return recipients

    def _extract_body(self, payload: dict) -> tuple[str, str]:
        """
        Extract plain text and HTML body from a Gmail payload.

        Gmail MIME structure can be:
          Simple:    payload.body.data  (single part)
          Multipart: payload.parts[]    (multiple parts, possibly nested)

        We always prefer plain text over HTML.
        Recursively searches nested parts for multipart/alternative messages.

        Returns
        -------
        (plain_text, html_text)  either can be empty string
        """
        plain = ""
        html  = ""

        mime_type = payload.get("mimeType", "")
        body      = payload.get("body", {})
        parts     = payload.get("parts", [])

        # Simple single-part message
        if mime_type == "text/plain" and body.get("data"):
            plain = self._decode_base64(body["data"])
            return plain, html

        if mime_type == "text/html" and body.get("data"):
            html = self._decode_base64(body["data"])
            return plain, html

        # Multipart — search through parts recursively
        for part in parts:
            part_mime = part.get("mimeType", "")
            part_body = part.get("body", {})
            part_data = part_body.get("data", "")

            if part_mime == "text/plain" and part_data:
                plain = self._decode_base64(part_data)

            elif part_mime == "text/html" and part_data:
                html = self._decode_base64(part_data)

            elif part_mime.startswith("multipart/"):
                # Nested multipart — recurse
                sub_plain, sub_html = self._extract_body(part)
                if sub_plain and not plain:
                    plain = sub_plain
                if sub_html and not html:
                    html = sub_html

        return plain, html

    def _decode_base64(self, data: str) -> str:
        """
        Decode a Gmail base64url-encoded string to plain text.

        WHY BASE64URL?
        Gmail uses base64url encoding (uses - and _ instead of + and /)
        for URL safety. Python's base64.urlsafe_b64decode handles this.

        The padding fix (+ "==") handles Gmail's unpadded base64
        which omits trailing = characters.
        """
        try:
            # Fix padding — Gmail omits trailing = characters
            padded  = data + "=="
            decoded = base64.urlsafe_b64decode(padded)
            return decoded.decode("utf-8", errors="replace")
        except Exception as e:
            print(f"[GmailClient] Base64 decode error: {e}")
            return ""

    # ──────────────────────────────────────────
    #  PRIVATE: SERVICE
    # ──────────────────────────────────────────

    def _service_call(self):
        """
        Lazy-load the Gmail service on first use.
        Avoids authenticating on import — only when a call is made.
        """
        if self._service is None:
            self._service = get_gmail_service()
        return self._service