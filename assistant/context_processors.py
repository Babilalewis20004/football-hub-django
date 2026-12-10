from django.conf import settings

from .guardrails import can_use_assistant, rollout_complete

# Which floating widget base.html renders:
#   'assistant' - the AI assistant (user may use it)
#   'login'     - the assistant's log-in prompt (anonymous, once the rollout
#                 is complete: not staff-only and 100%)
#   'support'   - the legacy human live chat (feature off, or not rolled out
#                 to this user yet)
# base.html treats anything else as 'support', so the legacy widget is the
# fallback even where this processor didn't run.
WIDGET_ASSISTANT = 'assistant'
WIDGET_LOGIN = 'login'
WIDGET_SUPPORT = 'support'


def assistant_widget(request):
    user = getattr(request, 'user', None)

    if not settings.ASSISTANT_ENABLED or user is None:
        mode = WIDGET_SUPPORT
    elif user.is_authenticated:
        mode = WIDGET_ASSISTANT if can_use_assistant(user) else WIDGET_SUPPORT
    else:
        mode = WIDGET_LOGIN if rollout_complete() else WIDGET_SUPPORT

    return {
        'assistant_widget_mode': mode,
        'assistant_max_input_chars': settings.ASSISTANT_MAX_INPUT_CHARS,
    }
