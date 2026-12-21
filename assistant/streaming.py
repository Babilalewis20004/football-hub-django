"""Runs one assistant turn and turns it into a server-sent event stream.

Events (each `event: <name>\\ndata: <json>\\n\\n`):
  meta       {message_id, conversation_id}           once, first
  tool       {name, label}                           when a tool is called
  delta      {text}                                  streamed answer text
  handoff    {session_id}                            the agent handed the chat to staff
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

from . import guardrails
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


def prepare_turn(conversation: Conversation, user_id: int, prompt: str) -> Turn:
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
    return Turn(conversation.id, user_id, prompt, user_message.id, assistant_message.id, history)


def _save_reply(turn: Turn, **fields) -> None:
    """Persist the reply and add its usage to the budget ledger together."""
    with transaction.atomic():
        Message.objects.filter(pk=turn.assistant_message_id).update(**fields)
        guardrails.record_usage(
            turn.user_id,
            UsageEvent.KIND_TURN,
            input_tokens=fields.get('input_tokens', 0),
            output_tokens=fields.get('output_tokens', 0),
            cost_usd=fields.get('cost_usd', 0),
            model=fields.get('model') or settings.ASSISTANT_MODEL,
        )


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

    try:
        yield sse('meta', {'message_id': turn.assistant_message_id, 'conversation_id': str(turn.conversation_id)})

        result = None
        status, error = Message.STATUS_COMPLETE, None
        try:
            async with agent.run_stream_events(
                turn.prompt,
                message_history=turn.history.messages,
                deps=deps,
                model=get_model(),
                model_settings=model_settings(),
                usage_limits=usage_limits(),
            ) as events:
                async for event in events:
                    text = None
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
                        # Whole text so far: a canary split across deltas is still caught.
                        if deps.canary in ''.join(streamed):
                            status = Message.STATUS_BLOCKED
                            break
                        yield sse('delta', {'text': text})
        except UsageLimitExceeded:
            status, error = Message.STATUS_ERROR, ('turn_limit', 'That question needed too much work. Try a narrower question.')
        except Exception:
            logger.exception('Assistant turn failed (conversation=%s)', turn.conversation_id)
            status, error = Message.STATUS_ERROR, ('unavailable', 'The assistant could not answer just now. Please try again.')

        latency_ms = int((time.monotonic() - started) * 1000)
        usage = result.usage if result is not None else None
        input_tokens = usage.input_tokens if usage else 0
        output_tokens = usage.output_tokens if usage else 0
        responses = [m for m in result.new_messages() if isinstance(m, ModelResponse)] if result else []
        cost = guardrails.turn_cost(input_tokens, output_tokens, responses)
        model_name = (responses[-1].model_name if responses and responses[-1].model_name else settings.ASSISTANT_MODEL)

        if deps.handoff:
            # Already committed by the tool, whatever happens to the answer.
            yield sse('handoff', deps.handoff)

        if status == Message.STATUS_BLOCKED:
            guardrails.log_canary_leak(turn.user_id, turn.conversation_id)
            await sync_to_async(_save_reply)(
                turn, status=status, content='', content_html='',
                input_tokens=input_tokens, output_tokens=output_tokens, cost_usd=cost,
                model=model_name, latency_ms=latency_ms,
            )
            persisted = True
            yield sse('error', {'code': 'blocked', 'message': 'That reply was withheld. Please ask something else.'})
            return

        if status == Message.STATUS_ERROR:
            await sync_to_async(_save_reply)(
                turn, status=status, content=''.join(streamed),
                input_tokens=input_tokens, output_tokens=output_tokens, cost_usd=cost,
                model=model_name, latency_ms=latency_ms,
            )
            persisted = True
            yield sse('error', {'code': error[0], 'message': error[1]})
            return

        answer = result.output if result is not None else ''.join(streamed)
        html = guardrails.render_answer_html(answer)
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
            partial = ''.join(streamed)
            output_estimate = estimate_tokens(partial)
            input_estimate = (
                turn.history.token_estimate + estimate_tokens(turn.prompt) + SYSTEM_PROMPT_TOKEN_ESTIMATE
            )
            await asyncio.shield(sync_to_async(_save_reply)(
                turn,
                status=Message.STATUS_CANCELLED,
                content=partial,
                content_html=guardrails.render_answer_html(partial),
                input_tokens=input_estimate,
                output_tokens=output_estimate,
                cost_usd=guardrails.turn_cost(input_estimate, output_estimate),
                latency_ms=int((time.monotonic() - started) * 1000),
            ))
        raise
    finally:
        await asyncio.shield(guardrails.arelease_stream_lock(turn.user_id))
