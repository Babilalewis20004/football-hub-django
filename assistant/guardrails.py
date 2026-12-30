"""Production guardrails for assistant turns.

Checked in this order before any model call (assistant.views):
monthly spend cap -> per-user daily token budget -> per-user rate limit ->
one live stream per user. Then the input is cleaned on the way in and the
output is sanitized (and checked for a prompt-leak canary) on the way out.

Counters that must be fast and atomic (rate windows, stream lock) live in
the Django cache (Redis in Docker). Anything about money or tokens is
computed from the UsageEvent ledger in Postgres, so it survives restarts,
cache flushes and readers deleting their conversations.
"""
import hashlib
import hmac
import logging
import math
import re
import time
import unicodedata
from html import escape
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from urllib.parse import urlsplit

import markdown
import nh3
from django.conf import settings
from django.core.cache import cache
from django.db.models import Sum
from django.utils import timezone

from chat.models import SUPPORT_ROLES
from core.html import as_browsers_read, fail_closed, plain_formatting
from core.security_events import DENIED, emit
from core.text import exception_outline

from .models import UsageEvent

logger = logging.getLogger('assistant')
security_logger = logging.getLogger('security')

STREAM_LOCK_SECONDS = 180  # outlives the longest allowed reply; nginx cuts at 120s
# From admission to the first byte of the reply. A reader who is gone by then
# leaves a lock and a reservation behind; both lapse after this (R-08).
BEGIN_WITHIN_SECONDS = 30

# Refused requests are not in the usage ledger, so they are counted per
# day and code in the cache for `manage.py assistant_stats`.
REJECTION_CODES = ('rate_limited', 'daily_budget', 'unavailable', 'busy')
REJECTION_COUNTER_SECONDS = 8 * 24 * 3600


@dataclass
class GuardrailError(Exception):
    code: str
    message: str
    status: int
    retry_after: int | None = None

    def __str__(self):
        return f'{self.code}: {self.message}'


# --------------------------------------------------------------------------
# Access
# --------------------------------------------------------------------------

def is_assistant_staff(user) -> bool:
    return user.is_authenticated and (
        user.is_staff or user.is_superuser or getattr(user, 'role', None) in SUPPORT_ROLES
    )


def rollout_bucket(user_id: int) -> int:
    """0-99, stable per user and not guessable from the id (keyed hash)."""
    digest = hmac.new(
        settings.SECRET_KEY.encode(), f'assistant-rollout:{user_id}'.encode(), hashlib.sha256,
    ).digest()
    return int.from_bytes(digest[:4], 'big') % 100


def rollout_complete() -> bool:
    """Everyone (who logs in) gets the assistant."""
    return (
        settings.ASSISTANT_ENABLED
        and not settings.ASSISTANT_STAFF_ONLY
        and settings.ASSISTANT_ROLLOUT_PERCENT >= 100
    )


def can_use_assistant(user) -> bool:
    if not settings.ASSISTANT_ENABLED or not user.is_authenticated:
        return False
    if is_assistant_staff(user):
        return True
    if settings.ASSISTANT_STAFF_ONLY:
        return False
    return rollout_bucket(user.pk) < settings.ASSISTANT_ROLLOUT_PERCENT


# --------------------------------------------------------------------------
# Input
# --------------------------------------------------------------------------

def clean_input(raw) -> str:
    """NFKC-normalise, drop control/format characters (zero-width, bidi
    overrides, NUL...) except newlines and tabs, and enforce the length cap.
    Too-long input is rejected, never silently truncated."""
    if not isinstance(raw, str):
        raise GuardrailError('invalid_message', 'Send your question as text.', 400)
    limit = settings.ASSISTANT_MAX_INPUT_CHARS
    too_long = GuardrailError('message_too_long', f'Keep questions under {limit} characters.', 400)
    # Far too long is refused as it came: one character can become eighteen,
    # and 2.5 MB of them took 1 GB of memory and seven seconds.
    if len(raw) > 4 * limit:
        raise too_long

    text = unicodedata.normalize('NFKC', raw)
    text = ''.join(ch for ch in text if ch in '\n\t' or unicodedata.category(ch)[0] != 'C')
    text = re.sub(r'\n{3,}', '\n\n', text).strip()

    if not text:
        raise GuardrailError('empty_message', 'Type a question first.', 400)
    if len(text) > limit:
        raise too_long
    return text


