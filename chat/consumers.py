import asyncio
import json
import logging
import time
from collections import deque
from datetime import timedelta

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer
from django.utils import timezone

from core.security_events import SUCCESS, emit
from core.text import exception_outline, storable
from users.session_policy import (
    revalidate_interval,
    session_group,
    touch_activity,
    user_group,
)

from .models import CHAT_MESSAGE_MAX_CHARS, ChatSession, ChatMessage
from .permissions import (
    can_access_session,
    is_support_agent,
    may_receive_event,
    socket_session_user,
)
from .services import NAME_CHARS, SUPPORT_GROUP, for_visitor, get_unread_count, room_group
from .socket_slots import SocketSlot

logger = logging.getLogger('chat')
security_logger = logging.getLogger('security')

# Per-connection flood limit for inbound messages; a client over it is
# disconnected. Far above anything a person typing can reach.
MESSAGE_RATE_LIMIT = 20
MESSAGE_RATE_WINDOW_SECONDS = 10

# The same for an account across all its sockets and reconnections, counted
# from the stored messages: several sockets, or one that keeps reconnecting,
# would otherwise multiply the limit above.
ACCOUNT_MESSAGE_LIMIT = 60
ACCOUNT_MESSAGE_WINDOW_SECONDS = 60

# Largest inbound text frame read at all (consolidated brief C): a JSON
# envelope around the longest allowed message, with room for escaping.
# Anything larger is a policy violation and closes the socket before it is
# parsed. nginx and Daphne bound the frame earlier still (see
# docs/security/operations-security.md, section 1).
MAX_FRAME_CHARS = CHAT_MESSAGE_MAX_CHARS * 2 + 256

# Application close codes (4000-4999 are free for application use).
CLOSE_UNAUTHORISED = 4403
CLOSE_POLICY = 4408
CLOSE_QUOTA = 4429

# Longest a consumer that is shutting down waits for its cancelled
# background re-check to finish. The task only sleeps or awaits a session
# read, so it normally ends at once; the bound keeps a stuck read from
# holding up the consumer's exit.
REVALIDATION_STOP_TIMEOUT = 2.0


