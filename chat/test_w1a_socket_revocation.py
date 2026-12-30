"""
W1-A regression tests for TM-02 (persistent WebSocket identity bypasses
session policy).

They drive the real consumers over a WebSocket with real database sessions
and the configured channel layer (in-memory, or Redis with the W0 ACL users
when REDIS_URL is set), and observe only what a client or the database would
see, so the same tests run before and after the remediation.
"""
import asyncio
import importlib
import time
from datetime import timedelta
from unittest import mock

from asgiref.sync import sync_to_async
from channels.layers import get_channel_layer
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.sessions.backends.db import SessionStore
from django.contrib.sessions.models import Session
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django_otp.plugins.otp_totp.models import TOTPDevice

from users.middleware import LAST_ACTIVITY_SESSION_KEY

from .consumers import CLOSE_UNAUTHORISED
from .models import ChatMessage, ChatSession
from .services import SUPPORT_GROUP
from .socket_testing import connect, logged_in_session

User = get_user_model()

# How long a test waits for something that must happen "immediately".
IMMEDIATE = 2.0


async def next_close(communicator, timeout):
    """Wait for the socket to be closed; returns (close code, the messages
    delivered before it). Raises TimeoutError if it stays open."""
    delivered = []
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise asyncio.TimeoutError
        output = await communicator.receive_output(timeout=remaining)
        if output["type"] == "websocket.close":
            return output.get("code"), delivered
        delivered.append(output)


async def stays_open(communicator, seconds):
    """True if nothing at all (no close, no message) arrives in `seconds`.
    Unlike receive_output, receive_nothing leaves the application running."""
    return await communicator.receive_nothing(timeout=seconds, interval=0.05)


def last_activity(session_key):
    return SessionStore(session_key).get(LAST_ACTIVITY_SESSION_KEY)


def set_last_activity(session_key, value):
    store = SessionStore(session_key)
    store[LAST_ACTIVITY_SESSION_KEY] = value
    store.save()


def silently_expire(session_key):
    """End a session without any signal (as a bulk update or an external
    process would), so only a periodic re-check can notice."""
    Session.objects.filter(session_key=session_key).update(
        expire_date=timezone.now() - timedelta(seconds=1)
    )


def http_logout(session_key):
    client = Client()
    client.cookies[settings.SESSION_COOKIE_NAME] = session_key
    return client.post(reverse("logout"))


def fresh_channel_layer():
    """channels_redis keeps asyncio locks on the layer object, and every async
    test runs in its own event loop, so a socket left mid-receive by one test
    would leave a lock bound to a dead loop for the next. Production has one
    loop per process; tests get a fresh layer each."""
    from channels.layers import channel_layers

    channel_layers.backends.clear()


class SocketTestCase(TransactionTestCase):
    def setUp(self):
        fresh_channel_layer()
        self.addCleanup(fresh_channel_layer)
        self.visitor = User.objects.create_user(username="w1a-visitor", password="Synthetic-Visitor-1!")
        self.agent = User.objects.create_user(username="w1a-agent", password="Synthetic-Agent-1!", role="editor")
        self.device = TOTPDevice.objects.create(user=self.agent, name="w1a", confirmed=True)
        self.chat = ChatSession.objects.create(visitor=self.visitor, visitor_name="w1a-visitor", agent=self.agent)
        self.room = f"/ws/chat/{self.chat.id}/"

    async def open_visitor(self):
        session = await sync_to_async(logged_in_session)(self.visitor)
        communicator, connected = await connect(self.room, session)
        self.assertTrue(connected)
        return communicator, session

    async def open_agent(self, path="/ws/chat/support/"):
        session = await sync_to_async(logged_in_session)(self.agent, otp_device=self.device)
        communicator, connected = await connect(path, session)
        self.assertTrue(connected)
        if path == "/ws/chat/support/":
            await communicator.receive_json_from(timeout=IMMEDIATE)  # initial unread count
        return communicator, session

    async def broadcast_to_room(self, body):
        await get_channel_layer().group_send(
            f"chat_{self.chat.id}",
            {"type": "chat.message", "session_id": self.chat.id, "message": body,
             "sender_name": "w1a-agent", "is_staff_message": True, "timestamp": "t"},
        )


