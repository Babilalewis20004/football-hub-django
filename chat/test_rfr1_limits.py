"""RFR-1 workstream D: socket quota with and without its cache (R-15) and the
per-account handoff limit under concurrency (R-11)."""
import threading
from unittest import mock

from asgiref.sync import sync_to_async
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connections
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from redis.exceptions import ConnectionError as RedisConnectionError

from assistant.models import Conversation
from chat import socket_slots
from chat.models import ChatMessage, ChatSession
from chat.services import HandoffLimitReached, create_handoff
from chat.socket_slots import SocketSlot
from core import degraded

User = get_user_model()
USER = 987_001  # not a real account: slots only use the id


class DownCache:
    """Every operation fails, as during a Redis outage."""

    def __getattr__(self, name):
        async def fail(*args, **kwargs):
            raise RedisConnectionError('synthetic outage')
        return fail


@override_settings(WEBSOCKET_MAX_PER_USER=2, WEBSOCKET_DEGRADED_MAX_PER_USER=1, WEBSOCKET_DEGRADED_MAX_TOTAL=3)
class SocketSlotTests(SimpleTestCase):
    def setUp(self):
        degraded._last.clear()
        socket_slots._open.clear()
        socket_slots._unshared.clear()
        for user in range(USER, USER + 6):
            for index in range(3):
                cache.delete(f'ws:slot:{user}:{index}')

    def outage(self):
        return mock.patch.object(socket_slots, 'cache', DownCache())

    async def test_quota_and_release(self):
        first, second, third = (SocketSlot(USER) for _ in range(3))
        self.assertEqual([await s.acquire() for s in (first, second, third)], [True, True, False])
        await third.release()  # held nothing, frees nothing
        self.assertFalse(await SocketSlot(USER).acquire())
        await first.release()
        await first.release()
        self.assertTrue(await SocketSlot(USER).acquire())
        self.assertFalse(await SocketSlot(USER).acquire())

    async def test_outage_enforces_a_lower_local_limit(self):
        with self.outage(), self.assertLogs('security', 'WARNING') as logs:
            self.assertTrue(await SocketSlot(USER).acquire())
            self.assertFalse(await SocketSlot(USER).acquire())
            # ...and a total for the process, over all accounts.
            others = [await SocketSlot(USER + n).acquire() for n in range(1, 5)]
        self.assertEqual(others, [True, True, False, False])
        self.assertEqual(sum('limit.degraded' in line for line in logs.output), 1)  # not one per attempt

    async def test_sockets_opened_before_the_outage_count_and_survive(self):
        slot = SocketSlot(USER)
        self.assertTrue(await slot.acquire())
        with self.outage():
            self.assertTrue(await slot.renew())
            self.assertFalse(await SocketSlot(USER).acquire())
            await slot.release()
            self.assertTrue(await SocketSlot(USER).acquire())

    async def test_recovery_restores_the_shared_quota(self):
        with self.outage():
            late = SocketSlot(USER)
            self.assertTrue(await late.acquire())
        # Meanwhile other processes fill the account's shared slots.
        for index in range(2):
            await cache.aset(f'ws:slot:{USER}:{index}', 'elsewhere', timeout=60)
        self.assertFalse(await late.renew())
        await cache.adelete(f'ws:slot:{USER}:1')
        self.assertTrue(await late.renew())
        self.assertEqual(await cache.aget(f'ws:slot:{USER}:1'), late.token)
        self.assertFalse(socket_slots._unshared)

    async def test_flushed_cache_does_not_reset_the_quota(self):
        slots = [SocketSlot(USER), SocketSlot(USER)]
        for slot in slots:
            await slot.acquire()
        for index in range(2):
            await cache.adelete(f'ws:slot:{USER}:{index}')
        self.assertEqual([await s.renew() for s in slots], [True, True])
        self.assertFalse(await SocketSlot(USER).acquire())

    async def test_release_leaves_a_slot_taken_over_by_another_socket(self):
        slot = SocketSlot(USER)
        await slot.acquire()
        await cache.aset(slot.key, 'someone-else', timeout=60)
        key = slot.key
        await slot.release()
        self.assertEqual(await cache.aget(key), 'someone-else')


class HandoffRaceTests(TransactionTestCase):
    def setUp(self):
        self.user = User.objects.create_user('handoff-race', password='Synthetic-Pass-1!')

    def race(self, conversations, limit):
        barrier, results = threading.Barrier(len(conversations)), []

        def attempt(conversation):
            try:
                barrier.wait(10)
                results.append(create_handoff(conversation, daily_limit=limit)[1])
            except HandoffLimitReached:
                results.append('limit')
            finally:
                connections.close_all()

        with mock.patch('chat.services.notify_support'):
            threads = [threading.Thread(target=attempt, args=(c,)) for c in conversations]
            for t in threads:
                t.start()
            for t in threads:
                t.join(30)
        return results

    def test_parallel_requests_for_different_conversations_stop_at_the_limit(self):
        conversations = [Conversation.objects.create(user=self.user) for _ in range(8)]
        results = self.race(conversations, limit=3)
        self.assertEqual((results.count(True), results.count('limit')), (3, 5))
        self.assertEqual(ChatSession.objects.count(), 3)

    def test_parallel_requests_for_one_conversation_create_one(self):
        conversation = Conversation.objects.create(user=self.user)
        results = self.race([conversation] * 6, limit=1)
        self.assertEqual((results.count(True), results.count(False)), (1, 5))
        self.assertEqual((ChatSession.objects.count(), ChatMessage.objects.count()), (1, 1))

    async def test_no_limit_argument_keeps_the_old_contract(self):
        conversation = await Conversation.objects.acreate(user=self.user)
        with mock.patch('chat.services.notify_support'):
            session, created = await sync_to_async(create_handoff)(conversation)
        self.assertTrue(created and session.pk)