class AuthorisedSocketMixin:
    """
    Who may use the socket is decided from the session, not from
    scope['user']: that is loaded once at connect and never refreshed, and
    Channels skips the Django middleware that enforces 2FA and the
    inactivity timeout (see users.session_policy).

    The policy is re-checked:
      * at connect and before every inbound message;
      * immediately, when an auth.revoke event arrives on the socket's
        session group (the session was deleted) or an auth.revalidate event
        on its user group (password, active flag, role or 2FA changed);
      * every WEBSOCKET_REVALIDATE_SECONDS by a background task, so an idle
        socket that misses an event still closes within that interval;
      * before forwarding a broadcast once the last check is older than that
        interval.
    Once revoked, a socket forwards nothing more and is closed.

    The background task ends with the consumer however the consumer ends:
    disconnect() stops it, and __call__ stops it again on every other exit
    (an exception such as a lost channel layer, for which Channels never
    calls disconnect(), or cancellation).
    """

    user = None
    _checked_at = 0.0
    _revoked = False
    _auth_groups = ()
    _revalidation_task = None
    _slot = None
    _joined_groups = None

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            # The consumer's own exception or cancellation still propagates:
            # this neither raises nor swallows anything.
            await self._end_revalidation()
            # An abnormal exit (lost channel layer, crash) never reaches
            # disconnect(): leave the groups and free the slot here, best
            # effort, so stale memberships do not keep receiving fan-out
            # until channels_redis's group expiry (consolidated brief J).
            await self._leave_all_groups()
            await self._release_socket_slot()

    async def _join(self, group):
        if self._joined_groups is None:
            self._joined_groups = set()
        await self.channel_layer.group_add(group, self.channel_name)
        self._joined_groups.add(group)

    async def _leave(self, group):
        if self._joined_groups is not None:
            self._joined_groups.discard(group)
        await self.channel_layer.group_discard(group, self.channel_name)

    async def _leave_all_groups(self):
        groups, self._joined_groups = (self._joined_groups or set()), set()
        for group in groups:
            try:
                await self.channel_layer.group_discard(group, self.channel_name)
            except Exception:  # noqa: BLE001 - best effort on the way out
                logger.warning('Could not leave channel group on socket exit')

    async def _accept_within_quota(self, user):
        """Take one of the account's socket slots (chat.socket_slots), or
        close the socket."""
        # Known to the consumer before it is taken, so a connection that is
        # cancelled halfway still gives the slot back on its way out.
        self._slot = SocketSlot(user.pk)
        if await self._slot.acquire():
            return True
        self._slot = None
        await self._close_over_quota(user.pk)
        return False

    async def _close_over_quota(self, user_pk):
        security_logger.warning('Socket refused: per-account limit reached (user %s)', user_pk)
        await self.close(code=CLOSE_QUOTA)

    async def _release_socket_slot(self):
        slot, self._slot = self._slot, None
        if slot is not None:
            await slot.release()

    def _session_key(self):
        session = self.scope.get('session')
        return getattr(session, 'session_key', None)

    async def _current_user(self):
        user = await database_sync_to_async(socket_session_user)(self._session_key())
        if user is not None and self.may_use(user):
            self.user = user
            self._checked_at = time.monotonic()
            return user
        return None

    async def _still_authorised(self):
        """For outbound events: a recent check is good enough."""
        if self._revoked:
            return False
        if self.user is not None and time.monotonic() - self._checked_at < revalidate_interval():
            return True
        return await self._current_user() is not None

    async def _record_activity(self, user):
        """A valid inbound message is activity, as an HTTP request is."""
        await database_sync_to_async(touch_activity)(self._session_key(), user)

    async def _start_session_watch(self, user):
        """Call once the socket is accepted."""
        self._auth_groups = (session_group(self._session_key()), user_group(user.pk))
        for group in self._auth_groups:
            await self._join(group)
        self._revalidation_task = asyncio.create_task(self._revalidate_periodically())

    async def _stop_session_watch(self):
        """Call from disconnect(): ends the background task and leaves the
        revocation groups, so nothing outlives the connection."""
        await self._end_revalidation()
        groups, self._auth_groups = self._auth_groups, ()
        for group in groups:
            await self._leave(group)
        await self._release_socket_slot()

    async def _end_revalidation(self):
        """Cancel the background re-check and wait for it to end, for at most
        REVALIDATION_STOP_TIMEOUT. Idempotent, and never raises: the task's
        own outcome is collected here rather than left unretrieved."""
        task = self._revalidation_task
        self._revalidation_task = None
        if task is None or task is asyncio.current_task():
            return
        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=REVALIDATION_STOP_TIMEOUT)
        if not done:
            security_logger.warning(
                'Socket re-check task did not stop within %ss of cancellation',
                REVALIDATION_STOP_TIMEOUT,
            )
        elif not task.cancelled():
            task.exception()  # retrieve it, so it is not reported as unhandled

    async def _revalidate_periodically(self):
        try:
            while not self._revoked:
                await asyncio.sleep(revalidate_interval())
                if self._revoked:
                    return
                if await self._current_user() is None:
                    await self._close_unauthorised()
                    return
                if self._slot is not None and not await self._slot.renew():
                    user_pk = self._slot.user_pk
                    self._revoked = True  # forward nothing more
                    await self._close_over_quota(user_pk)
                    return
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # fail closed
            security_logger.error('Socket re-check failed; closing the socket: %s', exception_outline(exc))
            await self._close_unauthorised()

    async def _close_unauthorised(self):
        if self._revoked:
            return
        self._revoked = True
        self.user = None
        await self.close(code=CLOSE_UNAUTHORISED)

    async def auth_revoke(self, event):
        """This socket's session was deleted elsewhere."""
        await self._close_unauthorised()

    async def auth_revalidate(self, event):
        """Something about this socket's user changed: check now."""
        if self._revoked:
            return
        if await self._current_user() is None:
            await self._close_unauthorised()

    def may_use(self, user):
        raise NotImplementedError


