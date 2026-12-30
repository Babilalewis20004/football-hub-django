"""
W1-A-R1 (TM-02): revocation under concurrency and failure, through the real
ASGI stack where it matters (origin validation, cookie sessions).
"""
import asyncio
import time
from unittest import mock

from asgiref.sync import sync_to_async
from channels.layers import get_channel_layer
from channels.testing import WebsocketCommunicator
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.db import transaction
from django.test import TransactionTestCase, override_settings
from django_otp.plugins.otp_totp.models import TOTPDevice

from config.asgi import application

from .consumers import CLOSE_UNAUTHORISED
from .models import ChatMessage, ChatSession
from .socket_testing import connect, logged_in_session
from .test_w1a_socket_revocation import IMMEDIATE, fresh_channel_layer, http_logout, next_close, stays_open

User = get_user_model()


class Rollback(Exception):
    pass


class R1SocketTestCase(TransactionTestCase):
    def setUp(self):
        fresh_channel_layer()
        self.addCleanup(fresh_channel_layer)
        self.visitor = User.objects.create_user(username="r1-visitor", password="Synthetic-R1-v!")
        self.agent = User.objects.create_user(username="r1-agent", password="Synthetic-R1-a!", role="editor")
        self.device = TOTPDevice.objects.create(user=self.agent, name="r1", confirmed=True)
        self.chat = ChatSession.objects.create(visitor=self.visitor, visitor_name="r1-visitor", agent=self.agent)
        self.room = f"/ws/chat/{self.chat.id}/"

    async def open_agent_room(self):
        session = await sync_to_async(logged_in_session)(self.agent, otp_device=self.device)
        communicator, connected = await connect(self.room, session)
        self.assertTrue(connected)
        return communicator, session


@override_settings(WEBSOCKET_REVALIDATE_SECONDS=30)
class CommittedVersusRolledBackTests(R1SocketTestCase):
    """Revocation events are sent only once the change commits."""

    async def test_rolled_back_demotion_keeps_the_socket(self):
        room, _ = await self.open_agent_room()

        def demote_then_roll_back():
            with transaction.atomic():
                self.agent.role = "reader"
                self.agent.save()
                raise Rollback

        with self.assertRaises(Rollback):
            await sync_to_async(demote_then_roll_back)()
        self.assertTrue(await stays_open(room, 1.0))
        await room.send_json_to({"message": "still staff"})
        self.assertEqual((await room.receive_json_from(timeout=IMMEDIATE))["message"], "still staff")
        await room.disconnect()

    async def test_rolled_back_session_deletion_keeps_the_socket(self):
        room, session = await self.open_agent_room()

        def delete_then_roll_back():
            with transaction.atomic():
                Session.objects.filter(pk=session.session_key).delete()
                raise Rollback

        with self.assertRaises(Rollback):
            await sync_to_async(delete_then_roll_back)()
        self.assertTrue(await stays_open(room, 1.0))
        await room.disconnect()

    async def test_committed_demotion_inside_a_transaction_closes_after_commit(self):
        room, _ = await self.open_agent_room()
        committed_at = []

        def demote_in_transaction():
            with transaction.atomic():
                self.agent.role = "reader"
                self.agent.save()
                time.sleep(0.5)  # the event must wait for the commit
            committed_at.append(time.monotonic())

        await sync_to_async(demote_in_transaction)()
        code, _ = await next_close(room, IMMEDIATE)
        self.assertEqual(code, CLOSE_UNAUTHORISED)


