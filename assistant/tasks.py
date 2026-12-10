"""Background jobs (django-rq, run by the `worker` service)."""
import logging

import django_rq
from rq import Retry

from .embeddings import embeddings_configured
from .indexing import index_post

logger = logging.getLogger('assistant')

QUEUE_NAME = 'default'


def index_post_job(post_id: int):
    result = index_post(post_id)
    logger.info('index_post_job post=%s action=%s', post_id, result.action)
    return result.action


def enqueue_post_index(post_id: int) -> bool:
    """Queue a re-index of one post. Never raises: a Redis outage must not
    break publishing, and `reindex_posts` repairs anything missed."""
    if not embeddings_configured():
        return False
    try:
        django_rq.get_queue(QUEUE_NAME).enqueue(
            index_post_job,
            post_id,
            # Embedding-provider hiccups are usually transient.
            retry=Retry(max=3, interval=[10, 60, 300]),
        )
    except Exception:
        logger.exception('Could not queue assistant re-index for post %s', post_id)
        return False
    return True