class UnknownPathConsumer(AsyncWebsocketConsumer):
    async def connect(self):
        await self.close()


class ChatConsumer(AuthorisedSocketMixin, AsyncWebsocketConsumer):
    """One room per ChatSession, shared by the assistant widget (after a
    handoff) and the staff support room. Only the visitor the chat belongs
    to, the agent it is assigned to and supervisors may join
    (chat.permissions). Joining changes nothing: a chat is claimed through
    chat.views.claim_chat."""

    async def connect(self):
        self.session_id = int(self.scope['url_route']['kwargs']['session_id'])
        self.room_group_name = room_group(self.session_id)
        self._recent_messages = deque()

        self._chat = await self._get_session(self.session_id)
        if self._chat is None:
            await self.close()
            return

        user = await self._current_user()
        if user is None:
            await self.close()
            return

        if not await self._accept_within_quota(user):
            return
        # On record before the first message can reach them.
        if user.pk not in (self._chat.visitor_id, self._chat.agent_id):
            emit('chat.supervisor_view', SUCCESS, actor=user, chat_id=self._chat.pk, via='socket')
        await self._join(self.room_group_name)
        await self.accept()
        await self._start_session_watch(user)

    async def _current_user(self):
        # The chat row is re-read with every check, so a reassignment or a
        # deleted chat takes effect on the next check (deny by default).
        chat = await self._get_session(self.session_id)
        if chat is None:
            return None
        self._chat = chat
        return await super()._current_user()

    def may_use(self, user):
        return can_access_session(user, self._chat)

    async def disconnect(self, close_code):
        await self._stop_session_watch()
        if hasattr(self, 'room_group_name'):
            await self._leave(self.room_group_name)

    async def _policy_close(self, reason):
        security_logger.warning(
            'Chat socket closed for policy violation (%s; session #%s, user %s)',
            reason, self.session_id, getattr(self.user, 'pk', None),
        )
        await self.close(code=CLOSE_POLICY)

    async def receive(self, text_data=None, bytes_data=None):
        if self._revoked:
            return
        # Every frame counts toward the flood limit, valid or not, so a
        # client cannot spin the server with malformed input.
        if self._flooding():
            await self._policy_close('flood')
            return
        if text_data is None:
            # The protocol is JSON text; binary frames have no meaning here.
            await self._policy_close('binary frame')
            return
        if len(text_data) > MAX_FRAME_CHARS:
            await self._policy_close('oversized frame')
            return
        try:
            data = json.loads(text_data)
        except (ValueError, RecursionError):  # ValueError: also an over-long number
            return
        if not isinstance(data, dict):
            return

        body = data.get('message')
        if not isinstance(body, str):
            return
        body = storable(body).strip()
        if not body:
            return

        if len(body) > CHAT_MESSAGE_MAX_CHARS:
            await self._policy_close('message too long')
            return

        # e.g. logged out, timed out or demoted since the socket opened
        user = await self._current_user()
        if user is None:
            await self._close_unauthorised()
            return
        if await self._over_account_limit(user):
            await self._policy_close('account message limit')
            return
        # An editor who asks for help is a visitor in their own chat.
        staff = is_support_agent(user) and user.pk != self._chat.visitor_id

        message = await self._save_message(
            session_id=self.session_id,
            sender=user,
            sender_name=user.username[:NAME_CHARS],
            is_staff_message=staff,
            body=body,
        )
        if message is None:
            return
        # Only now, with a valid message accepted, does the socket count as
        # activity; invalid input never extends the session.
        await self._record_activity(user)

        await self.channel_layer.group_send(self.room_group_name, {
            'type': 'chat.message',
            'session_id': self.session_id,
            'message': message.body,
            'sender_name': message.sender_name,
            'is_staff_message': message.is_staff_message,
            'timestamp': message.created_at.isoformat(),
        })
        # The inbox only learns that something happened in this chat: the
        # text stays in the room, with those who may read the chat.
        await self.channel_layer.group_send(SUPPORT_GROUP, {
            'type': 'chat.notify',
            'session_id': self.session_id,
            'agent_id': self._chat.agent_id,
        })
        if not staff:
            await self.channel_layer.group_send(SUPPORT_GROUP, {'type': 'unread.count'})

    def _flooding(self):
        now = time.monotonic()
        recent = self._recent_messages
        while recent and now - recent[0] > MESSAGE_RATE_WINDOW_SECONDS:
            recent.popleft()
        recent.append(now)
        return len(recent) > MESSAGE_RATE_LIMIT

    async def chat_message(self, event):
        if not await self._still_authorised():
            await self._close_unauthorised()
            return
        if self.user.pk == self._chat.visitor_id:
            event = for_visitor(event)
        await self.send(text_data=json.dumps(event))

    @database_sync_to_async
    def _get_session(self, session_id):
        return ChatSession.objects.filter(pk=session_id).first()

    @database_sync_to_async
    def _over_account_limit(self, user):
        since = timezone.now() - timedelta(seconds=ACCOUNT_MESSAGE_WINDOW_SECONDS)
        return ChatMessage.objects.filter(sender=user, created_at__gte=since).count() >= ACCOUNT_MESSAGE_LIMIT

    @database_sync_to_async
    def _save_message(self, session_id, sender, sender_name, is_staff_message, body):
        try:
            session = ChatSession.objects.get(pk=session_id, status='open')
        except ChatSession.DoesNotExist:
            return None

        message = ChatMessage.objects.create(
            session=session,
            sender=sender,
            sender_name=sender_name,
            is_staff_message=is_staff_message,
            body=body,
        )
        session.save(update_fields=['updated_at'])
        return message


