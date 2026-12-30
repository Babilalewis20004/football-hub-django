import importlib
import time

from asgiref.sync import sync_to_async
from django.contrib.auth import get_user_model
from django.test import TestCase, TransactionTestCase, Client
from django.urls import reverse

from django_otp import DEVICE_ID_SESSION_KEY
from django_otp.plugins.otp_totp.models import TOTPDevice

from assistant.models import Conversation
from users.middleware import LAST_ACTIVITY_SESSION_KEY, SESSION_INACTIVITY_TIMEOUT

from .consumers import CLOSE_POLICY, CLOSE_UNAUTHORISED, MESSAGE_RATE_LIMIT
from .models import CHAT_MESSAGE_MAX_CHARS, ChatMessage, ChatSession
from .socket_testing import connect, logged_in_session

User = get_user_model()


def _login_and_verify(client, username, password, device):
    """
    Logs a test client in and marks its session as having passed OTP
    verification (the way django_otp.login() would after a real verify).
    Needed because 'editor'/'admin' roles are gated by
    TwoFactorEnforcementMiddleware, which otherwise redirects every request
    to the 2FA setup/verify flow before it reaches the view under test.
    """
    client.login(username=username, password=password)
    session = client.session
    session[DEVICE_ID_SESSION_KEY] = device.persistent_id
    session.save()


class ChatBaseTestCase(TestCase):

    def setUp(self):
        self.client = Client()

        self.visitor = User.objects.create_user(
            username="visitor",
            email="visitor@test.com",
            password="Password123!",
        )

        self.other_user = User.objects.create_user(
            username="other",
            email="other@test.com",
            password="Password123!",
        )

        self.agent = User.objects.create_user(
            username="agent",
            email="agent@test.com",
            password="Password123!",
            role="editor",
        )
        self.agent_device = TOTPDevice.objects.create(
            user=self.agent, name="test-device", confirmed=True
        )


class LegacyWidgetRetiredTests(ChatBaseTestCase):
    """Phase 6: chats are opened only by an assistant handoff."""

    def test_start_endpoint_is_gone(self):
        self.client.login(username="visitor", password="Password123!")
        response = self.client.post("/chat/start/", data="{}", content_type="application/json")
        self.assertEqual(response.status_code, 404)
        self.assertFalse(ChatSession.objects.exists())

    def test_migration_closes_open_chats_from_the_old_widget(self):
        from django.apps import apps

        retire = importlib.import_module("chat.migrations.0003_retire_legacy_widget")
        legacy = ChatSession.objects.create(visitor_name="Visitor")
        closed_legacy = ChatSession.objects.create(visitor_name="Visitor", status="closed")
        conversation = Conversation.objects.create(user=self.visitor)
        handoff = ChatSession.objects.create(
            visitor=self.visitor, visitor_name="visitor", conversation=conversation,
        )

        retire.close_legacy_chats(apps, None)

        statuses = dict(ChatSession.objects.values_list("pk", "status"))
        self.assertEqual(
            (statuses[legacy.pk], statuses[closed_legacy.pk], statuses[handoff.pk]),
            ("closed", "closed", "open"),
        )


