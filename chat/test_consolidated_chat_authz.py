"""Consolidated remediation, workstreams C and F: object-level chat
authorization (assigned scope, atomic claim, filtered inbox fan-out,
superuser-only admin) and WebSocket input limits (binary/malformed frames
count toward the flood limit, oversized frames, per-account socket quota)."""
import json

from asgiref.sync import sync_to_async
from django.contrib.auth import get_user_model
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django_otp import DEVICE_ID_SESSION_KEY
from django_otp.plugins.otp_totp.models import TOTPDevice

from .consumers import CLOSE_POLICY, CLOSE_QUOTA, MAX_FRAME_CHARS, MESSAGE_RATE_LIMIT
from .models import ChatMessage, ChatSession
from .permissions import can_access_session, claim_session, may_receive_event, visible_sessions
from .socket_testing import connect, logged_in_session

User = get_user_model()
PASSWORD = "Synthetic-Chat-Pass1!"


def _staff(username, role="editor", **extra):
    user = User.objects.create_user(username=username, password=PASSWORD, role=role, **extra)
    TOTPDevice.objects.create(user=user, name="d", confirmed=True)
    return user


def _verified_client(client, user):
    client.force_login(user)
    session = client.session
    session[DEVICE_ID_SESSION_KEY] = TOTPDevice.objects.get(user=user).persistent_id
    session.save()
    return client


class ChatScopeRuleTests(TestCase):

    def setUp(self):
        self.visitor = User.objects.create_user("visitor", password=PASSWORD)
        self.agent_a = _staff("agent_a")
        self.agent_b = _staff("agent_b")
        self.supervisor = _staff("super_agent", role="admin")
        self.chat = ChatSession.objects.create(visitor=self.visitor, visitor_name="visitor")

    def test_unassigned_chat_is_listed_for_agents_but_open_only_to_supervisor_and_visitor(self):
        for user in (self.agent_a, self.agent_b, self.supervisor):
            self.assertIn(self.chat, visible_sessions(user, ChatSession.objects.all()))
        for user in (self.agent_a, self.agent_b):
            self.assertFalse(can_access_session(user, self.chat))
        for user in (self.supervisor, self.visitor):
            self.assertTrue(can_access_session(user, self.chat))

    def test_assigned_chat_is_denied_to_other_agents(self):
        claim_session(self.chat.pk, self.agent_a)
        self.chat.refresh_from_db()
        self.assertTrue(can_access_session(self.agent_a, self.chat))
        self.assertFalse(can_access_session(self.agent_b, self.chat))
        self.assertTrue(can_access_session(self.supervisor, self.chat))
        self.assertTrue(can_access_session(self.visitor, self.chat))

    @override_settings(CHAT_SUPPORT_SCOPE="all")
    def test_scope_all_restores_shared_access(self):
        claim_session(self.chat.pk, self.agent_a)
        self.chat.refresh_from_db()
        self.assertTrue(can_access_session(self.agent_b, self.chat))

    def test_claim_is_first_come(self):
        self.assertTrue(claim_session(self.chat.pk, self.agent_a))
        self.assertFalse(claim_session(self.chat.pk, self.agent_b))
        self.chat.refresh_from_db()
        self.assertEqual(self.chat.agent, self.agent_a)

    def test_inbox_lists_only_visible_chats(self):
        other = ChatSession.objects.create(visitor=self.visitor, visitor_name="visitor")
        claim_session(other.pk, self.agent_a)
        listed = set(visible_sessions(self.agent_b, ChatSession.objects.all()).values_list("pk", flat=True))
        self.assertEqual(listed, {self.chat.pk})

    def test_inbox_events_are_filtered(self):
        self.assertTrue(may_receive_event(self.agent_b, {"session_id": 1, "agent_id": None}))
        self.assertFalse(may_receive_event(self.agent_b, {"session_id": 1, "agent_id": self.agent_a.pk}))
        self.assertTrue(may_receive_event(self.supervisor, {"session_id": 1, "agent_id": self.agent_a.pk}))

    def test_inactive_agent_has_no_access(self):
        self.agent_a.is_active = False
        self.assertFalse(can_access_session(self.agent_a, self.chat))


class ChatViewScopeTests(TestCase):

    def setUp(self):
        self.visitor = User.objects.create_user("visitor", password=PASSWORD)
        self.agent_a = _staff("agent_a")
        self.agent_b = _staff("agent_b")
        self.chat = ChatSession.objects.create(visitor=self.visitor, visitor_name="visitor", agent=self.agent_a)
        ChatMessage.objects.create(session=self.chat, sender=self.visitor, sender_name="visitor", body="private")

    def test_other_agent_cannot_open_the_room_or_read_messages(self):
        client = _verified_client(self.client, self.agent_b)
        self.assertEqual(client.get(reverse("support_chat_room", kwargs={"session_id": self.chat.pk})).status_code, 404)
        self.assertEqual(client.get(reverse("chat_messages", kwargs={"session_id": self.chat.pk})).status_code, 404)
        self.assertNotContains(client.get(reverse("support_inbox")), "private")

    def test_other_agent_cannot_close_it(self):
        client = _verified_client(self.client, self.agent_b)
        self.assertEqual(client.post(reverse("chat_close", kwargs={"session_id": self.chat.pk})).status_code, 404)
        self.chat.refresh_from_db()
        self.assertEqual(self.chat.status, "open")

    def test_assigned_agent_still_can(self):
        client = _verified_client(self.client, self.agent_a)
        self.assertEqual(client.get(reverse("support_chat_room", kwargs={"session_id": self.chat.pk})).status_code, 200)


