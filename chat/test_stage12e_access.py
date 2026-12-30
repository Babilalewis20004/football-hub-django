"""Stage 12-E, workstream E6: claiming before reading, read receipts as a
write of their own, what each account hears about a chat, bounded reads, and
the socket slots' lease (N-08, N-09, N-14, N-33, N-34, OBS-01, CR-03)."""
import asyncio
import threading
import time
from unittest import mock

from asgiref.sync import sync_to_async
from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.db import connection, connections
from django.test import Client, SimpleTestCase, TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django_otp.plugins.otp_totp.models import TOTPDevice

from assistant.models import Conversation, Message
from core import degraded
from core.tests.logs import captured_logs
from users.session_policy import LAST_ACTIVITY_SESSION_KEY

from . import consumers, socket_slots, views
from .models import ChatMessage, ChatSession
from .permissions import claim_session
from .services import PREVIEW_CHARS, create_handoff, get_unread_count
from .socket_testing import connect, logged_in_session
from .test_consolidated_chat_authz import PASSWORD, _staff, _verified_client
from .test_w1a_socket_revocation import fresh_channel_layer

User = get_user_model()
SECRET_TEXT = "Only for the person who answers this chat."


def _say(chat, sender, body, **extra):
    return ChatMessage.objects.create(session=chat, sender=sender, sender_name=sender.username, body=body, **extra)


class BrokenLayer:
    async def group_send(self, group, message):
        raise ConnectionError("synthetic outage")


class ChatPagesTestCase(TestCase):
    def setUp(self):
        self.visitor = User.objects.create_user("visitor", password=PASSWORD)
        self.agent_a, self.agent_b = _staff("agent_a"), _staff("agent_b")
        self.supervisor = _staff("super_agent", role="admin")
        self.chat = ChatSession.objects.create(visitor=self.visitor, visitor_name="visitor")
        _say(self.chat, self.visitor, "x" * PREVIEW_CHARS + SECRET_TEXT)
        self.a, self.b, self.boss = (
            _verified_client(Client(), user) for user in (self.agent_a, self.agent_b, self.supervisor)
        )

    def url(self, name, chat=None):
        return reverse(name, kwargs={"session_id": (chat or self.chat).pk})

    def agent_id(self):
        return ChatSession.objects.values_list("agent_id", flat=True).get(pk=self.chat.pk)


