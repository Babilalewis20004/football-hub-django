"""Fixed-window request counters in the shared cache (TM-07, brief C).

    if ratelimit.exceeded("subscribe", ip, limit=5, window=3600): ...

For low-value anonymous forms (newsletter, feedback) where a database
counter would itself be a write amplifier. The cache key holds a SHA-256
of the identifier, never the raw IP or account id. If the cache is
unreachable the check fails open and logs: these forms are not a security
boundary, and refusing every visitor during a Redis outage would be worse.
Security-relevant limits (login, recovery, MFA, comments, the assistant)
use database counters elsewhere and do not fail open.
"""
import hashlib
import logging

from django.core.cache import cache

logger = logging.getLogger("core")


def _key(scope, ident, window):
    digest = hashlib.sha256(f"{scope}|{ident}".encode()).hexdigest()[:32]
    return f"fh:rl:{scope}:{window}:{digest}"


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
    except Exception:  # noqa: BLE001 - see module docstring
        logger.warning("Rate-limit cache unavailable for %s; allowing request", scope)
        return False
    return count > limit


def reset(scope, ident, *, window):
    """Forget the counter (tests, and an operator clearing a false positive)."""
    try:
        cache.delete(_key(scope, ident or "-", window))
    except Exception:  # noqa: BLE001
        logger.warning("Rate-limit cache unavailable for reset of %s", scope)
