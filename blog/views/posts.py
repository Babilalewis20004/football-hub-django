from datetime import timedelta

from django.shortcuts import render, get_object_or_404, redirect
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import permission_required, login_required
from django.core.paginator import Paginator
from django.views.decorators.http import require_POST
from django.http import Http404, HttpResponse, HttpResponseForbidden
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone
import logging

logger = logging.getLogger("blog")
security_logger = logging.getLogger("security")

from blog import permissions, workflow
from blog.models import Post, Comment, Notification, Bookmark
from blog.forms import PostForm, CommentForm
from blog.services.posts import get_related_posts
from blog.services.comments import create_comment
from core.security_events import DENIED, SUCCESS, emit

# Kept for importers; the rule itself lives in blog.permissions.
AUTHOR_EDITABLE_STATUSES = permissions.AUTHOR_EDITABLE_STATUSES


def _setting(name, default):
    return int(getattr(settings, name, default))


def _editor_media(request, form):
    """The form's media with the request's CSP nonce on the editor's inline
    import map, so an enforced script-src never needs 'unsafe-inline'."""
    from js_asset import Media

    # str() first: the lazy nonce is falsy until something reads it.
    return Media.from_media(form.media, nonce=str(getattr(request, "csp_nonce", "")))


def _form_page(request, form, title, post=None):
    context = {"form": form, "title": title, "editor_media": _editor_media(request, form)}
    if post is not None:
        context["post"] = post
    return render(request, "blog/post_form.html", context)


def _transition_response(request, exc):
    """403 for missing authority, 409 for a stale or wrong-state request."""
    return HttpResponse(exc.message, status=exc.status, content_type="text/plain; charset=utf-8")


def _comment_rate_limited(user):
    """At most COMMENT_RATE_LIMIT comments per COMMENT_RATE_WINDOW seconds
    per account (TM-07). Counted in the database, so it holds across
    workers and survives a cache flush."""
    window = _setting("COMMENT_RATE_WINDOW", 600)
    limit = _setting("COMMENT_RATE_LIMIT", 10)
    since = timezone.now() - timedelta(seconds=window)
    return Comment.objects.filter(user=user, created_at__gte=since).count() >= limit


# ---------------------------------------------------------
# POST DETAIL (public)
# ---------------------------------------------------------

def post_detail(request, slug):
    post = get_object_or_404(Post.objects.select_related("author", "category"), slug=slug)

    # Drafts and posts in review are hidden with the same 404 as a slug that
    # never existed, so the response does not reveal unpublished titles
    # (TM-04).
    if not permissions.can_view_post(request.user, post):
        raise Http404("No post matches the given query.")

    # atomic view increment
    Post.objects.filter(id=post.id).update(views=F("views") + 1)
    logger.info("Post viewed: %s by %s", post.pk, request.user.pk if request.user.is_authenticated else "anonymous")

    comments_qs = post.comments.select_related("user").order_by("created_at", "id")
    comments = Paginator(comments_qs, _setting("COMMENTS_PER_PAGE", 50)).get_page(request.GET.get("cpage"))
    related_posts = get_related_posts(post)

    is_bookmarked = (
        request.user.is_authenticated
        and Bookmark.objects.filter(user=request.user, post=post).exists()
    )
    bookmark_count = post.bookmarked_by.count()

    form = CommentForm(request.POST or None)
    status = 200

    if request.method == "POST":
        if not request.user.is_authenticated:
            security_logger.warning("Unauthenticated user attempted to comment on post %s", post.pk)
            return redirect("login")
        if not post.is_published:
            # Comments belong on published posts only; a reviewer previewing
            # a draft has no comment box (TM-04).
            return HttpResponseForbidden("Comments are open on published posts only.")
        if _comment_rate_limited(request.user):
            emit("comment.rate_limited", DENIED, request=request, post_id=post.pk)
            form.add_error(None, "You are commenting too quickly. Please wait a few minutes.")
            status = 429
        elif form.is_valid():
            comment = create_comment(post=post, user=request.user, form=form)
            emit("comment.create", SUCCESS, request=request, post_id=post.pk,
                 comment_id=comment.pk, chars=len(comment.content))
            return redirect("post_detail", slug=slug)

    return render(
        request,
        "blog/post_detail.html",
        {
            "post": post,
            "comments": comments,
            "form": form,
            "related_posts": related_posts,
            "is_bookmarked": is_bookmarked,
            "bookmark_count": bookmark_count,
        },
        status=status,
    )