class ClaimTests(ChatPagesTestCase):

    def test_an_unclaimed_chat_shows_only_its_beginning(self):
        room = self.a.get(self.url("support_chat_room"))
        self.assertTemplateUsed(room, "chat/support_claim.html")
        self.assertContains(room, "x" * PREVIEW_CHARS)
        for page in (room, self.a.get(reverse("support_inbox"))):
            self.assertNotContains(page, SECRET_TEXT)
        self.assertEqual(self.a.get(self.url("chat_messages")).status_code, 404)
        self.assertEqual(self.a.post(self.url("chat_close")).status_code, 404)
        self.assertIsNone(self.agent_id(), "looking claims nothing")

    def test_claiming_opens_it_for_one_agent(self):
        with self.assertLogs("security", "INFO") as logs:
            response = self.a.post(self.url("support_chat_claim"))
        self.assertRedirects(response, self.url("support_chat_room"))
        self.assertTrue(any('"chat.claim"' in line for line in logs.output))
        self.assertContains(self.a.get(self.url("support_chat_room")), SECRET_TEXT)

        # For the other agent it is now a chat like any missing one.
        for client_method, name in ((self.b.get, "support_chat_room"), (self.b.post, "support_chat_claim"),
                                    (self.b.post, "support_chat_read"), (self.b.get, "chat_messages")):
            foreign = client_method(self.url(name))
            missing = client_method(reverse(name, kwargs={"session_id": 999_999}))
            self.assertEqual((foreign.status_code, missing.status_code), (404, 404), name)
            self.assertEqual(foreign.content, missing.content, name)
        self.assertNotContains(self.b.get(reverse("support_inbox")), self.url("support_chat_room"))
        self.assertEqual(self.agent_id(), self.agent_a.pk)

    def test_claiming_twice_is_harmless(self):
        self.a.post(self.url("support_chat_claim"))
        with mock.patch.object(views, "emit") as emit:
            self.assertRedirects(self.a.post(self.url("support_chat_claim")), self.url("support_chat_room"))
        self.assertNotIn("chat.claim", [call.args[0] for call in emit.call_args_list])

    def test_claiming_needs_a_post_with_a_csrf_token_and_a_support_role(self):
        self.assertEqual(self.a.get(self.url("support_chat_claim")).status_code, 405)
        strict = _verified_client(Client(enforce_csrf_checks=True), self.agent_a)
        self.assertEqual(strict.post(self.url("support_chat_claim")).status_code, 403)
        reader = Client()
        reader.force_login(self.visitor)
        self.assertEqual(reader.post(self.url("support_chat_claim")).status_code, 403)
        self.assertIsNone(self.agent_id())

    def test_closed_chats_and_ones_own_request_cannot_be_claimed(self):
        own = ChatSession.objects.create(visitor=self.agent_a, visitor_name="agent_a")
        self.assertFalse(claim_session(own.pk, self.agent_a))
        self.assertTrue(claim_session(own.pk, self.agent_b))

        ChatSession.objects.filter(pk=self.chat.pk).update(status="closed")
        self.assertEqual(self.a.post(self.url("support_chat_claim")).status_code, 404)
        self.assertEqual(self.a.get(self.url("support_chat_room")).status_code, 404)
        self.assertIsNone(self.agent_id())

    def test_a_supervisor_reads_without_claiming_and_leaves_a_record(self):
        claim_session(self.chat.pk, self.agent_a)
        with self.assertLogs("security", "INFO") as logs:
            self.assertContains(self.boss.get(self.url("support_chat_room")), SECRET_TEXT)
        self.assertTrue(any('"chat.supervisor_view"' in line for line in logs.output))
        self.assertEqual(self.agent_id(), self.agent_a.pk)

        with mock.patch.object(views, "emit") as emit:  # not for one's own chats
            self.a.get(self.url("support_chat_room"))
        emit.assert_not_called()

    def test_a_supervisor_can_claim_from_the_room(self):
        self.assertContains(self.boss.get(self.url("support_chat_room")), self.url("support_chat_claim"))
        self.boss.post(self.url("support_chat_claim"))
        self.assertEqual(self.agent_id(), self.supervisor.pk)


class ReadReceiptTests(ChatPagesTestCase):

    def unread(self):
        return self.chat.messages.filter(is_read=False).count()

    def test_only_the_assigned_agents_reading_counts(self):
        claim_session(self.chat.pk, self.agent_a)
        self.a.get(self.url("support_chat_room"))
        self.assertEqual(self.unread(), 1)
        self.assertEqual(self.boss.post(self.url("support_chat_read")).json(), {"marked": 0})
        self.assertEqual(self.unread(), 1)
        self.assertEqual(self.a.post(self.url("support_chat_read")).json(), {"marked": 1})
        self.assertEqual(self.unread(), 0)

    def test_it_is_a_protected_write(self):
        claim_session(self.chat.pk, self.agent_a)
        self.assertEqual(self.a.get(self.url("support_chat_read")).status_code, 405)
        strict = _verified_client(Client(enforce_csrf_checks=True), self.agent_a)
        self.assertEqual(strict.post(self.url("support_chat_read")).status_code, 403)
        self.assertEqual(self.unread(), 1)

    def test_it_does_not_keep_the_session_alive(self):
        # Sent whenever a message arrives, also with nobody at the desk.
        claim_session(self.chat.pk, self.agent_a)
        self.a.get(self.url("support_chat_room"))
        session = self.a.session
        session[LAST_ACTIVITY_SESSION_KEY] = time.time() - 100
        # Not save(): the store never moves this stamp backwards.
        Session.objects.filter(session_key=session.session_key).update(
            session_data=session.encode(dict(session.items())))
        stamped = self.a.session[LAST_ACTIVITY_SESSION_KEY]
        self.assertEqual(self.a.post(self.url("support_chat_read")).status_code, 200)
        self.assertEqual(self.a.session[LAST_ACTIVITY_SESSION_KEY], stamped)


