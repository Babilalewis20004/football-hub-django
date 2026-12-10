"""Provider-agnostic embeddings, selected by settings.

ASSISTANT_EMBEDDING_MODEL uses PydanticAI's "<provider>:<model>" form
(e.g. "openai:<model-name>"); the provider's API key comes from its usual
environment variable. Everything else in the app talks to PostEmbedder, so
swapping providers is a settings change plus `reindex_posts --all`.
"""
from collections.abc import Sequence

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from pydantic_ai.embeddings import Embedder, EmbeddingModel, EmbeddingSettings

# Texts per provider request. Keeps one request well under typical
# per-request input limits for ~400-token chunks.
BATCH_SIZE = 64


class EmbeddingNotConfigured(ImproperlyConfigured):
    pass


class EmbeddingDimensionMismatch(ValueError):
    pass


class PostEmbedder:
    """Thin wrapper over pydantic_ai's Embedder that batches requests and
    rejects vectors whose size doesn't match the PostChunk column."""

    def __init__(self, model: str | EmbeddingModel, *, dimensions: int, model_name: str | None = None):
        self.dimensions = dimensions
        # Stored on each PostChunk; a change of model forces re-embedding.
        self.model_name = model_name or (model if isinstance(model, str) else model.model_name)
        self._embedder = Embedder(model, settings=EmbeddingSettings(dimensions=dimensions))

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for start in range(0, len(texts), BATCH_SIZE):
            batch = list(texts[start:start + BATCH_SIZE])
            result = self._embedder.embed_documents_sync(batch)
            vectors.extend(self._checked(v) for v in result.embeddings)
        return vectors

    def embed_query(self, text: str) -> list[float]:
        result = self._embedder.embed_query_sync(text)
        return self._checked(result.embeddings[0])

    def _checked(self, vector: Sequence[float]) -> list[float]:
        if len(vector) != self.dimensions:
            raise EmbeddingDimensionMismatch(
                f'{self.model_name} returned {len(vector)}-dimensional vectors; '
                f'ASSISTANT_EMBEDDING_DIMS is {self.dimensions}.'
            )
        return list(vector)


def embeddings_configured() -> bool:
    return bool(settings.ASSISTANT_EMBEDDING_MODEL)


def get_embedder() -> PostEmbedder:
    if not embeddings_configured():
        raise EmbeddingNotConfigured('ASSISTANT_EMBEDDING_MODEL is not set.')
    return PostEmbedder(
        settings.ASSISTANT_EMBEDDING_MODEL,
        dimensions=settings.ASSISTANT_EMBEDDING_DIMS,
    )
