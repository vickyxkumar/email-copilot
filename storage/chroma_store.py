"""
FILE:    storage/chroma_store.py
PURPOSE: ChromaDB implementation of the VectorStore abstract base class.
         This is the ONLY file in the whole project that imports chromadb.
WHY:     Everything outside this file uses the VectorStore interface.
         Swapping to Pinecone later means writing pinecone_store.py and
         changing one line in config.py — nothing else changes.
USED BY: ingestion/pipeline.py, retrieval/retriever.py (via config.py)
DEPENDS: chromadb, storage/vector_store.py
"""

import chromadb
from chromadb.config import Settings

from storage.vector_store import EmailChunk, SearchResult, VectorStore


class ChromaStore(VectorStore):
    """
    Stores and searches email chunks using ChromaDB.

    ChromaDB basics you need to know
    ---------------------------------
    - A "collection" in ChromaDB is like a table in a regular database.
      We use one collection called "email_chunks" to store everything.

    - Every item stored has three parts:
        id        → a unique string (our chunk_id)
        embedding → the vector (list of floats)
        document  → the original text
        metadata  → a dict of extra fields (thread_id, sender, date, etc.)

    - ChromaDB stores data to disk automatically when you use
      PersistentClient.  The data survives computer restarts.

    Similarity search
    -----------------
    ChromaDB measures distance between vectors — smaller distance means
    more similar.  It returns distances (0.0 = identical, 2.0 = opposite).
    We convert to a 0-1 score where 1.0 = perfect match so the rest of
    the code works with intuitive numbers.

    Score formula:  score = 1 - (distance / 2)
    """

    # Name of the ChromaDB collection we store all chunks in.
    # One collection is enough for v1 — thread_id in metadata separates threads.
    COLLECTION_NAME = "email_chunks"

    def __init__(self, persist_directory: str = "storage/chroma_data", collection_name: str | None = None):
        """
        Create or open a ChromaDB database at persist_directory.

        Parameters
        ----------
        persist_directory : str
            Folder path where ChromaDB saves its files.
            Created automatically if it does not exist.
            Default: "storage/chroma_data"  (inside your project folder)
        collection_name : str
            Every time collection name is passed.
            Email chunk is store per user in user's collection dedicated to all user

        What happens here
        -----------------
        1. PersistentClient opens (or creates) the database folder.
        2. get_or_create_collection gets the existing collection if it
           exists, or creates a new empty one if this is the first run.
        3. We store the collection in self._collection so every method
           can use it without reopening the database each time.
        """
        self._client = chromadb.PersistentClient(
            path=persist_directory,
            settings=Settings(anonymized_telemetry=False),  # Telemetry means sending anonymous usage statistics back to the Chroma team.
        )

        # cosine similarity is better than the default L2 distance for text
        # embeddings because it measures the angle between vectors, not the
        # raw distance — so two sentences about the same topic score high
        # even if one is longer than the other.
        name = collection_name or self.COLLECTION_NAME
        self._collection = self._client.get_or_create_collection(
            name=name,
            metadata={"hnsw:space": "cosine"},
        )

    # ------------------------------------------------------------------
    # WRITE METHODS
    # ------------------------------------------------------------------

    def add(self, chunk: EmailChunk) -> None:
        """
        Store a single EmailChunk in ChromaDB.

        If a chunk with the same chunk_id already exists it will be
        overwritten — this is safe for re-ingestion.

        Parameters
        ----------
        chunk : EmailChunk
            Must have a non-empty chunk_id and a valid embedding.
        """
        # ChromaDB's add() raises an error on duplicate ids.
        # upsert() adds if new, updates if exists — safer for re-ingestion.
        self._collection.upsert(
            ids=[chunk.chunk_id],
            embeddings=[chunk.embedding],
            documents=[chunk.text],
            metadatas=[self._build_metadata(chunk)],
        )

    def add_batch(self, chunks: list[EmailChunk]) -> None:
        """
        Store multiple EmailChunks in one database call.
        Much faster than calling add() in a loop for large threads.

        Parameters
        ----------
        chunks : list[EmailChunk]
            Can be empty — method does nothing if the list is empty.
        """
        if not chunks:
            return  # nothing to do

        self._collection.upsert(
            ids=[c.chunk_id for c in chunks],
            embeddings=[c.embedding for c in chunks],
            documents=[c.text for c in chunks],
            metadatas=[self._build_metadata(c) for c in chunks],
        )

    # ------------------------------------------------------------------
    # READ METHODS
    # ------------------------------------------------------------------

    def search(
        self,
        query_embedding: list[float],
        top_k: int = 5,
        thread_id: str | None = None,
    ) -> list[SearchResult]:
        """
        Find the top_k chunks most similar to the query embedding.

        Parameters
        ----------
        query_embedding : list[float]
            Vector produced by embedder.py for the user's question.
        top_k : int
            Number of results to return.  Capped at the total stored
            count so ChromaDB never errors on a small collection.
        thread_id : str | None
            Narrow the search to one thread.  Pass None to search all.

        Returns
        -------
        list[SearchResult]
            Sorted best-first (highest score first).
        """
        # Cap top_k at the number of stored chunks to avoid ChromaDB error
        total = self._collection.count()
        if total == 0:
            return []  # nothing stored yet
        k = min(top_k, total)

        # Build the optional where filter for thread scoping
        where = {"thread_id": thread_id} if thread_id else None

        raw = self._collection.query(
            query_embeddings=[query_embedding],
            n_results=k,
            where=where,
            include=["documents", "metadatas", "distances"],
        )

        # raw is a dict of parallel lists — index 0 because we sent one query
        ids        = raw["ids"][0]
        documents  = raw["documents"][0]
        metadatas  = raw["metadatas"][0]
        distances  = raw["distances"][0]

        results = []
        for chunk_id, text, meta, distance in zip(ids, documents, metadatas, distances):
            chunk = self._build_chunk(chunk_id, text, meta)
            # Convert cosine distance to similarity score (1.0 = perfect match)
            score = 1.0 - (distance / 2.0)
            results.append(SearchResult(chunk=chunk, score=score))

        # Already sorted best-first by ChromaDB, but be explicit
        results.sort(key=lambda r: r.score, reverse=True)
        return results

    def get_thread_chunks(self, thread_id: str) -> list[EmailChunk]:
        """
        Return all chunks for a thread sorted by chunk_index.
        Used when you need the full thread text, not just search results.

        Parameters
        ----------
        thread_id : str
            The thread to fetch.

        Returns
        -------
        list[EmailChunk]
            Ordered by chunk_index (the order they appeared in the email).
            Empty list if thread not found.
        """
        raw = self._collection.get(
            where={"thread_id": thread_id},
            include=["documents", "metadatas"],
        )

        if not raw["ids"]:
            return []

        chunks = [
            self._build_chunk(chunk_id, text, meta)
            for chunk_id, text, meta in zip(
                raw["ids"], raw["documents"], raw["metadatas"]
            )
        ]

        # Sort by chunk_index so the thread reads in the right order
        chunks.sort(key=lambda c: (c.metadata.get("email_position", 0),c.metadata.get("chunk_index", 0)))
        return chunks

    # ------------------------------------------------------------------
    # DELETE METHODS
    # ------------------------------------------------------------------

    def delete_thread(self, thread_id: str) -> None:
        """
        Delete every chunk that belongs to thread_id.
        Safe to call even if the thread does not exist.

        Parameters
        ----------
        thread_id : str
            All matching chunks are removed permanently.
        """
        self._collection.delete(where={"thread_id": thread_id})

    # ------------------------------------------------------------------
    # UTILITY METHODS
    # ------------------------------------------------------------------

    def count(self) -> int:
        """Return total number of chunks currently stored."""
        return self._collection.count()

    # ------------------------------------------------------------------
    # PRIVATE HELPERS  (prefix _ means "internal, don't call from outside")
    # ------------------------------------------------------------------

    def _build_metadata(self, chunk: EmailChunk) -> dict:
        """
        Flatten an EmailChunk into a ChromaDB-compatible metadata dict.

        WHY THIS METHOD EXISTS
        ----------------------
        ChromaDB metadata values must be str, int, float, or bool.
        No nested dicts, no lists, no None values.
        This method ensures the metadata is always safe to store.

        We always include thread_id and chunk_id at the top level so
        the where filter in search() and get_thread_chunks() always works.
        """
        safe_meta = {}

        for key, value in chunk.metadata.items():
            if isinstance(value, (str, int, float, bool)):
                safe_meta[key] = value
            else:
                # Convert anything else to string so it is not lost
                safe_meta[key] = str(value)

        # Always store these two at top level — retrieval depends on them
        safe_meta["thread_id"] = chunk.thread_id
        safe_meta["chunk_id"]  = chunk.chunk_id

        return safe_meta

    def _build_chunk(self, chunk_id: str, text: str, meta: dict) -> EmailChunk:
        """
        Reconstruct an EmailChunk from raw ChromaDB output.

        ChromaDB does not return embeddings in get()/query() results by
        default (it would be a lot of data).  We set embedding to an empty
        list here — that is fine because retrieval only needs the text and
        metadata, not the vector again.
        """
        thread_id = meta.get("thread_id", "")
        return EmailChunk(
            chunk_id=chunk_id,
            thread_id=thread_id,
            text=text,
            embedding=[],   # not returned by ChromaDB — not needed after storage
            metadata=meta,
        )