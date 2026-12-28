"""Concurrent WebSockets per account (R-15).

Each open socket holds one of WEBSOCKET_MAX_PER_USER slots in the shared
cache. A slot is a lease: the socket renews it while it lives, so slots of a
crashed process free themselves after LEASE_SECONDS, and an active socket
never loses its slot because a counter expired.

If the cache is unreachable the shared count is unknown. The limit is then
enforced per process, and lower: WEBSOCKET_DEGRADED_MAX_PER_USER sockets per
account and WEBSOCKET_DEGRADED_MAX_TOTAL sockets admitted this way in all.
Sockets that are already open stay open. When the cache is back, each one
takes a shared slot at its next renewal, or is closed if none is free.

Only the quota degrades. Who may open or keep a socket is decided from the
database on every check, whatever the state of the cache.
"""
import logging
import secrets
from collections import Counter

from django.conf import settings
from django.core.cache import cache

from core.degraded import report
from users.session_policy import revalidate_interval

logger = logging.getLogger('chat')

# Sockets open in this process, per account, and how many of them were
# admitted without a shared slot. One event loop runs all consumers of a
# process, so plain counters are enough.
_open = Counter()
_unshared = set()


def lease_seconds():
    return max(120, int(revalidate_interval() * 4))


def _limit(name, default):
    return max(0, int(getattr(settings, name, default)))


class SocketSlot:
    """One socket's place in the quota. Use acquire(), then renew() on every
    re-check, then release() once (repeated calls do nothing)."""

    def __init__(self, user_pk):
        self.user_pk = user_pk
        self.token = secrets.token_hex(8)
        self.key = None
        self.held = False

    async def _claim_shared(self):
        """True: got a shared slot. False: all taken. Raises if the cache fails."""
        for index in range(_limit('WEBSOCKET_MAX_PER_USER', 10)):
            key = f'ws:slot:{self.user_pk}:{index}'
            if await cache.aadd(key, self.token, timeout=lease_seconds()):
                self.key = key
                return True
        return False

    async def acquire(self):
        try:
            allowed = await self._claim_shared()
        except Exception as exc:  # noqa: BLE001 - any cache failure: use the local limit
            report('websocket_quota', exc)
            allowed = (
                _open[self.user_pk] < _limit('WEBSOCKET_DEGRADED_MAX_PER_USER', 3)
                and len(_unshared) < _limit('WEBSOCKET_DEGRADED_MAX_TOTAL', 200)
            )
            if allowed:
                _unshared.add(self.token)
        if allowed:
            self.held = True
            _open[self.user_pk] += 1
        return allowed

    async def renew(self):
        """False when the account is over its quota and this socket must close."""
        try:
            if self.key is not None:
                holder = await cache.aget(self.key)
                if holder == self.token:
                    await cache.atouch(self.key, lease_seconds())
                    return True
                self.key = None  # lease lost (cache restarted or flushed)
            if not await self._claim_shared():
                return False
            _unshared.discard(self.token)
        except Exception as exc:  # noqa: BLE001 - keep a socket that was admitted
            report('websocket_quota', exc)
        return True

    async def release(self):
        if not self.held:
            return
        self.held = False
        _unshared.discard(self.token)
        _open[self.user_pk] -= 1
        if _open[self.user_pk] <= 0:
            del _open[self.user_pk]
        key, self.key = self.key, None
        if key is None:
            return
        try:
            if await cache.aget(key) == self.token:
                await cache.adelete(key)
        except Exception as exc:  # noqa: BLE001 - the lease expires by itself
            report('websocket_quota', exc)
