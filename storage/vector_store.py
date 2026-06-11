"""
FILE:    storage/vector_store.py
PURPOSE: Abstract base class that defines the contract every vector store
         implementation must follow.
WHY:     The rest of the codebase (ingestion, retrieval) only ever talks to
         VectorStore — never to ChromaDB or Pinecone directly.  When you are
         ready to switch backends, you change ONE line in config.py and
         nothing else breaks.  This is the Repository Pattern.
USED BY: ingestion/pipeline.py, retrieval/retriever.py
"""

from abc import ABC, abstractmethod


class EmailChunk:
    """
    Represents one piece of an email thread that has been split up and is
    ready to be stored.

    WHY A CLASS INSTEAD OF A DICT?
    Dicts are easy to get wrong — you can mistype a key and Python will not
    complain until runtime.  A class makes every field explicit, so your
    editor can autocomplete it and warn you if something is missing.

    Attributes
    ----------
    chunk_id   : unique string id for this chunk, e.g. "thread_01_chunk_02"
    thread_id  : id of the email thread this chunk belongs to
    text       : the actual text content of this chunk
    embedding  : list of floats — the vector representation of the text
    metadata   : any extra info you want to store alongside the chunk
                 (sender, date, subject, chunk index, etc.)
    """

    def __init__(
        self,
        chunk_id: str,
        thread_id: str,
        text: str,
        embedding: list[float],
        metadata: dict,
    ):
        self.chunk_id = chunk_id
        self.thread_id = thread_id
        self.text = text
        self.embedding = embedding
        self.metadata = metadata


class SearchResult:
    """
    Represents one result returned after searching the vector store.

    Attributes
    ----------
    chunk      : the original EmailChunk that matched
    score      : similarity score — higher means more similar to the query
                 (ChromaDB returns distances, we convert to scores in
                 chroma_store.py so 1.0 = perfect match, 0.0 = no match)
    """

    def __init__(self, chunk: EmailChunk, score: float):
        self.chunk = chunk
        self.score = score


class VectorStore(ABC):
    """
    Abstract base class. Think of this as a contract — any class that
    inherits from VectorStore MUST implement all the methods below.
    If it does not, Python will raise an error when you try to use it.

    ABC stands for Abstract Base Class. The @abstractmethod decorator
    marks a method as 'must be implemented by subclass'.
    """

    @abstractmethod
    def add(self, chunk: EmailChunk) -> None:
        """
        Store one EmailChunk (text + embedding + metadata) in the database.

        Parameters
        ----------
        chunk : EmailChunk
            The chunk to store.  Must have a unique chunk_id — if you add
            two chunks with the same id the second one overwrites the first.
        """
        pass

    @abstractmethod
    def add_batch(self, chunks: list[EmailChunk]) -> None:
        """
        Store multiple chunks in one go.  More efficient than calling add()
        in a loop because the database can write them all at once.

        Parameters
        ----------
        chunks : list[EmailChunk]
            List of chunks to store.
        """
        pass

    @abstractmethod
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
            The vector of your search query (produced by embedder.py).
        top_k : int
            How many results to return.  Default is 5.
        thread_id : str | None
            If provided, only search within this specific email thread.
            If None, search across ALL stored emails.

        Returns
        -------
        list[SearchResult]
            Results sorted by score descending (best match first).
        """
        pass

    @abstractmethod
    def delete_thread(self, thread_id: str) -> None:
        """
        Delete all chunks belonging to a thread.
        Useful when an email is deleted or re-ingested.

        Parameters
        ----------
        thread_id : str
            All chunks with this thread_id will be removed.
        """
        pass

    @abstractmethod
    def get_thread_chunks(self, thread_id: str) -> list[EmailChunk]:
        """
        Retrieve all chunks for a thread in their original order.
        Used when you need the full thread text, not just search results.

        Parameters
        ----------
        thread_id : str
            The thread to fetch.

        Returns
        -------
        list[EmailChunk]
            All chunks for this thread, ordered by chunk index.
        """
        pass

    @abstractmethod
    def count(self) -> int:
        """
        Return the total number of chunks currently stored.
        Useful for debugging and health checks.
        """
        pass