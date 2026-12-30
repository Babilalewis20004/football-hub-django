import logging

from django.contrib.auth.decorators import login_required
from django.shortcuts import render

from blog.models import Bookmark, Post
from blog.paging import page_of

logger = logging.getLogger("blog")


def _saved(user):
    """The user's bookmarks of posts they may see now: one that has been
    unpublished since keeps its bookmark, but shows nowhere (N-26)."""
    return (
        Bookmark.objects.filter(user=user, post__in=Post.objects.visible_to(user))
        .select_related("post", "post__author").order_by("-created_at", "-id")
    )


@login_required
def dashboard(request):
    logger.info("Dashboard accessed by user %s", request.user.pk)

    return render(
        request,
        "blog/dashboard.html",
        {
            "user_posts": page_of(request, Post.objects.filter(author=request.user).order_by("-created_at", "-id"),
                                  name="posts"),
            "bookmarks": page_of(request, _saved(request.user), name="saved"),
        }
    )


@login_required
def saved_posts(request):
    logger.info("Saved posts viewed by user %s", request.user.pk)

    return render(
        request,
        "blog/saved_posts.html",
        {
            "bookmarks": page_of(request, _saved(request.user)),
        }
    )
