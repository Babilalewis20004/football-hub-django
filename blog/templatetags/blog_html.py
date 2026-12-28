from django import template
from django.utils.safestring import mark_safe

from blog.sanitize import clean_html

register = template.Library()


@register.filter
def sanitized_html(value):
    """Render stored article HTML through the article policy (blog.sanitize),
    whatever path wrote it. Use instead of |safe for post content."""
    # Bandit B308/B703 (mark_safe) are suppressed for this line only: the value is
    # the output of the nh3 allowlist (blog.sanitize.clean_html).
    return mark_safe(clean_html(value))  # nosec B308 B703
