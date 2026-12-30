"""Stage 12-E, E6: the worker starts only with safe settings, finds the work
whose job was lost, and what may already have happened is never repeated
without an operator (N-10, N-13, N-19, N-38, N-39)."""
import re
import signal
import uuid
from datetime import timedelta
from io import StringIO
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.contrib.sessions.models import Session
from django.core.management import CommandError, call_command, get_commands
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.urls import NoReverseMatch, reverse
from django.utils import timezone
from redis.exceptions import ConnectionError as RedisConnectionError

from core import jobs, outbox
from core.models import OutboxEvent
from core.worker import RecoveringWorker, recover_missed_work
from users.test_consolidated_admin_authz import verified

from .test_rfr1_operations import GOOD

User = get_user_model()
REPEATABLE = "test.stage12e_repeatable"
ONCE = "test.stage12e_once"
RUNS = []


@outbox.handler(REPEATABLE)
def _repeatable(payload):
    RUNS.append(payload)


@outbox.handler(ONCE, repeatable=False)
def _once(payload):
    RUNS.append(payload)
    if payload.get("refused"):
        raise outbox.NotDelivered("refused by the provider")
    if payload.get("silent"):
        raise TimeoutError("synthetic: no answer, with details nobody should log")


def event(key, kind=REPEATABLE, payload=None, **state):
    recorded, _ = outbox.record(kind, key, payload)
    if state:
        OutboxEvent.objects.filter(pk=recorded.pk).update(**state)
        recorded.refresh_from_db()
    return recorded


class WorkerCommandTests(SimpleTestCase):
    """manage.py rqworker, without a queue."""

    def setUp(self):
        for name in ("get_worker", "reset_db_connections", "setup_loghandlers"):
            patcher = mock.patch(f"django_rq.management.commands.rqworker.{name}")
            setattr(self, name, patcher.start())
            self.addCleanup(patcher.stop)

    def assertSafeStart(self):
        (queue,), options = self.get_worker.call_args
        self.assertEqual(queue, "fh_jobs")
        self.assertEqual(options["job_class"], "core.jobs.AllowlistedJob")
        self.assertEqual(options["serializer"], "rq.serializers.JSONSerializer")
        self.assertEqual(options["worker_class"], "core.worker.RecoveringWorker")
        self.assertTrue(self.get_worker.return_value.work.call_args.kwargs["with_scheduler"])

    def test_it_replaces_the_one_that_loads_pickles(self):
        self.assertEqual(get_commands()["rqworker"], "core")
        self.assertEqual(get_commands()["rqworker-pool"], "core")

    def test_no_options_means_the_safe_ones(self):
        call_command("rqworker")
        self.assertSafeStart()

    def test_the_compose_command_starts(self):
        path = Path(settings.BASE_DIR) / "docker-compose.yml"
        if not path.exists():
            self.skipTest("docker-compose.yml is not in this build context")
        command = re.search(r"python manage\.py rqworker(.+?)\n    environment:", path.read_text(encoding="utf-8"), re.S)
        call_command("rqworker", *command[1].split())
        self.assertSafeStart()

    def test_anything_weaker_is_refused(self):
        for args in (
            ["default"],
            ["fh_jobs", "default"],
            ["--job-class", "rq.job.Job"],
            ["--serializer", "rq.serializers.DefaultSerializer"],
            ["--serializer", "rq.serializers.PickleSerializer"],
            ["--worker-class", "rq.SimpleWorker"],
            ["--queue-class", "rq.Queue"],
        ):
            with self.subTest(args=args), self.assertRaises(CommandError):
                call_command("rqworker", *args)
        self.get_worker.assert_not_called()

    def test_the_worker_pool_is_refused(self):
        for args in ([], ["fh_jobs"], ["fh_jobs", "--num-workers", "2"]):
            with self.subTest(args=args), self.assertRaises(CommandError):
                call_command("rqworker-pool", *args)


