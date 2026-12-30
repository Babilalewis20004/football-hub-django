from django.apps import AppConfig


class CoreConfig(AppConfig):
    """Cross-cutting security plumbing (consolidated remediation): the
    transactional outbox, the allowlisted background-job class, structured
    security events, request correlation and uploaded-image handling."""

    default_auto_field = "django.db.models.BigAutoField"
    name = "core"

    def ready(self):
        from . import checks  # noqa: F401  registers system checks
