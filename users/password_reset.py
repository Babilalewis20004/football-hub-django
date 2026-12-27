"""
Password reset (W1-B, TM-23), on Django's token generator and views.

Request (`password_reset_request`):

* One outward response for every address - known, unknown, inactive,
  privileged without a recovery address, rate-limited, mail failure - and
  every request takes at least PASSWORD_RESET_MIN_RESPONSE_SECONDS, so
  neither the page nor its timing reveals whether an account exists.
* Rate limits (users.recovery_limits), separate from the login lockout:
  PASSWORD_RESET_MAX_PER_ADDRESS per submitted address and per resolved
  account, PASSWORD_RESET_MAX_PER_SOURCE per client source, per
  PASSWORD_RESET_WINDOW_MINUTES. Over a limit nothing is sent; nothing is
  ever locked.
* The recipient is chosen by users.recovery_address.reset_recipient, and
  the link is built from ACCOUNT_EMAIL_ORIGIN only.

Confirm (`PasswordResetConfirm`): Django's view - the token is moved from
the URL into the session on GET, and only a POST with a valid new password
(AUTH_PASSWORD_VALIDATORS) changes anything; the user is not logged in. The
token (Django's PasswordResetTokenGenerator: bound to the account, its
password hash, last login and email; PASSWORD_RESET_TIMEOUT 30 min) is
re-checked with the account row locked, so two submissions of one link
cannot both succeed. A completed reset ends every session of the account
(their sockets close after commit), revokes outstanding grants and is
audited. MFA is untouched: the next login still requires the second factor.
"""
import logging
import time

from django.conf import settings
from django.contrib.auth.forms import PasswordResetForm
from django.contrib.auth.tokens import PasswordResetTokenGenerator
from django.contrib.auth.views import INTERNAL_RESET_SESSION_TOKEN, PasswordResetConfirmView
from django.db import transaction
from django.http import HttpResponseRedirect
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.crypto import salted_hmac
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect

from . import audit, grants, recovery_limits
from .headers import mark_recovery_response, recovery_page
from .models import RecoveryAddress
from .recovery_address import reset_recipient, send_account_email
from .security import get_client_ip
from .twofactor import end_sessions, lock_account

security_logger = logging.getLogger("security")


class RecoveryTokenGenerator(PasswordResetTokenGenerator):
    """
    Django's reset-token generator (HMAC over the account's pk, password
    hash, last login, email and a timestamp; PASSWORD_RESET_TIMEOUT), with
    the account's recovery address and its verification time added to the
    hashed state: setting or changing the recovery address makes every
    outstanding reset link obsolete, as a password change already does.
    """

    key_salt = "users.password_reset.RecoveryTokenGenerator"

    def _make_hash_value(self, user, timestamp):
        address = RecoveryAddress.objects.filter(user_id=user.pk).values_list("email", "verified_at").first()
        return super()._make_hash_value(user, timestamp) + repr(address)


recovery_token_generator = RecoveryTokenGenerator()


def _limits():
    return (
        getattr(settings, "PASSWORD_RESET_MAX_PER_ADDRESS", 3),
        getattr(settings, "PASSWORD_RESET_MAX_PER_SOURCE", 20),
        getattr(settings, "PASSWORD_RESET_WINDOW_MINUTES", 15),
    )


def request_reset(email, ip):
    """Everything a reset request does after the form validated. Returns
    nothing the caller could leak: the response never depends on it."""
    per_address, per_source, window = _limits()
    allowed = recovery_limits.allow(
        recovery_limits.RESET_SOURCE, recovery_limits.source_value(ip), per_source, window,
    )
    allowed = recovery_limits.allow(
        recovery_limits.RESET_ADDRESS, recovery_limits.normalise_email(email), per_address, window,
    ) and allowed

    user, to_address = reset_recipient(email)
    if user is not None:
        allowed = recovery_limits.allow(
            recovery_limits.RESET_ACCOUNT, str(user.pk), per_address, window,
        ) and allowed

    if not allowed:
        security_logger.warning("Password reset request over the rate limit from IP %s; nothing sent", ip)
        return
    if user is None:
        # Comparable HMAC work to making a real token, discarded; the
        # response floor in the view covers the rest (e.g. mail delivery).
        salted_hmac("users.password_reset.unmatched", email, algorithm="sha256")
        return

    sent = send_account_email(
        to_address,
        "users/password_reset_subject.txt",
        "users/password_reset_email.html",
        {
            "email": to_address,
            "user": user,
            "uid": urlsafe_base64_encode(force_bytes(user.pk)),
            "token": recovery_token_generator.make_token(user),
        },
        purpose="password reset",
    )
    audit.record("password_reset_requested", audit.SUCCESS if sent else audit.FAILED, target=user, ip=ip)


@never_cache
@csrf_protect
@recovery_page
def password_reset_request(request):
    if request.method == "POST":
        started = time.monotonic()
        form = PasswordResetForm(request.POST)
        valid = form.is_valid()
        if valid:
            request_reset(form.cleaned_data["email"], get_client_ip(request))
        floor = getattr(settings, "PASSWORD_RESET_MIN_RESPONSE_SECONDS", 0)
        remaining = floor - (time.monotonic() - started)
        if remaining > 0:
            time.sleep(remaining)
        if valid:
            return redirect("password_reset_done")
    else:
        form = PasswordResetForm()
    return render(request, "users/password_reset_form.html", {"form": form})


class PasswordResetConfirm(PasswordResetConfirmView):
    """The link's first GET moves the token into the session and redirects
    to a clean .../set-password/ URL (Django); the password changes only on
    a POST, so a link preview or mail scanner changes nothing."""

    template_name = "users/password_reset_confirm.html"
    post_reset_login = False
    token_generator = recovery_token_generator

    def dispatch(self, *args, **kwargs):
        return mark_recovery_response(super().dispatch(*args, **kwargs))

    def get_success_url(self):
        return reverse("password_reset_complete")

    def form_valid(self, form):
        token = self.request.session.get(INTERNAL_RESET_SESSION_TOKEN)
        ip = get_client_ip(self.request)
        with transaction.atomic():
            account = lock_account(form.user)
            # Re-checked under the lock: a concurrent submission of the same
            # link that already changed the password has invalidated it.
            if not self.token_generator.check_token(account, token):
                self.validlink = False
                security_logger.warning("Password reset link used concurrently or no longer valid; refused")
                return self.render_to_response(self.get_context_data(form=form))
            form.user = account
            form.save()
            ended = end_sessions(account)
            revoked = grants.revoke_all(account)
            audit.record(
                "password_reset_completed", audit.SUCCESS, target=account, ip=ip,
                sessions_ended=ended, grants_revoked=revoked,
            )
        del self.request.session[INTERNAL_RESET_SESSION_TOKEN]
        return HttpResponseRedirect(self.get_success_url())
