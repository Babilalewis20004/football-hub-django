"""Move jobs off the legacy pickle queue onto the JSON queue (brief D).

    manage.py migrate_legacy_jobs            report what would move
    manage.py migrate_legacy_jobs --apply    move them

For each job id on the legacy queue (default `default`), the payload is read
statically (core.legacy_jobs - never unpickled). An allowlisted job with
valid arguments is re-enqueued on the JSON queue and its id removed from the
legacy queue list; its job hash is kept, marked `fh_migrated_to`, until it
expires. Anything else stays exactly where it is and is reported - nothing
is deleted. Jobs in the legacy queue's scheduled, deferred and failed
registries are counted, not moved (they need the retired pickle worker).

Safe to interrupt and repeat: the new job's id is written on the old job
before anything is queued, so a second run continues with the same id
instead of queueing the job again. The legacy queue is not in RQ_QUEUES;
nothing in this project can start a worker or a page that unpickles it.
"""
import uuid
from collections import Counter

import django_rq
from django.core.management.base import BaseCommand
from rq import Queue
from rq.serializers import JSONSerializer

from core import jobs
from core.legacy_jobs import UnsafePayload, parse_payload
from core.operators import operator_name
from core.security_events import DENIED, SUCCESS, emit


class Command(BaseCommand):
    help = "Re-enqueue allowlisted jobs from the legacy pickle queue onto the JSON queue."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--queue", default="default", help="legacy queue name")
        parser.add_argument("--target", default=None, help="JSON queue name (default RQ_JOB_QUEUE)")
        parser.add_argument("--limit", type=int, default=10000)

    def handle(self, *args, apply=False, queue="default", target=None, limit=10000, **options):
        connection = django_rq.get_connection(jobs.job_queue_name())
        target = target or jobs.job_queue_name()
        if target == queue:
            self.stderr.write("target and legacy queue must differ")
            return
        destination = Queue(target, connection=connection, serializer=JSONSerializer,
                            job_class=jobs.AllowlistedJob)
        list_key = f"rq:queue:{queue}"
        outcome = Counter()
        for raw_id in connection.lrange(list_key, 0, limit - 1):
            job_id = raw_id.decode() if isinstance(raw_id, bytes) else str(raw_id)
            job_key = f"rq:job:{job_id}"
            try:
                func_name, instance, job_args, kwargs = parse_payload(connection.hget(job_key, "data"))
                jobs.check_job(func_name, instance, job_args, kwargs)
            except (UnsafePayload, jobs.UnsafeJobError) as exc:
                outcome[f"left in place: {type(exc).__name__}"] += 1
                emit("job.refused", DENIED, actor=None, legacy_job=job_id[:64], reason=type(exc).__name__)
                continue
            outcome["migratable"] += 1
            if not apply:
                continue
            new_id = str(uuid.uuid4())
            if not connection.hsetnx(job_key, "fh_migrated_to", new_id):
                new_id = connection.hget(job_key, "fh_migrated_to").decode()
            if not connection.exists(f"rq:job:{new_id}"):
                destination.enqueue(func_name, *job_args, job_id=new_id)
            connection.lrem(list_key, 1, raw_id)
            outcome["moved"] += 1
        for registry in ("scheduled", "deferred", "failed", "started"):
            count = connection.zcard(f"rq:{registry}:{queue}")
            if count:
                outcome[f"in {registry} registry (not moved)"] = count
        for line, count in sorted(outcome.items()):
            self.stdout.write(f"{line}: {count}")
        if not outcome:
            self.stdout.write(f"legacy queue {queue!r} is empty")
        if apply:
            emit("job.legacy_migrated", SUCCESS, operator=operator_name(), moved=outcome.get("moved", 0))
            self.stdout.write(f"moved {outcome.get('moved', 0)} job(s) to {target!r}")
        else:
            self.stdout.write("report only; add --apply to move the migratable jobs")
