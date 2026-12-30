from django import template
from django.utils.html import format_html
from django.utils.safestring import mark_safe

from blog.sanitize import TooComplex, clean_html

register = template.Library()


@register.simple_tag(takes_context=True)
def page_url(context, number, param=""):
    """This page's address with another page number, keeping the rest of the
    query string: the search text, or the page of the other list."""
    query = context["request"].GET.copy()
    query[param or "page"] = number
    return "?" + query.urlencode()


@register.filter
def sanitized_html(value):
    """Render stored article HTML through the article policy (blog.sanitize),
    whatever path wrote it. Use instead of |safe for post content."""
    try:
        # Bandit B308/B703 (mark_safe) are suppressed for this line only: the value is
        # the output of the nh3 allowlist (blog.sanitize.clean_html).
        return mark_safe(clean_html(value))  # nosec B308 B703
    except TooComplex:  # written around Post.save(), which refuses it
        return format_html("<p>{}</p>", "This article is too complex to be shown. An editor can simplify it.")
