import logging
from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, F
from django.http import HttpResponse, HttpResponseForbidden
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST

from blog import permissions, workflow
from blog.forms import CommentForm, PostForm
from blog.models import Bookmark, Comment, Notification, Post
from blog.services.comments import create_comment
from blog.services.posts import engagement_context, get_related_posts
from blog.views.search import SEARCH_QUERY_MAX_CHARS
from core import ratelimit
from core.security_events import DENIED, SUCCESS, emit
from users.security import get_client_ip

logger = logging.getLogger("blog")
security_logger = logging.getLogger("security")

# Kept for importers; the rule itself lives in blog.permissions.
AUTHOR_EDITABLE_STATUSES = permissions.AUTHOR_EDITABLE_STATUSES


# Reading an article again within this time does not count as another view.
VIEW_WINDOW_SECONDS = 30 * 60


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


def _count_view(request, post):
    """One view per reader and article in VIEW_WINDOW_SECONDS, and only for
    what readers can see: refreshing, previews of a draft and requests that
    are not page views write nothing."""
    if request.method != "GET" or not post.is_published:
        return
    reader = f"user:{request.user.pk}" if request.user.is_authenticated else f"ip:{get_client_ip(request)}"
    if ratelimit.exceeded("post_view", f"{post.pk}|{reader}", limit=1, window=VIEW_WINDOW_SECONDS):
        return
    Post.objects.filter(pk=post.pk).update(views=F("views") + 1)


# ---------------------------------------------------------
# POST DETAIL (public)
# ---------------------------------------------------------

