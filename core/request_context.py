"""Per-request correlation id (TM-10, AWS-A16).

RequestIDMiddleware gives every HTTP request a random id, exposes it as the
X-Request-ID response header and keeps it in a context variable so security
events and log lines written while handling the request carry it. A
client-supplied X-Request-ID is never trusted (it would let a caller forge
correlation between unrelated events).
"""
import contextvars
import uuid

_request_id = contextvars.ContextVar("fh_request_id", default="")


def current_request_id():
    return _request_id.get()


def new_request_id():
    return uuid.uuid4().hex


class RequestIDMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request_id = new_request_id()
        token = _request_id.set(request_id)
        request.request_id = request_id
        try:
            response = self.get_response(request)
        finally:
            _request_id.reset(token)
        response["X-Request-ID"] = request_id
        return response
