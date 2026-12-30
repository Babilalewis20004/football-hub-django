"""Response headers Django does not set itself (PT-03, E3)."""
from django.conf import settings
from django.utils.cache import patch_vary_headers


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


class PrivatePagesMiddleware:
    """`Cache-Control: private, no-store` on everything a signed-in visitor
    gets, unless the view chose its own: their name, drafts, messages and
    forms are not kept by a proxy, nor shown by the browser's Back button
    after signing out. Placed right after AuthenticationMiddleware."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        # Asked before the view runs: signing out is a private answer too.
        signed_in = request.user.is_authenticated
        response = self.get_response(request)
        if "Cache-Control" not in response and (signed_in or request.user.is_authenticated):
            response["Cache-Control"] = "private, no-store"
            patch_vary_headers(response, ("Cookie",))
        return response
