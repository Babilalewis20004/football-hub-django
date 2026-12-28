"""Response headers Django does not set itself (PT-03)."""
from django.conf import settings


class SecurityHeadersMiddleware:
    """Permissions-Policy on every response (an upstream value wins)."""

    def __init__(self, get_response):
        self.get_response = get_response
        self.policy = getattr(settings, "PERMISSIONS_POLICY", "")

    def __call__(self, request):
        response = self.get_response(request)
        if self.policy and "Permissions-Policy" not in response:
            response["Permissions-Policy"] = self.policy
        return response