class WhatAgentsHearTests(ChatPagesTestCase):

    def test_the_unread_number_covers_only_listed_chats(self):
        other = ChatSession.objects.create(visitor=self.visitor, visitor_name="visitor", agent=self.agent_b)
        for n in range(3):
            _say(other, self.visitor, f"message {n}")
        closed = ChatSession.objects.create(visitor=self.visitor, visitor_name="visitor", status="closed")
        _say(closed, self.visitor, "old")

        counts = [get_unread_count(user) for user in (self.agent_a, self.agent_b, self.supervisor)]
        self.assertEqual(counts, [1, 4, 4])
        self.assertEqual(self.a.get(reverse("home")).context["support_unread_count"], 1)

    def test_the_inbox_costs_the_same_for_long_and_many_chats(self):
        self.a.get(reverse("support_inbox"))  # warm caches
        with CaptureQueriesContext(connection) as few:
            self.a.get(reverse("support_inbox"))
        for n in range(5):
            chat = ChatSession.objects.create(visitor=self.visitor, visitor_name=f"visitor {n}")
            for m in range(4):
                _say(chat, self.visitor, f"line {m} of chat {n}")
        with CaptureQueriesContext(connection) as many:
            page = self.a.get(reverse("support_inbox"))
        self.assertEqual(len(many), len(few))
        self.assertContains(page, "line 3 of chat 4")
        self.assertNotContains(page, "line 2 of chat 4")

    def test_a_visitor_does_not_learn_who_answered(self):
        claim_session(self.chat.pk, self.agent_a)
        _say(self.chat, self.agent_a, "How can I help?", is_staff_message=True)
        reader = Client()
        reader.force_login(self.visitor)
        answers = [m for m in reader.get(self.url("chat_messages")).json()["messages"] if m["is_staff_message"]]
        self.assertEqual([m["sender_name"] for m in answers], ["Football Hub team"])
        self.assertContains(self.a.get(self.url("support_chat_room")), "agent_a")

    def test_pages_hold_a_bounded_history(self):
        conversation = Conversation.objects.create(user=self.visitor)
        for n in range(4):
            Message.objects.create(conversation=conversation, role=Message.ROLE_USER, content=f"question {n}")
        chat = ChatSession.objects.create(
            visitor=self.visitor, visitor_name="visitor", conversation=conversation, agent=self.agent_a,
        )
        for n in range(4):
            _say(chat, self.visitor, f"reply {n}")
        with mock.patch.object(views, "CHAT_HISTORY_LIMIT", 2):
            page = self.a.get(self.url("support_chat_room", chat)).content.decode()
        for shown, text in ((False, "question 1"), (True, "question 2"), (True, "question 3"),
                            (False, "reply 1"), (True, "reply 2"), (True, "reply 3")):
            self.assertEqual(text in page, shown, text)
        self.assertLess(page.index("reply 2"), page.index("reply 3"), "oldest first")


