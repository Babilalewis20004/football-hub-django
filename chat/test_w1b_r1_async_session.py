"""
W1-B-R1 / R-W1B-14: is Django's async session save reachable?

users.session_store.SessionStore overrides save() (row-locked, monotonic
`last_activity`, UPDATE-only for existing sessions) but not asave(). These
tests drive the deployed entry points - the ASGI HTTP handler with its async
views (assistant) and the Channels WebSocket stack from config.asgi - with
asave() instrumented, and record every call.

Findings pinned here (see security-private/w1b/r1 for the analysis):
  * HTTP: Django's SessionMiddleware is a MiddlewareMixin; under ASGI its
    process_response runs through sync_to_async and calls the synchronous
    save(). Async views reading `request.auser()` do not save.
  * WebSocket: Channels' SessionMiddleware saves (with asave()) only on an
    `http.response.start` message; a WebSocket never sends one, and
    config.asgi routes HTTP to Django's handler, not through Channels.
  * Django's aget_user() could rotate a session whose auth hash matches a
    SECRET_KEY_FALLBACKS key with acycle_key() -> asave(must_create=True),
    but the synchronous middleware resolves request.user first, so the
    rotation happens through the synchronous store. Even if reached, it
    is an INSERT of a new key (must_create), which the W1-A store also
    passes straight to Django.
"""
from unittest import mock

from asgiref.sync import sync_to_async
from channels.testing import WebsocketCommunicator
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.test import AsyncClient, Client, TransactionTestCase, override_settings

from users.session_store import SessionStore

from .models import ChatSession
from .test_w1a_socket_revocation import fresh_channel_layer

User = get_user_model()

ASSISTANT_ON = override_settings(
    ASSISTANT_ENABLED=True, ASSISTANT_STAFF_ONLY=False, ASSISTANT_ROLLOUT_PERCENT=100,
)


class SaveRecorder:
    """Counts the store's sync and async saves; both still run for real."""

    def __init__(self):
        self.sync_calls, self.async_calls = [], []
        real_save, real_asave = SessionStore.save, SessionStore.asave
        recorder = self

        def save(store, must_create=False):
            recorder.sync_calls.append(must_create)
            return real_save(store, must_create=must_create)

        async def asave(store, must_create=False):
            recorder.async_calls.append(must_create)
            return await real_asave(store, must_create=must_create)

        self._patches = [mock.patch.object(SessionStore, "save", save),
                         mock.patch.object(SessionStore, "asave", asave)]

    def __enter__(self):
        for patch in self._patches:
            patch.start()
        return self

    def __exit__(self, *exc):
        for patch in reversed(self._patches):
            patch.stop()


def signed_in_cookie(user):
    client = Client()
    client.force_login(user)
    return client.cookies[settings.SESSION_COOKIE_NAME].value


@ASSISTANT_ON
class AsyncHttpPathTests(TransactionTestCase):
    def setUp(self):
        self.user = User.objects.create_user("w1b-r1-async", "a@example.test", "unused-Synthetic-1!")

    async def test_async_views_save_the_session_through_the_synchronous_store(self):
        key = await sync_to_async(signed_in_cookie)(self.user)
        client = AsyncClient()
        client.cookies[settings.SESSION_COOKIE_NAME] = key
        with SaveRecorder() as saves:
            listed = await client.get("/assistant/conversations/")
            created = await client.post("/assistant/conversations/")
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(created.status_code, 201)
        self.assertEqual(saves.async_calls, [])
        self.assertEqual(saves.sync_calls, [False, False])  # SESSION_SAVE_EVERY_REQUEST, UPDATE path

    async def test_secret_key_rotation_goes_through_the_synchronous_store_too(self):
        old_key = "w1b-r1-old-" + "x" * 50
        with override_settings(SECRET_KEY=old_key, SECRET_KEY_FALLBACKS=[]):
            key = await sync_to_async(signed_in_cookie)(self.user)
        client = AsyncClient()
        client.cookies[settings.SESSION_COOKIE_NAME] = key
        with override_settings(SECRET_KEY="w1b-r1-new-" + "y" * 50, SECRET_KEY_FALLBACKS=[old_key]), \
                SaveRecorder() as saves:
            response = await client.get("/assistant/conversations/")
        self.assertEqual(response.status_code, 200)
        # The synchronous middleware (W1-A inactivity, OTP, 2FA gate) reads
        # request.user first, so the rotation is the sync cycle_key():
        # save(must_create=True), then the response's ordinary save.
        self.assertEqual(saves.async_calls, [])
        self.assertEqual(saves.sync_calls, [True, False])
        self.assertFalse(await Session.objects.filter(session_key=key).aexists())


class WebSocketPathTests(TransactionTestCase):
    def setUp(self):
        fresh_channel_layer()
        self.addCleanup(fresh_channel_layer)
        self.visitor = User.objects.create_user("w1b-r1-socket", "s@example.test", "unused-Synthetic-1!")
        self.chat = ChatSession.objects.create(visitor=self.visitor, visitor_name="w1b-r1-socket")

    async def test_the_deployed_websocket_stack_never_saves_through_asave(self):
        from config.asgi import application

        # AllowedHostsOriginValidator captured ALLOWED_HOSTS when config.asgi
        # was first imported: use an origin it actually allows.
        validator = application.application_mapping["websocket"]
        host = next(h for h in validator.allowed_origins if h != "*" and not h.startswith("."))
        key = await sync_to_async(signed_in_cookie)(self.visitor)
        with SaveRecorder() as saves:
            communicator = WebsocketCommunicator(
                application, f"/ws/chat/{self.chat.id}/",
                headers=[(b"host", host.encode()), (b"origin", f"https://{host}".encode()),
                         (b"cookie", f"{settings.SESSION_COOKIE_NAME}={key}".encode())],
            )
            connected, _ = await communicator.connect()
            self.assertTrue(connected)
            await communicator.send_json_to({"message": "synthetic"})
            await communicator.receive_json_from(timeout=5)
            await communicator.disconnect()
        self.assertEqual(saves.async_calls, [])
