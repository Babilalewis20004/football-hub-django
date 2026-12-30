"""Conversation memory.

Short-term: the newest complete (question, answer) turns that fit in
HISTORY_TOKEN_BUDGET are replayed to the model. Only final answers are
replayed, never tool output. Older turns are folded into
Conversation.summary by a background job (assistant.tasks) and given to the
model as a <conversation_summary> block.

Personalisation comes from structured data via tools (favourite team,
bookmarks), never from free-form "remember this" memory.
"""
from dataclasses import dataclass

from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart

from .guardrails import redact_pii
from .models import Conversation, Message

HISTORY_TOKEN_BUDGET = 4000
# How far back to look for turns; anything older is summary territory.
HISTORY_SCAN_LIMIT = 60


def estimate_tokens(text: str) -> int:
    """~4 characters per token for English. Used for budgeting the history
    window and for reservations/estimates in assistant.ledger (a cancelled
    stream's charge is flagged UsageEvent.estimated)."""
    return len(text or '') // 4 + 1


@dataclass(frozen=True)
class Turn:
    user: Message
    assistant: Message

    @property
    def tokens(self) -> int:
        return estimate_tokens(self.user.content) + estimate_tokens(self.assistant.content)


@dataclass(frozen=True)
class History:
    messages: list
    summary: str
    # Complete turns exist that are neither in the window nor summarised.
    needs_summary: bool
    token_estimate: int


def complete_turns(conversation: Conversation, *, exclude_ids=(), after_id=None) -> list[Turn]:
    """(user, assistant) pairs whose reply completed, oldest first."""
    qs = Message.objects.filter(conversation=conversation).exclude(id__in=exclude_ids)
    if after_id:
        qs = qs.filter(id__gt=after_id)
    recent = list(qs.order_by('-created_at', '-id')[:HISTORY_SCAN_LIMIT])[::-1]

    turns = []
    for previous, current in zip(recent, recent[1:]):
        if (
            previous.role == Message.ROLE_USER
            and current.role == Message.ROLE_ASSISTANT
            and current.status == Message.STATUS_COMPLETE
        ):
            turns.append(Turn(previous, current))
    return turns


def build_history(conversation: Conversation, *, exclude_ids=(), budget=HISTORY_TOKEN_BUDGET) -> History:
    turns = complete_turns(
        conversation, exclude_ids=exclude_ids, after_id=conversation.summarized_through_id,
    )

    window, used = [], 0
    for turn in reversed(turns):
        if used + turn.tokens > budget:
            break
        window.append(turn)
        used += turn.tokens
    window.reverse()

    # Replies and the summary are masked too: they can repeat what the
    # reader typed.
    messages = []
    for turn in window:
        messages.append(ModelRequest(parts=[UserPromptPart(content=redact_pii(turn.user.content))]))
        messages.append(ModelResponse(parts=[TextPart(content=redact_pii(turn.assistant.content))]))
    summary = redact_pii(conversation.summary)

    return History(
        messages=messages,
        summary=summary,
        needs_summary=len(window) < len(turns),
        token_estimate=used + estimate_tokens(summary),
    )


def turns_to_summarize(conversation: Conversation, *, budget=HISTORY_TOKEN_BUDGET) -> list[Turn]:
    """The unsummarised turns that have fallen out of the history window."""
    turns = complete_turns(conversation, after_id=conversation.summarized_through_id)
    kept, used = 0, 0
    for turn in reversed(turns):
        if used + turn.tokens > budget:
            break
        kept += 1
        used += turn.tokens
    return turns[:len(turns) - kept]
