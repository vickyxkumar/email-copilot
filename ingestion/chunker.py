"""
FILE:    ingestion/chunker.py
PURPOSE: Split a ParsedThread into EmailChunk objects ready for embedding.
WHY:     Embedding a whole email as one vector loses detail — if an email
         covers 5 topics, one vector can't represent all of them accurately.
         Splitting into smaller pieces means each chunk has one clear topic,
         and similarity search finds exactly the right piece.
STRATEGY:
         Paragraph-first with sentence-window fallback.
         - Split on blank lines first (paragraphs preserve the writer's
           intended groupings — one idea per paragraph).
         - If a paragraph is still too long (> max_chars), apply a sliding
           sentence window with 1-sentence overlap so no idea is cut mid-thought.
         - Filter out very short chunks (greetings, sign-offs) that add noise.
USED BY: ingestion/pipeline.py
DEPENDS: ingestion/parser.py (ParsedThread, ParsedEmail)
         storage/vector_store.py (EmailChunk)
"""

import re
from dataclasses import dataclass

from ingestion.parser import ParsedEmail, ParsedThread
from storage.vector_store import EmailChunk


# ─────────────────────────────────────────────
#  CONFIGURATION
# ─────────────────────────────────────────────

@dataclass
class ChunkerConfig:
    """
    Tunable parameters for the chunker.

    WHY A CONFIG CLASS?
    These numbers affect retrieval quality. As you test with real emails
    you may need to adjust them. Keeping them in one place means you
    change a number here and it flows through the whole pipeline —
    you don't hunt for magic numbers buried in functions.

    Fields
    ------
    max_chars : int
        Maximum character length for one chunk.
        Paragraphs under this limit are kept whole.
        Paragraphs over this limit are split into sentences.
        Rule of thumb: sentence-transformers works best on 100-400 chars.
        Default 400 — long enough to hold a complete thought,
        short enough for precise retrieval.

    min_chars : int
        Minimum character length for a chunk to be kept.
        Filters out greetings ("Hi Bob,"), sign-offs ("Thanks,\nAlice"),
        and other short noise that confuses embeddings.
        Default 40.

    sentence_overlap : int
        When splitting a long paragraph into sentence windows,
        how many sentences to repeat at the start of the next chunk.
        Overlap = 1 means the last sentence of chunk N is also the
        first sentence of chunk N+1, giving context continuity.
        Default 1.

    include_metadata_prefix : bool
        If True, prepend "From: <name> | Subject: <subject> | " to each
        chunk before embedding. This biases the vector toward the email's
        identity, improving search when the user asks about a specific
        sender or topic.
        Default True.
    """
    max_chars             : int  = 400
    min_chars             : int  = 40
    sentence_overlap      : int  = 1
    include_metadata_prefix: bool = True


# ─────────────────────────────────────────────
#  CHUNKER CLASS
# ─────────────────────────────────────────────