@override_settings(WEBSOCKET_REVALIDATE_SECONDS=30)
class ImmediateRevocationTests(SocketTestCase):
    """Revocation events close idle sockets at once, well inside the 30 s
    fallback interval configured here."""

    async def assert_closed_now(self, communicator):
        code, delivered = await next_close(communicator, IMMEDIATE)
        self.assertEqual(code, CLOSE_UNAUTHORISED)
        return delivered

    async def test_http_logout_closes_an_idle_socket(self):
        communicator, session = await self.open_visitor()
        response = await sync_to_async(http_logout)(session.session_key)
        self.assertEqual(response.status_code, 302)
        await self.assert_closed_now(communicator)

    async def test_logout_closes_a_receiving_socket_before_its_next_broadcast(self):
        communicator, session = await self.open_visitor()
        await sync_to_async(http_logout)(session.session_key)
        await self.broadcast_to_room("after logout")
        delivered = await self.assert_closed_now(communicator)
        self.assertNotIn("after logout", str(delivered))

    async def test_password_change_elsewhere(self):
        communicator, _ = await self.open_visitor()

        def change():
            self.visitor.set_password("Synthetic-Changed-2!")
            self.visitor.save()

        await sync_to_async(change)()
        await self.assert_closed_now(communicator)

    async def test_account_deactivation(self):
        communicator, _ = await self.open_visitor()
        self.visitor.is_active = False
        await sync_to_async(self.visitor.save)()
        await self.assert_closed_now(communicator)

    async def test_staff_demotion_closes_the_support_inbox(self):
        inbox, _ = await self.open_agent()
        self.agent.role = "reader"
        await sync_to_async(self.agent.save)()
        await get_channel_layer().group_send(SUPPORT_GROUP, {"type": "chat.notify", "message": "staff only"})
        delivered = await self.assert_closed_now(inbox)
        self.assertNotIn("staff only", str(delivered))

    async def test_staff_demotion_closes_the_staff_room_socket(self):
        room, _ = await self.open_agent(self.room)
        self.agent.role = "reader"
        await sync_to_async(self.agent.save)()
        await self.assert_closed_now(room)

    async def test_two_factor_reset_closes_verified_staff_sockets(self):
        inbox, _ = await self.open_agent()
        await sync_to_async(self.device.delete)()
        await self.assert_closed_now(inbox)

    async def test_single_session_replacement(self):
        inbox, _ = await self.open_agent()
        # The password alone, entered elsewhere, does not close it (12-E).
        await sync_to_async(logged_in_session)(self.agent)
        self.assertTrue(await stays_open(inbox, 1.0))
        # A fresh login of this editor elsewhere evicts the old session.
        await sync_to_async(logged_in_session)(self.agent, otp_device=self.device)
        await self.assert_closed_now(inbox)

    async def test_unrelated_changes_leave_valid_sockets_open(self):
        communicator, _ = await self.open_visitor()
        self.visitor.bio = "unrelated"
        await sync_to_async(self.visitor.save)()
        other = await sync_to_async(User.objects.create_user)(username="w1a-other", password="Synthetic-Other-1!")
        other.is_active = False
        await sync_to_async(other.save)()
        self.assertTrue(await stays_open(communicator, 1.0))
        await self.broadcast_to_room("still here")
        self.assertEqual((await communicator.receive_json_from(timeout=IMMEDIATE))["message"], "still here")
        await communicator.disconnect()


