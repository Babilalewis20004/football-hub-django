"""Runs one assistant turn and turns it into a server-sent event stream.

Events (each `event: <name>\\ndata: <json>\\n\\n`):
  meta       {message_id, conversation_id}           once, first
  tool       {name, label}                           when a tool is called
  delta      {text}                                  streamed answer text
  handoff    {session_id}                            a confirmed handoff (not sent by the agent)
  handoff_offer {confirm_url}                       the agent offers a handoff; the reader confirms
  citations  {citations: [{post_id, slug, title, url}]}
  done       {message_id, html, usage}               final sanitized reply
  error      {code, message}                         instead of citations/done

The streamed deltas are plain text for live display (the widget inserts
them as text, never HTML). `done.html` is the sanitized rendering of the
final answer and replaces them.
"""
import asyncio
import json
import logging
import time
from dataclasses import dataclass

from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from pydantic_ai.exceptions import UsageLimitExceeded
from pydantic_ai.messages import (
    FunctionToolCallEvent,
    ModelResponse,
    PartDeltaEvent,
    PartStartEvent,
    TextPart,
    TextPartDelta,
)
from pydantic_ai.run import AgentRunResultEvent
from pydantic_ai.usage import RunUsage

from core.text import exception_outline, storable

from . import billing, guardrails, ledger
from .agent import TOOL_LABELS, AssistantDeps, agent, cited_sources, get_model, model_settings, usage_limits
from .memory import History, build_history, estimate_tokens
from .models import Conversation, Message, UsageEvent

logger = logging.getLogger('assistant')

SYSTEM_PROMPT_TOKEN_ESTIMATE = 1000
TITLE_LENGTH = 80


def sse(event: str, data: dict) -> bytes:
    return f'event: {event}\ndata: {json.dumps(data, separators=(",", ":"))}\n\n'.encode()


@dataclass
class Turn:
    conversation_id: object
    user_id: int
    prompt: str
    user_message_id: int
    assistant_message_id: int
    history: History
    # The admission reservation this turn settles (assistant.ledger). None
    # only for callers that bypass the views (tests, evals): their usage is
    # then recorded without a reservation.
    reservation_id: object = None


def prepare_turn(conversation: Conversation, user_id: int, prompt: str, reservation_id=None) -> Turn:
    """Persist the question and a placeholder reply, and build the history
    (which must not include either).

    Runs while the caller holds the user's stream lock, so any other reply
    of theirs still marked 'streaming' is dead: its stream never started or
    its process died. Close those off as errors so they don't linger.
    """
    with transaction.atomic():
        Message.objects.filter(
            conversation__user_id=user_id, role=Message.ROLE_ASSISTANT, status=Message.STATUS_STREAMING,
        ).update(status=Message.STATUS_ERROR)

        user_message = Message.objects.create(
            conversation=conversation, role=Message.ROLE_USER, content=prompt,
        )
        assistant_message = Message.objects.create(
            conversation=conversation,
            role=Message.ROLE_ASSISTANT,
            status=Message.STATUS_STREAMING,
            model=settings.ASSISTANT_MODEL,
        )
        if not conversation.title:
            conversation.title = prompt[:TITLE_LENGTH]
        conversation.save(update_fields=['title', 'updated_at'])

    history = build_history(conversation, exclude_ids=[user_message.id, assistant_message.id])
    return Turn(conversation.id, user_id, prompt, user_message.id, assistant_message.id, history, reservation_id)


OUTCOMES = {
    Message.STATUS_COMPLETE: UsageEvent.OUTCOME_COMPLETE,
    Message.STATUS_CANCELLED: UsageEvent.OUTCOME_CANCELLED,
    Message.STATUS_ERROR: UsageEvent.OUTCOME_ERROR,
    Message.STATUS_BLOCKED: UsageEvent.OUTCOME_BLOCKED,
}


