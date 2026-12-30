"""The background worker: RQ's, plus recovery of work that never reached the
queue (N-10).

A change is stored first and its job queued after the commit. If Redis is
down at that moment, or loses its queue later, the job is gone while the
change stays. The worker therefore looks in the database when it starts and
every ten minutes (RQ's own maintenance interval) for work without a result:

* outbox events that are due (core.outbox.queue_due);
* articles whose index for the assistant does not match what is published
  (assistant.tasks.queue_stale_posts), if an embedding model is configured.

Both are bounded, and both only queue: delivery and its limits stay in one
place. A failure here is logged and never ends the worker.
"""
import logging

from django.db import connections
from rq import Worker

logger = logging.getLogger("core")


def recover_missed_work():
    """Queue what is due. Returns {what: number queued}."""
    from assistant.tasks import queue_stale_posts
    from core.outbox import queue_due

    queued = {}
    for name, sweep in (("outbox", lambda: queue_due()[0]), ("index", queue_stale_posts)):
        try:
            queued[name] = sweep()
        except Exception as exc:  # noqa: BLE001 - the database or Redis may be away
            logger.error("Recovery sweep %s failed (%s)", name, type(exc).__name__)
    if any(queued.values()):
        logger.info("Recovery sweep queued %s", queued)
    return queued


class RecoveringWorker(Worker):
    def run_maintenance_tasks(self):
        super().run_maintenance_tasks()
        try:
            recover_missed_work()
        finally:
            # Each job runs in a fork of this process, which must not inherit
            # an open database connection.
            connections.close_all()
