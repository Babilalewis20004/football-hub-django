"""
W1-A-R3: a socket's background session re-check (AuthorisedSocketMixin.
_revalidate_periodically) ends with its consumer on every termination path,
and the consumer's own exception or cancellation still propagates.

Before this change only disconnect() stopped the task. Channels never calls
disconnect() when a consumer dies by exception or is cancelled, so the task
went on reading the session every WEBSOCKET_REVALIDATE_SECONDS and kept the
dead consumer alive (R2-1).

"Polling" below is counted at the session read the task makes
(chat.consumers.socket_session_user), with the interval shortened.
Runs with either channel layer; the Redis suite runs it against Redis.
"""
import asyncio
import time
from contextlib import contextmanager
from unittest import mock

from asgiref.sync import sync_to_async
from channels.layers import get_channel_layer
from channels.routing import URLRouter
from channels.testing import WebsocketCommunicator
from django.contrib.auth import get_user_model
from django.test import TransactionTestCase, override_settings

from . import consumers
from .consumers import CLOSE_UNAUTHORISED, AuthorisedSocketMixin, ChatConsumer
from .models import ChatSession
from .routing import websocket_urlpatterns
from .socket_testing import connect, logged_in_session
from .test_w1a_socket_revocation import (
    IMMEDIATE, fresh_channel_layer, http_logout, next_close, silently_expire,
)

User = get_user_model()

INTERVAL = 0.2          # seconds between background re-checks in these tests
QUIET = 5 * INTERVAL    # long enough for several re-checks, had any survived


def revalidation_tasks():
    return [t for t in asyncio.all_tasks()
            if "_revalidate_periodically" in getattr(t.get_coro(), "__qualname__", "")]


async def wait_for_revalidation_tasks(count, timeout=IMMEDIATE):
    deadline = time.monotonic() + timeout
    while len(revalidation_tasks()) != count and time.monotonic() < deadline:
        await asyncio.sleep(0.02)
    return len(revalidation_tasks())


@contextmanager
def counting_session_reads():
    with mock.patch.object(consumers, "socket_session_user", wraps=consumers.socket_session_user) as reads:
        yield reads


@override_settings(WEBSOCKET_REVALIDATE_SECONDS=INTERVAL)
class TaskLifecycleTests(TransactionTestCase):
    def setUp(self):
        fresh_channel_layer()
        self.addCleanup(fresh_channel_layer)
        self.visitor = User.objects.create_user(username="r3-visitor")
        self.chat = ChatSession.objects.create(visitor=self.visitor, visitor_name="r3-visitor")
        self.room = f"/ws/chat/{self.chat.id}/"

    async def open_socket(self):
        session = await sync_to_async(logged_in_session)(self.visitor)
        communicator, connected = await connect(self.room, session)
        self.assertTrue(connected)
        self.assertEqual(await wait_for_revalidation_tasks(1), 1)
        return communicator, session

    async def crash(self, communicator):
        """An event no handler accepts makes dispatch raise, as a lost
        channel-layer connection does; Channels then ends the consumer
        without calling disconnect()."""
        await get_channel_layer().group_send(f"chat_{self.chat.id}", {"type": "r3.no.such.handler"})
        with self.assertRaisesRegex(ValueError, "No handler for message type"):
            await communicator.receive_output(timeout=IMMEDIATE)

    async def assert_polling_stopped(self, reads):
        self.assertEqual(await wait_for_revalidation_tasks(0), 0)
        before = reads.call_count
        await asyncio.sleep(QUIET)
        self.assertEqual(reads.call_count, before, "the session is still being polled")
        self.assertEqual(revalidation_tasks(), [])

    # --- termination paths -------------------------------------------------

    async def test_normal_disconnect(self):
        with counting_session_reads() as reads:
            communicator, _ = await self.open_socket()
            await asyncio.sleep(2 * INTERVAL)
            self.assertGreater(reads.call_count, 1)  # the task was polling
            await communicator.disconnect()
            await self.assert_polling_stopped(reads)

    async def test_consumer_crash_propagates_and_stops_polling(self):
        with counting_session_reads() as reads:
            communicator, _ = await self.open_socket()
            await self.crash(communicator)
            self.assertTrue(communicator.future.done())
            self.assertIsInstance(communicator.future.exception(), ValueError)
            await self.assert_polling_stopped(reads)

    async def test_cancellation_while_connected_propagates_and_stops_polling(self):
        with counting_session_reads() as reads:
            communicator, _ = await self.open_socket()
            communicator.future.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await communicator.future
            await self.assert_polling_stopped(reads)

    async def test_cancellation_during_startup_after_the_watch_started(self):
        """Cancelled inside connect(), just after the re-check task exists."""
        started = asyncio.Event()
        original = AuthorisedSocketMixin._start_session_watch

        async def start_then_hang(consumer, user):
            await original(consumer, user)
            started.set()
            await asyncio.Event().wait()  # connect() never returns

        with counting_session_reads() as reads, \
                mock.patch.object(AuthorisedSocketMixin, "_start_session_watch", start_then_hang):
            session = await sync_to_async(logged_in_session)(self.visitor)
            communicator, connected = await connect(self.room, session)
            self.assertTrue(connected)  # accept() precedes the watch
            await asyncio.wait_for(started.wait(), IMMEDIATE)
            self.assertEqual(len(revalidation_tasks()), 1)
            communicator.future.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await communicator.future
            await self.assert_polling_stopped(reads)

    async def test_cancellation_during_startup_before_accept(self):
        """As when the server gives up on a slow handshake."""
        async def hang(*args, **kwargs):
            await asyncio.Event().wait()

        with counting_session_reads() as reads, mock.patch.object(ChatConsumer, "_get_session", hang):
            session = await sync_to_async(logged_in_session)(self.visitor)
            communicator = WebsocketCommunicator(URLRouter(websocket_urlpatterns), self.room)
            communicator.scope["session"] = session
            with self.assertRaises(asyncio.TimeoutError):
                await communicator.connect(timeout=0.5)  # times out and cancels the app
            self.assertTrue(communicator.future.cancelled())
            await self.assert_polling_stopped(reads)

    async def test_logout_closes_now_and_stops_polling(self):
        with counting_session_reads() as reads:
            communicator, session = await self.open_socket()
            await sync_to_async(http_logout)(session.session_key)
            code, _ = await next_close(communicator, IMMEDIATE)
            self.assertEqual(code, CLOSE_UNAUTHORISED)
            await communicator.disconnect()
            await self.assert_polling_stopped(reads)

    async def test_silent_revocation_still_closes_within_the_interval(self):
        with counting_session_reads() as reads:
            communicator, session = await self.open_socket()
            await sync_to_async(silently_expire)(session.session_key)
            code, _ = await next_close(communicator, 3 * INTERVAL)
            self.assertEqual(code, CLOSE_UNAUTHORISED)
            await communicator.disconnect()
            await self.assert_polling_stopped(reads)

    # --- repetition ----------------------------------------------------------

    async def test_repeated_connect_and_disconnect(self):
        with counting_session_reads() as reads:
            baseline = len(asyncio.all_tasks())
            for _ in range(25):
                communicator, _ = await self.open_socket()
                await communicator.disconnect()
            await self.assert_polling_stopped(reads)
            self.assertLessEqual(len(asyncio.all_tasks()), baseline)

    async def test_repeated_consumer_failures(self):
        with counting_session_reads() as reads:
            for _ in range(10):
                communicator, _ = await self.open_socket()
                await self.crash(communicator)
            await self.assert_polling_stopped(reads)

    async def test_other_sockets_keep_their_checks_when_one_crashes(self):
        """Ending one consumer leaves other consumers' re-checks running."""
        other_chat = await sync_to_async(ChatSession.objects.create)(visitor=self.visitor, visitor_name="r3-other")
        first, session = await self.open_socket()
        second, connected = await connect(f"/ws/chat/{other_chat.id}/", session)
        self.assertTrue(connected)
        self.assertEqual(await wait_for_revalidation_tasks(2), 2)
        await self.crash(first)  # only the first chat's room gets the bad event
        self.assertEqual(await wait_for_revalidation_tasks(1), 1)
        self.assertTrue(await second.receive_nothing(timeout=3 * INTERVAL))  # still open and checking
        self.assertEqual(len(revalidation_tasks()), 1)
        await second.disconnect()
        self.assertEqual(await wait_for_revalidation_tasks(0), 0)


