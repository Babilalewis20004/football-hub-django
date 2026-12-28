from django.apps import AppConfig


class BlogConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'blog'

    def ready(self):
        # Registers the outbox handler for post announcements, in the web
        # process and in the RQ worker alike.
        from . import workflow  # noqa: F401
