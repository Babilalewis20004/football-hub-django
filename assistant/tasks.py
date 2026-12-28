"""Background jobs (django-rq, run by the `worker` service).

Queued through core.jobs: JSON payloads on the `fh_jobs` queue, and the
worker runs only the functions in core.jobs.ALLOWED_JOBS (brief D).
"""
import logging

from rq import Retry

from core import jobs

from .embeddings import embeddings_configured
from .indexing import index_post

logger = logging.getLogger('assistant')


def index_post_job(post_id: int):
    result = index_post(post_id)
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
    except Exception:
        logger.exception('Could not queue summary for conversation %s', conversation_id)
        return False
    return True


def enqueue_post_index(post_id: int) -> bool:
    """Queue a re-index of one post. Never raises: a Redis outage must not
    break publishing, and `reindex_posts` repairs anything missed."""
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
    except Exception:
        logger.exception('Could not queue assistant re-index for post %s', post_id)
        return False
    return True
