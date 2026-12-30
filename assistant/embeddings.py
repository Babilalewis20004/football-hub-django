"""Provider-agnostic embeddings, selected by settings.

ASSISTANT_EMBEDDING_MODEL uses PydanticAI's "<provider>:<model>" form
(e.g. "openai:<model-name>"); the provider's API key comes from its usual
environment variable. Everything else in the app talks to PostEmbedder, so
swapping providers is a settings change plus `reindex_posts --all`.
"""
import math
from collections.abc import Sequence
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from pydantic_ai.embeddings import Embedder, EmbeddingModel, EmbeddingSettings

# Texts per provider request. Keeps one request well under typical
# per-request input limits for ~400-token chunks.
BATCH_SIZE = 64

# The provider SDK retries a failed embedding request twice by itself, and
# PydanticAI has no per-request switch for it (it has one for chat models).
EMBEDDING_ATTEMPTS = 3


class EmbeddingNotConfigured(ImproperlyConfigured):
    pass


class EmbeddingRejected(ValueError):
    """The provider's answer cannot be used: a wrong number of vectors, or
    vectors of a wrong size or without a direction. None of it is stored or
    searched with (N-11)."""


class EmbeddingDimensionMismatch(EmbeddingRejected):
    pass


class EmbeddingRefused(RuntimeError):
    """The usage ledger refused the call (no price, or the monthly cap)."""


class PostEmbedder:
    """Thin wrapper over pydantic_ai's Embedder that batches requests and
    rejects answers that do not hold one usable vector for each text."""

    def __init__(self, model: str | EmbeddingModel, *, dimensions: int, model_name: str | None = None,
                 usage_user_id=None):
        self.dimensions = dimensions
        # Stored on each PostChunk; a change of model forces re-embedding.
        self.model_name = model_name or (model if isinstance(model, str) else model.model_name)
        # Whose budget a query embedding counts against (None: site-wide,
        # e.g. indexing). Every provider call is reserved and settled in
        # the usage ledger (assistant.ledger), like turns and summaries.
        self.usage_user_id = usage_user_id
        self._embedder = Embedder(model, settings=EmbeddingSettings(dimensions=dimensions))

    def _metered(self, texts: Sequence[str], call):
        from . import billing, ledger
        from .memory import estimate_tokens
        from .models import UsageEvent

        estimate = sum(estimate_tokens(t) for t in texts)
        # A token is at least one byte, so this cannot be too low for any
        # language; the ~4-characters estimate can.
        most = max(estimate, sum(len(t.encode()) for t in texts))
        try:
            reservation = ledger.admit(
                user_id=self.usage_user_id, kind=UsageEvent.KIND_EMBEDDING,
                models=[self.model_name], reserve_tokens=most, cost_tokens=most * EMBEDDING_ATTEMPTS,
            )
        except (ledger.Unpriced, ledger.AdmissionRefused) as exc:
            raise EmbeddingRefused(type(exc).__name__) from exc
        rates = ledger.rates_for(self.model_name, UsageEvent.KIND_EMBEDDING)
        try:
            result = call()
        except BaseException as exc:
            tokens = 0 if billing.confirmed_unbilled(exc) else most * EMBEDDING_ATTEMPTS
            ledger.settle(reservation.pk, input_tokens=tokens, output_tokens=0,
                          cost_usd=rates.cost(tokens, 0), outcome=UsageEvent.OUTCOME_ERROR, estimated=True)
            raise
        reported = getattr(getattr(result, 'usage', None), 'input_tokens', 0) or 0
        tokens = reported or most
        try:
            cost = Decimal(str(result.cost().total_price))
        except Exception:  # noqa: BLE001 - not in the price table: configured rate
            cost = rates.cost(tokens, 0)
        if not cost:
            cost = rates.cost(tokens, 0)
        ledger.settle(reservation.pk, input_tokens=tokens, output_tokens=0, cost_usd=cost,
                      model=self.model_name, estimated=not reported)
        return result

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for start in range(0, len(texts), BATCH_SIZE):
            batch = list(texts[start:start + BATCH_SIZE])
            result = self._metered(batch, lambda: self._embedder.embed_documents_sync(batch))
            vectors.extend(self._checked(result.embeddings, len(batch)))
        return vectors

    def embed_query(self, text: str) -> list[float]:
        result = self._metered([text], lambda: self._embedder.embed_query_sync(text))
        return self._checked(result.embeddings, 1)[0]

    def _checked(self, vectors: Sequence[Sequence[float]], expected: int) -> list[list[float]]:
        """Vectors belong to texts by position, so with one missing every
        following text would be filed under another one's meaning."""
        if len(vectors) != expected:
            raise EmbeddingRejected(f'{self.model_name} returned {len(vectors)} vector(s) for {expected} text(s).')
        checked = []
        for vector in vectors:
            if len(vector) != self.dimensions:
                raise EmbeddingDimensionMismatch(
                    f'{self.model_name} returned {len(vector)}-dimensional vectors; '
                    f'ASSISTANT_EMBEDDING_DIMS is {self.dimensions}.'
                )
            values = [float(value) for value in vector]
            # Cosine distance to such a vector is not a number.
            if not all(math.isfinite(value) for value in values) or not any(values):
                raise EmbeddingRejected(f'{self.model_name} returned a vector that is zero or not finite.')
            checked.append(values)
        return checked


def embeddings_configured() -> bool:
    return bool(settings.ASSISTANT_EMBEDDING_MODEL)


def get_embedder(usage_user_id=None) -> PostEmbedder:
    if not embeddings_configured():
        raise EmbeddingNotConfigured('ASSISTANT_EMBEDDING_MODEL is not set.')
    return PostEmbedder(
        settings.ASSISTANT_EMBEDDING_MODEL,
        dimensions=settings.ASSISTANT_EMBEDDING_DIMS,
        usage_user_id=usage_user_id,
    )
