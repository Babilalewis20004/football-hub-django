"""Durable model-spend ledger: reserve before a call, settle after (TM-17).

Every paid model call goes through here:

1. ``admit`` takes a site-wide PostgreSQL advisory lock, settles any
   expired reservations, and checks -- against settled usage *plus* every
   reservation still in flight -- the monthly spend cap, the caller's daily
   token allowance and the concurrency limit. If they pass, it writes a
   UsageReservation holding the call's worst-case cost. Concurrent requests
   are serialised by the lock, so they cannot all pass the same check.
2. ``settle`` turns the reservation into exactly one UsageEvent with the
   reported (or, for a cancelled stream, estimated) usage. It is
   idempotent: settling twice, or after reconciliation, adds nothing.
3. ``reconcile_expired`` (also run by ``admit`` and by
   ``manage.py assistant_reconcile``) settles reservations whose process
   died at their full reserved amount, so a crash never frees budget. A
   turn is admitted before its reply starts to stream; if the reader is gone
   by then, ``begin`` is never called, nothing was sent to a provider, and
   the reservation lapses after a short time without a charge (R-08).
4. ``reconcile_usage`` records usage the provider reported after an estimate
   (or an expired reservation) had been charged: the part above it, once.

Every one of them, and ``record_unreserved``, holds the same advisory lock
until its transaction commits (IR-02). Admission reads settled usage and
reservations in separate statements; without the lock a settlement
committing between them could be counted in neither, and a call admitted
over the cap. Lock order everywhere: advisory lock, reservation row, usage
event. Callers that also write other rows in the same transaction take
``lock()`` first.

Periods are UTC days and months. A call's spend belongs to the period in
which it is settled; until then its reservation counts against whichever
period is current, so a call running over midnight is never uncounted.

This is an application-side budget: it bounds what this site starts, from
the prices it knows. It is not a cap enforced by the provider. Set a spend
limit in the provider's own console as well.

A model with no price -- none configured and none in PydanticAI's
genai-prices table -- is refused unless ASSISTANT_ALLOW_ZERO_PRICE is set,
because the monthly cap could not see what it spends.
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import timedelta
from decimal import ROUND_UP, Decimal
from functools import lru_cache

from django.conf import settings
from django.db import connection, transaction
from django.db.models import Sum
from django.utils import timezone

from core.security_events import SUCCESS, emit

from .models import UsageEvent, UsageReservation

logger = logging.getLogger('assistant')

# pg_advisory_xact_lock key for admission ("FH" + 2). blog.roles uses 0x46480001.
ADMISSION_LOCK_KEY = 0x46480002
MTOK = Decimal(1_000_000)

# PydanticAI "<provider>:<model>" prefixes whose genai-prices provider id differs.
PROVIDER_ALIASES = {
    'google-gla': 'google',
    'google-vertex': 'google',
    'gemini': 'google',
    'bedrock': 'aws',
}


class Unpriced(Exception):
    """No price is known for a model and zero-price use is not allowed."""

    def __init__(self, model_ref: str):
        super().__init__(model_ref)
        self.model_ref = model_ref


class AdmissionRefused(Exception):
    """Admission said no. ``code`` is one of the guardrail rejection codes."""

    def __init__(self, code: str, retry_after: int | None = None):
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after


@dataclass(frozen=True)
class Rates:
    """USD per token."""
    input: Decimal
    output: Decimal

    def cost(self, input_tokens: int, output_tokens: int) -> Decimal:
        return self.input * input_tokens + self.output * output_tokens

    @property
    def worst(self) -> Decimal:
        return max(self.input, self.output)


def split_model_ref(model_ref: str) -> tuple[str | None, str]:
    provider, sep, name = str(model_ref).partition(':')
    if not sep:
        return None, provider
    return PROVIDER_ALIASES.get(provider, provider), name


@lru_cache(maxsize=64)
def _table_rates(model_ref: str) -> Rates | None:
    from genai_prices import Usage, calc_price

    provider, name = split_model_ref(model_ref)
    if not name:
        return None
    try:
        per_in = calc_price(Usage(input_tokens=1_000_000, output_tokens=0), name, provider_id=provider)
        per_out = calc_price(Usage(input_tokens=0, output_tokens=1_000_000), name, provider_id=provider)
    except (LookupError, ValueError, TypeError):  # unknown model/provider, or a malformed ref
        return None
    return Rates(Decimal(str(per_in.total_price)) / MTOK, Decimal(str(per_out.total_price)) / MTOK)


def rates_for(model_ref: str, kind: str = UsageEvent.KIND_TURN) -> Rates:
    """Prices used both to reserve and to settle when a provider response
    carries no cost of its own. Configured prices win over the table."""
    if kind == UsageEvent.KIND_EMBEDDING:
        configured = Decimal(str(settings.ASSISTANT_EMBEDDING_PRICE_PER_MTOK))
        if configured > 0:
            return Rates(configured / MTOK, Decimal(0))
    else:
        pin = Decimal(str(settings.ASSISTANT_INPUT_PRICE_PER_MTOK))
        pout = Decimal(str(settings.ASSISTANT_OUTPUT_PRICE_PER_MTOK))
        if pin > 0 or pout > 0:
            return Rates(pin / MTOK, pout / MTOK)

    table = _table_rates(str(model_ref))
    if table is not None and (table.input > 0 or table.output > 0):
        return table
    if settings.ASSISTANT_ALLOW_ZERO_PRICE:
        return Rates(Decimal(0), Decimal(0))
    raise Unpriced(str(model_ref))


def turn_models() -> list[str]:
    return [m for m in (settings.ASSISTANT_MODEL, settings.ASSISTANT_FALLBACK_MODEL) if m]


def worst_rates(models, kind: str = UsageEvent.KIND_TURN) -> Rates:
    """The most expensive of the models a call may end up on (a fallback
    model only runs when the primary fails, but either may)."""
    rates = [rates_for(m, kind) for m in models]
    if not rates:
        raise Unpriced('')
    return Rates(max(r.input for r in rates), max(r.output for r in rates))


# --------------------------------------------------------------------------
# Totals (settled + in flight)
# --------------------------------------------------------------------------

def start_of_day():
    return timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)


def start_of_month():
    return start_of_day().replace(day=1)


def settled_month_cost() -> Decimal:
    total = UsageEvent.objects.filter(created_at__gte=start_of_month()).aggregate(s=Sum('cost_usd'))['s']
    return total or Decimal(0)


def settled_tokens_today(user_id) -> int:
    totals = UsageEvent.objects.filter(
        user_id=user_id, created_at__gte=start_of_day(),
    ).aggregate(i=Sum('input_tokens'), o=Sum('output_tokens'))
    return (totals['i'] or 0) + (totals['o'] or 0)


def _active():
    return UsageReservation.objects.filter(state=UsageReservation.STATE_ACTIVE)


def reserved_month_cost() -> Decimal:
    return _active().aggregate(s=Sum('reserved_usd'))['s'] or Decimal(0)


def lock():
    """Serialise with every other ledger write until this transaction ends."""
    if connection.vendor == 'postgresql':
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_advisory_xact_lock(%s)', [ADMISSION_LOCK_KEY])


def _seconds_to_midnight() -> int:
    reset = start_of_day() + timedelta(days=1)
    return max(1, math.ceil((reset - timezone.now()).total_seconds()))


# --------------------------------------------------------------------------
# Reserve / settle / reconcile
# --------------------------------------------------------------------------

def admit(
    *,
    user_id,
    kind: str,
    models,
    reserve_tokens: int,
    cost_tokens: int | None = None,
    daily_headroom: int | None = None,
    concurrency: bool = False,
    begin_within: int | None = None,
) -> UsageReservation:
    """Reserve worst-case spend for one call, or raise AdmissionRefused /
    Unpriced. ``reserve_tokens`` counts against the user's daily allowance;
    the money held is for ``cost_tokens`` (default: the same) at the dearest
    rate. ``daily_headroom`` (tokens) enables the per-user daily allowance
    check; ``concurrency`` applies ASSISTANT_MAX_CONCURRENT_TURNS. With
    ``begin_within`` (seconds) the caller must call begin() in that time and
    before the provider is asked; without it the call counts as begun."""
    models = list(models)
    rates = worst_rates(models, kind)  # Unpriced before any lock is taken
    reserved_usd = (rates.worst * (cost_tokens or reserve_tokens)).quantize(Decimal('0.000001'), ROUND_UP)
    budget = Decimal(str(settings.ASSISTANT_MONTHLY_BUDGET_USD))

    with transaction.atomic():
        lock()
        _reconcile_expired_locked()

        if settled_month_cost() + reserved_month_cost() + reserved_usd > budget:
            raise AdmissionRefused('unavailable', retry_after=3600)

        if daily_headroom is not None and user_id is not None:
            in_flight = _active().filter(user_id=user_id).aggregate(t=Sum('reserved_tokens'))['t'] or 0
            if settled_tokens_today(user_id) + in_flight + daily_headroom > settings.ASSISTANT_DAILY_TOKEN_BUDGET:
                raise AdmissionRefused('daily_budget', retry_after=_seconds_to_midnight())

        if concurrency and _active().filter(kind=UsageEvent.KIND_TURN).count() >= settings.ASSISTANT_MAX_CONCURRENT_TURNS:
            raise AdmissionRefused('busy', retry_after=5)

        now = timezone.now()
        return UsageReservation.objects.create(
            user_id=user_id,
            kind=kind,
            model=(models[0] if models else '')[:200],
            reserved_tokens=reserve_tokens,
            reserved_usd=reserved_usd,
            created_at=now,
            begun_at=None if begin_within else now,
            expires_at=now + timedelta(seconds=begin_within or settings.ASSISTANT_RESERVATION_TTL_SECONDS),
        )


def begin(reservation_id) -> bool:
    """The reserved call starts now: from here on it is charged, whatever
    happens. False if it has lapsed; the provider must then not be asked.

    Needs no advisory lock: the reservation stays active, so admission counts
    the same amount before and after, and reconciliation re-reads the row
    once it holds its lock."""
    now = timezone.now()
    return bool(_active().filter(pk=reservation_id, expires_at__gt=now).update(
        begun_at=now, expires_at=now + timedelta(seconds=settings.ASSISTANT_RESERVATION_TTL_SECONDS),
    ))


def settle(
    reservation_id,
    *,
    input_tokens: int,
    output_tokens: int,
    cost_usd,
    model: str = '',
    outcome: str = UsageEvent.OUTCOME_COMPLETE,
    estimated: bool = False,
) -> UsageEvent | None:
    """Finalize a reservation. Returns the new UsageEvent, or None when
    nothing new was written: already settled (idempotent), or the call used
    nothing at all. If the reservation expired meanwhile, its full amount is
    already charged; reported usage above that is added (reconcile_usage)."""
    with transaction.atomic():
        lock()
        reservation = UsageReservation.objects.select_for_update().filter(pk=reservation_id).first()
        if reservation is None:
            return None
        if reservation.state == UsageReservation.STATE_EXPIRED and not estimated:
            return _adjust_locked(reservation.pk, input_tokens, output_tokens, cost_usd, model)
        if reservation.state != UsageReservation.STATE_ACTIVE:
            return None
        reservation.state = UsageReservation.STATE_SETTLED
        reservation.settled_at = timezone.now()
        reservation.save(update_fields=['state', 'settled_at'])

        if not (input_tokens or output_tokens or cost_usd):
            return None
        return UsageEvent.objects.create(
            user_id=reservation.user_id,
            kind=reservation.kind,
            model=(model or reservation.model)[:200],
            input_tokens=max(0, int(input_tokens)),
            output_tokens=max(0, int(output_tokens)),
            cost_usd=Decimal(str(cost_usd)),
            reservation_id=reservation.pk,
            outcome=outcome,
            estimated=estimated,
        )


def _adjust_locked(reservation_id, input_tokens, output_tokens, cost_usd, model='') -> UsageEvent | None:
    base = UsageEvent.objects.filter(reservation_id=reservation_id).first()
    if base is not None and not base.estimated:
        return None  # already the provider's own figures
    if UsageEvent.objects.filter(adjusts_reservation=reservation_id).exists():
        return None
    source = base or UsageReservation.objects.filter(pk=reservation_id).first()
    if source is None:
        return None
    # Compared as totals: an expired reservation is recorded as input only.
    charged = base.input_tokens + base.output_tokens if base else 0
    extra = max(0, int(input_tokens) + int(output_tokens) - charged)
    extra_output = min(extra, int(output_tokens))
    extra_input = extra - extra_output
    extra_cost = max(Decimal(0), Decimal(str(cost_usd)) - (base.cost_usd if base else 0))
    if not (extra_input or extra_output or extra_cost):
        return None  # the estimate covered it; it is kept, never credited back
    event = UsageEvent.objects.create(
        user_id=source.user_id, kind=source.kind, model=(model or source.model)[:200],
        input_tokens=extra_input, output_tokens=extra_output, cost_usd=extra_cost,
        adjusts_reservation=reservation_id, outcome=UsageEvent.OUTCOME_ADJUSTED, estimated=False,
    )
    emit('assistant.usage_adjusted', SUCCESS, reservation=str(reservation_id))
    return event


def reconcile_usage(reservation_id, *, input_tokens: int, output_tokens: int, cost_usd,
                    model: str = '') -> UsageEvent | None:
    """Record usage the provider reported for a call that was charged an
    estimate. Adds the difference when the real figures are higher, at most
    once; returns the adjustment or None. A lower figure changes nothing: the
    ledger is append-only and errs towards having spent more."""
    with transaction.atomic():
        lock()
        reservation = UsageReservation.objects.select_for_update().filter(pk=reservation_id).first()
        if reservation is not None and reservation.state == UsageReservation.STATE_ACTIVE:
            return settle(reservation_id, input_tokens=input_tokens, output_tokens=output_tokens,
                          cost_usd=cost_usd, model=model)
        return _adjust_locked(reservation_id, input_tokens, output_tokens, cost_usd, model)


def _reconcile_expired_locked(now=None, limit: int = 500) -> int:
    now = now or timezone.now()
    expired = list(
        _active().filter(expires_at__lt=now).select_for_update(skip_locked=True).order_by('expires_at')[:limit]
    )
    charged = 0
    for reservation in expired:
        never_begun = reservation.begun_at is None
        reservation.state = UsageReservation.STATE_SETTLED if never_begun else UsageReservation.STATE_EXPIRED
        reservation.settled_at = now
        reservation.save(update_fields=['state', 'settled_at'])
        if never_begun:
            continue
        charged += 1
        UsageEvent.objects.create(
            user_id=reservation.user_id,
            kind=reservation.kind,
            model=reservation.model,
            input_tokens=reservation.reserved_tokens,
            output_tokens=0,
            cost_usd=reservation.reserved_usd,
            reservation_id=reservation.pk,
            outcome=UsageEvent.OUTCOME_EXPIRED,
            estimated=True,
        )
    if charged:
        logger.warning('Settled %s expired assistant reservation(s) at their reserved amount.', charged)
        emit('assistant.reservation_expired', SUCCESS, count=charged)
    return len(expired)


def reconcile_expired(now=None, limit: int = 500) -> int:
    with transaction.atomic():
        lock()
        return _reconcile_expired_locked(now, limit)


def record_unreserved(user_id, kind: str, *, input_tokens: int, output_tokens: int, cost_usd, model: str = '',
                      outcome: str = UsageEvent.OUTCOME_COMPLETE, estimated: bool = False) -> UsageEvent | None:
    """Spend inside an already-admitted call (e.g. the query embedding of a
    turn's article search). Never skipped silently except for zero usage."""
    if not (input_tokens or output_tokens or cost_usd):
        return None
    with transaction.atomic():
        lock()
        return UsageEvent.objects.create(
            user_id=user_id, kind=kind, model=(model or '')[:200],
            input_tokens=max(0, int(input_tokens)), output_tokens=max(0, int(output_tokens)),
            cost_usd=Decimal(str(cost_usd)), outcome=outcome, estimated=estimated,
        )