def _save_reply(turn: Turn, *, estimated: bool = False, **fields) -> None:
    """Persist the reply and settle its usage in the ledger together."""
    for name in ('content', 'content_html'):
        if name in fields:
            fields[name] = storable(fields[name])
    usage = {
        'input_tokens': fields.get('input_tokens', 0),
        'output_tokens': fields.get('output_tokens', 0),
        'cost_usd': fields.get('cost_usd', 0),
        'model': fields.get('model') or settings.ASSISTANT_MODEL,
    }
    with transaction.atomic():
        ledger.lock()  # before any row lock: see assistant.ledger
        Message.objects.filter(pk=turn.assistant_message_id).update(**fields)
        if turn.reservation_id is not None:
            ledger.settle(
                turn.reservation_id,
                outcome=OUTCOMES.get(fields.get('status'), UsageEvent.OUTCOME_ERROR),
                estimated=estimated,
                **usage,
            )
        else:
            guardrails.record_usage(turn.user_id, UsageEvent.KIND_TURN, **usage)


def release_reservation(reservation_id) -> None:
    """Free a reservation whose turn never started (no model call made)."""
    if reservation_id is not None:
        ledger.settle(reservation_id, input_tokens=0, output_tokens=0, cost_usd=0,
                      outcome=UsageEvent.OUTCOME_ERROR)


def _turn_rates():
    try:
        return ledger.worst_rates(ledger.turn_models())
    except ledger.Unpriced:
        return None


def _price(input_tokens: int, output_tokens: int, rates):
    cost = guardrails.turn_cost(input_tokens, output_tokens)
    if not cost and rates is not None:
        cost = rates.cost(input_tokens, output_tokens)
    return cost


def _request_estimate(turn: Turn, done: RunUsage) -> int:
    """Input tokens of one more request: the turn's context, or everything
    the finished requests sent and received if that is more (each request
    resends what came before)."""
    context = turn.history.token_estimate + estimate_tokens(turn.prompt) + SYSTEM_PROMPT_TOKEN_ESTIMATE
    return max(context, (done.input_tokens or 0) + (done.output_tokens or 0))


def _failed_attempts(turn: Turn, done: RunUsage, attempts: int) -> tuple[int, int]:
    """Conservative (input, output) for failed requests that may have been
    billed: full context in, a full-length reply out, for each."""
    return attempts * _request_estimate(turn, done), attempts * settings.ASSISTANT_MAX_OUTPUT_TOKENS


def _unfinished_usage(turn: Turn, done: RunUsage, partial: str, rates, *, failure=None, failures=(),
                      in_flight=True):
    """Usage of a turn that did not finish: (input, output, cost, estimated).

    ``done`` is what the provider reported for the requests that finished.
    To it is added an estimate for what it did not report: the request that
    was streaming ``partial`` when the reader stopped it, or failed requests
    that may have been billed (assistant.billing). Zero only when nothing
    was billed, or nothing was sent."""
    extra_in = extra_out = 0
    if failure is None:
        if in_flight:
            extra_in, extra_out = _request_estimate(turn, done), estimate_tokens(partial)
    else:
        # `failures` lists what each model of a fallback pair raised; the
        # final exception repeats them, so only one of the two is counted.
        attempts = billing.possibly_billed(failures or [failure])
        if partial:
            attempts = max(1, attempts)
        extra_in, extra_out = _failed_attempts(turn, done, attempts)
        if partial:
            extra_out = max(extra_out, estimate_tokens(partial))
    input_tokens = (done.input_tokens or 0) + extra_in
    output_tokens = (done.output_tokens or 0) + extra_out
    return input_tokens, output_tokens, _price(input_tokens, output_tokens, rates), bool(extra_in or extra_out)


def _maybe_queue_summary(turn: Turn) -> None:
    if turn.history.needs_summary:
        from .tasks import enqueue_conversation_summary
        enqueue_conversation_summary(turn.conversation_id)