class EmailChunker:
    """
    Converts a ParsedThread into a flat list of EmailChunk objects.

    Each chunk:
    - Contains one coherent piece of content (a paragraph or sentence group)
    - Has a globally unique chunk_id (thread_id + email index + chunk index)
    - Carries metadata: sender, date, subject, position — so retrieval
      results can be displayed with context, not just raw text

    USAGE
    -----
        config  = ChunkerConfig()  # or ChunkerConfig(max_chars=300)
        chunker = EmailChunker(config)
        chunks  = chunker.chunk_thread(parsed_thread)
        # chunks is List[EmailChunk], ready for embedder.py
    """

    def __init__(self, config: ChunkerConfig | None = None):
        """
        Parameters
        ----------
        config : ChunkerConfig | None
            Pass a custom config to tune chunk sizes.
            Uses defaults if None.
        """
        self.config = config or ChunkerConfig()

    # ──────────────────────────────────────────
    #  PUBLIC API
    # ──────────────────────────────────────────

    def chunk_thread(self, thread: ParsedThread) -> list[EmailChunk]:
        """
        Chunk every email in a thread and return a flat list of EmailChunks.

        The chunks are returned in thread order (email 0 first, then email 1,
        etc.) with chunk_index incrementing within each email.
        Embedding is NOT done here — embedder.py handles that.

        Parameters
        ----------
        thread : ParsedThread
            A fully parsed thread from parser.py.

        Returns
        -------
        list[EmailChunk]
            All chunks across all emails, ordered oldest-email-first.
            Embeddings are set to [] — filled in by embedder.py.
        """
        all_chunks = []

        for email in thread.emails:
            email_chunks = self._chunk_email(email, thread)
            all_chunks.extend(email_chunks)

        return all_chunks

    def chunk_single_email(
        self, email: ParsedEmail, thread: ParsedThread
    ) -> list[EmailChunk]:
        """
        Chunk one email only — used for incremental ingestion when a
        single new reply arrives and you don't want to re-chunk the
        whole thread.

        Parameters
        ----------
        email  : ParsedEmail  — the new email to chunk
        thread : ParsedThread — the thread it belongs to (for metadata)
        """
        return self._chunk_email(email, thread)

    # ──────────────────────────────────────────
    #  PRIVATE: EMAIL → CHUNKS
    # ──────────────────────────────────────────

    def _chunk_email(
        self, email: ParsedEmail, thread: ParsedThread
    ) -> list[EmailChunk]:
        """
        Split one ParsedEmail into EmailChunk objects.

        Steps
        -----
        1. Split body into raw text segments (paragraphs / sentence windows)
        2. Filter out segments that are too short
        3. Optionally prepend metadata prefix for better embedding
        4. Wrap each segment in an EmailChunk with metadata
        """
        # Step 1 — split body into text segments
        segments = self._split_into_segments(email.body)

        # Step 2 — filter noise
        segments = [s for s in segments if len(s.strip()) >= self.config.min_chars]

        if not segments:
            # Edge case: email body was entirely noise after cleaning.
            # Store one chunk with whatever text is left so we don't lose
            # the email completely — at least the metadata will be searchable.
            fallback = email.body.strip()
            if fallback:
                segments = [fallback]
            else:
                return []

        # Step 3 & 4 — build EmailChunk for each segment
        chunks = []
        for chunk_index, segment in enumerate(segments):
            chunk_id = self._make_chunk_id(
                thread.thread_id, email.position, chunk_index
            )

            # The text that gets embedded — optionally prefixed with metadata
            embed_text = self._build_embed_text(email, segment)

            chunk = EmailChunk(
                chunk_id  = chunk_id,
                thread_id = thread.thread_id,
                text      = embed_text,
                embedding = [],  # filled by embedder.py
                metadata  = self._build_metadata(
                    email, thread, chunk_index, len(segments), segment
                ),
            )
            chunks.append(chunk)

        return chunks

    # ──────────────────────────────────────────
    #  PRIVATE: SPLITTING LOGIC
    # ──────────────────────────────────────────

    def _split_into_segments(self, text: str) -> list[str]:
        """
        Hybrid split: paragraph-first, sentence-window fallback.

        WHY PARAGRAPHS FIRST?
        Email writers naturally group one idea per paragraph.
        Splitting on blank lines respects the writer's own structure.
        This is almost always better than blindly cutting every N chars.

        WHY SENTENCE WINDOW FALLBACK?
        Some emails have one giant paragraph with no line breaks.
        The sentence window ensures we never exceed max_chars while
        keeping complete sentences together (no mid-sentence cuts).
        """
        # Normalise: replace single newlines inside paragraphs with space
        # so they don't create false paragraph boundaries
        normalised = re.sub(r"(?<!\n)\n(?!\n)", " ", text.strip())

        # Split on double newline = paragraph boundary
        paragraphs = re.split(r"\n\n+", normalised)
        paragraphs = [p.strip() for p in paragraphs if p.strip()]

        segments = []
        for para in paragraphs:
            if len(para) <= self.config.max_chars:
                # Short enough — keep the whole paragraph as one chunk
                segments.append(para)
            else:
                # Too long — apply sentence sliding window
                sub_segments = self._sentence_window(para)
                segments.extend(sub_segments)

        return segments

    def _sentence_window(self, text: str) -> list[str]:
        """
        Split a long paragraph into overlapping sentence windows.

        HOW OVERLAP WORKS
        -----------------
        Without overlap:
            chunk 0: "Alice confirmed the deadline is Friday. Bob will send the report."
            chunk 1: "Carol needs the report before she can start QA."
            → "Carol needs the report" has no context about what report.

        With overlap=1:
            chunk 0: "Alice confirmed the deadline is Friday. Bob will send the report."
            chunk 1: "Bob will send the report. Carol needs the report before she can start QA."
            → Chunk 1 now carries the context from the previous sentence.

        Parameters
        ----------
        text : str
            A single paragraph that exceeds max_chars.

        Returns
        -------
        list[str]
            Sentence groups, each under max_chars, with 1-sentence overlap.
        """
        # Split into sentences on .  !  ? followed by whitespace
        sentences = re.split(r"(?<=[.!?])\s+", text)
        sentences = [s.strip() for s in sentences if s.strip()]

        if not sentences:
            return [text]

        segments = []
        i = 0
        while i < len(sentences):
            current_sentences = []
            total_chars = 0
            j = i

            while j < len(sentences):
                sentence = sentences[j]
                # If adding this sentence would exceed max_chars AND we already
                # have at least one sentence, stop here
                if total_chars + len(sentence) > self.config.max_chars and current_sentences:
                    break
                current_sentences.append(sentence)
                total_chars += len(sentence)
                j += 1

            segment = " ".join(current_sentences)
            segments.append(segment)

            # Move i forward, stepping back by overlap so the last
            # `sentence_overlap` sentences appear again in the next chunk
            i = max(i + 1, j - self.config.sentence_overlap)

        return segments

    # ──────────────────────────────────────────
    #  PRIVATE: METADATA & IDs
    # ──────────────────────────────────────────

    def _make_chunk_id(
        self, thread_id: str, email_position: int, chunk_index: int
    ) -> str:
        """
        Build a unique, human-readable chunk_id.

        Format: {thread_id}_e{email_position:03d}_c{chunk_index:03d}

        Example: "thread_abc_e002_c004"
         → email at position 2, chunk 4 within that email.

        WHY ZERO-PADDED?
        Sorting "e002" before "e010" works correctly with string sort.
        Without padding "e10" sorts before "e9" (lexicographic order).
        """
        return f"{thread_id}_e{email_position:03d}_c{chunk_index:03d}"

    def _build_embed_text(self, email: ParsedEmail, segment: str) -> str:
        """
        Optionally prepend metadata to the segment before embedding.

        WHY THIS MATTERS
        ----------------
        Without prefix:
            chunk text = "Please confirm by Friday."
            → The vector has no idea who said this or what it's about.

        With prefix:
            chunk text = "From: Alice Smith | Subject: Q3 Report | Please confirm by Friday."
            → The vector captures that Alice said something about the Q3 report.

        This dramatically improves retrieval for queries like:
            "What did Alice say about the report?"

        The prefix is included in the TEXT stored in ChromaDB (what gets
        searched), but the raw_text in metadata still holds just the segment
        for clean display to the user.
        """
        if not self.config.include_metadata_prefix:
            return segment

        parts = []
        if email.sender_name:
            parts.append(f"From: {email.sender_name}")
        elif email.sender:
            parts.append(f"From: {email.sender}")

        if email.subject:
            parts.append(f"Subject: {email.subject}")

        if parts:
            return " | ".join(parts) + " | " + segment
        return segment

    def _build_metadata(
        self,
        email: ParsedEmail,
        thread: ParsedThread,
        chunk_index: int,
        total_chunks_in_email: int,
        raw_segment: str,
    ) -> dict:
        """
        Build the metadata dict stored alongside each chunk in ChromaDB.

        WHAT GOES IN METADATA?
        ----------------------
        Anything you might want to:
        - Filter by (thread_id — already in VectorStore, sender, date range)
        - Display alongside a search result (sender name, subject, date)
        - Use for ordering (email_position, chunk_index)

        ChromaDB metadata values must be str, int, float, or bool.
        Dates are stored as ISO strings. None values are stored as "".

        raw_text stores the segment WITHOUT the metadata prefix,
        so the UI can display clean text to the user.
        """
        return {
            # identity
            "thread_id"      : email.thread_id,
            "message_id"     : email.message_id,

            # ordering
            "email_position" : email.position,
            "chunk_index"    : chunk_index,
            "total_chunks"   : total_chunks_in_email,

            # sender info
            "sender"         : email.sender,
            "sender_name"    : email.sender_name or "",

            # email header info
            "subject"        : email.subject or "",
            "date_iso"       : email.date.isoformat() if email.date else "",

            # thread context
            "thread_subject"       : thread.subject or "",
            "thread_email_count"   : thread.email_count,

            # clean display text (no metadata prefix)
            "raw_text"       : raw_segment,
        }