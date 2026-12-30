"""Consolidated remediation, workstream D: transactional outbox and the
background-job trust boundary (JSON payloads, allowlisted functions, static
reading of legacy pickle jobs). Redis-backed tests use synthetic queue
names only and are skipped when no Redis is configured."""
import os
import pickle
import tempfile
import uuid
import zlib
from datetime import timedelta
from unittest import mock

from django.conf import settings
from django.core.management import call_command
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from core import jobs, outbox
from core.legacy_jobs import UnsafePayload, parse_payload
from core.models import OutboxEvent

TEST_KIND = "test.fake_delivery"
CALLS = []


@outbox.handler(TEST_KIND)
def _fake_handler(payload):
    CALLS.append(payload)
    if payload.get("fail"):
        raise ConnectionError("synthetic provider outage")
    if payload.get("skip"):
        raise outbox.Skip("no longer applies")


class JobAllowlistTests(TestCase):

    def test_known_jobs_with_valid_arguments_pass(self):
        jobs.check_job("assistant.tasks.index_post_job", None, (5,), {})
        jobs.check_job("assistant.tasks.summarize_conversation_job", None, (str(uuid.uuid4()),), {})

    def test_everything_else_is_refused(self):
        bad = [
            ("os.system", None, ("id",), {}),
            ("assistant.tasks.index_post_job", None, ("5",), {}),
            ("assistant.tasks.index_post_job", None, (True,), {}),
            ("assistant.tasks.index_post_job", None, (-1,), {}),
            ("assistant.tasks.index_post_job", None, (5, 6), {}),
            ("assistant.tasks.index_post_job", None, (5,), {"x": 1}),
            ("assistant.tasks.index_post_job", object(), (5,), {}),
            ("assistant.tasks.summarize_conversation_job", None, ("../../etc",), {}),
        ]
        for case in bad:
            with self.subTest(case=case[0]), self.assertRaises(jobs.UnsafeJobError):
                jobs.check_job(*case)

    def test_enqueue_refuses_at_the_call_site(self):
        with mock.patch("core.jobs.get_queue") as get_queue, self.assertRaises(jobs.UnsafeJobError):
            jobs.enqueue("subprocess.run", "id")
        get_queue.assert_not_called()

    def test_allowlisted_job_refuses_before_importing(self):
        from rq.serializers import JSONSerializer

        job = jobs.AllowlistedJob.create("os.system", args=("touch /tmp/x",),
                                         connection=mock.MagicMock(), serializer=JSONSerializer)
        with mock.patch("rq.job.import_attribute") as importer, self.assertRaises(jobs.UnsafeJobError):
            job.perform()
        importer.assert_not_called()
        self.assertIsNone(job.success_callback)
        self.assertIsNone(job.failure_callback)


class LegacyPayloadTests(TestCase):

    def test_reads_allowlisted_jobs_of_every_protocol(self):
        for proto in range(2, pickle.HIGHEST_PROTOCOL + 1):
            data = zlib.compress(pickle.dumps(("assistant.tasks.index_post_job", None, (42,), {}), protocol=proto))
            self.assertEqual(parse_payload(data), ("assistant.tasks.index_post_job", None, (42,), {}))

    def test_refuses_code_without_running_it(self):
        marker = os.path.join(tempfile.mkdtemp(), "ran")

        class Evil:
            def __reduce__(self):
                return (open, (marker, "w"))

        for payload in (pickle.dumps(("x", None, (Evil(),), {})), pickle.dumps(Evil()),
                        zlib.compress(pickle.dumps(Evil())), b"not a pickle", b"x" * (70 * 1024)):
            with self.assertRaises(UnsafePayload):
                parse_payload(payload)
        self.assertFalse(os.path.exists(marker))


class OutboxTests(TestCase):

    def setUp(self):
        CALLS.clear()
        patcher = mock.patch("core.outbox._queue_delivery", return_value=True)
        self.queue = patcher.start()
        self.addCleanup(patcher.stop)

    def test_record_is_idempotent_per_key(self):
        first, created = outbox.record(TEST_KIND, "k1", {"n": 1})
        again, created_again = outbox.record(TEST_KIND, "k1", {"n": 2})
        self.assertTrue(created)
        self.assertFalse(created_again)
        self.assertEqual(first.pk, again.pk)

    def test_delivery_is_queued_only_after_commit(self):
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            outbox.record(TEST_KIND, "k2")
        self.queue.assert_not_called()
        for callback in callbacks:
            callback()
        self.queue.assert_called_once()

    def test_success_and_no_second_delivery(self):
        event, _ = outbox.record(TEST_KIND, "k3", {"n": 3})
        self.assertEqual(outbox.deliver(event.pk), OutboxEvent.STATE_DELIVERED)
        self.assertIsNone(outbox.deliver(event.pk))
        self.assertEqual(len(CALLS), 1)

    def test_failure_backs_off_then_fails_at_the_limit(self):
        event, _ = outbox.record(TEST_KIND, "k4", {"fail": True})
        OutboxEvent.objects.filter(pk=event.pk).update(max_attempts=2)
        self.assertEqual(outbox.deliver(event.pk), OutboxEvent.STATE_PENDING)
        event.refresh_from_db()
        self.assertEqual((event.attempts, event.last_error), (1, "ConnectionError"))
        self.assertGreater(event.next_attempt_at, timezone.now() + timedelta(seconds=20))
        self.assertIsNone(outbox.deliver(event.pk), "not due yet")

        OutboxEvent.objects.filter(pk=event.pk).update(next_attempt_at=timezone.now())
        self.assertEqual(outbox.deliver(event.pk), OutboxEvent.STATE_FAILED)
        self.assertNotIn("outage", OutboxEvent.objects.get(pk=event.pk).last_error)

    def test_skip(self):
        event, _ = outbox.record(TEST_KIND, "k5", {"skip": True})
        self.assertEqual(outbox.deliver(event.pk), OutboxEvent.STATE_SKIPPED)

    def test_expired_lease_is_reclaimed_by_the_sweep(self):
        event, _ = outbox.record(TEST_KIND, "k6")
        OutboxEvent.objects.filter(pk=event.pk).update(
            state=OutboxEvent.STATE_DELIVERING, lease_until=timezone.now() - timedelta(seconds=1), attempts=1)
        self.assertEqual(dict(outbox.dispatch_due()), {event.pk: OutboxEvent.STATE_DELIVERED})

    def test_unknown_kind_cannot_be_recorded(self):
        with self.assertRaises(ValueError):
            outbox.record("nope", "k7")

    def test_dispatch_command(self):
        outbox.record(TEST_KIND, "k8")
        from io import StringIO

        out = StringIO()
        # Stage 12-E: without --direct the command hands events to the worker
        # (core/tests/test_stage12e_jobs.py).
        call_command("outbox_dispatch", "--direct", stdout=out)
        self.assertIn("delivered: 1", out.getvalue())


