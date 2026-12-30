"""Background jobs (django-rq, run by the `worker` service).

Queued through core.jobs: JSON payloads on the `fh_jobs` queue, and the
worker runs only the functions in core.jobs.ALLOWED_JOBS (brief D).
"""
import logging

from django.core.cache import cache
from rq import Retry

from core import jobs
from core.text import exception_outline

from .embeddings import EmbeddingRejected, embeddings_configured
from .indexing import index_post, stale_index_post_ids

logger = logging.getLogger('assistant')

# The worker's sweep queues the same article again no sooner than this: one
# the provider keeps refusing must not use up the budget.
REQUEUE_EVERY_SECONDS = 6 * 3600


def index_post_job(post_id: int):
    try:
        result = index_post(post_id)
    except EmbeddingRejected as exc:
        # Paid for, and no better if asked again at once: no retry.
        logger.error('index_post_job post=%s rejected: %s', post_id, exc)
        return 'rejected'
    logger.info('index_post_job post=%s action=%s', post_id, result.action)
    return result.action


def summarize_conversation_job(conversation_id) -> str:
    from .summaries import summarize_conversation
    return summarize_conversation(conversation_id)


def enqueue_conversation_summary(conversation_id) -> bool:
    """Queue a rolling-summary update. Never raises (same reasoning as below)."""
    try:
        jobs.enqueue(
            'assistant.tasks.summarize_conversation_job',
            str(conversation_id),
            retry=Retry(max=2, interval=[30, 120]),
        )
    except Exception as exc:
        logger.error('Could not queue summary for conversation %s: %s', conversation_id, exception_outline(exc))
        return False
    return True


def enqueue_post_index(post_id: int) -> bool:
    """Queue a re-index of one post. Never raises: a Redis outage must not
    break publishing. What is missed that way, the worker's sweep queues
    again (queue_stale_posts)."""
    if not embeddings_configured():
        return False
    try:
        jobs.enqueue(
            'assistant.tasks.index_post_job',
            int(post_id),
            # Embedding-provider hiccups are usually transient. Retries need
            # the worker's scheduler (rqworker --with-scheduler).
            retry=Retry(max=3, interval=[10, 60, 300]),
        )
    except Exception as exc:
        logger.error('Could not queue assistant re-index for post %s: %s', post_id, exception_outline(exc))
        return False
    return True


def queue_stale_posts(limit: int = 20) -> int:
    """Queue articles whose index does not match what is published, because
    their job was lost or used up its retries (N-10). Returns how many.
    Called by the worker when it starts and every ten minutes; what is
    indexed correctly costs nothing, so nothing is embedded twice."""
    if not embeddings_configured():
        return 0
    queued = 0
    for post_id in stale_index_post_ids():
        if queued >= limit:
            break
        marker = f'assistant:requeued:{post_id}'
        if not cache.add(marker, 1, timeout=REQUEUE_EVERY_SECONDS):
            continue
        if not enqueue_post_index(post_id):
            cache.delete(marker)
            break
        queued += 1
    return queued