# ---------------------------------------------------------
# CREATE POST (Admin, Editor, Author, Contributor)
# ---------------------------------------------------------

@login_required
@permission_required("blog.add_post", raise_exception=True)
def post_create(request):
    form = PostForm(request.POST or None, request.FILES or None)

    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            post = form.save(commit=False)
            post.author = request.user

            post.status = "draft"
            post.is_published = False
            post.is_approved = False

            post.save()
            form.save_m2m()

            workflow._notify(request.user, f"Your post '{workflow._short_title(post)}' is saved as a draft.")
            emit("post.create", SUCCESS, request=request, post_id=post.pk)

        return redirect("author_dashboard")

    return _form_page(request, form, "Create Post")


# ---------------------------------------------------------
# UPDATE POST - blog.permissions.can_edit_post decides, on the locked row.
# ---------------------------------------------------------

@login_required
def post_update(request, slug):
    if request.method != "POST":
        post = get_object_or_404(Post, slug=slug)
        allowed, reason = permissions.can_edit_post(request.user, post)
        if not allowed:
            emit("post.edit_denied", DENIED, request=request, post_id=post.pk)
            return HttpResponseForbidden(reason)
        form = PostForm(instance=post)
        return _form_page(request, form, "Edit Post", post)

    try:
        with transaction.atomic():
            post = workflow.lock(slug=slug)
            allowed, reason = permissions.can_edit_post(request.user, post)
            if not allowed:
                emit("post.edit_denied", DENIED, request=request, post_id=post.pk)
                return HttpResponseForbidden(reason)
            form = PostForm(request.POST, request.FILES, instance=post)
            if form.is_valid():
                workflow.save_edit(request.user, post, form, request=request)
                saved = True
            else:
                saved = False
    except workflow.TransitionError as exc:
        return _transition_response(request, exc)

    if saved:
        # Editors (blog.change_post — can edit any post) land back on the
        # editorial queue they came from; authors editing their own post
        # land back on their own dashboard.
        if request.user.has_perm("blog.change_post"):
            return redirect("editor_dashboard")
        return redirect("author_dashboard")

    return _form_page(request, form, "Edit Post", post)


# ---------------------------------------------------------
# WORKFLOW TRANSITIONS - all in blog.workflow
# ---------------------------------------------------------

def _run(request, func, *args, **kwargs):
    try:
        func(request.user, *args, request=request, **kwargs)
    except workflow.TransitionError as exc:
        return _transition_response(request, exc)
    return None


@require_POST
@login_required
@permission_required("blog.can_publish_post", raise_exception=True)
def post_publish(request, slug):
    post = get_object_or_404(Post, slug=slug)
    url = request.build_absolute_uri(post.get_absolute_url())
    return _run(request, workflow.publish, slug, request.POST.get("expected_revision"), absolute_url=url) \
        or redirect("editor_dashboard")


@require_POST
@login_required
@permission_required("blog.can_publish_post", raise_exception=True)
def post_unpublish(request, slug):
    return _run(request, workflow.unpublish, slug, request.POST.get("expected_revision")) \
        or redirect("editor_dashboard")


@require_POST
@login_required
@permission_required("blog.can_approve_post", raise_exception=True)
def post_approve(request, slug):
    return _run(request, workflow.approve, slug, request.POST.get("expected_revision")) \
        or redirect("editor_dashboard")


@require_POST
@login_required
@permission_required("blog.can_approve_post", raise_exception=True)
def post_request_changes(request, slug):
    return _run(
        request, workflow.request_changes, slug,
        feedback=request.POST.get("feedback", ""),
        expected_revision=request.POST.get("expected_revision"),
    ) or redirect("editor_dashboard")


@require_POST
@login_required
def post_submit_for_review(request, slug):
    return _run(request, workflow.submit, slug, request.POST.get("expected_revision")) \
        or redirect("author_dashboard")


@require_POST
@login_required
def post_withdraw_from_review(request, slug):
    return _run(request, workflow.withdraw, slug, request.POST.get("expected_revision")) \
        or redirect("author_dashboard")


