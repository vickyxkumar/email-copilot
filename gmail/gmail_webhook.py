"""
FILE:    gmail/gmail_webhook.py
PURPOSE: FastAPI router that receives Gmail push notifications via
         Google Cloud Pub/Sub and triggers the ingestion pipeline.
WHY:     This is the entry point for all real-time email processing.
         When a new email arrives in Gmail, Google pushes a notification
         here. This file decodes it, fetches the new messages, normalizes
         them and feeds them into the ingestion pipeline.
FLOW:
         Gmail → Pub/Sub → POST /gmail/webhook (this file)
                                    ↓
                           decode Pub/Sub message
                                    ↓
                           get new historyId
                                    ↓
                           gmail_client.get_new_messages()
                                    ↓
                           gmail_normalizer.normalize_thread()
                                    ↓
                           pipeline.ingest_thread()
                                    ↓
                           history_store.set_history_id()
                                    ↓
                           return HTTP 200 (must be fast)
USED BY: api/main.py (mounted as a router)
DEPENDS: gmail/gmail_auth.py, gmail/gmail_client.py,
         gmail/gmail_normalizer.py, gmail/history_store.py
         ingestion/pipeline.py, storage/chroma_store.py
"""

from __future__ import annotations

import base64
import json
import os
from datetime import datetime, timezone

from dotenv import load_dotenv
from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from fastapi.responses import JSONResponse

from gmail.gmail_auth       import setup_gmail_watch, get_authenticated_email
from gmail.gmail_client     import GmailClient
from gmail.gmail_normalizer import GmailNormalizer
from gmail.history_store    import HistoryStore
from ingestion.pipeline     import IngestionPipeline
from storage.chroma_store   import ChromaStore

load_dotenv()


# ─────────────────────────────────────────────
#  CONFIGURATION
# ─────────────────────────────────────────────

WEBHOOK_VERIFY_TOKEN = os.getenv("WEBHOOK_VERIFY_TOKEN", "")
PUBSUB_PROJECT_ID    = os.getenv("PUBSUB_PROJECT_ID",    "")
PUBSUB_TOPIC_NAME    = os.getenv("PUBSUB_TOPIC_NAME",    "")


# ─────────────────────────────────────────────
#  SHARED INSTANCES
# ─────────────────────────────────────────────

# Created once at module load — shared across all webhook calls
_store      = ChromaStore()
_pipeline   = IngestionPipeline(_store)
_client     = GmailClient()
_normalizer = GmailNormalizer(_client)
_history    = HistoryStore()


# ─────────────────────────────────────────────
#  ROUTER
# ─────────────────────────────────────────────

router = APIRouter(prefix="/gmail", tags=["gmail"])


# ─────────────────────────────────────────────
#  WEBHOOK ENDPOINT
# ─────────────────────────────────────────────

