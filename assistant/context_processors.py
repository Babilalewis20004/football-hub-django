from django.conf import settings

from .guardrails import can_use_assistant, rollout_complete

# What base.html renders in the corner:
#   'assistant' - the AI assistant (user may use it)
#   'login'     - the assistant's log-in prompt (anonymous, once the rollout
#                 is complete: not staff-only and 100%)
#   ''          - nothing (feature off, or not rolled out to this user yet).
#                 The human-only chat widget this used to fall back to was
#                 retired in Phase 6: people reach staff through the
#                 assistant's "Talk to a person" handoff.
WIDGET_ASSISTANT = 'assistant'
WIDGET_LOGIN = 'login'
WIDGET_NONE = ''


def assistant_widget(request):
    user = getattr(request, 'user', None)

    if not settings.ASSISTANT_ENABLED or user is None:
        mode = WIDGET_NONE
    elif user.is_authenticated:
        mode = WIDGET_ASSISTANT if can_use_assistant(user) else WIDGET_NONE
    else:
        mode = WIDGET_LOGIN if rollout_complete() else WIDGET_NONE

    return {
        'assistant_widget_mode': mode,
        'assistant_max_input_chars': settings.ASSISTANT_MAX_INPUT_CHARS,
    }
