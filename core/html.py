"""What both HTML policies need, that of articles (blog.sanitize) and that of
the assistant's replies (assistant.guardrails)."""
import re

_IGNORED = str.maketrans({"\t": None, "\n": None, "\r": None, "\\": "/"})

# The formatting elements of the HTML standard, without <a>.
_FORMATTING = re.compile(r"<(b|big|code|em|font|i|nobr|s|small|strike|strong|tt|u)[\t\n\f\r /][^>]*(>|\Z)", re.IGNORECASE)


def as_browsers_read(url):
    """An address the way a browser takes it: no outer space, no tab or line
    break anywhere, and a backslash is a slash. Check this one, not the text."""
    return (url or "").strip().translate(_IGNORED)


def fail_closed(attribute_filter):
    """`attribute_filter` for nh3.clean(), which keeps an attribute as it was
    when its filter raises an error. urlsplit() does so for some addresses, so
    they got past the filter. Here such an attribute is dropped."""
    def checked(tag, attribute, value):
        try:
            return attribute_filter(tag, attribute, value)
        except Exception:  # noqa: BLE001 - whatever it is, it was not allowed
            return None

    return checked


def plain_formatting(html):
    """`html` with no attributes on its formatting tags; neither policy keeps
    one. A parser opens formatting that a paragraph left open again in every
    later one. It limits how often for equal tags only, so 42 KB of
    <b x=1><b x=2>... and paragraphs took more than 1 GB of memory."""
    return _FORMATTING.sub(r"<\1\2", html)
