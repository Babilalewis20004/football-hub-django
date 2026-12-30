"""JSON + event-stream endpoints for the assistant widget.

All of them sit behind ASSISTANT_ENABLED and the staff-only rollout gate,
and answer 404 when either says no (so the feature is invisible, not
"forbidden"). They are ordinary Django views: session auth, CSRF, the 2FA
gate and the inactivity timeout all apply, unlike Channels consumers.
"""
import asyncio
import json
from functools import wraps

from asgiref.sync import sync_to_async
from django.conf import settings
from django.http import Http404, HttpResponse, JsonResponse, StreamingHttpResponse
from django.urls import reverse
from django.views.decorators.http import require_http_methods, require_POST

from chat.services import HandoffLimitReached, create_handoff, open_handoff
from core.security_events import DENIED, SUCCESS, emit

from . import guardrails
from .guardrails import GuardrailError
from .models import Conversation, Message
from .streaming import prepare_turn, release_reservation, stream_turn

CONVERSATION_LIST_LIMIT = 50
# The newest messages of one conversation that the widget shows.
MESSAGE_LIST_LIMIT = 200


def _error(code: str, message: str, status: int, retry_after: int | None = None) -> JsonResponse:
    response = JsonResponse({'error': code, 'message': message}, status=status)
    if retry_after:
        response['Retry-After'] = str(retry_after)
    return response


def _json_body(request) -> dict:
    try:
        data = json.loads(request.body or b'{}')
    except (ValueError, RecursionError) as exc:
        # ValueError: bad JSON, bad UTF-8, an over-long number. RecursionError:
        # brackets nested thousands deep.
        raise GuardrailError('invalid_json', 'Request body must be JSON.', 400) from exc
    if not isinstance(data, dict):
        raise GuardrailError('invalid_json', 'Request body must be a JSON object.', 400)
    return data


def assistant_endpoint(view):
    """Feature flag, rollout gate, login, and GuardrailError -> JSON."""
    @wraps(view)
    async def wrapped(request, *args, **kwargs):
        if not settings.ASSISTANT_ENABLED:
            raise Http404
        user = await request.auser()
        if not user.is_authenticated:
            return _error('login_required', 'Log in to use the assistant.', 401)
        if not guardrails.can_use_assistant(user):
            raise Http404
        try:
            response = await view(request, user, *args, **kwargs)
        except GuardrailError as exc:
            await guardrails.arecord_rejection(exc.code)
            return _error(exc.code, exc.message, exc.status, exc.retry_after)
        if response.status_code == 429:  # e.g. 'busy', returned rather than raised
            await guardrails.arecord_rejection('busy')
        return response
    return wrapped


async def _own_conversation(user, conversation_id) -> Conversation:
    conversation = await Conversation.objects.filter(pk=conversation_id, user=user).afirst()
    if conversation is None:
        raise Http404
    return conversation


def _conversation_json(conversation: Conversation) -> dict:
    return {
        'id': str(conversation.id),
        'title': conversation.title,
        'status': conversation.status,
        'updated_at': conversation.updated_at.isoformat(),
    }


def _handoff_json(session) -> dict | None:
    if session is None:
        return None
    return {
        'session_id': session.id,
        'status': session.status,
        'messages_url': reverse('chat_messages', args=[session.id]),
        'socket_path': f'/ws/chat/{session.id}/',
    }


def _message_json(message: Message) -> dict:
    data = {
        'id': message.id,
        'role': message.role,
        'status': message.status,
        'created_at': message.created_at.isoformat(),
    }
    if message.role == Message.ROLE_USER:
        data['text'] = message.content  # shown with textContent, never as HTML
    else:
        data['html'] = message.content_html
        data['citations'] = message.citations
        data['feedback'] = message.feedback
    return data


@assistant_endpoint
@require_http_methods(['GET', 'POST'])
async def conversations(request, user):
    if request.method == 'POST':
        # One without messages is used again, so that asking for new ones
        # does not fill the table: only questions do, and those are limited.
        unused = await Conversation.objects.filter(
            user=user, status=Conversation.STATUS_ACTIVE, messages__isnull=True,
        ).order_by('-created_at').afirst()
        conversation = unused or await Conversation.objects.acreate(user=user)
        return JsonResponse(_conversation_json(conversation), status=200 if unused else 201)

    items = [
        _conversation_json(c)
        async for c in Conversation.objects.filter(user=user).order_by('-updated_at')[:CONVERSATION_LIST_LIMIT]
    ]
    return JsonResponse({'conversations': items})