class QueueConfigurationTests(SimpleTestCase):

    def test_no_configured_queue_can_load_a_pickle(self):
        self.assertEqual(set(settings.RQ_QUEUES), {jobs.job_queue_name()})
        for name, queue in settings.RQ_QUEUES.items():
            self.assertEqual(queue["SERIALIZER"], "rq.serializers.JSONSerializer", name)
        self.assertEqual(settings.RQ["JOB_CLASS"], "core.jobs.AllowlistedJob")

    def test_no_queue_pages(self):
        from django_rq.models import Dashboard

        self.assertFalse(admin.site.is_registered(Dashboard))
        with self.assertRaises(NoReverseMatch):
            reverse("admin:django_rq_home")


class SweepTests(TestCase):

    def setUp(self):
        RUNS.clear()
        patcher = mock.patch("core.outbox._queue_delivery", return_value=True)
        self.queue = patcher.start()
        self.addCleanup(patcher.stop)

    def test_only_due_events_are_queued(self):
        now = timezone.now()
        due = [
            event("lost").pk,
            event("lost in Redis", next_attempt_at=now - timedelta(minutes=9)).pk,
            event("process died", state="delivering", lease_until=now - timedelta(seconds=1)).pk,
        ]
        event("later", next_attempt_at=now + timedelta(minutes=5))
        event("being delivered", state="delivering", lease_until=now + timedelta(seconds=60))
        for state in ("delivered", "skipped", "failed", "unclear", "settled"):
            event(state, state=state)

        self.assertEqual(outbox.queue_due(), (3, 3))
        self.assertEqual({call.args[0] for call in self.queue.call_args_list}, set(due))
        self.assertEqual(RUNS, [], "queueing must not deliver")

    def test_bounded(self):
        for n in range(4):
            event(f"n{n}")
        self.assertEqual(outbox.queue_due(limit=2), (2, 2))

    def test_stops_when_the_queue_is_down(self):
        for n in range(3):
            event(f"n{n}")
        self.queue.return_value = False
        self.assertEqual(outbox.queue_due(), (0, 3))
        self.assertEqual(self.queue.call_count, 1)
        self.assertEqual(OutboxEvent.objects.filter(state="pending").count(), 3)
        with self.assertRaisesMessage(CommandError, "3 event(s) stay pending"):
            call_command("outbox_dispatch", stdout=StringIO())

    def test_one_failing_sweep_does_not_stop_the_other(self):
        with mock.patch("core.outbox.queue_due", side_effect=RedisConnectionError("redis://u:pw@host")), \
                mock.patch("assistant.tasks.queue_stale_posts", return_value=2), \
                self.assertLogs("core", "INFO") as logs:
            self.assertEqual(recover_missed_work(), {"index": 2})
        self.assertNotIn("pw@host", "".join(logs.output))

    def test_the_worker_sweeps_with_its_own_maintenance(self):
        worker = mock.MagicMock(spec=RecoveringWorker)
        with mock.patch("rq.Worker.run_maintenance_tasks") as own, \
                mock.patch("core.worker.recover_missed_work", side_effect=RuntimeError("x")) as sweep, \
                mock.patch("core.worker.connections") as connections, self.assertRaises(RuntimeError):
            RecoveringWorker.run_maintenance_tasks(worker)
        own.assert_called_once()
        sweep.assert_called_once()
        connections.close_all.assert_called_once()  # jobs run in forks


