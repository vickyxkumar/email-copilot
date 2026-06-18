"""
FILE:    gmail/history_store.py
PURPOSE: Persist the last processed Gmail historyId between server restarts.
WHY:     historyId is a cursor in Gmail's event log. If your server restarts
         and loses the last historyId, you either miss emails (bad) or
         re-process everything from scratch (wasteful). Persisting it to
         disk solves both problems.
ANALOGY: Think of historyId like a bookmark in a book. history_store.py
         saves your bookmark when you close the book (server stops) and
         finds it again when you open it (server starts).
USED BY: gmail/gmail_webhook.py
DEPENDS: nothing — pure Python stdlib (json, pathlib)
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


# ─────────────────────────────────────────────
#  CONFIGURATION
# ─────────────────────────────────────────────

# Where to save the history state file.
# Default: gmail_history.json in the project root.
# Override via GMAIL_HISTORY_FILE in .env if needed.
HISTORY_FILE = os.getenv("GMAIL_HISTORY_FILE", "gmail_history.json")


# ─────────────────────────────────────────────
#  HISTORY STORE CLASS
# ─────────────────────────────────────────────

class HistoryStore:
    """
    Saves and loads Gmail historyId and watch expiry to/from disk.

    WHAT IS STORED
    --------------
    {
        "history_id"        : "12345",
        "watch_expiration"  : "1234567890000",
        "last_updated"      : "2025-06-02T09:00:00+00:00",
        "gmail_address"     : "yourname@gmail.com"
    }

    history_id       : last historyId successfully processed
    watch_expiration : Unix ms timestamp when Gmail watch expires (7 days)
    last_updated     : ISO timestamp of last write (for debugging)
    gmail_address    : which Gmail account this belongs to (for logging)

    USAGE
    -----
        store = HistoryStore()

        # save after processing a webhook
        store.set_history_id("12345")

        # load on server startup
        last_id = store.get_history_id()

        # check if Gmail watch needs renewing
        if store.is_watch_expiring_soon():
            setup_gmail_watch(...)
    """

    def __init__(self, filepath: str = HISTORY_FILE):
        """
        Parameters
        ----------
        filepath : str
            Path to the JSON state file.
            Created automatically if it does not exist.
        """
        self._path = Path(filepath)
        self._state: dict = self._load()

    # ──────────────────────────────────────────
    #  HISTORY ID
    # ──────────────────────────────────────────

    def get_history_id(self) -> str | None:
        """
        Return the last processed historyId.

        Returns
        -------
        str   e.g. "12345"
              None if no historyId has been saved yet
              (first run — no emails processed yet)
        """
        return self._state.get("history_id")

    def set_history_id(self, history_id: str) -> None:
        """
        Save a new historyId after successfully processing a webhook.

        WHEN TO CALL THIS
        -----------------
        Call AFTER you have finished ingesting all new messages
        for a given webhook call — not before. If you save the new
        historyId before ingesting and the server crashes mid-ingest,
        those messages are lost forever. Save after success only.

        Parameters
        ----------
        history_id : str
            The new historyId from the Pub/Sub notification or
            the highest historyId seen in history.list() results.
        """
        # Only update if the new historyId is higher than the current one
        # historyIds are always increasing — never go backwards
        current = self._state.get("history_id")
        if current and int(history_id) <= int(current):
            return  # already at this point or ahead — skip

        self._state["history_id"]  = history_id
        self._state["last_updated"] = _now_iso()
        self._save()
        print(f"[HistoryStore] historyId updated: {current} → {history_id}")

    def has_history_id(self) -> bool:
        """True if a historyId has been saved (not first run)."""
        return bool(self._state.get("history_id"))

    # ──────────────────────────────────────────
    #  GMAIL WATCH EXPIRY
    # ──────────────────────────────────────────

    def set_watch_expiration(
        self,
        expiration_ms : str,
        gmail_address : str = "",
    ) -> None:
        """
        Save the Gmail watch expiration timestamp after calling watch().

        Parameters
        ----------
        expiration_ms : str
            Unix timestamp in milliseconds from Gmail watch() response.
            Gmail watches expire after exactly 7 days.
        gmail_address : str
            The Gmail address being watched (for logging/display).
        """
        self._state["watch_expiration"] = expiration_ms
        self._state["last_updated"]     = _now_iso()
        if gmail_address:
            self._state["gmail_address"] = gmail_address
        self._save()
        print(f"[HistoryStore] Watch expiration saved: {expiration_ms}")

    def get_watch_expiration(self) -> str | None:
        """
        Return the saved watch expiration timestamp (Unix ms string).
        None if no watch has been set up yet.
        """
        return self._state.get("watch_expiration")

    def is_watch_expiring_soon(self, within_hours: int = 24) -> bool:
        """
        Check if the Gmail watch will expire within the next N hours.

        WHY CHECK 24 HOURS EARLY?
        If the watch expires and you don't renew it, Gmail stops sending
        push notifications and you miss emails silently. Checking 24 hours
        early gives you a window to renew before expiry.

        Parameters
        ----------
        within_hours : int
            Warn if expiry is within this many hours. Default 24.

        Returns
        -------
        bool
            True if watch is expiring soon OR if no watch is active.
            False if watch is valid and not expiring soon.
        """
        expiration_ms = self._state.get("watch_expiration")

        if not expiration_ms:
            return True  # no watch set — treat as expired

        try:
            expiry_dt = datetime.fromtimestamp(
                int(expiration_ms) / 1000,
                tz=timezone.utc,
            )
            now       = datetime.now(tz=timezone.utc)
            hours_left = (expiry_dt - now).total_seconds() / 3600

            if hours_left <= within_hours:
                print(
                    f"[HistoryStore] Gmail watch expiring in "
                    f"{hours_left:.1f} hours — renewal needed."
                )
                return True

            return False

        except (ValueError, TypeError):
            return True  # malformed timestamp — treat as expired

    def watch_is_active(self) -> bool:
        """
        True if a Gmail watch is currently active (not expired).
        Used by the /health endpoint to report watch status.
        """
        expiration_ms = self._state.get("watch_expiration")
        if not expiration_ms:
            return False
        try:
            expiry_dt = datetime.fromtimestamp(
                int(expiration_ms) / 1000,
                tz=timezone.utc,
            )
            return datetime.now(tz=timezone.utc) < expiry_dt
        except (ValueError, TypeError):
            return False

    # ──────────────────────────────────────────
    #  DISPLAY / DEBUG
    # ──────────────────────────────────────────

    def get_status(self) -> dict:
        """
        Return a summary dict for the /health endpoint and logging.

        Returns
        -------
        dict with keys:
            history_id       : current historyId or None
            watch_active     : bool
            watch_expiration : ISO string or None
            gmail_address    : str or None
            last_updated     : ISO string or None
        """
        expiration_ms = self._state.get("watch_expiration")
        expiry_iso    = None

        if expiration_ms:
            try:
                expiry_iso = datetime.fromtimestamp(
                    int(expiration_ms) / 1000,
                    tz=timezone.utc,
                ).isoformat()
            except (ValueError, TypeError):
                pass

        return {
            "history_id"      : self._state.get("history_id"),
            "watch_active"    : self.watch_is_active(),
            "watch_expiration": expiry_iso,
            "gmail_address"   : self._state.get("gmail_address"),
            "last_updated"    : self._state.get("last_updated"),
        }

    def reset(self) -> None:
        """
        Clear all stored state. Use when doing a full re-sync.

        WARNING: After reset, the next webhook will have no historyId
        to start from. You must call setup_gmail_watch() again to get
        a fresh starting historyId.
        """
        self._state = {}
        self._save()
        print("[HistoryStore] State reset. setup_gmail_watch() required.")

    def __str__(self) -> str:
        status = self.get_status()
        return (
            f"HistoryStore("
            f"history_id={status['history_id']} "
            f"watch_active={status['watch_active']} "
            f"gmail={status['gmail_address']})"
        )

    # ──────────────────────────────────────────
    #  PRIVATE: FILE I/O
    # ──────────────────────────────────────────

    def _load(self) -> dict:
        """
        Load state from the JSON file.
        Returns empty dict if file does not exist yet (first run).
        """
        if not self._path.exists():
            return {}
        try:
            with open(self._path, "r", encoding="utf-8") as f:
                data = json.load(f)
                print(
                    f"[HistoryStore] Loaded state from {self._path} "
                    f"(historyId={data.get('history_id')})"
                )
                return data
        except (json.JSONDecodeError, OSError) as e:
            print(f"[HistoryStore] Could not load {self._path}: {e} — starting fresh.")
            return {}

    def _save(self) -> None:
        """
        Save current state to the JSON file atomically.

        WHY ATOMIC WRITE?
        Writing directly to the file risks corruption if the server
        crashes mid-write. We write to a temp file first, then rename
        it — rename is atomic on all major operating systems.
        """
        tmp_path = self._path.with_suffix(".tmp")
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(self._state, f, indent=2)
            # Atomic rename — replaces the old file in one operation
            tmp_path.replace(self._path)
        except OSError as e:
            print(f"[HistoryStore] Failed to save state: {e}")


# ─────────────────────────────────────────────
#  HELPERS
# ─────────────────────────────────────────────

def _now_iso() -> str:
    """Current UTC time as ISO string."""
    return datetime.now(tz=timezone.utc).isoformat()