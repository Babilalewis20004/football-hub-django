"""
W1-A-R2: the Redis channel layer must not drop idle consumers.

channels_redis waits for messages with a blocking BZPOPMIN of
RedisChannelLayer.brpop_timeout (5 s); redis-py 8 defaults every
connection's read timeout to 5 s as well. When the read timeout won the
race, an idle consumer died with redis TimeoutError and its WebSocket closed
with 1011 (django/channels_redis#422). config/settings.py now gives the
channel layer a finite read timeout well above the blocking receive.

The settings tests run everywhere; the behavioural tests need the Redis
layer (REDIS_URL) and are skipped without it.
"""
import asyncio
import json
import unittest

from asgiref.sync import sync_to_async
from channels.layers import get_channel_layer
from channels_redis.core import RedisChannelLayer
from channels_redis.utils import create_pool
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TransactionTestCase

from config.test_w0_hardening import last_json_line, load_settings_in_subprocess

from .models import ChatSession
from .socket_testing import connect, logged_in_session
from .test_w1a_socket_revocation import IMMEDIATE, fresh_channel_layer

User = get_user_model()

# Seconds a read must be able to wait beyond one blocking receive: network
# latency plus a busy event loop must never turn an empty BZPOPMIN reply
# into a read timeout.
REQUIRED_MARGIN = 5

PROBE = (
    "import json, config.settings as s\n"
    "layer = s.CHANNEL_LAYERS['default']\n"
    "host = layer['CONFIG']['hosts'][0]\n"
    "print(json.dumps({'backend': layer['BACKEND'], 'prefix': layer['CONFIG']['prefix'],\n"
    "                  'host': {k: v for k, v in host.items() if k != 'password'},\n"
    "                  'has_password': bool(host.get('password'))}))\n"
)


def redis_layer_settings(**env):
    result = load_settings_in_subprocess(PROBE, REDIS_URL="redis://redis:6379/0", **env)
    if result.returncode != 0:
        raise AssertionError(result.stderr[-500:])
    return last_json_line(result)


class ChannelLayerTimeoutSettingsTests(SimpleTestCase):
    def test_read_timeout_outlasts_the_blocking_receive(self):
        host = redis_layer_settings(REDIS_CHANNELS_PASSWORD="channels-pw")["host"]
        timeout = host["socket_timeout"]
        self.assertIsInstance(timeout, (int, float), "must be finite, never None")
        self.assertGreaterEqual(timeout, RedisChannelLayer.brpop_timeout + REQUIRED_MARGIN)
        self.assertEqual(timeout, settings.CHANNELS_REDIS_SOCKET_TIMEOUT)

    def test_connect_timeout_is_not_disabled(self):
        host = redis_layer_settings()["host"]
        self.assertNotIn("socket_connect_timeout", host)  # redis-py's finite default
        pool = create_pool(host)
        self.assertEqual(pool.connection_kwargs["socket_timeout"], settings.CHANNELS_REDIS_SOCKET_TIMEOUT)
        self.assertIsNotNone(pool.connection_kwargs.get("socket_connect_timeout", 5))
        self.assertGreater(pool.connection_kwargs.get("socket_connect_timeout", 5), 0)

    def test_acl_user_and_prefix_are_unchanged(self):
        out = redis_layer_settings(REDIS_CHANNELS_PASSWORD="channels-pw")
        self.assertEqual(out["backend"], "channels_redis.core.RedisChannelLayer")
        self.assertEqual(out["prefix"], "asgi")
        self.assertEqual(out["host"]["username"], "fh_channels")
        self.assertTrue(out["has_password"])
        self.assertEqual(out["host"]["address"], "redis://redis:6379/0")


# Long enough for several blocking receives to come back empty: before the
# fix an idle consumer rarely lived this long.
IDLE_SECONDS = 4 * RedisChannelLayer.brpop_timeout + 2


@unittest.skipUnless(settings.REDIS_URL, "needs the Redis channel layer")
class IdleRedisConsumerTests(TransactionTestCase):
    def setUp(self):
        fresh_channel_layer()
        self.addCleanup(fresh_channel_layer)
        self.visitor = User.objects.create_user(username="r2-visitor")
        self.chat = ChatSession.objects.create(visitor=self.visitor, visitor_name="r2-visitor")

    async def test_idle_receive_survives_empty_blocking_pops(self):
        layer = get_channel_layer()
        channel = await layer.new_channel()
        with self.assertRaises(asyncio.TimeoutError):  # ours, not redis's TimeoutError
            await asyncio.wait_for(layer.receive(channel), timeout=IDLE_SECONDS)
        await layer.send(channel, {"type": "r2.ping"})
        self.assertEqual((await asyncio.wait_for(layer.receive(channel), timeout=IMMEDIATE))["type"], "r2.ping")

    async def test_idle_socket_stays_open_and_still_broadcasts(self):
        session = await sync_to_async(logged_in_session)(self.visitor)
        first, connected = await connect(f"/ws/chat/{self.chat.id}/", session)
        self.assertTrue(connected)
        second, connected = await connect(f"/ws/chat/{self.chat.id}/", session)
        self.assertTrue(connected)
        try:
            # No traffic at all, for several blocking-receive cycles.
            self.assertTrue(await first.receive_nothing(timeout=IDLE_SECONDS, interval=0.5))
            await first.send_to(text_data=json.dumps({"message": "after idle"}))
            for communicator in (first, second):
                event = await communicator.receive_json_from(timeout=IMMEDIATE)
                self.assertEqual((event["type"], event["message"]), ("chat.message", "after idle"))
        finally:
            await first.disconnect()
            await second.disconnect()