@require_http_methods(["GET", "HEAD", "POST"])
def post_detail(request, slug):
    # Drafts and posts in review are hidden with the same 404 as a slug that
    # never existed, so the response does not reveal unpublished titles
    # (TM-04).
    post = workflow.find(request.user, slug=slug)

    _count_view(request, post)
    logger.info("Post viewed: %s by %s", post.pk, request.user.pk if request.user.is_authenticated else "anonymous")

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

    comments_qs = post.comments.select_related("user").order_by("created_at", "id")
    comments = Paginator(comments_qs, _setting("COMMENTS_PER_PAGE", 50)).get_page(request.GET.get("cpage"))

    return render(
        request,
        "blog/post_detail.html",
        {
            "post": post,
            "comments": comments,
            "form": form,
            "related_posts": get_related_posts(post),
            **engagement_context(request.user, post),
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

            post.edited_by(request.user).save()
            form.save_m2m()

            workflow._notify(request.user, f"Your post '{workflow._short_title(post)}' is saved as a draft.")
            emit("post.create", SUCCESS, request=request, post_id=post.pk)

        return redirect("author_dashboard")

    return _form_page(request, form, "Create Post")


# ---------------------------------------------------------
# UPDATE POST - blog.permissions.can_edit_post decides, on the locked row.
# ---------------------------------------------------------

def _edit_refusal(request, post):
    """The 403 for a post this user can see but not edit, or None."""
    allowed, reason = permissions.can_edit_post(request.user, post)
    if allowed:
        return None
    emit("post.edit_denied", DENIED, request=request, post_id=post.pk)
    return HttpResponseForbidden(reason)


@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def post_update(request, slug):
    if request.method != "POST":
        post = workflow.find(request.user, slug=slug)
        return _edit_refusal(request, post) or _form_page(request, PostForm(instance=post), "Edit Post", post)

    try:
        with transaction.atomic():
            post = workflow.lock(request.user, slug=slug)
            refusal = _edit_refusal(request, post)
            if refusal is not None:
                return refusal
            form = PostForm(request.POST, request.FILES, instance=post)
            # A form from an older revision is refused for that reason, not
            # for whatever else may be wrong with it.
            workflow.check_revision(post, request.POST.get("expected_revision"))
            saved = form.is_valid()
            if saved:
                workflow.save_edit(request.user, post, form, request=request)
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
#
# None of these checks a permission here: workflow answers 404 for a post
# the user may not see, whether or not it exists, and only then 403.
# ---------------------------------------------------------

def _run(request, func, slug, back_to, **kwargs):
    try:
        func(request.user, slug, expected_revision=request.POST.get("expected_revision"), request=request, **kwargs)
    except workflow.TransitionError as exc:
        return _transition_response(request, exc)
    return redirect(back_to)


@require_POST
@login_required
def post_publish(request, slug):
    return _run(request, workflow.publish, slug, "editor_dashboard")


@require_POST
@login_required
def post_unpublish(request, slug):
    return _run(request, workflow.unpublish, slug, "editor_dashboard")


@require_POST
@login_required
def post_approve(request, slug):
    return _run(request, workflow.approve, slug, "editor_dashboard")


@require_POST
@login_required
def post_request_changes(request, slug):
    return _run(request, workflow.request_changes, slug, "editor_dashboard",
                feedback=request.POST.get("feedback", ""))


@require_POST
@login_required
def post_submit_for_review(request, slug):
    return _run(request, workflow.submit, slug, "author_dashboard")


@require_POST
@login_required
def post_withdraw_from_review(request, slug):
    return _run(request, workflow.withdraw, slug, "author_dashboard")


@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def post_delete(request, slug):
    if request.method == "POST":
        response = _run(request, workflow.delete, slug,
                        "editor_dashboard" if request.user.has_perm("blog.change_post") else "dashboard")
        if response.status_code == 302:
            messages.success(request, "Deleted successfully")
        return response

    post = workflow.find(request.user, slug=slug)
    if not permissions.can_delete(request.user, post):
        return HttpResponseForbidden("You do not have permission to delete posts.")
    return render(request, "blog/post_confirm_delete.html", {"post": post, "title": "Delete Post"})


# ---------------------------------------------------------
#  Editor && Author Dashboard
# ---------------------------------------------------------

# Newest posts shown per column. The totals count them all, and the search
# box and the status filter reach the rest.
BOARD_COLUMN_LIMIT = 30


def _column(posts, *statuses):
    matching = posts.filter(status__in=statuses)
    shown = list(matching.select_related("author").order_by("-status_changed_at", "-created_at")[:BOARD_COLUMN_LIMIT])
    total = matching.count() if len(shown) == BOARD_COLUMN_LIMIT else len(shown)
    return {"posts": shown, "total": total, "more": total - len(shown)}


def _board(request, posts, columns):
    """The dashboards' data: one list per column of {name: statuses}, reduced
    to the title search and the status filter of the request."""
    status_filter = request.GET.get("status", "")
    query = request.GET.get("q", "").strip()[:SEARCH_QUERY_MAX_CHARS]
    if query:
        posts = posts.filter(title__icontains=query)
    counts = dict(posts.order_by().values_list("status").annotate(Count("pk")))
    context = {
        name: _column(posts.none() if status_filter and status_filter not in statuses else posts, *statuses)
        for name, statuses in columns.items()
    }
    context.update(status_filter=status_filter, query=query, status_counts=counts, all_count=sum(counts.values()))
    return context


def _take_notifications(user):
    """This user's unread notifications, marked as read by being shown."""
    notes = list(Notification.objects.filter(user=user, is_read=False).order_by("-created_at", "-id")[:50])
    Notification.objects.filter(pk__in=[note.pk for note in notes]).update(is_read=True)
    return notes


def _editor_dashboard_context(request):
    context = _board(request, Post.objects.all(), {
        "drafts": ("draft", "needs_changes"),
        "in_review": ("in_review",),
        "approved": ("approved",),
        "published": ("published",),
    })
    # Which posts this editor may approve: not their own, nor their own edits.
    for name in ("in_review", "published"):
        for post in context[name]["posts"]:
            post.approvable = permissions.can_approve(request.user, post)
    counts = context["status_counts"]
    context["counts"] = {
        "all": context["all_count"],
        "draft": counts.get("draft", 0) + counts.get("needs_changes", 0),
        "in_review": counts.get("in_review", 0),
        "approved": counts.get("approved", 0),
        "published": counts.get("published", 0),
    }
    context["recent_activity"] = Post.objects.order_by("-status_changed_at", "-created_at")[:8]
    return context


@login_required
@permission_required("blog.can_approve_post")
def editor_dashboard(request):
    context = _editor_dashboard_context(request)
    context.update({
        "notifications": _take_notifications(request.user),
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
    context = _board(request, Post.objects.filter(author=request.user), {
        "drafts": ("draft",),
        "needs_changes": ("needs_changes",),
        "in_review": ("in_review", "approved"),
        "published": ("published",),
    })
    counts = context["status_counts"]
    context["counts"] = {
        "all": context["all_count"],
        "draft": counts.get("draft", 0),
        "in_review": counts.get("in_review", 0) + counts.get("approved", 0),
        "needs_changes": counts.get("needs_changes", 0),
        "published": counts.get("published", 0),
    }
    return context


@login_required
@permission_required("blog.add_post", raise_exception=True)
def author_dashboard(request):
    context = _author_dashboard_context(request)
    context.update({
        "notifications": _take_notifications(request.user),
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
