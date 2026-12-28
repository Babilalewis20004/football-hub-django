from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404
from django.contrib.auth.decorators import login_required
from django.views.decorators.http import require_POST
from django.template.loader import render_to_string
import logging

logger = logging.getLogger("blog")

from blog.models import Post, Bookmark
from blog.permissions import can_view_post


@require_POST
@login_required
def like_post(request, slug):
    post = get_object_or_404(Post, slug=slug)

    if not can_view_post(request.user, post):
        # Same 404 as a missing slug: no oracle for unpublished titles.
        raise Http404("No post matches the given query.")

    # Toggle like
    if post.likes.filter(pk=request.user.pk).exists():
        post.likes.remove(request.user)
        logger.info("User %s unliked post %s", request.user.pk, post.pk)
    else:
        post.likes.add(request.user)
        logger.info("User %s liked post %s", request.user.pk, post.pk)

    is_bookmarked = Bookmark.objects.filter(user=request.user, post=post).exists()

    # Re-render the whole engagement block (like/comment/share/bookmark icons
    # + the likes/views count line) so the count stays in sync with the icon
    # state in a single HTMX swap, instead of drifting out of sync with a
    # narrower partial that only covered the button itself.
    html = render_to_string(
        "partials/post_engagement.html",
        {"post": post, "user": request.user, "is_bookmarked": is_bookmarked},
        request=request,
    )

    return HttpResponse(html)

@require_POST
@login_required
def bookmark_post(request, slug):
    post = get_object_or_404(Post, slug=slug)

    if not can_view_post(request.user, post):
        # Same 404 as a missing slug: no oracle for unpublished titles.
        raise Http404("No post matches the given query.")

    bookmark, created = Bookmark.objects.get_or_create(user=request.user, post=post)
    if created:
        logger.info("User %s bookmarked post %s", request.user.pk, post.pk)
    else:
        bookmark.delete()
        logger.info("User %s removed bookmark from post %s", request.user.pk, post.pk)

    html = render_to_string(
        "partials/post_engagement.html",
        {"post": post, "user": request.user, "is_bookmarked": created},
        request=request,
    )

    return HttpResponse(html)