class EndRevalidationUnitTests(TransactionTestCase):
    """AuthorisedSocketMixin._end_revalidation on its own."""

    def consumer_with(self, task):
        consumer = ChatConsumer()
        consumer._revalidation_task = task
        return consumer

    async def test_cancels_waits_and_is_idempotent(self):
        task = asyncio.create_task(asyncio.sleep(60))
        consumer = self.consumer_with(task)
        await consumer._end_revalidation()
        self.assertTrue(task.cancelled())
        self.assertIsNone(consumer._revalidation_task)
        await consumer._end_revalidation()  # second call: nothing to do
        self.assertIsNone(consumer._revalidation_task)

    async def test_wait_is_bounded_if_the_task_ignores_cancellation(self):
        release = asyncio.Event()

        async def stubborn():
            while not release.is_set():
                try:
                    await asyncio.sleep(10)
                except asyncio.CancelledError:
                    continue

        task = asyncio.create_task(stubborn())
        await asyncio.sleep(0)
        consumer = self.consumer_with(task)
        try:
            with mock.patch.object(consumers, "REVALIDATION_STOP_TIMEOUT", 0.2), \
                    self.assertLogs("security", "WARNING") as logs:
                started = time.monotonic()
                await consumer._end_revalidation()
                self.assertLess(time.monotonic() - started, 1.0)
            self.assertIn("did not stop", logs.output[0])
        finally:
            # Let the task end even if the test failed, or the event loop's
            # own shutdown would wait on it for ever.
            release.set()
            task.cancel()
            await asyncio.wait({task}, timeout=11)

    async def test_task_failure_is_collected_not_raised(self):
        async def fails():
            raise RuntimeError("boom")

        task = asyncio.create_task(fails())
        await asyncio.sleep(0)
        consumer = self.consumer_with(task)
        await consumer._end_revalidation()  # does not raise
        self.assertIsInstance(task.exception(), RuntimeError)

    async def test_never_cancels_the_calling_task(self):
        consumer = ChatConsumer()

        async def inside():
            consumer._revalidation_task = asyncio.current_task()
            await consumer._end_revalidation()
            return "finished"

        self.assertEqual(await asyncio.create_task(inside()), "finished")

    async def test_stop_session_watch_twice(self):
        consumer = ChatConsumer()
        consumer.channel_layer = get_channel_layer()
        consumer.channel_name = await consumer.channel_layer.new_channel()
        consumer._auth_groups = ("r3-a", "r3-b")
        consumer._revalidation_task = asyncio.create_task(asyncio.sleep(60))
        await consumer._stop_session_watch()
        await consumer._stop_session_watch()
        self.assertEqual(consumer._auth_groups, ())
        self.assertIsNone(consumer._revalidation_task)