class WithoutChannelLayerTests(ChatPagesTestCase):
    """The change is stored before anybody is told, so a channel layer that
    is down must not turn it into an error 500."""

    def setUp(self):
        super().setUp()
        degraded._last.clear()

    def test_closing_claiming_and_reading_succeed(self):
        with mock.patch("chat.services.get_channel_layer", return_value=BrokenLayer()), \
                self.assertLogs("security", "WARNING") as logs:
            self.assertEqual(self.a.post(self.url("support_chat_claim")).status_code, 302)
            self.assertEqual(self.a.post(self.url("support_chat_read")).json(), {"marked": 1})
            self.assertEqual(self.a.post(self.url("chat_close")).json(), {"status": "closed"})
        self.assertEqual(sum("chat_broadcast" in line for line in logs.output), 1)
        self.chat.refresh_from_db()
        self.assertEqual(self.chat.status, "closed")

    def test_a_hand_off_succeeds(self):
        conversation = Conversation.objects.create(user=self.visitor)
        with mock.patch("chat.services.get_channel_layer", return_value=BrokenLayer()), \
                self.captureOnCommitCallbacks(execute=True):
            _, created = create_handoff(conversation)
        self.assertTrue(created)

    def test_closing_twice_announces_it_once(self):
        claim_session(self.chat.pk, self.agent_a)
        with mock.patch.object(views, "broadcast") as broadcast, mock.patch.object(views, "emit") as emit:
            for _ in range(2):
                self.assertEqual(self.a.post(self.url("chat_close")).json(), {"status": "closed"})
        self.assertEqual(broadcast.call_count, 1)
        self.assertEqual([call.args[0] for call in emit.call_args_list], ["chat.close"])


class ClaimRaceTests(TransactionTestCase):

    def test_of_several_agents_one_gets_the_chat(self):
        visitor = User.objects.create_user("race-visitor", password=PASSWORD)
        agents = [_staff(f"race-agent-{n}") for n in range(4)]
        chat = ChatSession.objects.create(visitor=visitor, visitor_name="race-visitor")
        barrier, winners = threading.Barrier(len(agents)), []

        def attempt(agent):
            try:
                barrier.wait(10)
                if claim_session(chat.pk, agent):
                    winners.append(agent.pk)
            finally:
                connections.close_all()

        threads = [threading.Thread(target=attempt, args=(agent,)) for agent in agents]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        chat.refresh_from_db()
        self.assertEqual(winners, [chat.agent_id])