class NoSecondDeliveryTests(TestCase):

    def setUp(self):
        RUNS.clear()
        patcher = mock.patch("core.outbox._queue_delivery", return_value=True)
        self.queue = patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_refusal_is_retried(self):
        refused = event("k", ONCE, {"refused": True})
        self.assertEqual(outbox.deliver(refused.pk), "pending")
        refused.refresh_from_db()
        self.assertEqual(refused.last_error, "refused by the provider")
        self.assertGreater(refused.next_attempt_at, timezone.now() + timedelta(seconds=25))
        self.queue.assert_called_with(refused.pk, at=refused.next_attempt_at)
        self.assertEqual(refused.next_attempt_at.microsecond, 0)

    def test_silence_is_not_retried(self):
        silent = event("k", ONCE, {"silent": True})
        with self.assertLogs("security", "WARNING") as security, self.assertLogs("core", "ERROR") as log:
            self.assertEqual(outbox.deliver(silent.pk), "unclear")
        for _ in range(2):
            self.assertIsNone(outbox.deliver(silent.pk))
        self.assertEqual(outbox.queue_due(), (0, 0))
        self.assertEqual(len(RUNS), 1)
        self.assertIn("outbox.unclear", security.output[0])
        self.assertNotIn("synthetic", "".join(security.output + log.output))

    def test_a_dead_process_is_repeated_only_where_harmless(self):
        lost = {"state": "delivering", "attempts": 1, "lease_until": timezone.now() - timedelta(seconds=1)}
        self.assertEqual(outbox.deliver(event("harmless", REPEATABLE, **lost).pk), "delivered")
        self.assertEqual(outbox.deliver(event("visible", ONCE, **lost).pk), "unclear")
        self.assertEqual(len(RUNS), 1)

    def test_a_held_event_is_left_alone(self):
        held = event("k", ONCE, state="delivering", lease_until=timezone.now() + timedelta(seconds=60))
        self.assertIsNone(outbox.deliver(held.pk))
        held.refresh_from_db()
        self.assertEqual(held.state, "delivering")

    def test_an_unknown_kind_is_kept_for_the_version_that_knows_it(self):
        newer = OutboxEvent.objects.create(kind="test.from_the_future", key="k")
        self.assertEqual(outbox.deliver(newer.pk), "pending")
        newer.refresh_from_db()
        self.assertIn("no handler", newer.last_error)

    def test_a_skipped_event_is_put_back_in_line_by_the_same_change(self):
        skipped = event("k", state="skipped", attempts=5, finished_at=timezone.now())
        again, queued = outbox.record(REPEATABLE, "k")
        self.assertEqual((again.pk, queued, again.state, again.finished_at), (skipped.pk, True, "pending", None))
        self.assertGreater(again.max_attempts, again.attempts)
        self.assertEqual(outbox.deliver(again.pk), "delivered")
        self.assertEqual(outbox.record(REPEATABLE, "k")[1], False, "delivered is final")


