"""Article HTML policy (TM-05, AWS code review F4).

One explicit allowlist, applied at two points:

* on every write: Post.save() stores only sanitized content, whichever path
  saved it (editor form, Django admin, management command, shell);
* on every read: the post page renders `post.content|sanitized_html`
  (blog.templatetags.blog_html) instead of `|safe`, so content written
  around save() - a queryset .update(), raw SQL, a restored backup - is
  still rendered through the same policy.

The policy keeps what the editor produces for articles (structure, emphasis,
lists, quotes, links, images, simple tables) and removes everything that can
run code or restyle the page: scripts and event handlers, iframes/objects,
forms, `style` attributes and tags, `class`/`id` (no hooking into site CSS
or JS), and URLs other than https/http/mailto (and site-relative links).
Images may only come from this site or over https. Links get
rel="noopener noreferrer nofollow".

Changing the policy only ever needs this module: both points import it.

A text can cost far more to clean than its length suggests: the time grows
with the square of the nesting. Beyond MAX_ELEMENTS or MAX_DEPTH it is refused
(TooComplex); articles from the editor are far below both.
"""
import re
from urllib.parse import urlsplit

import nh3

from core.html import as_browsers_read, fail_closed, plain_formatting

MAX_ELEMENTS = 10_000  # a table with all matches of a season has about 5,000
MAX_DEPTH = 100

ALLOWED_TAGS = {
    "p", "br", "hr", "h2", "h3", "h4", "h5", "h6",
    "strong", "b", "em", "i", "u", "s", "sub", "sup", "small", "mark",
    "blockquote", "q", "cite", "pre", "code",
    "ul", "ol", "li", "dl", "dt", "dd",
    "a", "img", "figure", "figcaption",
    "table", "thead", "tbody", "tfoot", "tr", "th", "td", "caption",
    "span", "div",
}

ALLOWED_ATTRIBUTES = {
    "a": {"href", "title"},
    "img": {"src", "alt", "title", "width", "height"},
    "th": {"colspan", "rowspan", "scope"},
    "td": {"colspan", "rowspan"},
    "ol": {"start"},
    "q": {"cite"},
    "blockquote": {"cite"},
}

URL_SCHEMES = {"https", "http", "mailto"}
IMAGE_SCHEMES = {"https"}
LINK_REL = "noopener noreferrer nofollow"


def _relative(url):
    """Site-relative, not protocol-relative ("//host")."""
    return url.startswith("/") and not url.startswith("//")


def _attribute_filter(tag, attribute, value):
    value = (value or "").strip()
    if tag == "img" and attribute == "src":
        value = as_browsers_read(value)
        if _relative(value):
            return value
        return value if urlsplit(value).scheme.lower() in IMAGE_SCHEMES else None
    if attribute in ("width", "height", "colspan", "rowspan", "start"):
        return value if value.isdigit() and len(value) <= 4 else None
    return value


_OPENING_TAG = re.compile(r"<[a-zA-Z]")
# nh3 writes every tag in this form, and closes every element in order.
_CLEANED_TAG = re.compile(r'<(/?)([a-z0-9]+)(?: [^\s=]+="[^"]*")*>')
_NEVER_CLOSED = {"br", "hr", "img"}


class TooComplex(ValueError):
    """Too many elements, or nested too deeply. The message is for the author."""


def _check_count(html):
    if max(html.count("</"), len(_OPENING_TAG.findall(html))) > MAX_ELEMENTS:
        raise TooComplex(f"The text has more than {MAX_ELEMENTS} paragraphs, links, table cells and other elements.")


def _depth(cleaned):
    level = deepest = 0
    for end, tag in _CLEANED_TAG.findall(cleaned):
        if end:
            level -= 1
        elif tag not in _NEVER_CLOSED:
            level += 1
            deepest = max(deepest, level)
    return deepest


def clean_html(html):
    html = plain_formatting(html or "")
    _check_count(html)
    cleaned = nh3.clean(
        html,
        tags=ALLOWED_TAGS,
        clean_content_tags={"script", "style"},
        attributes=ALLOWED_ATTRIBUTES,
        attribute_filter=fail_closed(_attribute_filter),
        url_schemes=URL_SCHEMES,
        link_rel=LINK_REL,
        strip_comments=True,
    )
    _check_count(cleaned)  # it can have more than the text had, and has to pass when it is read
    if _depth(cleaned) > MAX_DEPTH:
        raise TooComplex(f"Lists, quotes or tables in the text are nested more than {MAX_DEPTH} levels deep.")
    return cleaned
