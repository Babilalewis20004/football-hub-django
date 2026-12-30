"""Requests no view should have to deal with (E5).

* A body larger than MAX_REQUEST_BYTES gets 413 before it is parsed, and one
  that does not say its size (chunked, which browsers never send) 411. nginx
  does the first itself, and measures the second, in the hardened setup; the
  local demo has no nginx.
* A NUL character in the path or the query string gets 400. PostgreSQL text
  cannot hold one, so every search or lookup by such a value ended in a 500.
"""
from django.conf import settings
from django.http import HttpResponse


def _refuse(status, message):
    return HttpResponse(message, status=status, content_type="text/plain; charset=utf-8",
                        headers={"Cache-Control": "no-store"})


class RequestLimitsMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if "HTTP_TRANSFER_ENCODING" in request.META:
            return _refuse(411, "Length required.")
        try:
            length = int(request.META.get("CONTENT_LENGTH") or 0)
        except ValueError:
            return _refuse(400, "Bad request.")
        if length > settings.MAX_REQUEST_BYTES:
            return _refuse(413, "Request too large.")
        if "\x00" in request.path_info or "%00" in request.META.get("QUERY_STRING", ""):
            return _refuse(400, "Bad request.")
        return self.get_response(request)