@assistant_endpoint
@require_POST
async def delete_conversation(request, user, conversation_id):
    conversation = await _own_conversation(user, conversation_id)
    await conversation.adelete()
    return HttpResponse(status=204)


@assistant_endpoint
@require_http_methods(['GET', 'POST'])
async def conversation_messages(request, user, conversation_id):
    conversation = await _own_conversation(user, conversation_id)

    if request.method == 'GET':
        newest = Message.objects.filter(conversation=conversation).order_by('-created_at', '-id')[:MESSAGE_LIST_LIMIT]
        messages = [_message_json(m) async for m in newest][::-1]
        handoff = await sync_to_async(open_handoff)(conversation)
        return JsonResponse({
            'conversation': _conversation_json(conversation),
            'messages': messages,
            'handoff': _handoff_json(handoff),
        })

    prompt = guardrails.clean_input(_json_body(request).get('message'))
    if conversation.status == Conversation.STATUS_ESCALATED:
        return _error('escalated', 'This conversation is with our support team now.', 409)

    await sync_to_async(guardrails.enforce_turn_limits)(user.id)
    if not await guardrails.aacquire_stream_lock(user.id):
        return _error('busy', 'Wait for the current reply to finish first.', 429, retry_after=5)

    reservation_id = None
    try:
        # Authoritative budget/concurrency check: reserves the turn's
        # worst-case spend under a site-wide lock (assistant.ledger).
        reservation_id = await sync_to_async(guardrails.admit_turn)(user.id)
        turn = await sync_to_async(prepare_turn)(conversation, user.id, prompt, reservation_id)
    except BaseException:
        await asyncio.shield(sync_to_async(release_reservation)(reservation_id))
        await guardrails.arelease_stream_lock(user.id)
        raise

    # From here stream_turn owns the lock and releases it on every exit. If
    # it never runs (the reader left meanwhile), lock and reservation lapse
    # after guardrails.BEGIN_WITHIN_SECONDS.
    response = StreamingHttpResponse(stream_turn(turn), content_type='text/event-stream; charset=utf-8')
    response['Cache-Control'] = 'no-cache, no-store'
    response['X-Accel-Buffering'] = 'no'
    return response


@assistant_endpoint
@require_POST
async def request_handoff(request, user, conversation_id):
    """"Talk to a human": hand the conversation to the support team."""
    conversation = await _own_conversation(user, conversation_id)
    reason = _json_body(request).get('reason', '')
    if not isinstance(reason, str):
        raise GuardrailError('invalid_reason', 'Send the reason as text.', 400)
    reason = guardrails.clean_input(reason) if reason.strip() else ''

    existing = await sync_to_async(open_handoff)(conversation)
    if existing is not None:  # idempotent: re-confirming costs nothing
        return JsonResponse(_handoff_json(existing), status=200)

    # Each handoff pings every support agent: it shares the question
    # limits, and has its own daily cap, counted in the database under a
    # per-account lock (chat.services.create_handoff).
    await sync_to_async(guardrails.enforce_rate_limit)(user.id)
    try:
        session, created = await sync_to_async(create_handoff)(
            conversation, reason=reason, daily_limit=settings.ASSISTANT_HANDOFFS_PER_DAY)
    except HandoffLimitReached as exc:
        await sync_to_async(emit)('assistant.handoff_refused', DENIED, user_id=user.id)
        raise GuardrailError(
            'handoff_limit',
            "You have reached today's limit for contacting the team from the assistant. Try again tomorrow.",
            429,
            retry_after=guardrails.seconds_to_midnight(),
        ) from exc
    if created:
        await sync_to_async(emit)('assistant.handoff', SUCCESS, user_id=user.id, chat_id=session.id)
    return JsonResponse(_handoff_json(session), status=201 if created else 200)


@assistant_endpoint
@require_POST
async def message_feedback(request, user, message_id):
    value = _json_body(request).get('value')
    if value not in (-1, 0, 1) or isinstance(value, bool):
        raise GuardrailError('invalid_feedback', 'Feedback must be -1, 0 or 1.', 400)

    updated = await Message.objects.filter(
        pk=message_id, role=Message.ROLE_ASSISTANT, conversation__user=user,
    ).aupdate(feedback=value)
    if not updated:
        raise Http404
    return JsonResponse({'id': message_id, 'feedback': value})
