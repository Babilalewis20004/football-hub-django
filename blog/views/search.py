import logging

from django.conf import settings
from django.http import HttpResponse
from django.shortcuts import render

from blog.paging import page_of
from blog.services.search import search_posts_queryset
from core import ratelimit
from core.security_events import DENIED, emit
from users.security import get_client_ip

logger = logging.getLogger("blog")

# Bounded input (TM-07): longer queries are cut, not rejected, so a pasted
# paragraph still searches its start.
SEARCH_QUERY_MAX_CHARS = 100


def search_posts(request):
    query = request.GET.get("q", "").strip()[:SEARCH_QUERY_MAX_CHARS]

    if query and ratelimit.exceeded("search", get_client_ip(request),
                                    limit=settings.SEARCH_RATE_LIMIT_PER_MINUTE, window=60):
        emit("request.rate_limited", DENIED, request=request, scope="search")
        response = HttpResponse("Too many searches. Please wait a minute.", status=429, content_type="text/plain")
        response["Retry-After"] = "60"
        return response

    results = page_of(request, search_posts_queryset(query), size=10)

    # The query text is not logged: it is user input (log injection) and can
    # be personal data. Its length and the result count (from the paginator's
    # single COUNT) are enough for operations.
    logger.info("Search: %s chars, %s results", len(query), results.paginator.count if query else 0)

    return render(
        request,
        "blog/search_results.html",
        {
            "results": results,
            "query": query,
        }
    )
