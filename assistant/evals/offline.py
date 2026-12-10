"""A deterministic, offline embedder (no provider, no cost).

Bag-of-words hashed into the full vector size, so texts that share words
are closer by cosine distance: enough for retrieval rankings to mean
something. Used by the unit tests and by `run_assistant_evals --embedder
keyword` (a harness dry run, or evaluating the model without paying for
embeddings).
"""
import re
import zlib

from assistant.models import EMBEDDING_DIMENSIONS


class KeywordEmbedder:
    """Duck-types assistant.embeddings.PostEmbedder. Records every call."""

    def __init__(self, model_name='test:fake', dimensions=EMBEDDING_DIMENSIONS):
        self.model_name = model_name
        self.dimensions = dimensions
        self.document_calls = []
        self.query_calls = []

    def _vector(self, text):
        vector = [0.0] * self.dimensions
        vector[0] = 0.01  # never the zero vector (cosine distance undefined)
        for word in re.findall(r'[a-z0-9]+', text.lower()):
            vector[1 + zlib.crc32(word.encode()) % (self.dimensions - 1)] += 1.0
        return vector

    def embed_documents(self, texts):
        self.document_calls.append(list(texts))
        return [self._vector(t) for t in texts]

    def embed_query(self, text):
        self.query_calls.append(text)
        return self._vector(text)

    @property
    def embedded_texts(self):
        return [t for call in self.document_calls for t in call]
