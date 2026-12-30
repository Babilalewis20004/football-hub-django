"""
Inactivity-based session timeout.

SESSION_COOKIE_AGE alone only bounds how long a session can live since it
was last *saved*; with SESSION_SAVE_EVERY_REQUEST it becomes a genuine
inactivity window at the storage layer, but Django expires that session
silently - the next request just looks logged-out, with no message
explaining why.

This middleware stamps the timestamp of a user's last authenticated
request into their own session, so the 5-minute window resets on every
request rather than counting down from login. When more time than
SESSION_INACTIVITY_TIMEOUT has passed since that timestamp, it logs the
user out itself and surfaces a message, so the login page can explain
what happened instead of a silent redirect.

Requests that a page sends without anybody touching it (PASSIVE_URL_NAMES)
are not activity: an open dashboard refreshes itself every ten seconds and
would otherwise keep an unattended editor signed in for ever.
"""
import logging
from urllib.parse import quote

from django.contrib import messages
from django.contrib.auth import logout
from django.http import HttpResponse
from django.shortcuts import redirect
from django.urls import Resolver404, resolve, reverse

from .session_policy import (  # noqa: F401  (re-exported for callers and tests)
    LAST_ACTIVITY_SESSION_KEY,
    SESSION_INACTIVITY_TIMEOUT,
    idle_expired,
    now_ts,
)
from .mfa_secrets import SecretUnavailable
from .security import safe_next_url
from .twofactor import two_factor_gate

security_logger = logging.getLogger("security")

SESSION_TIMEOUT_MESSAGE = "Your session expired due to inactivity. Please log in again."

PASSIVE_URL_NAMES = frozenset({
    "editor_dashboard_partial", "author_dashboard_partial",  # refresh timers
    "media",  # the pictures in what they refresh
    "support_chat_read",  # an open support chat, when a message arrives
    "csp_report", "favicon",  # sent by the browser
})


def _url_name(request):
    try:
        return resolve(request.path).url_name
    except Resolver404:
        return None


def _sign_in_page_for_htmx(request):
    """A page fragment asked for after the session ended: send the whole page
    to the sign-in form, instead of loading the form into the fragment."""
    target = reverse("login")
    page = safe_next_url(request, request.headers.get("HX-Current-URL"))
    if page:
        target = f"{target}?next={quote(page)}"
    return HttpResponse(status=204, headers={"HX-Redirect": target, "Cache-Control": "no-store"})


class SessionInactivityTimeoutMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.user.is_authenticated:
            # The same rule WebSocket consumers apply (users.session_policy).
            now = now_ts()

            if idle_expired(request.session, now):
                logout(request)
                messages.error(request, SESSION_TIMEOUT_MESSAGE)
            elif _url_name(request) in PASSIVE_URL_NAMES:
                # The clock starts with the first request, whatever it is.
                request.session.setdefault(LAST_ACTIVITY_SESSION_KEY, now)
            else:
                request.session[LAST_ACTIVITY_SESSION_KEY] = now

        if (request.headers.get("HX-Request") == "true" and not request.user.is_authenticated
                and _url_name(request) in PASSIVE_URL_NAMES):
            return _sign_in_page_for_htmx(request)
        return self.get_response(request)


class TwoFactorEnforcementMiddleware:
    """
    Backstop that keeps an authenticated user from reaching anything else
    while they owe a mandatory TOTP enrollment or an OTP verification for
    this session - regardless of which login path put them in that state.

    users.views.login_view already redirects straight to the right 2FA
    step immediately after a successful password login, but that alone
    isn't enough: it doesn't cover the separate /admin/ login form (which
    calls django.contrib.auth.login() directly, bypassing this view
    entirely), and it can't stop a user from later navigating straight to
    a bookmarked URL in an unverified session. This middleware runs on
    every request instead, after django_otp.middleware.OTPMiddleware has
    populated request.user.is_verified().
    """

    EXEMPT_URL_NAMES = {
        "two_factor_setup", "two_factor_verify", "logout",
        # Emailed one-time links only move their token into the session and
        # redirect to a clean URL (which is not exempt). Redirecting them to
        # setup/verify instead would copy the token into ?next= (W1-B-R1).
        "password_reset_confirm", "two_factor_enroll_link",
        "recovery_address_verify", "recovery_address_approve_link",
    }

    # Requests that shouldn't be hijacked even though they're not part of
    # the 2FA flow itself: the CSP violation beacon is fired automatically
    # by the browser, not navigated to by the user.
    EXEMPT_PATH_PREFIXES = ("/csp-report/",)

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = request.user

        if user.is_authenticated and not self._is_exempt(request):
            gate = two_factor_gate(user)

            if gate == "setup":
                return self._redirect_to(request, "two_factor_setup")

            if gate == "verify" and not user.is_verified():
                return self._redirect_to(request, "two_factor_verify")

        return self.get_response(request)

    def process_exception(self, request, exception):
        """R-26: an authenticator secret that cannot be stored or read safely
        ends the request with a 503. Nothing was saved: the views change
        factors inside transactions, which this exception rolled back."""
        if not isinstance(exception, SecretUnavailable):
            return None
        from core.security_events import FAILED, emit

        security_logger.error("Authenticator secret storage unavailable: %s", exception)
        emit("mfa.storage_unavailable", FAILED, request=request)
        return HttpResponse(
            "Two-factor authentication changes are temporarily unavailable. Nothing was changed. "
            "Please try again later.",
            status=503, content_type="text/plain; charset=utf-8", headers={"Cache-Control": "no-store"},
        )

    def _is_exempt(self, request):
        if request.path.startswith(self.EXEMPT_PATH_PREFIXES):
            return True
        return _url_name(request) in self.EXEMPT_URL_NAMES

    @staticmethod
    def _redirect_to(request, view_name):
        target = reverse(view_name)
        if request.method == "GET":
            target = f"{target}?next={quote(request.get_full_path())}"
        return redirect(target)
