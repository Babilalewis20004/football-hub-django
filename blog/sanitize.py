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
"""
from urllib.parse import urlsplit

import nh3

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
    """Site-relative, not protocol-relative ("//host", "/\\host")."""
    return url.startswith("/") and url[1:2] not in ("/", "\\")


def _attribute_filter(tag, attribute, value):
    value = (value or "").strip()
    if tag == "img" and attribute == "src":
        if _relative(value):
            return value
        return value if urlsplit(value).scheme.lower() in IMAGE_SCHEMES else None
    if attribute in ("width", "height", "colspan", "rowspan", "start"):
        return value if value.isdigit() and len(value) <= 4 else None
    return value


def clean_html(html):
    return nh3.clean(
        html or "",
        tags=ALLOWED_TAGS,
        clean_content_tags={"script", "style"},
        attributes=ALLOWED_ATTRIBUTES,
        attribute_filter=_attribute_filter,
        url_schemes=URL_SCHEMES,
        link_rel=LINK_REL,
        strip_comments=True,
    )
