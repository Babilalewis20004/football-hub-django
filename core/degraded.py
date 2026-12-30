"""Report that a limit, or a live update, is running without its shared
store (IR-07).

    report("search", exc)

At most one event per scope and minute in each process, so an outage cannot
flood the security log. The exception's type is logged, not its text, which
can contain a connection URL.
"""
import time

from .security_events import FAILED, emit

REPORT_EVERY_SECONDS = 60
_last = {}


def report(scope, exc):
    now = time.monotonic()
    last = _last.get(scope)
    if last is not None and now - last < REPORT_EVERY_SECONDS:
        return
    _last[scope] = now
    emit("limit.degraded", FAILED, scope=scope, reason=type(exc).__name__)