class SupportInboxConsumer(AuthorisedSocketMixin, AsyncWebsocketConsumer):
    """Live feed for the staff support inbox, so agents don't have to poll:
    new handoffs, activity in the chats this agent may list, and their own
    number of unread messages. It never carries the text of a message."""

    async def connect(self):
        if await self._current_user() is None:
            await self.close()
            return
        if not await self._accept_within_quota(self.user):
            return

        await self._join(SUPPORT_GROUP)
        await self.accept()
        await self._start_session_watch(self.user)
        await self._send_unread_count()

    async def _send_unread_count(self):
        count = await database_sync_to_async(get_unread_count)(self.user)
        await self.send(text_data=json.dumps({'type': 'unread.count', 'count': count}))

    def may_use(self, user):
        return is_support_agent(user)

    async def disconnect(self, close_code):
        await self._stop_session_watch()
        await self._leave(SUPPORT_GROUP)

    async def receive(self, text_data=None, bytes_data=None):
        # The inbox is receive-only; any inbound frame is ignored, and a
        # stream of them is a flood like any other.
        if not hasattr(self, '_recent_frames'):
            self._recent_frames = deque()
        now = time.monotonic()
        while self._recent_frames and now - self._recent_frames[0] > MESSAGE_RATE_WINDOW_SECONDS:
            self._recent_frames.popleft()
        self._recent_frames.append(now)
        if len(self._recent_frames) > MESSAGE_RATE_LIMIT:
            await self.close(code=CLOSE_POLICY)

    async def _forward(self, event):
        if not await self._still_authorised():
            await self._close_unauthorised()
            return
        # Only chats this agent may see (chat.permissions.may_receive_event).
        if 'session_id' in event and not may_receive_event(self.user, event):
            return
        await self.send(text_data=json.dumps(event))

    async def chat_notify(self, event):
        await self._forward(event)

    async def session_closed(self, event):
        await self._forward(event)

    async def handoff_requested(self, event):
        await self._forward(event)

    async def session_claimed(self, event):
        """Everybody hears that a chat was taken, so it leaves the list of
        those who can no longer open it. By whom is not said."""
        if not await self._still_authorised():
            await self._close_unauthorised()
            return
        await self.send(text_data=json.dumps({
            'type': 'session.claimed',
            'session_id': event['session_id'],
            'visible': may_receive_event(self.user, event),
        }))

    async def unread_count(self, event):
        """The event carries no number: what counts differs per agent."""
        if not await self._still_authorised():
            await self._close_unauthorised()
            return
        await self._send_unread_count()