@override_settings(WEBSOCKET_REVALIDATE_SECONDS=1)
class PeriodicRevalidationTests(SocketTestCase):
    """Changes no signal reports are still enforced within the interval
    (1 s here; 30 s by default)."""

    async def test_idle_socket_closes_within_the_interval(self):
        communicator, session = await self.open_visitor()
        await sync_to_async(silently_expire)(session.session_key)
        started = time.monotonic()
        code, _ = await next_close(communicator, 3.0)
        self.assertEqual(code, CLOSE_UNAUTHORISED)
        self.assertLess(time.monotonic() - started, 2.5)

    async def test_no_broadcast_reaches_a_revoked_socket_after_the_interval(self):
        communicator, session = await self.open_visitor()
        await sync_to_async(silently_expire)(session.session_key)
        await asyncio.sleep(1.5)
        await self.broadcast_to_room("too late")
        code, delivered = await next_close(communicator, IMMEDIATE)
        self.assertEqual(code, CLOSE_UNAUTHORISED)
        self.assertNotIn("too late", str(delivered))

    async def test_revoked_sending_socket_cannot_post(self):
        communicator, session = await self.open_visitor()
        await sync_to_async(silently_expire)(session.session_key)
        await communicator.send_json_to({"message": "after revocation"})
        code, _ = await next_close(communicator, IMMEDIATE)
        self.assertEqual(code, CLOSE_UNAUTHORISED)
        self.assertFalse(await ChatMessage.objects.filter(body="after revocation").aexists())

    async def test_inactivity_timeout_reaches_a_passive_socket(self):
        communicator, session = await self.open_visitor()
        await sync_to_async(set_last_activity)(session.session_key, time.time() - 10_000)
        code, _ = await next_close(communicator, 3.0)
        self.assertEqual(code, CLOSE_UNAUTHORISED)
        self.assertFalse(await sync_to_async(Session.objects.filter(pk=session.session_key).exists)())

    async def test_valid_socket_keeps_working_across_rechecks(self):
        communicator, _ = await self.open_visitor()
        await asyncio.sleep(2.5)
        await communicator.send_json_to({"message": "hello"})
        self.assertEqual((await communicator.receive_json_from(timeout=IMMEDIATE))["message"], "hello")
        await communicator.disconnect()

    async def test_channel_layer_failure_does_not_block_logout(self):
        """Selected failure behaviour: if the revocation event cannot be
        sent (Redis down), logout still succeeds and the socket is closed by
        the periodic re-check."""
        communicator, session = await self.open_visitor()
        layer = get_channel_layer()
        real_group_send = layer.group_send

        async def failing_group_send(group, message):
            if group.startswith("fh-"):
                raise ConnectionError("channel layer unavailable (test)")
            return await real_group_send(group, message)

        with mock.patch.object(layer, "group_send", side_effect=failing_group_send):
            response = await sync_to_async(http_logout)(session.session_key)
            self.assertEqual(response.status_code, 302)
            code, _ = await next_close(communicator, 3.0)
        self.assertEqual(code, CLOSE_UNAUTHORISED)

    async def test_connections_leave_no_background_tasks_behind(self):
        baseline = len(asyncio.all_tasks())
        for _ in range(3):
            communicator, _ = await self.open_visitor()
            await communicator.disconnect()
        await asyncio.sleep(0.1)
        self.assertLessEqual(len(asyncio.all_tasks()), baseline)


class _FastMonotonic:
    """Stands in for the `time` module inside chat.consumers only: every
    reading is 31 s after the last, so each outbound event re-checks the
    session instead of trusting an earlier check."""

    def __init__(self):
        self.value = time.monotonic()

    def monotonic(self):
        self.value += 31
        return self.value


class SessionLifetimeTests(SocketTestCase):
    """Only a valid inbound message is activity. Opening a socket, idling and
    receiving broadcasts must not keep a session alive."""

    OLD = 200  # seconds ago: past the 60 s refresh step, inside the 300 s timeout

    async def aged_visitor_session(self):
        session = await sync_to_async(logged_in_session)(self.visitor)
        stamp = time.time() - self.OLD
        await sync_to_async(set_last_activity)(session.session_key, stamp)
        return session, stamp

    async def test_opening_a_socket_does_not_extend_the_session(self):
        session, stamp = await self.aged_visitor_session()
        communicator, connected = await connect(self.room, session)
        self.assertTrue(connected)
        self.assertEqual(await sync_to_async(last_activity)(session.session_key), stamp)
        await communicator.disconnect()

    async def test_receiving_broadcasts_does_not_extend_the_session(self):
        communicator, session = await self.open_visitor()
        stamp = time.time() - self.OLD
        await sync_to_async(set_last_activity)(session.session_key, stamp)
        with mock.patch("chat.consumers.time", _FastMonotonic()):
            for i in range(3):
                await self.broadcast_to_room(f"broadcast {i}")
                await communicator.receive_json_from(timeout=IMMEDIATE)
        self.assertEqual(await sync_to_async(last_activity)(session.session_key), stamp)
        await communicator.disconnect()

    async def test_invalid_messages_do_not_extend_the_session(self):
        communicator, session = await self.open_visitor()
        stamp = time.time() - self.OLD
        await sync_to_async(set_last_activity)(session.session_key, stamp)
        for raw in ("not json", "[1, 2]", '{"message": 5}', '{"message": "   "}', "{}"):
            await communicator.send_to(text_data=raw)
        await asyncio.sleep(0.5)
        self.assertEqual(await sync_to_async(last_activity)(session.session_key), stamp)
        await communicator.disconnect()

    async def test_rejected_message_to_a_closed_chat_does_not_extend_the_session(self):
        communicator, session = await self.open_visitor()
        stamp = time.time() - self.OLD
        await sync_to_async(set_last_activity)(session.session_key, stamp)
        await ChatSession.objects.filter(pk=self.chat.pk).aupdate(status="closed")
        await communicator.send_json_to({"message": "into the void"})
        await asyncio.sleep(0.5)
        self.assertEqual(await sync_to_async(last_activity)(session.session_key), stamp)
        await communicator.disconnect()

    async def test_a_valid_message_is_activity(self):
        communicator, session = await self.open_visitor()
        stamp = time.time() - self.OLD
        await sync_to_async(set_last_activity)(session.session_key, stamp)
        await communicator.send_json_to({"message": "typing away"})
        await communicator.receive_json_from(timeout=IMMEDIATE)
        self.assertGreater(await sync_to_async(last_activity)(session.session_key), stamp + 100)
        await communicator.disconnect()


