"""Fresh MFA for sensitive administrative actions (consolidated brief A).

A verified session proves the second factor once, at sign-in, and may then
live for hours. Changing someone's privileges, password or existence is
gated on a *recent* proof instead: the session records when its OTP check
last succeeded, and those actions require that to be within
ADMIN_FRESH_MFA_MINUTES (default 15). An older session is sent to
/users/2fa/reauth/, which asks for the password and a current code
(users.twofactor.check_step_up: throttled, audited) and restamps the time.

The stamp is set by every successful OTP verification (sign-in, enrollment,
re-authentication). It is server-side session state; the client cannot
set it.
"""
import time

from django.conf import settings
from django.urls import reverse
from django.utils.http import urlencode

SESSION_KEY = "_fh_mfa_verified_at"


def window_seconds():
    return int(getattr(settings, "ADMIN_FRESH_MFA_MINUTES", 15)) * 60


def mark_fresh(request):
    request.session[SESSION_KEY] = int(time.time())


def is_fresh(request):
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated or not user.is_active:
        return False
    if not getattr(user, "is_verified", lambda: False)():
        return False
    stamp = request.session.get(SESSION_KEY)
    if not isinstance(stamp, int):
        return False
    age = time.time() - stamp
    return 0 <= age <= window_seconds()


def reauth_url(next_path):
    return f"{reverse('two_factor_reauth')}?{urlencode({'next': next_path})}"