# Outbound minimisation (TM-18): contact details a reader types are not
# needed to answer a football question, so they are replaced before the
# text leaves for the model provider. What is stored and shown back to the
# reader is unchanged.
_EMAIL = re.compile(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+')
# 9+ digits, optionally led by + and split by spaces, dots, dashes or
# brackets. Scores ("2-1"), years and short numbers are left alone.
_PHONE = re.compile(r'(?<![\w])\+?\d(?:[\s().-]{0,2}\d){8,}(?![\w])')


def redact_pii(text: str) -> str:
    if not settings.ASSISTANT_REDACT_PII or not text:
        return text
    return _PHONE.sub('[phone number]', _EMAIL.sub('[email address]', text))


# --------------------------------------------------------------------------
# Rate limit and stream lock (cache)
# --------------------------------------------------------------------------

def cache_unavailable(exc) -> GuardrailError:
    """The assistant's request limits and stream lock live in the cache. If
    it is down they cannot be checked, so the request is refused cleanly
    (fail closed, IR-07) instead of ending in a server error."""
    logger.error('Assistant refused a request: cache unavailable (%s)', type(exc).__name__)
    return GuardrailError(
        'unavailable', 'The assistant is taking a break for now. Please try again later.', 503, retry_after=60,
    )


def _cache_errors():
    from redis.exceptions import RedisError

    return (RedisError, OSError)


def enforce_rate_limit(user_id: int, now: float | None = None) -> None:
    try:
        _count_request(user_id, now)
    except _cache_errors() as exc:
        raise cache_unavailable(exc) from exc


def _count_request(user_id: int, now: float | None = None) -> None:
    now = time.time() if now is None else now
    windows = (
        ('minute', 60, settings.ASSISTANT_RATE_LIMIT_PER_MINUTE),
        ('day', 86400, settings.ASSISTANT_RATE_LIMIT_PER_DAY),
    )
    for name, length, limit in windows:
        window = int(now // length)
        key = f'assistant:rate:{name}:{user_id}:{window}'
        cache.add(key, 0, timeout=length + 5)
        try:
            count = cache.incr(key)
        except ValueError:  # expired between add() and incr()
            cache.set(key, 1, timeout=length + 5)
            count = 1
        if count > limit:
            raise GuardrailError(
                'rate_limited',
                'You are sending questions too quickly. Try again shortly.'
                if name == 'minute' else
                "You have reached today's question limit. Try again tomorrow.",
                429,
                retry_after=max(1, math.ceil((window + 1) * length - now)),
            )


def _lock_key(user_id: int) -> str:
    return f'assistant:stream-lock:{user_id}'


async def aacquire_stream_lock(user_id: int) -> bool:
    """Held briefly at first; aextend_stream_lock() when the reply starts."""
    try:
        return await cache.aadd(_lock_key(user_id), 1, timeout=BEGIN_WITHIN_SECONDS)
    except _cache_errors() as exc:
        raise cache_unavailable(exc) from exc


async def aextend_stream_lock(user_id: int) -> None:
    try:
        if not await cache.atouch(_lock_key(user_id), STREAM_LOCK_SECONDS):
            await cache.aadd(_lock_key(user_id), 1, timeout=STREAM_LOCK_SECONDS)
    except _cache_errors():
        logger.warning('Could not extend an assistant stream lock; it may end before the reply does')


async def arelease_stream_lock(user_id: int) -> None:
    try:
        await cache.adelete(_lock_key(user_id))
    except _cache_errors():
        # Runs while a turn ends; it must not hide the turn's own result.
        logger.warning('Could not release an assistant stream lock; it expires in %ss', STREAM_LOCK_SECONDS)


def rejection_key(day, code: str) -> str:
    return f'assistant:rejected:{day.isoformat()}:{code}'


async def arecord_rejection(code: str) -> None:
    """Count a refused request (429/503) for today. Best effort: monitoring
    must never turn a clean refusal into a server error."""
    if code not in REJECTION_CODES:
        return
    logger.info('Assistant request refused: %s', code)
    key = rejection_key(timezone.now().date(), code)
    try:
        if not await cache.aadd(key, 1, timeout=REJECTION_COUNTER_SECONDS):
            await cache.aincr(key)
    except Exception as exc:  # noqa: BLE001 - cache down or key expired mid-way
        logger.warning('Could not record an assistant rejection (%s): %s', code, exception_outline(exc))


def rejection_counts(day) -> dict[str, int]:
    return {code: int(cache.get(rejection_key(day, code)) or 0) for code in REJECTION_CODES}


# --------------------------------------------------------------------------
# Token budget and spend cap (UsageEvent ledger)
# --------------------------------------------------------------------------

def _start_of_day():
    return timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)


def record_usage(user_id, kind: str, *, input_tokens: int, output_tokens: int, cost_usd, model: str = '') -> None:
    """Add spend to the ledger the budgets are computed from. Nothing is
    written for a call that used nothing (e.g. it failed before any model
    request)."""
    from . import ledger

    ledger.record_unreserved(
        user_id, kind, input_tokens=input_tokens, output_tokens=output_tokens, cost_usd=cost_usd, model=model,
    )


def tokens_used_today(user_id: int) -> int:
    totals = UsageEvent.objects.filter(
        user_id=user_id, created_at__gte=_start_of_day(),
    ).aggregate(i=Sum('input_tokens'), o=Sum('output_tokens'))
    return (totals['i'] or 0) + (totals['o'] or 0)


def enforce_daily_budget(user_id: int) -> None:
    # Reserve room for a full-length reply before starting one.
    if tokens_used_today(user_id) + settings.ASSISTANT_MAX_OUTPUT_TOKENS > settings.ASSISTANT_DAILY_TOKEN_BUDGET:
        reset = _start_of_day() + timedelta(days=1)
        raise GuardrailError(
            'daily_budget',
            "You have used today's assistant allowance. It resets at midnight UTC.",
            429,
            retry_after=max(1, math.ceil((reset - timezone.now()).total_seconds())),
        )


def monthly_spend() -> Decimal:
    month_start = _start_of_day().replace(day=1)
    key = f'assistant:spend:{month_start:%Y-%m}'

    def compute():
        total = UsageEvent.objects.filter(created_at__gte=month_start).aggregate(s=Sum('cost_usd'))['s']
        return total or Decimal('0')

    # Cached briefly: this is only the cheap pre-check; ledger.admit decides.
    try:
        return cache.get_or_set(key, compute, timeout=60)
    except _cache_errors():
        return compute()


def enforce_monthly_budget() -> None:
    if monthly_spend() >= Decimal(str(settings.ASSISTANT_MONTHLY_BUDGET_USD)):
        logger.warning('Assistant monthly budget reached; refusing new turns.')
        raise GuardrailError(
            'unavailable',
            'The assistant is taking a break for now. Please try again later.',
            503,
            retry_after=3600,
        )


def seconds_to_midnight() -> int:
    reset = _start_of_day() + timedelta(days=1)
    return max(1, math.ceil((reset - timezone.now()).total_seconds()))


def handoffs_today(user_id: int) -> int:
    """Support chats the user opened today, UTC (handoffs and
    direct chats both notify every agent)."""
    from chat.models import ChatSession

    return ChatSession.objects.filter(visitor_id=user_id, created_at__gte=_start_of_day()).count()


def enforce_turn_limits(user_id: int) -> None:
    """Cheap pre-checks before the stream lock. They read cached/settled
    totals only; the authoritative check is admit_turn(), which also
    counts reservations in flight, under a lock."""
    enforce_monthly_budget()
    enforce_daily_budget(user_id)
    enforce_rate_limit(user_id)


ADMISSION_MESSAGES = {
    'unavailable': ('The assistant is taking a break for now. Please try again later.', 503),
    'daily_budget': ("You have used today's assistant allowance. It resets at midnight UTC.", 429),
    'busy': ('The assistant is busy right now. Try again in a few seconds.', 429),
}


def _refusal(code: str, retry_after: int | None) -> GuardrailError:
    message, status = ADMISSION_MESSAGES[code]
    return GuardrailError(code, message, status, retry_after=retry_after)


def turn_cost_tokens() -> int:
    """Tokens a turn could be billed for at worst. The turn limit is checked
    after each response, so the last request may still run: it resends at
    most what came before (up to the limit again) and adds one reply. With a
    fallback model, both models may be billed for the same requests."""
    from . import ledger

    once = 2 * settings.ASSISTANT_TURN_TOKEN_LIMIT + settings.ASSISTANT_MAX_OUTPUT_TOKENS
    return once * max(1, len(ledger.turn_models()))


def admit_turn(user_id: int):
    """Reserve one turn's worst-case spend (assistant.ledger). Returns the
    reservation id; raises GuardrailError when refused."""
    from . import ledger

    try:
        reservation = ledger.admit(
            user_id=user_id,
            kind=UsageEvent.KIND_TURN,
            models=ledger.turn_models(),
            reserve_tokens=settings.ASSISTANT_TURN_TOKEN_LIMIT,
            cost_tokens=turn_cost_tokens(),
            daily_headroom=settings.ASSISTANT_MAX_OUTPUT_TOKENS,
            concurrency=True,
            begin_within=BEGIN_WITHIN_SECONDS,
        )
    except ledger.Unpriced as exc:
        _warn_unpriced(exc.model_ref or 'unset')
        emit('assistant.unpriced_model', DENIED, user_id=user_id, model=exc.model_ref or 'unset')
        raise _refusal('unavailable', 3600) from exc
    except ledger.AdmissionRefused as exc:
        if exc.code == 'unavailable':
            logger.warning('Assistant monthly budget reached (with reservations); refusing new turns.')
        emit('assistant.budget_refused', DENIED, user_id=user_id, reason=exc.code)
        raise _refusal(exc.code, exc.retry_after) from exc
    return reservation.pk


_warned_unpriced: set[str] = set()


def _warn_unpriced(name: str) -> None:
    if name not in _warned_unpriced:
        _warned_unpriced.add(name)
        logger.warning(
            'No price known for model %s: calls to it are refused (set '
            'ASSISTANT_*_PRICE_PER_MTOK, or ASSISTANT_ALLOW_ZERO_PRICE for a free model).', name,
        )


def turn_cost(input_tokens: int, output_tokens: int, responses=(), rates=None) -> Decimal:
    """USD for one turn. Uses the configured per-million prices when set,
    otherwise PydanticAI's price table per model response. A response the
    table cannot price is charged at ``rates`` (the admitted worst case)
    when given, so an unexpected model name never makes a turn free."""
    pin, pout = settings.ASSISTANT_INPUT_PRICE_PER_MTOK, settings.ASSISTANT_OUTPUT_PRICE_PER_MTOK
    if pin or pout:
        return (Decimal(str(pin)) * input_tokens + Decimal(str(pout)) * output_tokens) / Decimal(1_000_000)

    total = Decimal('0')
    for response in responses:
        try:
            total += Decimal(str(response.cost().total_price))
        except Exception:  # unknown model/provider in the price table
            name = getattr(response, 'model_name', None) or 'unknown'
            usage = getattr(response, 'usage', None)
            if rates is not None and usage is not None:
                total += rates.cost(getattr(usage, 'input_tokens', 0) or 0, getattr(usage, 'output_tokens', 0) or 0)
            else:
                _warn_unpriced(name)
    return total


# --------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------

# No <img> (markdown-image exfiltration), no tables/HTML blocks, no styles.
ALLOWED_TAGS = {'p', 'br', 'ul', 'ol', 'li', 'strong', 'em', 'code', 'pre', 'blockquote', 'a'}


def _href_allowed(href: str) -> bool:
    href = as_browsers_read(href)
    # Site-relative only: "//host" is protocol-relative in browsers.
    if href.startswith('/') and not href.startswith('//'):
        return True
    parts = urlsplit(href)
    return (parts.scheme == 'https' and '@' not in parts.netloc
            and (parts.hostname or '') in settings.ASSISTANT_LINK_ALLOWED_HOSTS)


def _site_path(href: str) -> str:
    return urlsplit(href.strip()).path


def _attribute_filter_for(sources):
    """Keep an href only if it passes _href_allowed and, when the turn's
    retrieved sources are known, a site link points at one of them. The
    model may only link to articles its tools actually returned (an
    injected article cannot plant a link to an arbitrary site page)."""
    source_paths = None if sources is None else {_site_path(url) for url in sources}

    def attribute_filter(tag, attribute, value):
        if tag == 'a' and attribute == 'href':
            value = as_browsers_read(value)  # what is checked is what is written
            if not _href_allowed(value):
                return None
            if source_paths is not None and value.startswith('/') and _site_path(value) not in source_paths:
                return None
        return value

    return fail_closed(attribute_filter)


_EXTERNAL_LINK = re.compile(r'(<a href="https://([^"/?#]+)[^"]*"[^>]*>.*?</a>)', re.S)


def _show_external_hosts(html: str) -> str:
    """Make an external (allowlisted) link's destination visible next to it."""
    def add_host(match):
        host = escape(match.group(2).lower())
        return f'{match.group(1)} ({host})'
    return _EXTERNAL_LINK.sub(add_host, html)


def render_answer_html(text: str, sources=None) -> str:
    """Markdown -> the safe HTML subset. ``sources`` is the turn's
    retrieved-source map (url -> source); live turns always pass it. None
    (offline evals) only applies the syntactic link rules."""
    html = markdown.markdown(text or '', extensions=['sane_lists'])
    cleaned = nh3.clean(
        plain_formatting(html),
        tags=ALLOWED_TAGS,
        attributes={'a': {'href'}},
        url_schemes={'https'},
        link_rel='nofollow noopener noreferrer',
        attribute_filter=_attribute_filter_for(sources),
    )
    return _show_external_hosts(cleaned)


def canary() -> str:
    """A per-deployment secret planted in the system prompt. If it ever
    shows up in a reply, the prompt is being leaked and the reply is
    blocked."""
    digest = hmac.new(settings.SECRET_KEY.encode(), b'assistant-prompt-canary', hashlib.sha256)
    return f'FHC-{digest.hexdigest()[:20]}'


def log_canary_leak(user_id: int, conversation_id) -> None:
    security_logger.warning(
        'Assistant reply blocked: system prompt canary leaked (user=%s conversation=%s)',
        user_id, conversation_id,
    )
