import logging

from django.contrib.auth import get_user_model
from django.http import Http404
from django.shortcuts import get_object_or_404, render
from taggit.models import Tag

from blog.models import Category, Post
from blog.paging import page_of

logger = logging.getLogger("blog")

User = get_user_model()


def _viewer(request):
    return request.user.pk if request.user.is_authenticated else "anonymous"


def _published():
    return Post.objects.published().select_related("author").order_by("-created_at", "-id")


def author_posts(request, username):
    # Only for people who have published something: for every other name, in
    # use or not, there is no such page (N-27).
    author = User.objects.filter(username=username).first()
    posts = page_of(request, _published().filter(author=author)) if author else None
    if not posts:
        raise Http404("No author matches the given query.")

    logger.info("Author posts viewed: author=%s viewer=%s count=%s", author.pk, _viewer(request), posts.paginator.count)
    return render(request, "blog/author_posts.html", {"author": author, "posts": posts})


def category_posts(request, slug):
    category = get_object_or_404(Category, slug=slug)
    posts = page_of(request, _published().filter(category=category))

    logger.info("Category posts viewed: category=%s viewer=%s count=%s",
                category.pk, _viewer(request), posts.paginator.count)
    return render(request, "blog/category_posts.html", {"category": category, "posts": posts})


def tag_posts(request, slug):
    # Like an author's page: a tag only hidden posts carry is not public.
    tag = get_object_or_404(Tag, slug=slug)
    posts = page_of(request, _published().filter(tags__in=[tag]))
    if not posts:
        raise Http404("No Tag matches the given query.")

    logger.info("Tag posts viewed: tag=%s viewer=%s count=%s", tag.pk, _viewer(request), posts.paginator.count)
    return render(request, "blog/tag_posts.html", {"tag": tag, "posts": posts})