@router.post("/webhook")
async def gmail_webhook(
    request         : Request,
    background_tasks: BackgroundTasks,
):
    """
    Receive a Gmail push notification from Google Cloud Pub/Sub.

    CRITICAL RULES
    --------------
    1. Must return HTTP 200 within 10 seconds or Pub/Sub will retry.
    2. Pub/Sub retries on any non-2xx response — always return 200
       even when you can't process the message (log the error instead).
    3. Pub/Sub delivers at-least-once — the same notification may
       arrive twice. Our ingestion pipeline is idempotent so this
       is safe (upsert() never creates duplicates).

    HOW PUB/SUB PAYLOAD LOOKS
    -------------------------
    {
      "message": {
        "data": "<base64-encoded JSON>",
        "messageId": "...",
        "publishTime": "..."
      },
      "subscription": "projects/.../subscriptions/gmail-push-sub"
    }

    The base64-decoded data contains:
    {
      "emailAddress": "yourname@gmail.com",
      "historyId": "12345"
    }
    """
    try:
        body = await request.json()
    except Exception:
        # Malformed JSON — return 200 anyway so Pub/Sub doesn't retry
        print("[Webhook] Received non-JSON body — ignoring.")
        return JSONResponse({"status": "ignored"}, status_code=200)

    # ── Step 1: verify the request token ──────────────────────────
    # Check the token in the query param that we set when creating
    # the Pub/Sub subscription endpoint URL
    token = request.query_params.get("token", "")
    if WEBHOOK_VERIFY_TOKEN and token != WEBHOOK_VERIFY_TOKEN:
        print(f"[Webhook] Invalid token received: {token!r}")
        # Return 200 not 401 — we don't want Pub/Sub to retry
        return JSONResponse({"status": "invalid_token"}, status_code=200)

    # ── Step 2: decode the Pub/Sub message ─────────────────────────
    notification = _decode_pubsub_message(body)
    if not notification:
        print("[Webhook] Could not decode Pub/Sub message — ignoring.")
        return JSONResponse({"status": "decode_failed"}, status_code=200)

    email_address = notification.get("emailAddress", "")
    new_history_id = str(notification.get("historyId", ""))

    print(f"[Webhook] Notification for {email_address} "
          f"historyId={new_history_id}")

    # ── Step 3: check if we have a starting historyId ─────────────
    last_history_id = _history.get_history_id()

    if not last_history_id:
        # First notification ever — save this historyId and wait
        # for the next one. We have no "from" point to list history.
        print(f"[Webhook] First notification — saving historyId "
              f"{new_history_id} as starting point.")
        _history.set_history_id(new_history_id)
        return JSONResponse({"status": "initialized"}, status_code=200)

    # ── Step 4: process in background so we return 200 quickly ────
    # Pub/Sub requires a response within 10 seconds.
    # Ingestion (embed + store) can take longer for large threads.
    # BackgroundTasks lets us return 200 immediately and process after.
    background_tasks.add_task(
        _process_new_messages,
        last_history_id = last_history_id,
        new_history_id  = new_history_id,
    )

    return JSONResponse(
        {"status": "accepted", "historyId": new_history_id},
        status_code=200,
    )


# ─────────────────────────────────────────────
#  WATCH MANAGEMENT ENDPOINTS
# ─────────────────────────────────────────────

@router.post("/watch/start")
async def start_watch():
    """
    Start (or renew) the Gmail push notification watch.

    Call this:
      - Once when your server first starts
      - Every 7 days before the watch expires
      - After the /watch/stop endpoint

    Returns the historyId to use as the starting point for
    processing new messages.
    """
    if not PUBSUB_PROJECT_ID or not PUBSUB_TOPIC_NAME:
        raise HTTPException(
            status_code=500,
            detail="PUBSUB_PROJECT_ID and PUBSUB_TOPIC_NAME must be set in .env"
        )

    try:
        response = setup_gmail_watch(PUBSUB_PROJECT_ID, PUBSUB_TOPIC_NAME)

        history_id = str(response.get("historyId", ""))
        expiration = str(response.get("expiration", ""))

        # Save historyId as our starting point
        if history_id:
            _history.set_history_id(history_id)

        # Save watch expiration for renewal tracking
        if expiration:
            email = get_authenticated_email()
            _history.set_watch_expiration(expiration, gmail_address=email)

        return {
            "status"     : "watch_started",
            "history_id" : history_id,
            "expiration" : _expiry_iso(expiration),
            "gmail"      : get_authenticated_email(),
        }

    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to start Gmail watch: {str(e)}"
        )


@router.post("/watch/stop")
async def stop_watch():
    """
    Stop the Gmail push notification watch.
    Call when shutting down the server cleanly.
    """
    from gmail.gmail_auth import stop_gmail_watch
    try:
        stop_gmail_watch()
        return {"status": "watch_stopped"}
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to stop Gmail watch: {str(e)}"
        )


@router.get("/status")
async def gmail_status():
    """
    Return the current Gmail integration status.
    Shows historyId, watch expiry, and chunk count.
    """
    status = _history.get_status()
    return {
        "gmail_status"   : status,
        "chunks_in_store": _store.count(),
        "watch_expiring" : _history.is_watch_expiring_soon(),
    }