class ChatAdminTests(TestCase):

    def test_staff_with_model_permissions_cannot_read_chats_in_admin(self):
        from django.contrib.auth.models import Permission

        staff = _staff("nosy", role="editor", is_staff=True)
        staff.user_permissions.add(*Permission.objects.filter(content_type__app_label__in=["chat", "pages"]))
        client = _verified_client(self.client, staff)
        for name in ("admin:chat_chatsession_changelist", "admin:chat_chatmessage_changelist",
                     "admin:pages_feedback_changelist", "admin:pages_subscriber_changelist"):
            self.assertEqual(client.get(reverse(name)).status_code, 403, name)

    def test_superuser_sees_chats_read_only(self):
        root = User.objects.create_superuser("root", "root@example.test", PASSWORD, role="admin")
        TOTPDevice.objects.create(user=root, name="d", confirmed=True)
        visitor = User.objects.create_user("v", password=PASSWORD)
        chat = ChatSession.objects.create(visitor=visitor, visitor_name="v")
        client = _verified_client(self.client, root)
        self.assertEqual(client.get(reverse("admin:chat_chatsession_change", args=[chat.pk])).status_code, 200)
        response = client.post(reverse("admin:chat_chatsession_change", args=[chat.pk]),
                               {"visitor_name": "rewritten", "status": "closed"})
        self.assertEqual(response.status_code, 403)
        chat.refresh_from_db()
        self.assertEqual(chat.visitor_name, "v")


class SocketLimitTests(TransactionTestCase):

    def setUp(self):
        self.visitor = User.objects.create_user("ws-visitor", password=PASSWORD)
        self.agent_a = _staff("ws-agent-a")
        self.agent_b = _staff("ws-agent-b")
        self.chat = ChatSession.objects.create(visitor=self.visitor, visitor_name="ws-visitor")

    async def _visitor_socket(self):
        session = await sync_to_async(logged_in_session)(self.visitor)
        return await connect(f"/ws/chat/{self.chat.pk}/", session)

    async def test_binary_frame_closes_the_socket(self):
        communicator, connected = await self._visitor_socket()
        self.assertTrue(connected)
        await communicator.send_to(bytes_data=b"\x00\x01")
        self.assertEqual((await communicator.receive_output())["code"], CLOSE_POLICY)

    async def test_oversized_frame_closes_before_parsing(self):
        communicator, _ = await self._visitor_socket()
        await communicator.send_to(text_data="[" * (MAX_FRAME_CHARS + 1))
        self.assertEqual((await communicator.receive_output())["code"], CLOSE_POLICY)

    async def test_malformed_frames_count_toward_the_flood_limit(self):
        communicator, _ = await self._visitor_socket()
        for _ in range(MESSAGE_RATE_LIMIT + 1):
            await communicator.send_to(text_data="{not json")
        self.assertEqual((await communicator.receive_output())["code"], CLOSE_POLICY)
        self.assertEqual(await ChatMessage.objects.acount(), 0)

    @override_settings(WEBSOCKET_MAX_PER_USER=2)
    async def test_per_account_socket_quota(self):
        sockets = []
        for _ in range(2):
            communicator, connected = await self._visitor_socket()
            self.assertTrue(connected)
            sockets.append(communicator)
        session = await sync_to_async(logged_in_session)(self.visitor)
        communicator, connected = await connect(f"/ws/chat/{self.chat.pk}/", session)
        self.assertFalse(connected)
        await sockets[0].disconnect()
        communicator, connected = await connect(f"/ws/chat/{self.chat.pk}/", session)
        self.assertTrue(connected, "a slot is released on disconnect")
        for c in sockets[1:] + [communicator]:
            await c.disconnect()

    async def test_an_agent_joins_only_after_claiming(self):
        device_a = await TOTPDevice.objects.aget(user=self.agent_a)
        device_b = await TOTPDevice.objects.aget(user=self.agent_b)
        session_a = await sync_to_async(logged_in_session)(self.agent_a, otp_device=device_a)
        _, connected = await connect(f"/ws/chat/{self.chat.pk}/", session_a)
        self.assertFalse(connected)
        await self.chat.arefresh_from_db()
        self.assertIsNone(self.chat.agent_id, "connecting a socket claims nothing")

        await sync_to_async(claim_session)(self.chat.pk, self.agent_a)
        first, connected = await connect(f"/ws/chat/{self.chat.pk}/", session_a)
        self.assertTrue(connected)

        session_b = await sync_to_async(logged_in_session)(self.agent_b, otp_device=device_b)
        _, connected = await connect(f"/ws/chat/{self.chat.pk}/", session_b)
        self.assertFalse(connected)
        await first.disconnect()

    async def test_inbox_does_not_forward_other_agents_chats(self):
        await ChatSession.objects.filter(pk=self.chat.pk).aupdate(agent=self.agent_a)
        device_b = await TOTPDevice.objects.aget(user=self.agent_b)
        session_b = await sync_to_async(logged_in_session)(self.agent_b, otp_device=device_b)
        inbox, connected = await connect("/ws/chat/support/", session_b)
        self.assertTrue(connected)
        json.loads(await inbox.receive_from())  # initial unread count

        from channels.layers import get_channel_layer
        from .services import SUPPORT_GROUP

        layer = get_channel_layer()
        await layer.group_send(SUPPORT_GROUP, {"type": "chat.notify", "session_id": self.chat.pk,
                                               "agent_id": self.agent_a.pk, "message": "secret"})
        await layer.group_send(SUPPORT_GROUP, {"type": "chat.notify", "session_id": 999999,
                                               "agent_id": None, "message": "open to all"})
        event = json.loads(await inbox.receive_from())
        self.assertEqual(event["message"], "open to all")
        await inbox.disconnect()


assert CLOSE_QUOTA == 4429
