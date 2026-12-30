"""Concurrent WebSockets per account (R-15).

Each open socket holds one of WEBSOCKET_MAX_PER_USER slots in the shared
cache. A slot is a lease: the socket renews it while it lives, so slots of a
crashed process free themselves after lease_seconds(), and an active socket
never loses its slot because a counter expired.

Claiming a slot is one atomic command (SET NX). Renewing and releasing need
two, and the cache account may not run scripts, so their order carries the
guarantee: the lease is extended first and the owner read second (_holds).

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
import time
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
        """True: got a shared slot. False: all taken. Raises if the cache fails.

        `key` is set before each attempt, so a claim whose answer never
        arrived (a timeout, a connection cancelled halfway) can still be
        recognised by _holds() and given back by release()."""
        for index in range(_limit('WEBSOCKET_MAX_PER_USER', 10)):
            self.key = f'ws:slot:{self.user_pk}:{index}'
            if await cache.aadd(self.key, self.token, timeout=lease_seconds()):
                return True
        self.key = None
        return False

    async def _holds(self):
        """Whether the shared slot is this socket's, with a fresh lease if so.

        Extending comes first (CR-03). After it the key lives for a whole
        lease, so if it then names this socket, no other can take it before
        that lease ends. Reading first left a moment in which the lease could
        expire and another socket claim the slot, which this one would then
        have prolonged as its own, or deleted. Extending a slot that turns
        out to be someone else's does no harm: they renew it as well."""
        if self.key is None or not await cache.atouch(self.key, lease_seconds()):
            return False
        return await cache.aget(self.key) == self.token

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
            # Not held: the lease was lost (cache restarted or flushed, this
            # process stalled for longer than it lasts) or never taken.
            if not await self._holds() and not await self._claim_shared():
                return False
            _unshared.discard(self.token)
        except Exception as exc:  # noqa: BLE001 - keep a socket that was admitted
            report('websocket_quota', exc)
        return True

    async def release(self):
        if self.held:
            self.held = False
            _unshared.discard(self.token)
            _open[self.user_pk] -= 1
            if _open[self.user_pk] <= 0:
                del _open[self.user_pk]
        if self.key is None:
            return
        started = time.monotonic()
        try:
            # Deleting is safe only within the lease _holds() just extended.
            # A process that stalls in between leaves the slot to expire.
            if await self._holds() and time.monotonic() - started < lease_seconds() / 2:
                await cache.adelete(self.key)
        except Exception as exc:  # noqa: BLE001 - the lease expires by itself
            report('websocket_quota', exc)
        finally:
            self.key = None