class OperatorTests(TestCase):

    def setUp(self):
        RUNS.clear()
        patcher = mock.patch("core.outbox._queue_delivery", return_value=True)
        self.queue = patcher.start()
        self.addCleanup(patcher.stop)

    def run_it(self, *args):
        out = StringIO()
        call_command("outbox_dispatch", *args, stdout=out)
        return out.getvalue()

    def test_list_shows_what_stopped(self):
        event("fine", state="delivered")
        self.assertIn("no stopped events", self.run_it("--list"))
        unclear = event("telegram:post:7", ONCE, state="unclear", attempts=1, last_error="TimedOut")
        text = self.run_it("--list")
        for part in (str(unclear.pk), "unclear", "telegram:post:7", "TimedOut"):
            self.assertIn(part, text)
        self.assertIn("stopped, see --list: 1 unclear", self.run_it())

    def test_retry_sends_again_and_is_logged(self):
        stopped = event("k", ONCE, state="failed", attempts=5, finished_at=timezone.now())
        with self.assertLogs("security", "INFO") as logs, self.captureOnCommitCallbacks(execute=True):
            self.run_it("--retry", str(stopped.pk), "--reason", "not in the channel")
        self.queue.assert_called_with(stopped.pk)
        self.assertIn("outbox.retry", logs.output[0])
        self.assertIn("not in the channel", logs.output[0])
        self.assertEqual(outbox.deliver(stopped.pk), "delivered")

    def test_settle_closes_without_sending(self):
        stopped = event("k", ONCE, state="unclear")
        with self.assertLogs("security", "INFO") as logs:
            self.run_it("--settle", str(stopped.pk), "--reason", "it did arrive")
        stopped.refresh_from_db()
        self.assertEqual(stopped.state, "settled")
        self.assertIsNone(outbox.deliver(stopped.pk))
        self.assertEqual(RUNS, [])
        self.assertIn("outbox.settle", logs.output[0])

    def test_only_stopped_events_and_only_with_a_reason(self):
        for state in ("pending", "delivering", "delivered", "skipped", "settled"):
            other = event(state, state=state, lease_until=timezone.now() + timedelta(seconds=60))
            for action in ("--retry", "--settle"):
                with self.subTest(state=state, action=action), self.assertRaises(CommandError):
                    self.run_it(action, str(other.pk), "--reason", "x")
            other.refresh_from_db()
            self.assertEqual(other.state, state)
        stopped = event("k", state="failed")
        with self.assertRaisesMessage(CommandError, "--reason"):
            self.run_it("--retry", str(stopped.pk))

    def test_direct_delivery_needs_the_process_with_the_credentials(self):
        waiting = event("k")
        for service in ("web", "ops", "migrate"):
            with self.subTest(service=service), override_settings(SERVICE=service), self.assertRaises(CommandError):
                self.run_it("--direct")
        waiting.refresh_from_db()
        self.assertEqual((waiting.state, RUNS), ("pending", []))
        with override_settings(SERVICE="worker"):
            self.assertIn("delivered: 1", self.run_it("--direct"))

    def test_the_admin_shows_events_to_superusers_only_and_changes_nothing(self):
        stopped = event("telegram:post:7", ONCE, state="unclear")
        listing = reverse("admin:core_outboxevent_changelist")
        detail = reverse("admin:core_outboxevent_change", args=[stopped.pk])

        staff = User.objects.create_user("deskstaff", password="Str0ng-Test-Passphrase!", is_staff=True)
        staff.user_permissions.add(*Permission.objects.filter(content_type__app_label="core"))
        client, _ = verified(staff)
        self.assertEqual(client.get(listing).status_code, 403)

        root = User.objects.create_superuser("root", "root@example.test", "Str0ng-Test-Passphrase!")
        client, _ = verified(root)
        self.assertContains(client.get(listing), "unclear")
        self.assertEqual(client.get(detail).status_code, 200)
        self.assertEqual(client.post(detail, {"state": "pending"}).status_code, 403)
        for page in (reverse("admin:core_outboxevent_add"), reverse("admin:core_outboxevent_delete", args=[stopped.pk])):
            self.assertEqual(client.get(page).status_code, 403)
        stopped.refresh_from_db()
        self.assertEqual(stopped.state, "unclear")


class DriftTests(TestCase):
    """The role groups are compared with their manifest without changing them."""

    def setUp(self):
        call_command("setup_roles", stdout=StringIO())

    def _drift(self):
        Group.objects.get(name="Author").permissions.add(Permission.objects.get(
            content_type__app_label="users", codename="change_customuser"))

    def test_maintenance_reports_drift_and_leaves_it(self):
        call_command("run_maintenance", "--apply", "--task", "roles", stdout=StringIO())
        self._drift()
        out = StringIO()
        with self.assertRaises(CommandError), self.assertLogs("security", "WARNING") as logs:
            call_command("run_maintenance", "--apply", "--task", "roles", stdout=out)
        self.assertIn("drift in 1 group", out.getvalue())
        self.assertIn("roles.reconcile", "".join(logs.output))
        self.assertTrue(Group.objects.get(name="Author").permissions.filter(codename="change_customuser").exists())

    @override_settings(**GOOD)
    def test_the_start_names_drift_and_stopped_announcements(self):
        out = StringIO()
        call_command("preflight", stdout=out, stderr=StringIO())
        self.assertNotIn("role groups differ", out.getvalue())
        self.assertNotIn("announcement(s)", out.getvalue())

        self._drift()
        OutboxEvent.objects.create(kind=ONCE, key="k", state="unclear")
        out = StringIO()
        call_command("preflight", stdout=out, stderr=StringIO())
        self.assertIn("role groups differ from blog/roles.py (Author)", out.getvalue())
        self.assertIn("1 announcement(s) failed or unclear", out.getvalue())

    @override_settings(**GOOD)
    def test_the_start_names_overdue_maintenance(self):
        def warned():
            out = StringIO()
            call_command("preflight", stdout=out, stderr=StringIO())
            return "no maintenance for more than 7 days" in out.getvalue()

        Session.objects.create(session_key="yesterday", session_data="", expire_date=timezone.now() - timedelta(days=1))
        self.assertFalse(warned())
        Session.objects.create(session_key="long-ago", session_data="", expire_date=timezone.now() - timedelta(days=8))
        self.assertTrue(warned())
        call_command("run_maintenance", "--apply", "--task", "sessions", stdout=StringIO())
        self.assertFalse(warned())