class SocketAccessTests(TransactionTestCase):

    def setUp(self):
        fresh_channel_layer()
        self.addCleanup(fresh_channel_layer)
        self.visitor = User.objects.create_user("e6-visitor", password=PASSWORD)
        self.agent_a, self.agent_b = _staff("e6-agent-a"), _staff("e6-agent-b")
        self.supervisor = _staff("e6-supervisor", role="admin")
        self.chat = ChatSession.objects.create(visitor=self.visitor, visitor_name="e6-visitor")

    async def open(self, user, path=None):
        device = await TOTPDevice.objects.filter(user=user).afirst()
        session = await sync_to_async(logged_in_session)(user, otp_device=device)
        return await connect(path or f"/ws/chat/{self.chat.pk}/", session)

    async def inbox(self, user):
        communicator, connected = await self.open(user, "/ws/chat/support/")
        self.assertTrue(connected)
        self.assertEqual((await communicator.receive_json_from())["type"], "unread.count")
        return communicator

    async def test_inboxes_hear_that_not_what(self):
        await sync_to_async(claim_session)(self.chat.pk, self.agent_a)
        mine, theirs = await self.inbox(self.agent_a), await self.inbox(self.agent_b)
        visitor, connected = await self.open(self.visitor)
        self.assertTrue(connected)

        await visitor.send_json_to({"message": SECRET_TEXT})
        self.assertEqual((await visitor.receive_json_from())["message"], SECRET_TEXT)

        self.assertEqual(await mine.receive_json_from(), {
            "type": "chat.notify", "session_id": self.chat.pk, "agent_id": self.agent_a.pk,
        })
        self.assertEqual(await mine.receive_json_from(), {"type": "unread.count", "count": 1})
        # The other agent gets no event about the chat, and their own number.
        self.assertEqual(await theirs.receive_json_from(), {"type": "unread.count", "count": 0})
        for communicator in (mine, theirs, visitor):
            await communicator.disconnect()

    async def claim(self, agent):
        """The way an agent does it: the button in the inbox."""
        def post():
            return _verified_client(Client(), agent).post(
                reverse("support_chat_claim", kwargs={"session_id": self.chat.pk}))

        self.assertEqual((await sync_to_async(post)()).status_code, 302)

    async def test_a_claimed_chat_leaves_the_other_inboxes(self):
        theirs, bosses = await self.inbox(self.agent_b), await self.inbox(self.supervisor)
        await self.claim(self.agent_a)
        for communicator, visible in ((theirs, False), (bosses, True)):
            self.assertEqual(await communicator.receive_json_from(), {
                "type": "session.claimed", "session_id": self.chat.pk, "visible": visible,
            })
            await communicator.disconnect()

    async def test_a_supervisor_joining_is_recorded(self):
        with self.assertLogs("security", "INFO") as logs:
            communicator, connected = await self.open(self.supervisor)
        self.assertTrue(connected)
        self.assertTrue(any('"chat.supervisor_view"' in line for line in logs.output))
        await self.chat.arefresh_from_db()
        self.assertIsNone(self.chat.agent_id)
        await communicator.disconnect()

    async def test_an_editor_asking_for_help_is_a_visitor(self):
        own = await ChatSession.objects.acreate(
            visitor=self.agent_a, visitor_name="e6-agent-a", agent=self.agent_b,
        )
        communicator, connected = await self.open(self.agent_a, f"/ws/chat/{own.pk}/")
        self.assertTrue(connected)
        await communicator.send_json_to({"message": "It is me who needs help"})
        self.assertFalse((await communicator.receive_json_from())["is_staff_message"])
        self.assertEqual(await sync_to_async(get_unread_count)(self.agent_b), 1)
        await communicator.disconnect()

    async def test_the_message_limit_covers_all_sockets_of_an_account(self):
        first, _ = await self.open(self.visitor)
        second, _ = await self.open(self.visitor)
        with mock.patch.object(consumers, "ACCOUNT_MESSAGE_LIMIT", 2):
            for communicator, text in ((first, "one"), (second, "two")):
                await communicator.send_json_to({"message": text})
                for listener in (first, second):
                    self.assertEqual((await listener.receive_json_from())["message"], text)
            await second.send_json_to({"message": "one too many"})
            output = await second.receive_output(timeout=5)
        self.assertEqual((output["type"], output.get("code")), ("websocket.close", consumers.CLOSE_POLICY))
        self.assertEqual(await ChatMessage.objects.acount(), 2)
        await first.disconnect()

    async def test_the_log_does_not_repeat_what_was_written(self):
        with captured_logs() as lines:
            await self.claim(self.agent_a)
            visitor, _ = await self.open(self.visitor)
            await visitor.send_json_to({"message": SECRET_TEXT})
            await visitor.receive_json_from()
            await visitor.send_json_to({"message": SECRET_TEXT * 100})  # too long: the socket is closed
            self.assertEqual((await visitor.receive_output())["type"], "websocket.close")
        written = "\n".join(lines)
        self.assertIn("chat.claim", written)
        self.assertIn("message too long", written)
        self.assertNotIn(SECRET_TEXT, written)

    async def test_a_character_the_database_cannot_store_is_dropped(self):
        communicator, _ = await self.open(self.visitor)
        await communicator.send_json_to({"message": "\x00"})  # nothing left: ignored
        await communicator.send_json_to({"message": "a\x00b"})
        self.assertEqual((await communicator.receive_json_from())["message"], "ab")
        await communicator.disconnect()

    async def test_frames_no_parser_accepts_do_not_end_the_chat(self):
        communicator, _ = await self.open(self.visitor)
        for frame in ("{", "[" * 8000, '{"message": ' + "9" * 5000 + "}"):
            await communicator.send_to(text_data=frame)
        await communicator.send_json_to({"message": "still here"})
        self.assertEqual((await communicator.receive_json_from())["message"], "still here")
        await communicator.disconnect()

    async def test_half_an_emoji_does_not_end_the_chat(self):
        communicator, _ = await self.open(self.visitor)
        await communicator.send_json_to({"message": "cut off \ud83d"})  # sent as an escape, as browsers do
        self.assertEqual((await communicator.receive_json_from())["message"], "cut off \ufffd")
        await communicator.disconnect()

    async def test_a_username_may_be_longer_than_a_chat_keeps(self):
        reader = await sync_to_async(User.objects.create_user)("e6-" + "v" * 147, password=PASSWORD)
        chat = await ChatSession.objects.acreate(visitor=reader, visitor_name="e6-long")
        communicator, _ = await self.open(reader, f"/ws/chat/{chat.pk}/")
        await communicator.send_json_to({"message": "hello"})
        self.assertEqual((await communicator.receive_json_from())["sender_name"], "e6-" + "v" * 97)
        await communicator.disconnect()

    async def test_unknown_paths_are_refused_quietly(self):
        for path in ("/ws/", "/ws/chat/", "/ws/chat/none/", f"/ws/chat/{'9' * 5000}/"):
            _, connected = await self.open(self.visitor, path)
            self.assertFalse(connected, path[:40])


