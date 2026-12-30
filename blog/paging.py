"""Page-by-page lists (N-04): no page loads every row there is."""
from django.core.paginator import Paginator

PAGE_SIZE = 12


def page_of(request, queryset, *, size=PAGE_SIZE, name="page"):
    """The page the request asks for; the first or last one if that is not a
    page number. templates/components/pagination.html links to the others."""
    return Paginator(queryset, size).get_page(request.GET.get(name))
