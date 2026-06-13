"""
FILE:    ingestion/embedder.py
PURPOSE: Convert EmailChunk text into embedding vectors (lists of floats).
         Fills in the chunk.embedding field that chunker.py left empty.
WHY:     Embeddings are the numerical representation of meaning.
         Two chunks about the same topic will have similar vectors even
         if they use completely different words. This is what makes
         semantic search possible — "find emails about the deadline"
         matches "please submit by Friday" without the word "deadline"
         appearing anywhere.
MODEL:   all-MiniLM-L6-v2 (default)
         - 384-dimensional vectors
         - 80MB download, stored locally after first use
         - Runs on CPU, no GPU needed
         - Best speed/quality balance for short-to-medium text like emails
USED BY: ingestion/pipeline.py
DEPENDS: sentence-transformers  (pip install sentence-transformers)
         storage/vector_store.py (EmailChunk)
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from storage.vector_store import EmailChunk


# ─────────────────────────────────────────────
#  MODEL REGISTRY
# ─────────────────────────────────────────────

# Supported models with their properties.
# Add new models here — the rest of the code uses MODEL_REGISTRY automatically.
#
# dims        : size of the output vector
# max_tokens  : maximum tokens the model handles (longer text is truncated)
# description : plain-English note for the decision log
MODEL_REGISTRY: dict[str, dict] = {
    "all-MiniLM-L6-v2": {
        "dims"       : 384,
        "max_tokens" : 256,
        "description": "Default. Best speed/quality balance for email text. 80MB.",
    },
    "all-MiniLM-L12-v2": {
        "dims"       : 384,
        "max_tokens" : 256,
        "description": "Slightly higher quality than L6, 50% slower. 120MB.",
    },
    "all-mpnet-base-v2": {
        "dims"       : 768,
        "max_tokens" : 384,
        "description": "Highest quality, 5x slower, 5x larger vectors. 420MB.",
    },
}

DEFAULT_MODEL = "all-MiniLM-L6-v2"


# ─────────────────────────────────────────────
#  CONFIGURATION
# ─────────────────────────────────────────────

@dataclass
class EmbedderConfig:
    """
    Tunable parameters for the embedder.

    Fields
    ------
    model_name : str
        Which sentence-transformers model to use.
        See MODEL_REGISTRY above for options.
        Default: "all-MiniLM-L6-v2"

    batch_size : int
        How many chunks to embed in one model call.
        Larger = faster overall but uses more RAM.
        32 is safe for most laptops.
        Reduce to 8-16 if you get memory errors.

    normalize : bool
        If True, vectors are scaled to length 1.0 (unit vectors).
        Required for cosine similarity to work correctly —
        always keep True unless you know what you're doing.

    show_progress : bool
        Show a tqdm progress bar during encoding.
        Useful for large batches, noise for single emails.
        Default False.
    """
    model_name    : str  = DEFAULT_MODEL
    batch_size    : int  = 32
    normalize     : bool = True
    show_progress : bool = False


# ─────────────────────────────────────────────
#  EMBEDDER CLASS
# ─────────────────────────────────────────────

class Embedder:
    """
    Loads a sentence-transformers model and embeds EmailChunks.

    The model is downloaded on first use (~80MB for the default) and
    cached locally by sentence-transformers. Subsequent runs load from
    cache — no internet needed after the first download.

    USAGE
    -----
        embedder = Embedder()                        # loads model
        chunks   = embedder.embed_chunks(chunks)     # fills embeddings in-place
        vector   = embedder.embed_query("deadline?") # embed a search query

    WHY LAZY LOADING?
    -----------------
    Loading the model takes ~2 seconds. We delay it until the first
    embed call so importing this file is instant — useful for tests
    and the API layer where you don't want a 2s startup delay on import.
    """

    def __init__(self, config: EmbedderConfig | None = None):
        """
        Parameters
        ----------
        config : EmbedderConfig | None
            Custom config. Uses defaults if None.
        """
        self.config = config or EmbedderConfig()
        self._model = None  # loaded lazily on first use

    # ──────────────────────────────────────────
    #  PUBLIC API
    # ──────────────────────────────────────────

    def embed_chunks(self, chunks: list[EmailChunk]) -> list[EmailChunk]:
        """
        Fill in the embedding field for every chunk in the list.

        Processes in batches for efficiency — embedding 100 chunks in
        one model call is much faster than 100 individual calls.
        Modifies chunks IN PLACE and also returns them (for chaining).

        Parameters
        ----------
        chunks : list[EmailChunk]
            Chunks from chunker.py. embedding field should be [] (empty).
            After this call every chunk.embedding is a list of floats.

        Returns
        -------
        list[EmailChunk]
            Same list with embeddings filled in. Returned for convenience
            so you can chain: chunks = embedder.embed_chunks(chunker.chunk_thread(t))
        """
        if not chunks:
            return chunks

        self._ensure_model_loaded()

        # Extract the text that will be embedded
        # This is chunk.text which already has the metadata prefix from chunker.py
        texts = [c.text for c in chunks]

        # Embed in batches — faster than one-at-a-time
        all_vectors = self._encode_in_batches(texts)

        # Write each vector back into its chunk
        for chunk, vector in zip(chunks, all_vectors):
            chunk.embedding = vector

        return chunks

    def embed_query(self, query: str) -> list[float]:
        """
        Embed a single search query string into a vector.

        Used by retriever.py to turn the user's question into a vector
        so it can be compared against stored chunk vectors in ChromaDB.

        Parameters
        ----------
        query : str
            The user's search query, e.g. "did Alice confirm the deadline?"

        Returns
        -------
        list[float]
            384-dimensional vector (for the default model).
        """
        self._ensure_model_loaded()
        vectors = self._model.encode(
            [query],
            batch_size         = 1,
            normalize_embeddings = self.config.normalize,
            show_progress_bar  = False,
        )
        return [float(v) for v in vectors[0]]

    @property
    def embedding_dims(self) -> int:
        """
        Number of dimensions in this model's output vectors.
        Useful for validation — ChromaDB expects consistent dimensions
        across all chunks in a collection.
        """
        info = MODEL_REGISTRY.get(self.config.model_name)
        if info:
            return info["dims"]
        # Unknown model — load it and check
        self._ensure_model_loaded()
        return self._model.get_sentence_embedding_dimension()

    @property
    def model_name(self) -> str:
        """The name of the model currently in use."""
        return self.config.model_name

    # ──────────────────────────────────────────
    #  PRIVATE HELPERS
    # ──────────────────────────────────────────

    def _ensure_model_loaded(self) -> None:
        """
        Load the sentence-transformers model if not already loaded.

        WHY LAZY LOADING?
        Importing this file is instant. The model only loads when you
        first call embed_chunks() or embed_query(). This means:
        - Tests that mock the embedder don't pay the 2s load cost
        - The API server starts immediately (model loads on first request)
        - You can import Embedder at the top of pipeline.py with no delay
        """
        if self._model is not None:
            return  # already loaded

        try:
            from sentence_transformers import SentenceTransformer
        except ImportError:
            raise ImportError(
                "sentence-transformers is not installed.\n"
                "Run: pip install sentence-transformers"
            )

        print(f"[Embedder] Loading model '{self.config.model_name}'...")
        print( "[Embedder] First run downloads ~80MB. Subsequent runs load from cache.")

        start = time.time()
        self._model = SentenceTransformer(self.config.model_name)
        elapsed = time.time() - start

        print(f"[Embedder] Model loaded in {elapsed:.1f}s  "
              f"(dims={self.embedding_dims})")

    def _encode_in_batches(self, texts: list[str]) -> list[list[float]]:
        """
        Run model.encode() in batches and return a flat list of vectors.

        WHY BATCH?
        ----------
        Calling model.encode(["text1", "text2", ... "text100"]) is faster
        than calling model.encode(["text1"]) 100 times because the model
        can process multiple texts in parallel on CPU/GPU.

        batch_size=32 is a safe default for a laptop with 8GB RAM.
        Reduce to 8 if you hit memory errors on large threads.

        Parameters
        ----------
        texts : list[str]
            All the texts to embed (one per chunk).

        Returns
        -------
        list[list[float]]
            One vector per text, in the same order as the input.
        """
        all_vectors: list[list[float]] = []

        # Split texts into batches of config.batch_size
        for batch_start in range(0, len(texts), self.config.batch_size):
            batch = texts[batch_start : batch_start + self.config.batch_size]

            vectors = self._model.encode(
                batch,
                batch_size           = self.config.batch_size,
                normalize_embeddings = self.config.normalize,
                show_progress_bar    = self.config.show_progress,
            )

            # vectors is a numpy array — convert to plain Python lists
            # so it's JSON-serialisable and ChromaDB-compatible
            for vec in vectors:
                all_vectors.append([float(v) for v in vec])

        return all_vectors