# ─────────────────────────────────────────────
#  BACKGROUND PROCESSING
# ─────────────────────────────────────────────

async def _process_new_messages(
    last_history_id: str,
    new_history_id : str,
) -> None:
    """
    Fetch and ingest all new messages since last_history_id.
    Runs in the background after the webhook returns 200.

    Steps
    -----
    1. Get all new message events from Gmail history
    2. Deduplicate by thread_id — one ingest per thread, not per message
    3. For each thread: normalize → ingest
    4. Save the new historyId
    """
    print(f"[Webhook] Processing history "
          f"{last_history_id} → {new_history_id}")

    # Step 1 — get new message events
    events = list(_client.get_new_messages(
        since_history_id=last_history_id,
    ))


    if not events:
        print("[Webhook] No new messages found in history range.")
        _history.set_history_id(new_history_id)
        return

    print(f"[Webhook] Found {len(events)} new message event(s).")

    # Step 2 — deduplicate by thread_id
    # Multiple messages in the same thread should trigger ONE
    # ingest call, not one per message. The normalizer fetches
    # the full thread anyway, so multiple calls would be redundant.
    seen_threads: set[str] = set()
    unique_events = []
    for event in events:
        if event.thread_id not in seen_threads:
            seen_threads.add(event.thread_id)
            unique_events.append(event)

    print(f"[Webhook] {len(unique_events)} unique thread(s) to process.")

    # Step 3 — normalize and ingest each thread
    ingested   = 0
    skipped    = 0
    errors     = 0

    for event in unique_events:
        try:
            # Fetch and normalize the full thread
            normalized = _normalizer.normalize_thread(event.thread_id)

            if not normalized:
                print(f"[Webhook] Could not normalize thread "
                      f"{event.thread_id} — skipping.")
                skipped += 1
                continue

            # Ingest into ChromaDB
            result = _pipeline.ingest_thread(
                raw       = normalized.raw_text,
                thread_id = normalized.thread_id,
            )

            print(
                f"[Webhook] Ingested thread {event.thread_id}: "
                f"{result.emails_processed} emails, "
                f"{result.chunks_created} chunks created, "
                f"{result.chunks_skipped} skipped "
                f"({'incremental' if result.was_incremental else 'full'})"
            )
            ingested += 1

        except Exception as e:
            print(f"[Webhook] Error processing thread "
                  f"{event.thread_id}: {e}")
            errors += 1

    # Step 4 — save new historyId AFTER successful processing
    # We save after (not before) so a crash mid-ingest doesn't
    # skip those messages permanently
    _history.set_history_id(new_history_id)

    print(
        f"[Webhook] Done. "
        f"ingested={ingested} skipped={skipped} errors={errors} "
        f"new_historyId={new_history_id}"
    )


# ─────────────────────────────────────────────
#  HELPERS
# ─────────────────────────────────────────────

def _decode_pubsub_message(body: dict) -> dict | None:
    """
    Decode the base64-encoded Pub/Sub message data.

    Pub/Sub wraps the Gmail notification in a base64-encoded JSON string:
    {
      "message": {
        "data": "<base64 of {emailAddress, historyId}>",
        ...
      }
    }

    Returns the decoded inner dict or None if decoding fails.
    """
    try:
        message = body.get("message", {})
        data    = message.get("data", "")

        if not data:
            return None

        # base64url decode (add padding just in case)
        decoded_bytes = base64.urlsafe_b64decode(data + "==")
        decoded_str   = decoded_bytes.decode("utf-8")
        return json.loads(decoded_str)

    except Exception as e:
        print(f"[Webhook] Failed to decode Pub/Sub message: {e}")
        return None


def _expiry_iso(expiration_ms: str) -> str:
    """Convert Unix ms timestamp to ISO string for display."""
    try:
        return datetime.fromtimestamp(
            int(expiration_ms) / 1000,
            tz=timezone.utc,
        ).isoformat()
    except (ValueError, TypeError):
        return ""