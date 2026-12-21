"""Helpers for tests that drive the chat consumers over a WebSocket.

The consumers authorise from the session store (chat.permissions.
socket_session_user), not from scope['user'], so tests connect with a real
logged-in session - the same thing a browser's session cookie points at.
Not named test_*.py so pytest doesn't collect it.
"""
from channels.routing import URLRouter
from channels.testing import WebsocketCommunicator
from django.contrib.sessions.backends.db import SessionStore
from django.test import Client
from django_otp import DEVICE_ID_SESSION_KEY

from .routing import websocket_urlpatterns


def logged_in_session(user, *, otp_device=None):
    """A saved session for `user`, as after a password login - plus an OTP
    verification with `otp_device` if given. Note: logging in an
    admin/editor/author evicts their other sessions (users.signals)."""
    client = Client()
    client.force_login(user)
    session = client.session
    if otp_device is not None:
        session[DEVICE_ID_SESSION_KEY] = otp_device.persistent_id
        session.save()
    return SessionStore(session.session_key)


def anonymous_session():
    return SessionStore()


async def connect(path, session):
    communicator = WebsocketCommunicator(URLRouter(websocket_urlpatterns), path)
    communicator.scope['session'] = session
    connected, _ = await communicator.connect()
    return communicator, connected