class ChatMessagesViewTests(ChatBaseTestCase):

    def setUp(self):
        super().setUp()
        self.session = ChatSession.objects.create(
            visitor=self.visitor,
            visitor_name="visitor",
        )
        ChatMessage.objects.create(
            session=self.session,
            sender=self.visitor,
            sender_name="visitor",
            body="Hello, need help",
        )

    def test_owner_can_view_messages(self):
        self.client.login(username="visitor", password="Password123!")
        response = self.client.get(
            reverse("chat_messages", kwargs={"session_id": self.session.id})
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(len(data["messages"]), 1)
        self.assertEqual(data["messages"][0]["message"], "Hello, need help")

    def test_assigned_support_agent_can_view_messages(self):
        ChatSession.objects.filter(pk=self.session.pk).update(agent=self.agent)
        _login_and_verify(self.client, "agent", "Password123!", self.agent_device)
        response = self.client.get(
            reverse("chat_messages", kwargs={"session_id": self.session.id})
        )
        self.assertEqual(response.status_code, 200)

    # A chat of somebody else and one that does not exist (below) give the
    # same answer (OBS-01).

    def test_unrelated_user_gets_404(self):
        self.client.login(username="other", password="Password123!")
        response = self.client.get(
            reverse("chat_messages", kwargs={"session_id": self.session.id})
        )
        self.assertEqual(response.status_code, 404)

    def test_anonymous_gets_404_even_for_a_visitorless_chat(self):
        # Chats from the retired anonymous widget have no visitor; an
        # anonymous browser must not match them.
        orphan = ChatSession.objects.create(visitor_name="Anon Visitor")

        for session in (self.session, orphan):
            response = self.client.get(reverse("chat_messages", kwargs={"session_id": session.id}))
            self.assertEqual(response.status_code, 404)

    def test_missing_session_404(self):
        response = self.client.get(reverse("chat_messages", kwargs={"session_id": 999999}))
        self.assertEqual(response.status_code, 404)


class CloseChatViewTests(ChatBaseTestCase):

    def setUp(self):
        super().setUp()
        self.session = ChatSession.objects.create(
            visitor=self.visitor,
            visitor_name="visitor",
        )

    def test_get_not_allowed(self):
        response = self.client.get(reverse("chat_close", kwargs={"session_id": self.session.id}))
        self.assertEqual(response.status_code, 405)

    def test_owner_can_close_session(self):
        self.client.login(username="visitor", password="Password123!")
        response = self.client.post(reverse("chat_close", kwargs={"session_id": self.session.id}))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "closed")
        self.session.refresh_from_db()
        self.assertEqual(self.session.status, "closed")

    def test_unrelated_user_and_anonymous_get_404(self):
        self.assertEqual(
            self.client.post(reverse("chat_close", kwargs={"session_id": self.session.id})).status_code, 404,
        )
        self.client.login(username="other", password="Password123!")
        response = self.client.post(reverse("chat_close", kwargs={"session_id": self.session.id}))
        self.assertEqual(response.status_code, 404)
        self.session.refresh_from_db()
        self.assertEqual(self.session.status, "open")

    def test_assigned_agent_can_close_session(self):
        ChatSession.objects.filter(pk=self.session.pk).update(agent=self.agent)
        _login_and_verify(self.client, "agent", "Password123!", self.agent_device)
        response = self.client.post(reverse("chat_close", kwargs={"session_id": self.session.id}))
        self.assertEqual(response.status_code, 200)


class SupportInboxViewTests(ChatBaseTestCase):

    def test_anonymous_redirected_to_login(self):
        response = self.client.get(reverse("support_inbox"))
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login/", response.url)

    def test_non_agent_forbidden(self):
        self.client.login(username="visitor", password="Password123!")
        response = self.client.get(reverse("support_inbox"))
        self.assertEqual(response.status_code, 403)

    def test_agent_can_view_inbox(self):
        _login_and_verify(self.client, "agent", "Password123!", self.agent_device)
        response = self.client.get(reverse("support_inbox"))
        self.assertEqual(response.status_code, 200)


class SupportChatRoomViewTests(ChatBaseTestCase):

    def setUp(self):
        super().setUp()
        self.session = ChatSession.objects.create(
            visitor=self.visitor,
            visitor_name="visitor",
        )
        ChatMessage.objects.create(
            session=self.session,
            sender=self.visitor,
            sender_name="visitor",
            body="Unread visitor message",
            is_staff_message=False,
            is_read=False,
        )

    def test_non_agent_forbidden(self):
        self.client.login(username="visitor", password="Password123!")
        response = self.client.get(
            reverse("support_chat_room", kwargs={"session_id": self.session.id})
        )
        self.assertEqual(response.status_code, 403)

    def test_assigned_agent_can_view_room_and_mark_messages_read(self):
        ChatSession.objects.filter(pk=self.session.pk).update(agent=self.agent)
        _login_and_verify(self.client, "agent", "Password123!", self.agent_device)
        response = self.client.get(
            reverse("support_chat_room", kwargs={"session_id": self.session.id})
        )
        self.assertEqual(response.status_code, 200)
        message = ChatMessage.objects.get(session=self.session)
        self.assertFalse(message.is_read)  # a GET changes nothing (N-08)

        response = self.client.post(
            reverse("support_chat_read", kwargs={"session_id": self.session.id})
        )
        self.assertEqual(response.json(), {"marked": 1})
        message.refresh_from_db()
        self.assertTrue(message.is_read)

    def test_missing_session_404(self):
        _login_and_verify(self.client, "agent", "Password123!", self.agent_device)
        response = self.client.get(reverse("support_chat_room", kwargs={"session_id": 999999}))
        self.assertEqual(response.status_code, 404)


