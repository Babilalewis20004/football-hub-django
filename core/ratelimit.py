"""Fixed-window request counters in the shared cache (TM-07, brief C, IR-07).

    if ratelimit.exceeded("subscribe", ip, limit=5, window=3600): ...

For anonymous, low-value requests (newsletter, feedback, search) where a
database counter would itself be a write amplifier. The cache key holds a
SHA-256 of the identifier, never the raw IP or account id.

If the cache is unreachable the check does not fail open: each process
counts by itself, with the same limit, until the cache is back. With several
processes the effective limit is then up to the limit times their number.
The local table is bounded; if it is full of live counters, new callers are
refused.

Security-relevant limits (login, registration, recovery, MFA, comments, the
assistant's budgets) use database counters elsewhere.
"""
import hashlib
import logging
import threading
import time

from django.core.cache import cache

from .degraded import report

logger = logging.getLogger("core")

LOCAL_MAX_KEYS = 10_000
_local = {}  # key -> [count, window end (monotonic)]
_local_lock = threading.Lock()


def _key(scope, ident, window):
    digest = hashlib.sha256(f"{scope}|{ident}".encode()).hexdigest()[:32]
    return f"fh:rl:{scope}:{window}:{digest}"


def _count_locally(key, window):
    """This process's count for `key`; None when the table is full."""
    now = time.monotonic()
    with _local_lock:
        entry = _local.get(key)
        if entry is None or entry[1] <= now:
            if entry is None and len(_local) >= LOCAL_MAX_KEYS:
                for old in [k for k, (_, end) in _local.items() if end <= now]:
                    del _local[old]
                if len(_local) >= LOCAL_MAX_KEYS:
                    return None
            entry = _local[key] = [0, now + window]
        entry[0] += 1
        return entry[0]


def exceeded(scope, ident, *, limit, window):
    """Count one hit; True once more than `limit` hits fell in this window."""
    key = _key(scope, ident or "-", window)
    try:
        if cache.add(key, 1, timeout=window):
            count = 1
        else:
            try:
                count = cache.incr(key)
            except ValueError:  # expired between add and incr
                cache.add(key, 1, timeout=window)
                count = 1
    except Exception as exc:  # noqa: BLE001 - any cache failure: count locally
        report(scope, exc)
        count = _count_locally(key, window)
        if count is None:
            return True
    return count > limit


def reset(scope, ident, *, window):
    """Forget the counter (tests, and an operator clearing a false positive)."""
    key = _key(scope, ident or "-", window)
    with _local_lock:
        _local.pop(key, None)
    try:
        cache.delete(key)
    except Exception:  # noqa: BLE001
        logger.warning("Rate-limit cache unavailable for reset of %s", scope)