async def stream_turn(turn: Turn):
    """Async generator of SSE bytes for one turn.

    Every exit path persists the reply and releases the user's stream lock:
    normal completion, model errors, the canary guardrail, and the client
    going away. Django consumes streams with aclosing(), so a disconnect or
    Stop arrives here as GeneratorExit (or CancelledError while awaiting).
    """
    started = time.monotonic()
    deps = AssistantDeps(
        user_id=turn.user_id,
        canary=guardrails.canary(),
        summary=turn.history.summary,
        conversation_id=turn.conversation_id,
    )
    streamed: list[str] = []
    persisted = False
    owns_lock = True
    run_usage = RunUsage()  # filled in as each model response completes
    failures: list[Exception] = []  # primary-model errors behind a fallback
    unreported: list[str] = []  # text of the response now streaming
    responses_done = 0
    failure = None
    started_model = False
    rates = await sync_to_async(_turn_rates)()

    try:
        if turn.reservation_id is not None and not await sync_to_async(ledger.begin)(turn.reservation_id):
            # Too late: the reservation has lapsed, and so has the lock,
            # which may belong to another question by now.
            owns_lock = False
            await sync_to_async(_save_reply)(turn, status=Message.STATUS_ERROR)
            persisted = True
            yield sse('error', {'code': 'unavailable', 'message': 'That took too long to start. Please try again.'})
            return
        await guardrails.aextend_stream_lock(turn.user_id)

        yield sse('meta', {'message_id': turn.assistant_message_id, 'conversation_id': str(turn.conversation_id)})

        result = None
        status, error = Message.STATUS_COMPLETE, None
        try:
            model = get_model(failures)
            started_model = True
            async with agent.run_stream_events(
                guardrails.redact_pii(turn.prompt),
                message_history=turn.history.messages,
                deps=deps,
                model=model,
                model_settings=model_settings(),
                usage_limits=usage_limits(),
                usage=run_usage,
                timeout=settings.ASSISTANT_TURN_TIMEOUT_SECONDS,
            ) as events:
                async for event in events:
                    text = None
                    if run_usage.requests != responses_done:
                        responses_done = run_usage.requests
                        unreported.clear()
                    if isinstance(event, PartStartEvent) and isinstance(event.part, TextPart):
                        text = event.part.content
                    elif isinstance(event, PartDeltaEvent) and isinstance(event.delta, TextPartDelta):
                        text = event.delta.content_delta
                    elif isinstance(event, FunctionToolCallEvent):
                        name = event.part.tool_name
                        yield sse('tool', {'name': name, 'label': TOOL_LABELS.get(name, 'Working…')})
                    elif isinstance(event, AgentRunResultEvent):
                        result = event.result

                    if text:
                        streamed.append(text)
                        unreported.append(text)
                        # Whole text so far: a canary split across deltas is still caught.
                        if deps.canary in ''.join(streamed):
                            status = Message.STATUS_BLOCKED
                            break
                        yield sse('delta', {'text': text})
        except UsageLimitExceeded:
            # Raised between requests: every response so far is in run_usage.
            status, error = Message.STATUS_ERROR, ('turn_limit', 'That question needed too much work. Try a narrower question.')
        except Exception as exc:
            failure = exc
            logger.error('Assistant turn failed (conversation=%s): %s', turn.conversation_id, exception_outline(exc))
            status, error = Message.STATUS_ERROR, ('unavailable', 'The assistant could not answer just now. Please try again.')

        latency_ms = int((time.monotonic() - started) * 1000)
        usage = result.usage if result is not None else None
        input_tokens = usage.input_tokens if usage else 0
        output_tokens = usage.output_tokens if usage else 0
        responses = [m for m in result.new_messages() if isinstance(m, ModelResponse)] if result else []
        cost = guardrails.turn_cost(input_tokens, output_tokens, responses, rates)
        estimated = False
        if usage is None:
            # Failed, over the turn limit, or blocked mid-reply.
            input_tokens, output_tokens, cost, estimated = _unfinished_usage(
                turn, run_usage, ''.join(unreported), rates, failure=failure, failures=failures,
                in_flight=status == Message.STATUS_BLOCKED,
            )
        elif failures:
            # The fallback model answered, but the primary may have been
            # billed for the attempts that failed.
            extra_in, extra_out = _failed_attempts(turn, RunUsage(), billing.possibly_billed(failures))
            if extra_in or extra_out:
                input_tokens, output_tokens = input_tokens + extra_in, output_tokens + extra_out
                cost, estimated = cost + _price(extra_in, extra_out, rates), True
        model_name = (responses[-1].model_name if responses and responses[-1].model_name else settings.ASSISTANT_MODEL)

        if deps.handoff:
            yield sse('handoff', deps.handoff)
        if deps.handoff_offer and status != Message.STATUS_BLOCKED:
            # The reader decides: the widget shows a confirm button that
            # posts to the handoff endpoint (brief G).
            yield sse('handoff_offer', {'confirm_url': reverse('assistant:handoff', args=[turn.conversation_id])})

        if status == Message.STATUS_BLOCKED:
            guardrails.log_canary_leak(turn.user_id, turn.conversation_id)
            await sync_to_async(_save_reply)(
                turn, status=status, content='', content_html='',
                input_tokens=input_tokens, output_tokens=output_tokens, cost_usd=cost,
                model=model_name, latency_ms=latency_ms, estimated=estimated,
            )
            persisted = True
            yield sse('error', {'code': 'blocked', 'message': 'That reply was withheld. Please ask something else.'})
            return

        if status == Message.STATUS_ERROR:
            await sync_to_async(_save_reply)(
                turn, status=status, content=''.join(streamed),
                input_tokens=input_tokens, output_tokens=output_tokens, cost_usd=cost,
                model=model_name, latency_ms=latency_ms, estimated=estimated,
            )
            persisted = True
            yield sse('error', {'code': error[0], 'message': error[1]})
            return

        answer = storable(result.output if result is not None else ''.join(streamed))
        html = guardrails.render_answer_html(answer, deps.sources)
        citations = cited_sources(answer, deps.sources)
        await sync_to_async(_save_reply)(
            turn,
            status=Message.STATUS_COMPLETE,
            content=answer,
            content_html=html,
            citations=citations,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=cost,
            model=model_name,
            latency_ms=latency_ms,
            estimated=estimated,
        )
        persisted = True
        await sync_to_async(Conversation.objects.filter(pk=turn.conversation_id).update)(updated_at=timezone.now())
        await sync_to_async(_maybe_queue_summary)(turn)

        yield sse('citations', {'citations': citations})
        yield sse('done', {
            'message_id': turn.assistant_message_id,
            'html': html,
            'usage': {'input_tokens': input_tokens, 'output_tokens': output_tokens},
        })
    except (asyncio.CancelledError, GeneratorExit):
        # Stop button or disconnect. Keep what was shown and bill an
        # estimate: exact usage is only known when a run finishes.
        if not persisted:
            partial = storable(''.join(streamed))
            input_estimate, output_estimate, cost_estimate, estimated = _unfinished_usage(
                turn, run_usage, ''.join(unreported), rates, in_flight=started_model,
            )
            await asyncio.shield(sync_to_async(_save_reply)(
                turn,
                status=Message.STATUS_CANCELLED,
                content=partial,
                content_html=guardrails.render_answer_html(partial, deps.sources),
                input_tokens=input_estimate,
                output_tokens=output_estimate,
                cost_usd=cost_estimate,
                latency_ms=int((time.monotonic() - started) * 1000),
                estimated=estimated,
            ))
        raise
    finally:
        if owns_lock:
            await asyncio.shield(guardrails.arelease_stream_lock(turn.user_id))
