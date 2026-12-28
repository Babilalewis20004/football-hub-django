from django.shortcuts import render
from django.db.models import Q
from django.core.paginator import Paginator
import logging

logger = logging.getLogger("blog")

from blog.models import Post


# Bounded input (TM-07): longer queries are cut, not rejected, so a pasted
# paragraph still searches its start.
SEARCH_QUERY_MAX_CHARS = 100


def search_posts(request):
    query = request.GET.get("q", "").strip()[:SEARCH_QUERY_MAX_CHARS]
    results = Post.objects.none()

    if query:
        results = Post.objects.filter(
            Q(title__icontains=query) |
            Q(content__icontains=query) |
            Q(category__name__icontains=query) |
            Q(tags__name__icontains=query),
            is_published=True,
        ).distinct().order_by("-published_at", "-created_at", "-id")

    paginator = Paginator(results, 10)
    page_obj = paginator.get_page(request.GET.get("page"))

    # The query text is not logged: it is user input (log injection) and can
    # be personal data. Its length and the result count (from the paginator's
    # single COUNT) are enough for operations.
    logger.info("Search: %s chars, %s results", len(query), paginator.count if query else 0)

    return render(
        request,
        "blog/search_results.html",
        {
            "results": page_obj,
            "query": query,
        }
    )