class SteppingCache:
    """Just enough of the cache, with a clock that a test moves on between
    two commands."""

    def __init__(self):
        self.now, self.entries, self.between = 0, {}, None

    def holder(self, key):
        value, until = self.entries.get(key, (None, 0))
        return value if until > self.now else None

    async def _command(self, result):
        hook, self.between = self.between, None
        if hook:
            await hook()
        return result

    async def aadd(self, key, value, timeout):
        if self.holder(key) is not None:
            return False
        self.entries[key] = (value, self.now + timeout)
        return await self._command(True)

    async def aget(self, key):
        return await self._command(self.holder(key))

    async def atouch(self, key, timeout):
        value = self.holder(key)
        if value is not None:
            self.entries[key] = (value, self.now + timeout)
        return await self._command(value is not None)

    async def adelete(self, key):
        return await self._command(self.entries.pop(key, None) is not None)


class SlotLeaseTests(SimpleTestCase):
    """The lease runs out between the two commands of a renewal or a release,
    and another socket is waiting for the slot."""

    USER = 987_100

    def setUp(self):
        socket_slots._open.clear()
        socket_slots._unshared.clear()
        self.cache = SteppingCache()
        patcher = mock.patch.object(socket_slots, "cache", self.cache)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.key = f"ws:slot:{self.USER}:0"

    async def slot_about_to_expire(self):
        slot = socket_slots.SocketSlot(self.USER)
        self.assertTrue(await slot.acquire())
        self.cache.now = socket_slots.lease_seconds() - 1
        self.rival = []

        async def expiry_and_rival():
            self.cache.now += 2
            self.rival.append(await self.cache.aadd(self.key, "rival", timeout=120))

        self.cache.between = expiry_and_rival
        return slot

    async def test_renewing_keeps_the_slot(self):
        slot = await self.slot_about_to_expire()
        self.assertTrue(await slot.renew())
        self.assertEqual(self.rival, [False])
        self.assertEqual(self.cache.holder(self.key), slot.token)

    async def test_releasing_never_deletes_a_rivals_slot(self):
        slot = await self.slot_about_to_expire()
        await slot.release()
        self.assertEqual(self.rival, [False])
        self.assertIsNone(self.cache.holder(self.key))

    async def test_an_expired_lease_is_not_taken_back(self):
        slot = await self.slot_about_to_expire()
        self.cache.between = None
        self.cache.now += 2
        self.assertTrue(await self.cache.aadd(self.key, "rival", timeout=120))
        with self.settings(WEBSOCKET_MAX_PER_USER=1):
            self.assertFalse(await slot.renew())
        await slot.release()
        self.assertEqual(self.cache.holder(self.key), "rival")

    async def test_a_claim_cancelled_before_its_answer_is_given_back(self):
        async def never():
            await asyncio.sleep(3600)

        self.cache.between = never
        slot = socket_slots.SocketSlot(self.USER)
        task = asyncio.ensure_future(slot.acquire())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        self.assertEqual(self.cache.holder(self.key), slot.token)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await slot.release()
        self.assertIsNone(self.cache.holder(self.key))
        self.assertFalse(socket_slots._open)
