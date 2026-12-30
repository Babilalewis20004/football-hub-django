"""
Response headers for account-recovery pages (W1-B-R1).

`recovery_page` marks a view's responses as never stored by browsers or
caches (`Cache-Control: no-store`) and as never sending the page's path
onward (`Referrer-Policy: strict-origin`: at most the site's own origin), so
neither a one-time token in the URL nor a page showing recovery codes or a
secret can leak through history, shared caches or the Referer of a later
request. Not `no-referrer`: under it browsers send `Origin: null` with the
page's own form, which the CSRF check rightly refuses, so nobody could
submit a code. It also applies Django's
never_cache (Expires, Pragma-free cache-busting headers).
"""
from functools import wraps

from django.utils.cache import add_never_cache_headers

NO_STORE = "no-store, no-cache, must-revalidate, private, max-age=0"
REFERRER_POLICY = "strict-origin"


def mark_recovery_response(response):
    add_never_cache_headers(response)
    response["Cache-Control"] = NO_STORE
    response["Referrer-Policy"] = REFERRER_POLICY
    return response


def recovery_page(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        return mark_recovery_response(view(request, *args, **kwargs))
    return wrapped
