from django.conf import settings
from django.core.checks import Error, register

from .guardrails import STREAM_LOCK_SECONDS
from .loadtest import LOADTEST_MODEL
from .models import EMBEDDING_DIMENSIONS


@register()
def check_embedding_settings(app_configs, **kwargs):
    errors = []

    if settings.ASSISTANT_EMBEDDING_DIMS != EMBEDDING_DIMENSIONS:
        errors.append(Error(
            f'ASSISTANT_EMBEDDING_DIMS is {settings.ASSISTANT_EMBEDDING_DIMS} but the '
            f'PostChunk.embedding column holds {EMBEDDING_DIMENSIONS}-dimensional vectors.',
            hint=(
                'Use an embedding size of EMBEDDING_DIMENSIONS, or change '
                'assistant.models.EMBEDDING_DIMENSIONS, add a migration and run '
                '`manage.py reindex_posts --all`.'
            ),
            id='assistant.E001',
        ))

    model = settings.ASSISTANT_EMBEDDING_MODEL
    if model and ':' not in model:
        errors.append(Error(
            f'ASSISTANT_EMBEDDING_MODEL "{model}" has no provider prefix.',
            hint='Use the "<provider>:<model>" form, e.g. "openai:<model-name>".',
            id='assistant.E002',
        ))

    if settings.ASSISTANT_ENABLED:
        chat_model = settings.ASSISTANT_MODEL
        if not chat_model or ':' not in chat_model:
            errors.append(Error(
                'ASSISTANT_ENABLED is True but ASSISTANT_MODEL is not a "<provider>:<model>" id.',
                hint='Set ASSISTANT_MODEL, e.g. "anthropic:<model-name>", or set ASSISTANT_ENABLED=False.',
                id='assistant.E003',
            ))

    if settings.ASSISTANT_MODEL == LOADTEST_MODEL and not settings.ASSISTANT_ALLOW_LOADTEST_MODEL:
        errors.append(Error(
            f'ASSISTANT_MODEL is the offline load-test model "{LOADTEST_MODEL}".',
            hint='Set ASSISTANT_ALLOW_LOADTEST_MODEL=True for a load-test deployment, '
                 'or configure a real model.',
            id='assistant.E004',
        ))

    # A reservation must outlive the call it covers, and the stream lock the
    # stream, or a slow turn is charged as if its process had died (IR-04).
    longest = max(settings.ASSISTANT_TURN_TIMEOUT_SECONDS, settings.ASSISTANT_REQUEST_TIMEOUT_SECONDS)
    if not 0 < longest < min(settings.ASSISTANT_RESERVATION_TTL_SECONDS, STREAM_LOCK_SECONDS):
        errors.append(Error(
            'ASSISTANT_TURN_TIMEOUT_SECONDS and ASSISTANT_REQUEST_TIMEOUT_SECONDS must be positive and shorter '
            f'than ASSISTANT_RESERVATION_TTL_SECONDS and the stream lock ({STREAM_LOCK_SECONDS}s).',
            id='assistant.E006',
        ))

    if not 0 <= settings.ASSISTANT_ROLLOUT_PERCENT <= 100:
        errors.append(Error(
            f'ASSISTANT_ROLLOUT_PERCENT is {settings.ASSISTANT_ROLLOUT_PERCENT}.',
            hint='Use a whole number from 0 to 100.',
            id='assistant.E005',
        ))

    return errors