class QueueOutageTests(TestCase):

    def test_queue_delivery_never_raises(self):
        with mock.patch("core.jobs.get_queue", side_effect=ConnectionError("redis down")):
            self.assertFalse(outbox._queue_delivery(123))


def _redis_available():
    return bool(getattr(settings, "REDIS_URL", ""))


class RedisQueueTests(TransactionTestCase):
    """Real Redis, synthetic queue names (never the deployment's queues)."""

    def setUp(self):
        if not _redis_available():
            self.skipTest("needs Redis (redis test mode)")
        import django_rq

        self.connection = django_rq.get_connection(jobs.job_queue_name())
        self.legacy = f"fh_test_legacy_{uuid.uuid4().hex[:8]}"
        self.target = f"fh_test_json_{uuid.uuid4().hex[:8]}"
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        from rq import Queue

        for name in (self.legacy, self.target):
            queue = Queue(name, connection=self.connection)
            for job_id in queue.get_job_ids() + queue.failed_job_registry.get_job_ids():
                self.connection.delete(f"rq:job:{job_id}")
            for key in self.connection.scan_iter(f"rq:*:{name}"):
                self.connection.delete(key)

    def _legacy_job(self, payload):
        job_id = uuid.uuid4().hex
        self.connection.hset(f"rq:job:{job_id}", mapping={"data": payload, "status": "queued"})
        self.connection.rpush(f"rq:queue:{self.legacy}", job_id)
        return job_id

    def test_migrates_allowlisted_jobs_and_leaves_the_rest(self):
        good = self._legacy_job(zlib.compress(pickle.dumps(("assistant.tasks.index_post_job", None, (7,), {}))))
        bad = self._legacy_job(zlib.compress(pickle.dumps(("os.system", None, ("id",), {}))))
        from io import StringIO

        call_command("migrate_legacy_jobs", "--queue", self.legacy, "--target", self.target, stdout=StringIO())
        self.assertEqual(self.connection.llen(f"rq:queue:{self.legacy}"), 2, "report-only changes nothing")

        out = StringIO()
        call_command("migrate_legacy_jobs", "--queue", self.legacy, "--target", self.target, "--apply", stdout=out)
        remaining = [x.decode() for x in self.connection.lrange(f"rq:queue:{self.legacy}", 0, -1)]
        self.assertEqual(remaining, [bad])
        self.assertTrue(self.connection.exists(f"rq:job:{good}"), "the legacy hash is kept")
        self.assertEqual(self.connection.llen(f"rq:queue:{self.target}"), 1)
        self.assertIn("moved 1", out.getvalue())

    def test_interrupted_migration_is_finished_without_a_second_job(self):
        from io import StringIO

        legacy = self._legacy_job(zlib.compress(pickle.dumps(("assistant.tasks.index_post_job", None, (7,), {}))))
        command = ("migrate_legacy_jobs", "--queue", self.legacy, "--target", self.target, "--apply")
        call_command(*command, stdout=StringIO())
        # As if the first run had stopped after queueing the new job, before
        # it took the old one off its list.
        self.connection.rpush(f"rq:queue:{self.legacy}", legacy)

        call_command(*command, stdout=StringIO())

        self.assertEqual(self.connection.llen(f"rq:queue:{self.legacy}"), 0)
        self.assertEqual(self.connection.llen(f"rq:queue:{self.target}"), 1)

    def test_worker_runs_allowlisted_json_jobs_and_refuses_others(self):
        from rq import Queue, SimpleWorker
        from rq.serializers import JSONSerializer

        queue = Queue(self.target, connection=self.connection, serializer=JSONSerializer,
                      job_class=jobs.AllowlistedJob)
        ok = queue.enqueue("core.outbox.deliver_event_job", 999999)
        refused = queue.enqueue("os.getcwd")
        SimpleWorker([queue], connection=self.connection, job_class=jobs.AllowlistedJob,
                     serializer=JSONSerializer).work(burst=True)
        self.assertEqual(ok.get_status(refresh=True), "finished")
        self.assertEqual(refused.get_status(refresh=True), "failed")
        self.assertIsNone(refused.return_value())
