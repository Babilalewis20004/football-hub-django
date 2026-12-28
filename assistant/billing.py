"""Was a failed provider call billed? (IR-03)

A provider that times out, drops the connection or answers 5xx may already
have generated (and charged for) output. Only failures where the request
demonstrably did no work count as unbilled:

* it was never sent (no connection to the provider);
* the provider refused it before running the model (the 4xx statuses below),
  and not from inside a response stream that had started.

Everything else, including error types this module has never heard of, is
treated as possibly billed and charged a conservative estimate
(UsageEvent.estimated). Prices and refusals are the provider's policy, not
something this code can prove: compare the ledger with the provider's own
usage report, and correct it with `manage.py assistant_reconcile
--reservation`.
"""
from pydantic_ai.exceptions import ModelAPIError, ModelConnectionError, ModelHTTPError, UserError

# Refused before generation: malformed, unauthorised, unpaid, unknown model,
# too large, rate limited. Not 408 (timeout) or 409.
REFUSED_STATUSES = frozenset({400, 401, 402, 403, 404, 405, 413, 415, 422, 429})


def confirmed_unbilled(exc) -> bool:
    if isinstance(exc, BaseExceptionGroup):
        return bool(exc.exceptions) and all(confirmed_unbilled(e) for e in exc.exceptions)
    if isinstance(exc, UserError):  # configuration error, raised before any request
        return True
    if not isinstance(exc, ModelAPIError) or getattr(exc, 'in_stream', False):
        return False
    if isinstance(exc, ModelHTTPError):
        return exc.status_code in REFUSED_STATUSES
    if isinstance(exc, ModelConnectionError):
        return exc.phase in ('pool', 'connect')
    return False


def possibly_billed(exceptions) -> int:
    """How many of these failed attempts may have been billed."""
    count = 0
    for exc in exceptions:
        if isinstance(exc, BaseExceptionGroup):
            count += possibly_billed(exc.exceptions)
        elif not confirmed_unbilled(exc):
            count += 1
    return count
