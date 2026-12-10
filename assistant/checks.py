from django.conf import settings
from django.core.checks import Error, register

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

    return errors