@login_required
@permission_required("blog.delete_post", raise_exception=True)
def post_delete(request, slug):
    post = get_object_or_404(Post, slug=slug)

    if request.method == "POST":
        post_id = post.pk
        post.delete()
        emit("post.delete", SUCCESS, request=request, post_id=post_id)
        messages.success(request, "Deleted successfully")

        if request.user.has_perm("blog.change_post"):
            return redirect("editor_dashboard")

        return redirect("dashboard")

    return render(
        request,
        "blog/post_confirm_delete.html",
        {
            "post": post,
            "title": "Delete Post",
        }
    )

# ---------------------------------------------------------
#  Editor && Author Dashboard
# ---------------------------------------------------------

def _editor_dashboard_context(request):
    status_filter = request.GET.get("status", "")
    query = request.GET.get("q", "").strip()

    posts = Post.objects.all()
    if query:
        posts = posts.filter(Q(title__icontains=query))

    def bucket(*statuses):
        qs = posts.filter(status__in=statuses).order_by("-status_changed_at", "-created_at")
        if status_filter and status_filter not in statuses:
            return qs.none()
        return qs

    drafts = bucket("draft", "needs_changes")
    in_review = bucket("in_review")
    approved = bucket("approved")
    published = bucket("published")[:20]

    recent_activity = Post.objects.order_by("-status_changed_at", "-created_at")[:8]

    return {
        "drafts": drafts,
        "in_review": in_review,
        "approved": approved,
        "published": published,
        "recent_activity": recent_activity,
        "status_filter": status_filter,
        "query": query,
        "counts": {
            "all": posts.count(),
            "draft": posts.filter(status__in=["draft", "needs_changes"]).count(),
            "in_review": posts.filter(status="in_review").count(),
            "approved": posts.filter(status="approved").count(),
            "published": posts.filter(status="published").count(),
        },
    }


@login_required
@permission_required("blog.can_approve_post")
def editor_dashboard(request):
    notifications = list(Notification.objects.filter(user=request.user, is_read=False))
    # Mark notifications as read once dashboard is opened
    Notification.objects.filter(id__in=[n.id for n in notifications]).update(is_read=True)

    context = _editor_dashboard_context(request)
    context.update({
        "notifications": notifications,
        "title": "Editor Dashboard",
    })

    return render(request, "blog/editor_dashboard.html", context)


@login_required
@permission_required("blog.can_approve_post")
def editor_dashboard_partial(request):
    return render(
        request,
        "blog/partials/editor_dashboard_lists.html",
        _editor_dashboard_context(request),
    )


def _author_dashboard_context(request):
    status_filter = request.GET.get("status", "")
    query = request.GET.get("q", "").strip()

    posts = Post.objects.filter(author=request.user)
    if query:
        posts = posts.filter(Q(title__icontains=query))

    def bucket(*statuses):
        qs = posts.filter(status__in=statuses).order_by("-status_changed_at", "-created_at")
        if status_filter and status_filter not in statuses:
            return qs.none()
        return qs

    drafts = bucket("draft")
    needs_changes = bucket("needs_changes")
    in_review = bucket("in_review", "approved")
    published = bucket("published")

    return {
        "drafts": drafts,
        "needs_changes": needs_changes,
        "in_review": in_review,
        "published": published,
        "status_filter": status_filter,
        "query": query,
        "counts": {
            "all": posts.count(),
            "draft": posts.filter(status="draft").count(),
            "in_review": posts.filter(status__in=["in_review", "approved"]).count(),
            "needs_changes": posts.filter(status="needs_changes").count(),
            "published": posts.filter(status="published").count(),
        },
    }


@login_required
@permission_required("blog.add_post", raise_exception=True)
def author_dashboard(request):
    notifications = list(Notification.objects.filter(user=request.user, is_read=False))
    Notification.objects.filter(id__in=[n.id for n in notifications]).update(is_read=True)

    context = _author_dashboard_context(request)
    context.update({
        "notifications": notifications,
        "title": "My Posts",
    })

    return render(request, "blog/author_dashboard.html", context)


@login_required
@permission_required("blog.add_post", raise_exception=True)
def author_dashboard_partial(request):
    return render(
        request,
        "blog/partials/author_dashboard_lists.html",
        _author_dashboard_context(request),
    )