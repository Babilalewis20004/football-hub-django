"""Uploaded images, given out by the visibility of what shows them (E3).

Files under MEDIA_ROOT used to be handed to anyone who knew their name, by
nginx or by the development server: the picture of a draft, of a post that
was unpublished or deleted, or one that had been replaced stayed readable.
Now a file is looked up first:

* used by a published post (as its picture, or inside its text) or as an
  account's avatar, both of which any visitor sees: public;
* used only by posts that are not published: for the people who may open one
  of those posts (Post.objects.visible_to), and not to be stored by caches;
* used by nothing any more, or not an image: 404, like a missing file. The
  files themselves are kept; `manage.py media_report` lists them.

A public image is answered by PublicMediaMiddleware before the session is
opened, so a page full of pictures does not write the reader's session once
per picture, and the answer does not depend on who asks.

With MEDIA_ACCEL_REDIRECT set (behind the bundled nginx) Django only decides:
it names the file in X-Accel-Redirect and nginx sends it.
"""
import posixpath
from urllib.parse import quote

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import SuspiciousFileOperation
from django.core.files.storage import default_storage
from django.db.models import Q
from django.http import Http404, HttpResponse, HttpResponseNotModified
from django.utils.http import http_date
from django.views.decorators.http import require_safe
from django.views.static import was_modified_since

from blog.models import Post

IMAGE_TYPES = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp", ".gif": "image/gif",
}
# Short: this is how long a copy may outlive the post being unpublished.
PUBLIC = "public, max-age=300"
PRIVATE = "private, no-store"
# An image opened by itself can load and run nothing.
IMAGE_CSP = "default-src 'none'; img-src 'self'; sandbox"


def is_servable(name):
    """An image file that exists. Checked before any query."""
    if posixpath.splitext(name)[1].lower() not in IMAGE_TYPES or "\x00" in name or "\\" in name:
        return False
    try:
        return posixpath.normpath(name) == name and default_storage.exists(name)
    except (SuspiciousFileOperation, ValueError, OSError):
        return False


def posts_showing(name):
    address = settings.MEDIA_URL + name
    in_text = Q(content__contains=address)
    if quote(address) != address:
        in_text |= Q(content__contains=quote(address))
    return Post.objects.filter(featured_image=name), Post.objects.filter(in_text)


def is_public(name):
    as_picture, in_text = posts_showing(name)
    return (
        as_picture.published().exists()
        or get_user_model().objects.filter(avatar=name).exists()
        or in_text.published().exists()  # reads the articles: only when nothing else matched
    )


def is_visible_to(user, name):
    return any(posts.visible_to(user).exists() for posts in posts_showing(name))


def _send(request, name, cache_control):
    headers = {"Cache-Control": cache_control, "Content-Security-Policy": IMAGE_CSP}
    content_type = IMAGE_TYPES[posixpath.splitext(name)[1].lower()]
    if settings.MEDIA_ACCEL_REDIRECT:
        headers["X-Accel-Redirect"] = settings.MEDIA_ACCEL_REDIRECT + quote(name)
        return HttpResponse(content_type=content_type, headers=headers)
    try:
        modified = default_storage.get_modified_time(name).timestamp()
        headers["Last-Modified"] = http_date(modified)
        if not was_modified_since(request.META.get("HTTP_IF_MODIFIED_SINCE"), modified):
            return HttpResponseNotModified(headers=headers)
        with default_storage.open(name) as file:
            return HttpResponse(file.read(), content_type=content_type, headers=headers)
    except OSError:  # removed since it was looked up
        raise Http404("No image matches the given query.")


class PublicMediaMiddleware:
    """Answers requests for images every visitor may see (see above); any
    other request goes on to media_file()."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.method in ("GET", "HEAD") and request.path_info.startswith(settings.MEDIA_URL):
            name = request.path_info.removeprefix(settings.MEDIA_URL)
            if is_servable(name) and is_public(name):
                return _send(request, name, PUBLIC)
        return self.get_response(request)


@require_safe
def media_file(request, name):
    """What the middleware left: images for some people, and everything else."""
    if not request.user.is_authenticated or not is_servable(name) or not is_visible_to(request.user, name):
        raise Http404("No image matches the given query.")
    return _send(request, name, PRIVATE)
