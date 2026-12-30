from django.apps import AppConfig


class AssistantConfig(AppConfig):
    """AI Football Assistant (docs/architecture/ai-football-assistant.md).
    Its endpoints answer 404 unless ASSISTANT_ENABLED is set."""

    default_auto_field = 'django.db.models.BigAutoField'
    name = 'assistant'

    def ready(self):
        # Registers the Post post_save receiver and the system checks.
        from . import checks, signals  # noqa: F401