class ConcurrentSessionWriteTests(SocketTestCase):
    """A socket's activity write must not overwrite what an HTTP request
    wrote to the same session meanwhile, nor recreate a deleted session."""

    def during_the_socket_check(self, action):
        """Run `action(session_key)` while the socket is checking the
        session: after it has read the row, before it writes anything."""
        from users import twofactor

        real = twofactor.session_passes_two_factor
        fired = []

        def hooked(user, session):
            if not fired:
                fired.append(1)
                action(session.session_key)
            return real(user, session)

        patches = []
        # Wherever the socket's check imports the 2FA rule from: before the
        # remediation chat.permissions, after it users.session_policy.
        for target in ("chat.permissions", "users.session_policy"):
            try:
                module = importlib.import_module(target)
            except ImportError:
                continue
            if hasattr(module, "session_passes_two_factor"):
                patches.append(mock.patch.object(module, "session_passes_two_factor", hooked))
        return patches

    async def send_with(self, action):
        communicator, session = await self.open_visitor()
        await sync_to_async(set_last_activity)(session.session_key, time.time() - 200)
        patches = self.during_the_socket_check(action)
        for patch in patches:
            patch.start()
        try:
            await communicator.send_json_to({"message": "concurrent"})
            await asyncio.sleep(0.7)
        finally:
            for patch in patches:
                patch.stop()
        return communicator, session

    async def test_concurrent_http_write_survives(self):
        def http_write(key):
            store = SessionStore(key)
            store["w1a_http_marker"] = "kept"
            store.save()

        communicator, session = await self.send_with(http_write)
        self.assertEqual(await sync_to_async(lambda: SessionStore(session.session_key).get("w1a_http_marker"))(), "kept")
        await communicator.disconnect()

    async def test_deleted_session_is_not_recreated(self):
        communicator, session = await self.send_with(lambda key: Session.objects.filter(pk=key).delete())
        self.assertFalse(await sync_to_async(Session.objects.filter(pk=session.session_key).exists)())


class ConsistencyWithHttpTests(SocketTestCase):
    """The socket admits a session exactly when HTTP does."""

    async def http_allows(self, session_key):
        def fetch():
            client = Client()
            client.cookies[settings.SESSION_COOKIE_NAME] = session_key
            return client.get(reverse("profile")).status_code == 200
        return await sync_to_async(fetch)()

    async def check(self, user, *, otp=None, mutate=None):
        session = await sync_to_async(logged_in_session)(user, otp_device=otp)
        if mutate:
            await sync_to_async(mutate)(session.session_key)
        path = "/ws/chat/support/" if user.role == "editor" else self.room
        communicator, socket_allowed = await connect(path, session)
        if socket_allowed:
            await communicator.disconnect()
        # Check HTTP second: an allowed HTTP request counts as activity.
        self.assertEqual(socket_allowed, await self.http_allows(session.session_key))
        return socket_allowed

    async def test_matrix(self):
        self.assertTrue(await self.check(self.visitor))
        self.assertTrue(await self.check(self.agent, otp=self.device))
        self.assertFalse(await self.check(self.agent))  # password only: MFA pending
        self.assertFalse(await self.check(
            self.visitor, mutate=lambda key: set_last_activity(key, time.time() - 10_000)))
        self.assertFalse(await self.check(self.visitor, mutate=silently_expire))

    async def test_anonymous_and_wrong_owner_are_refused(self):
        _, connected = await connect(self.room, SessionStore())
        self.assertFalse(connected)
        stranger = await sync_to_async(User.objects.create_user)(username="w1a-stranger", password="Synthetic-S-1!")
        session = await sync_to_async(logged_in_session)(stranger)
        _, connected = await connect(self.room, session)
        self.assertFalse(connected)
        _, connected = await connect("/ws/chat/support/", session)
        self.assertFalse(connected)
