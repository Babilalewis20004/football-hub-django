import logging

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse
from django.shortcuts import render
from django.views.decorators.http import require_POST

from blog import workflow
from blog.models import Bookmark
from blog.services.posts import engagement_context
from core import ratelimit
from core.security_events import DENIED, emit

logger = logging.getLogger("blog")


def _too_many(request):
    """Likes and bookmarks per account and minute (N-07); 429 over the limit."""
    limit = int(getattr(settings, "ENGAGEMENT_RATE_LIMIT_PER_MINUTE", 60))
    if not ratelimit.exceeded("engagement", request.user.pk, limit=limit, window=60):
        return None
    emit("request.rate_limited", DENIED, request=request, scope="engagement")
    return HttpResponse("Too many clicks. Please wait a minute.", status=429, content_type="text/plain",
                        headers={"Retry-After": "60"})


def _engagement(request, post):
    # Re-render the whole engagement block (like/comment/share/bookmark icons
    # + the likes/views count line) so the count stays in sync with the icon
    # state in a single HTMX swap, instead of drifting out of sync with a
    # narrower partial that only covered the button itself.
    return render(request, "partials/post_engagement.html",
                  {"post": post, **engagement_context(request.user, post)})


@require_POST
@login_required
def like_post(request, slug):
    # Same 404 for a hidden post as for a missing one.
    post = workflow.find(request.user, slug=slug)
    refused = _too_many(request)
    if refused is not None:
        return refused

    # Toggle like
    if post.likes.filter(pk=request.user.pk).exists():
        post.likes.remove(request.user)
        logger.info("User %s unliked post %s", request.user.pk, post.pk)
    else:
        post.likes.add(request.user)
        logger.info("User %s liked post %s", request.user.pk, post.pk)

    return _engagement(request, post)


@require_POST
@login_required
def bookmark_post(request, slug):
    post = workflow.find(request.user, slug=slug)
    refused = _too_many(request)
    if refused is not None:
        return refused

    bookmark, created = Bookmark.objects.get_or_create(user=request.user, post=post)
    if created:
        logger.info("User %s bookmarked post %s", request.user.pk, post.pk)
    else:
        bookmark.delete()
        logger.info("User %s removed bookmark from post %s", request.user.pk, post.pk)

    return _engagement(request, post)
