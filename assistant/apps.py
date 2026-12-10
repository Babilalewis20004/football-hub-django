from django.apps import AppConfig


class AssistantConfig(AppConfig):
    """AI Football Assistant (docs/architecture/ai-football-assistant.md).

    Phase 1 provides only the knowledge base: published posts are chunked,
    embedded and stored in PostChunk for retrieval. Nothing here is exposed
    to users yet.
    """

    default_auto_field = 'django.db.models.BigAutoField'
    name = 'assistant'

    def ready(self):
        # Registers the Post post_save receiver and the system checks.
        from . import checks, signals  # noqa: F401
