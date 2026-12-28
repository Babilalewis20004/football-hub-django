"""Hybrid article search for the assistant.

Two ranked lists over PostChunk, both limited to published posts:

* vector: cosine distance to the query embedding (meaning, paraphrase);
* full text: Postgres websearch query (exact names: players, clubs).

They are merged with Reciprocal Rank Fusion, which needs no score
calibration between the two: each chunk scores sum(1 / (k + rank)).
"""
from collections import defaultdict
from dataclasses import dataclass

from django.contrib.postgres.search import SearchQuery, SearchRank
from django.db.models import F
from pgvector.django import CosineDistance

from .embeddings import get_embedder
from .indexing import FTS_CONFIG
from .models import PostChunk

DEFAULT_LIMIT = 6
CANDIDATES_PER_LEG = 20
RRF_K = 60  # the constant from the original RRF paper; damps top-rank dominance


@dataclass(frozen=True)
class RetrievedChunk:
    chunk_id: int
    post_id: int
    post_slug: str
    post_title: str
    content: str
    score: float


def _published_chunks():
    # Current revision only: chunks from an earlier revision (the post was
    # edited and the re-index is pending, or failed) are never served.
    return PostChunk.objects.filter(post__is_published=True, post_revision=F('post__revision'))


def hybrid_search(query: str, *, limit: int = DEFAULT_LIMIT, embedder=None, user_id=None) -> list[RetrievedChunk]:
    query = (query or '').strip()
    if not query or limit <= 0:
        return []

    embedder = embedder or get_embedder(usage_user_id=user_id)
    query_vector = embedder.embed_query(query)

    vector_ids = list(
        _published_chunks()
        # Vectors from a different model live in a different space.
        .filter(embedding_model=embedder.model_name)
        .annotate(distance=CosineDistance('embedding', query_vector))
        .order_by('distance', 'id')
        .values_list('id', flat=True)[:CANDIDATES_PER_LEG]
    )

    text_query = SearchQuery(query, search_type='websearch', config=FTS_CONFIG)
    text_ids = list(
        _published_chunks()
        .filter(search_vector=text_query)
        .annotate(rank=SearchRank(F('search_vector'), text_query))
        .order_by('-rank', 'id')
        .values_list('id', flat=True)[:CANDIDATES_PER_LEG]
    )

    scores = defaultdict(float)
    for ranked in (vector_ids, text_ids):
        for rank, chunk_id in enumerate(ranked, start=1):
            scores[chunk_id] += 1.0 / (RRF_K + rank)

    top_ids = sorted(scores, key=lambda cid: (-scores[cid], cid))[:limit]
    # Re-filtered: a post edited, unpublished or re-indexed between the
    # ranking queries and this one drops out instead of serving stale text
    # (or raising KeyError for a chunk that was replaced).
    chunks = _published_chunks().select_related('post').in_bulk(top_ids)
    top_ids = [cid for cid in top_ids if cid in chunks]
    return [
        RetrievedChunk(
            chunk_id=cid,
            post_id=chunks[cid].post_id,
            post_slug=chunks[cid].post.slug,
            post_title=chunks[cid].post.title,
            content=chunks[cid].content,
            score=scores[cid],
        )
        for cid in top_ids
    ]
