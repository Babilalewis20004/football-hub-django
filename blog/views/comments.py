from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect
from django.views.decorators.http import require_POST
import logging

from blog.models import Comment
from core.security_events import SUCCESS, emit

logger = logging.getLogger("blog")


@require_POST
@login_required
def delete_comment(request, pk):
    # Scoped to the caller's own comments: someone else's comment gets the
    # same 404 as a missing one, so comment ids cannot be probed (TM-04).
    comment = get_object_or_404(Comment.objects.select_related("post"), pk=pk, user=request.user)

    post_slug = comment.post.slug
    post_id = comment.post_id
    comment.delete()
    emit("comment.delete", SUCCESS, request=request, post_id=post_id, comment_id=pk)
    return redirect("post_detail", slug=post_slug)