class SocketAuthorisationTests(TransactionTestCase):
    """Channels skips Django middleware, so the consumers re-apply its rules
    (2FA, inactivity timeout, session validity, role) from the session
    store - at connect and again on every message."""

    def setUp(self):
        self.visitor = User.objects.create_user(username="visitor", password="Password123!")
        self.agent = User.objects.create_user(username="agent", password="Password123!", role="editor")
        self.device = TOTPDevice.objects.create(user=self.agent, name="test-device", confirmed=True)
        self.chat = ChatSession.objects.create(visitor=self.visitor, visitor_name="visitor", agent=self.agent)
        self.room = f"/ws/chat/{self.chat.id}/"

    async def assert_rejected(self, session):
        for path in ("/ws/chat/support/", self.room):
            communicator, connected = await connect(path, session)
            self.assertFalse(connected, path)

    async def test_staff_password_only_session_is_rejected(self):
        # Enrolled but this session never passed the OTP step.
        await self.assert_rejected(await sync_to_async(logged_in_session)(self.agent))

    async def test_staff_who_owe_enrollment_are_rejected(self):
        await sync_to_async(self.device.delete)()
        await self.assert_rejected(await sync_to_async(logged_in_session)(self.agent))

    async def test_staff_session_verified_with_another_users_device_is_rejected(self):
        other = await sync_to_async(User.objects.create_user)(username="other", password="x", role="editor")
        their_device = await sync_to_async(TOTPDevice.objects.create)(user=other, name="d", confirmed=True)
        await self.assert_rejected(
            await sync_to_async(logged_in_session)(self.agent, otp_device=their_device)
        )

    async def test_verified_staff_connect(self):
        session = await sync_to_async(logged_in_session)(self.agent, otp_device=self.device)
        inbox, connected = await connect("/ws/chat/support/", session)
        self.assertTrue(connected)
        await inbox.disconnect()

    async def test_session_idle_past_the_timeout_is_rejected_and_ended(self):
        def idle_session():
            session = logged_in_session(self.visitor)
            session[LAST_ACTIVITY_SESSION_KEY] = time.time() - SESSION_INACTIVITY_TIMEOUT - 1
            session.save()
            return session

        session = await sync_to_async(idle_session)()

        communicator, connected = await connect(self.room, session)

        self.assertFalse(connected)
        self.assertFalse(await sync_to_async(session.exists)(session.session_key))

    async def test_logging_out_elsewhere_closes_the_socket_on_its_next_message(self):
        session = await sync_to_async(logged_in_session)(self.visitor)
        communicator, connected = await connect(self.room, session)
        self.assertTrue(connected)

        await sync_to_async(session.delete)()  # logout in another tab
        await communicator.send_json_to({"message": "still there?"})

        output = await communicator.receive_output(timeout=5)
        self.assertEqual((output["type"], output["code"]), ("websocket.close", CLOSE_UNAUTHORISED))
        self.assertFalse(await ChatMessage.objects.filter(body="still there?").aexists())

    async def test_demoted_staff_lose_the_room_on_their_next_message(self):
        session = await sync_to_async(logged_in_session)(self.agent, otp_device=self.device)
        communicator, connected = await connect(self.room, session)
        self.assertTrue(connected)

        self.agent.role = "reader"
        await sync_to_async(self.agent.save)()
        await communicator.send_json_to({"message": "one more"})

        output = await communicator.receive_output(timeout=5)
        self.assertEqual((output["type"], output["code"]), ("websocket.close", CLOSE_UNAUTHORISED))
        self.assertFalse(await ChatMessage.objects.filter(body="one more").aexists())

    async def test_password_change_ends_socket_sessions(self):
        session = await sync_to_async(logged_in_session)(self.visitor)
        self.visitor.set_password("a-new-password-123")
        await sync_to_async(self.visitor.save)()

        communicator, connected = await connect(self.room, session)
        self.assertFalse(connected)

    async def test_oversized_message_closes_the_socket(self):
        session = await sync_to_async(logged_in_session)(self.visitor)
        communicator, connected = await connect(self.room, session)
        self.assertTrue(connected)

        await communicator.send_json_to({"message": "x" * (CHAT_MESSAGE_MAX_CHARS + 1)})

        output = await communicator.receive_output(timeout=5)
        self.assertEqual((output["type"], output["code"]), ("websocket.close", CLOSE_POLICY))
        self.assertFalse(await ChatMessage.objects.aexists())

    async def test_message_flood_closes_the_socket(self):
        session = await sync_to_async(logged_in_session)(self.visitor)
        communicator, connected = await connect(self.room, session)
        self.assertTrue(connected)

        for i in range(MESSAGE_RATE_LIMIT + 1):
            await communicator.send_json_to({"message": f"spam {i}"})

        while True:
            output = await communicator.receive_output(timeout=5)
            if output["type"] == "websocket.close":
                break
        self.assertEqual(output["code"], CLOSE_POLICY)
        self.assertEqual(await ChatMessage.objects.acount(), MESSAGE_RATE_LIMIT)
