"""Background-job trust boundary (TM-11, W0-Q1/Q2).

RQ stores a job as (dotted function path, instance, args, kwargs) and the
worker imports and calls whatever path it finds. With RQ's default pickle
serializer, merely loading a job executes code; with any serializer, a
holder of the queue credential could enqueue `os.system`. Two controls:

* Jobs are written and read with RQ's JSON serializer (queue settings
  SERIALIZER, `rqworker --serializer`): a job's data is plain JSON, never
  code. A pickle payload placed on a JSON queue fails to deserialize.
* AllowlistedJob (`rqworker --job-class core.jobs.AllowlistedJob`) refuses,
  before anything is imported, every job whose function is not in
  ALLOWED_JOBS, that has an instance (a method call), keyword arguments,
  or arguments that are not exactly the declared primitive types; and it
  never resolves success/failure/stopped callbacks.

`enqueue()` is the only producer API and applies the same checks, so a
programming error fails at the call site rather than in the worker.
"""
import logging
import re
import uuid

from django.conf import settings
from rq.job import Job
from rq.timeouts import JobTimeoutException

from core.text import exception_outline

logger = logging.getLogger("security")

_UUID = re.compile(r"\A[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")


def positive_int(value):
    return type(value) is int and 0 < value < 2 ** 63


def uuid_text(value):
    return type(value) is str and bool(_UUID.match(value))


# Function path -> one validator per positional argument.
ALLOWED_JOBS = {
    "assistant.tasks.index_post_job": (positive_int,),
    "assistant.tasks.summarize_conversation_job": (uuid_text,),
    "core.outbox.deliver_event_job": (positive_int,),
}


class UnsafeJobError(Exception):
    """A job that is not allowed to run. Raised before its function is
    imported; the worker records the job as failed."""


class JobFailed(Exception):
    """A job's exception, reduced to core.text.exception_outline(): RQ prints
    it and keeps it in Redis for as long as the failed job."""


def check_job(func_name, instance, args, kwargs):
    validators = ALLOWED_JOBS.get(func_name)
    if validators is None:
        raise UnsafeJobError(f"job function not allowed: {str(func_name)[:120]!r}")
    if instance is not None:
        raise UnsafeJobError("job instances are not allowed")
    if kwargs:
        raise UnsafeJobError("job keyword arguments are not allowed")
    args = tuple(args or ())
    if len(args) != len(validators) or not all(check(arg) for check, arg in zip(validators, args)):
        raise UnsafeJobError(f"job arguments rejected for {func_name}")


class AllowlistedJob(Job):
    """RQ Job that only ever runs allowlisted functions with typed arguments."""

    def _ensure_allowed(self):
        try:
            check_job(self.func_name, self.instance, self.args, self.kwargs)
        except UnsafeJobError:
            logger.warning("Refused background job %s: not allowlisted", self.id)
            raise

    @property
    def func(self):
        self._ensure_allowed()
        return super().func

    # Callbacks are another import path. None of our jobs use them, so a
    # callback name on a job (only an attacker could put one there) is
    # ignored rather than imported.
    @property
    def success_callback(self):
        return None

    @property
    def failure_callback(self):
        return None

    @property
    def stopped_callback(self):
        return None

    def perform(self):
        self._ensure_allowed()
        try:
            return super().perform()
        except (UnsafeJobError, JobTimeoutException):
            raise
        except Exception as exc:
            raise JobFailed(exception_outline(exc)) from None


def job_queue_name():
    return getattr(settings, "RQ_JOB_QUEUE", "fh_jobs")


def get_queue():
    import django_rq

    return django_rq.get_queue(job_queue_name(), job_class=AllowlistedJob)


def enqueue(func_path, *args, retry=None, at_front=False):
    """Queue an allowlisted job on the JSON queue. Raises UnsafeJobError for a
    job the worker would refuse, and whatever the queue raises if Redis is
    unreachable (callers decide whether that is fatal)."""
    check_job(func_path, None, args, {})
    return get_queue().enqueue(func_path, *args, retry=retry, at_front=at_front)


def enqueue_at(when, func_path, *args):
    """Like enqueue(), run at `when` or a moment later; needs the worker's
    scheduler (`rqworker --with-scheduler`). RQ cuts off fractions of a
    second, so with one the job would come early: give whole seconds."""
    check_job(func_path, None, args, {})
    return get_queue().enqueue_at(when, func_path, *args)


def new_idempotency_key(prefix):
    return f"{prefix}:{uuid.uuid4()}"