class WorkerProcessTests(TransactionTestCase):
    """The real command with a real Redis, on a queue of its own."""

    def setUp(self):
        if not settings.REDIS_URL:
            self.skipTest("needs Redis (redis test mode)")
        import django_rq

        self.name = f"fh_test_{uuid.uuid4().hex[:8]}"
        overrides = override_settings(
            RQ_JOB_QUEUE=self.name, RQ_QUEUES={self.name: settings.RQ_QUEUES[settings.RQ_JOB_QUEUE]})
        overrides.enable()
        self.addCleanup(overrides.disable)
        self.connection = django_rq.get_connection(self.name)
        self.addCleanup(self._remove_keys)
        # The worker installs its own handlers for these.
        for number in (signal.SIGINT, signal.SIGTERM):
            self.addCleanup(signal.signal, number, signal.getsignal(number))

    def _remove_keys(self):
        queue = jobs.get_queue()
        for job_id in queue.get_job_ids() + queue.failed_job_registry.get_job_ids() \
                + queue.finished_job_registry.get_job_ids() + queue.scheduled_job_registry.get_job_ids():
            self.connection.delete(f"rq:job:{job_id}")
        for key in self.connection.scan_iter(f"rq:*{self.name}*"):
            self.connection.delete(key)

    def _work(self):
        call_command("rqworker", "--burst", "--worker-ttl", "90", verbosity=0)

    def test_an_event_that_never_reached_the_queue_is_delivered(self):
        with mock.patch("core.jobs.get_queue", side_effect=RedisConnectionError("down")), \
                self.assertLogs("core", "WARNING"):
            lost = event("written while Redis was down")
        self.assertEqual(jobs.get_queue().count, 0)

        self._work()

        lost.refresh_from_db()
        self.assertEqual((lost.state, lost.attempts), ("delivered", 1))

    def test_a_retry_is_due_when_its_job_comes(self):
        """The queue keeps whole seconds. With a fraction in the event's own
        time the job came too early, did nothing, and the announcement waited
        for the next sweep (V-15)."""
        refused = event("k", ONCE, {"refused": True})
        self.assertEqual(outbox.deliver(refused.pk), "pending")
        refused.refresh_from_db()
        registry = jobs.get_queue().scheduled_job_registry
        (job_id,) = registry.get_job_ids()
        comes_at = registry.get_scheduled_time(job_id)
        self.assertEqual(comes_at, refused.next_attempt_at)
        with mock.patch("django.utils.timezone.now", return_value=comes_at):
            outbox.deliver(refused.pk)
        refused.refresh_from_db()
        self.assertEqual(refused.attempts, 2)

    def test_it_runs_allowlisted_jobs_only(self):
        waiting = event("k")  # queued on commit, as in production
        self.assertEqual(jobs.get_queue().count, 1)
        refused = jobs.get_queue().enqueue("os.getcwd")

        self._work()

        waiting.refresh_from_db()
        self.assertEqual(waiting.state, "delivered")
        self.assertEqual(refused.get_status(refresh=True), "failed")

    def test_a_pickled_job_on_the_queue_is_not_loaded(self):
        import os
        import pickle
        import tempfile
        import zlib

        marker = os.path.join(tempfile.mkdtemp(), "ran")

        class Evil:
            def __reduce__(self):
                return (open, (marker, "w"))

        job = jobs.get_queue().enqueue("core.outbox.deliver_event_job", 1)
        self.connection.hset(f"rq:job:{job.id}", "data", zlib.compress(pickle.dumps(Evil())))

        self._work()

        self.assertFalse(os.path.exists(marker))
        self.assertEqual(job.get_status(refresh=True), "failed")