@override_settings(WEBSOCKET_REVALIDATE_SECONDS=30)
class ChangesDuringActivityTests(R1SocketTestCase):
    """A socket that is busy sending when its user's role or 2FA changes."""

    async def flood_until_closed(self, room, change):
        """Keep sending (under the consumer's 20-per-10 s flood limit) while
        `change` commits; returns the close code and when the change was
        committed."""

        async def sender():
            for i in range(12):
                try:
                    await room.send_json_to({"message": f"busy {i}"})
                except Exception:  # the application has finished
                    return
                await asyncio.sleep(0.6)

        sender_task = asyncio.create_task(sender())
        await asyncio.sleep(1.0)  # a couple of messages accepted first
        await sync_to_async(change)()
        changed_at = time.time()
        code, _ = await next_close(room, IMMEDIATE + 2)
        sender_task.cancel()
        self.assertGreaterEqual(
            await ChatMessage.objects.filter(sender=self.agent).acount(), 1, "nothing was sent before the change",
        )
        return code, changed_at

    async def assert_no_messages_after(self, changed_at, grace=0.5):
        late = await ChatMessage.objects.filter(
            sender=self.agent, created_at__gt=self.aware(changed_at + grace),
        ).acount()
        self.assertEqual(late, 0)

    @staticmethod
    def aware(ts):
        from datetime import datetime, timezone as dt_timezone
        return datetime.fromtimestamp(ts, tz=dt_timezone.utc)

    async def test_demotion_while_sending(self):
        room, _ = await self.open_agent_room()

        def demote():
            self.agent.role = "reader"
            self.agent.save()

        code, changed_at = await self.flood_until_closed(room, demote)
        self.assertEqual(code, CLOSE_UNAUTHORISED)
        await self.assert_no_messages_after(changed_at)

    async def test_two_factor_reset_while_sending(self):
        room, _ = await self.open_agent_room()
        code, changed_at = await self.flood_until_closed(room, self.device.delete)
        self.assertEqual(code, CLOSE_UNAUTHORISED)
        await self.assert_no_messages_after(changed_at)


class ChannelLayerOutageTests(R1SocketTestCase):
    """At the default 30 s interval: with every revocation event lost (the
    channel layer down for them), an unauthorized socket still closes
    within 30 seconds of the logout."""

    async def test_logout_with_events_failing_closes_within_30_seconds(self):
        self.assertEqual(getattr(settings, "WEBSOCKET_REVALIDATE_SECONDS", 30), 30)
        session = await sync_to_async(logged_in_session)(self.visitor)
        room, connected = await connect(self.room, session)
        self.assertTrue(connected)
        layer = get_channel_layer()
        real = layer.group_send

        async def failing(group, message):
            if group.startswith("fh-"):
                raise ConnectionError("channel layer unavailable (test)")
            return await real(group, message)

        with mock.patch.object(layer, "group_send", side_effect=failing):
            started = time.monotonic()
            response = await sync_to_async(http_logout)(session.session_key)
            self.assertEqual(response.status_code, 302)
            code, delivered = await next_close(room, 33)
            elapsed = time.monotonic() - started
        self.assertEqual(code, CLOSE_UNAUTHORISED)
        self.assertLessEqual(elapsed, 30.5)


class AsgiStackTests(R1SocketTestCase):
    """Through config.asgi.application: origin validation, cookie session
    middleware and object authorization are all still in force."""

    def setUp(self):
        super().setUp()
        # config.asgi read ALLOWED_HOSTS when it was first imported, before the
        # test runner added "testserver": use a host the origin check allows.
        allowed = application.application_mapping["websocket"].allowed_origins
        self.host = next(h for h in allowed if h != "*" and not h.startswith("."))
        self.same_origin = f"http://{self.host}"

    async def handshake(self, path, *, origin, session_key=None):
        headers = [(b"host", self.host.encode()), (b"origin", origin.encode())]
        if session_key:
            headers.append((b"cookie", f"{settings.SESSION_COOKIE_NAME}={session_key}".encode()))
        communicator = WebsocketCommunicator(application, path, headers=headers)
        connected, _ = await communicator.connect()
        if connected:
            await communicator.disconnect()
        return connected

    async def test_foreign_origin_is_refused_even_with_a_valid_session(self):
        session = await sync_to_async(logged_in_session)(self.visitor)
        self.assertFalse(await self.handshake(self.room, origin="http://evil.example", session_key=session.session_key))

    async def test_same_origin_owner_is_accepted(self):
        session = await sync_to_async(logged_in_session)(self.visitor)
        self.assertTrue(await self.handshake(self.room, origin=self.same_origin, session_key=session.session_key))

    async def test_wrong_owner_and_anonymous_are_refused(self):
        stranger = await sync_to_async(User.objects.create_user)(username="r1-stranger", password="Synthetic-R1-s!")
        session = await sync_to_async(logged_in_session)(stranger)
        self.assertFalse(await self.handshake(self.room, origin=self.same_origin, session_key=session.session_key))
        self.assertFalse(await self.handshake("/ws/chat/support/", origin=self.same_origin, session_key=session.session_key))
        self.assertFalse(await self.handshake(self.room, origin=self.same_origin))

    async def test_pending_mfa_staff_are_refused(self):
        session = await sync_to_async(logged_in_session)(self.agent)
        self.assertFalse(await self.handshake("/ws/chat/support/", origin=self.same_origin, session_key=session.session_key))
