"""The container this process runs in (settings.SERVICE, docker-compose.yml)."""
from django.conf import settings
from django.core.management.base import CommandError


def require_site_key():
    """Refuse a command that issues links or codes, or looks for sessions,
    when this container was not given the site's SECRET_KEY: what it signs
    would never work, and it could read no session."""
    if settings.SERVICE in settings.SERVICES_WITHOUT_SITE_KEY:
        raise CommandError(
            f"The '{settings.SERVICE}' container does not have the site's SECRET_KEY, which this command needs. "
            "Run it in the web container instead: docker compose exec web python manage.py ..."
        )
