import base64
import io
from base64 import b32encode
from urllib.parse import quote

import qrcode
from django_otp import login as otp_login

from django.shortcuts import render, redirect
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from .models import CustomUser, RecoveryAddress
from .forms import RegisterForm, ProfileUpdateForm, LoginCaptchaForm, TwoFactorCodeForm
from . import fresh_mfa, throttle
from .session_store import end_session
from .signals import holds_single_session
from .usernames import canonical_username, possible_username
from .security import (
    audit_name,
    get_client_ip,
    record_attempt,
    requires_captcha,
    safe_next_url,
    throttle_message,
)
from .twofactor import (
    two_factor_gate,
    user_requires_2fa,
    user_has_2fa_enabled,
    get_confirmed_totp_device,
    get_or_create_pending_totp_device,
    generate_recovery_codes,
    recovery_codes_remaining,
    reset_2fa_for_user,
    check_step_up,
    end_sessions,
    fresh_pending_totp_device,
    is_privileged,
    lock_account,
    rotate_session,
    verify_user_code,
    RECOVERY_DEVICE_NAME,
)
from . import audit, grants, mfa_secrets, recovery_limits, superusers
from core import ratelimit
from core.security_events import DENIED, SUCCESS, emit
from .headers import mark_recovery_response, recovery_page
from .recovery_address import (
    ROUTE_APPROVE,
    ROUTE_FACTOR,
    ROUTE_OPERATOR,
    ROUTE_REGISTRATION,
    approval_link,
    change_route,
    checked_address,
    record_verified_address,
    send_account_email,
    settle_hours,
    usable_recovery_address,
    verification_link,
    absolute_url,
)
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.http import HttpResponse
from django.views.decorators.cache import never_cache
from django_otp import DEVICE_ID_SESSION_KEY
from django_otp.plugins.otp_totp.models import TOTPDevice
from django_otp.plugins.otp_static.models import StaticDevice

import logging
logger = logging.getLogger("users")
security_logger = logging.getLogger("security")


def _record_failure_and_get_error(username, ip_address, reason, attempt):
    """
    Records a failed attempt (already counted by throttle.begin_attempt) and
    reports a lock this very attempt set immediately, instead of requiring
    one more attempt to notice. Always returns the same generic message for
    non-locked failures, regardless of `reason`.
    """
    record_attempt(username, ip_address, successful=False, reason=reason)

    if attempt.locked_scope:
        security_logger.warning(
            "Login locked (%s) after repeated failures: '%s' from IP %s",
            attempt.locked_scope,
            audit_name(username),
            ip_address,
        )
        return throttle_message(attempt.locked_scope, attempt.unlock_at)

    return "Invalid credentials"


def _refuse_locked(request, username, ip_address, scope, unlock_at, next_url):
    """A request refused because the account or source is locked. Audited,
    but never counted, so it can't move the lock's expiry."""
    record_attempt(username, ip_address, successful=False, reason="locked_out")
    security_logger.warning(
        "Login blocked - %s locked: '%s' from IP %s (unlocks %s)",
        scope,
        audit_name(username),
        ip_address,
        unlock_at.isoformat(),
    )
    return render(
        request,
        "users/login.html",
        {"error": throttle_message(scope, unlock_at), "next": next_url},
    )


def _maybe_captcha_form(username):
    """
    A fresh, unbound LoginCaptchaForm if `username` now needs one on its
    next attempt, otherwise None. Called after recording a failure so a
    failure that just crossed the CAPTCHA threshold shows the field
    immediately, same pattern as the lockout re-check.
    """
    return LoginCaptchaForm() if requires_captcha(username) else None


def register(request):
    if request.method == "POST":
        form = RegisterForm(request.POST)

        # Counted in the database, so it holds during a Redis outage (IR-07).
        if not recovery_limits.allow(
            recovery_limits.REGISTER_SOURCE, recovery_limits.source_value(get_client_ip(request)),
            settings.REGISTER_MAX_PER_SOURCE, settings.REGISTER_WINDOW_MINUTES,
        ):
            emit("request.rate_limited", DENIED, request=request, scope="register")
            messages.error(request, "Too many registrations from your network. Please try again later.")
            return render(request, 'users/register.html', {'form': RegisterForm()}, status=429)

        user = None
        if form.is_valid():
            try:
                with transaction.atomic():
                    user = form.save()
            except IntegrityError:
                # Somebody took the name, or the same name in other letter
                # case, after the form looked (users migration 0009).
                form.add_error("username", form.instance.unique_error_message(CustomUser, ["username"]))
        if user is not None:
            logger.info("New user registered: %s", audit_name(user.username))

            login(request, user)
            logger.info("User logged in immediately after registration: %s", audit_name(user.username))

            return redirect('/')
        security_logger.warning("Failed registration attempt from IP %s", get_client_ip(request))
    else:
        form = RegisterForm()

    return render(
        request,
        'users/register.html',
        {'form': form}
    )

PUBLIC_LOGIN_ROLES = ("editor", "author", "contributor", "reader")


def _check_password(request, username, password):
    """The account `username` (canonical) signs in to with `password`, or
    None. A name no account can have is not looked up, but costs the same
    password hash as an unknown one (django.contrib.auth.backends.
    ModelBackend), so the two cannot be told apart by timing either."""
    if not possible_username(username):
        CustomUser().set_password(password)
        return None
    return authenticate(request, username=username, password=password)


def login_view(request):
    # `next` can arrive via querystring (GET, e.g. ?next=/posts/my-slug/)
    # or as a hidden field re-submitted with the POST.
    next_url = request.POST.get("next") or request.GET.get("next")

    if request.method == "POST":
        # One spelling for the counters, the password check and the audit
        # trail, so they all speak of the same account (FR-01).
        username = canonical_username(request.POST.get("username"))
        password = request.POST.get("password") or ""
        role = request.POST.get("role")
        ip_address = get_client_ip(request)

        # Checked before anything else touches credentials, so a locked
        # account or source never reaches authenticate() while it's locked.
        state = throttle.status(username, ip_address)
        if state.locked:
            return _refuse_locked(
                request, username, ip_address, state.locked_scope, state.unlock_at, next_url,
            )

        # Progressive CAPTCHA: once a username's recent failures cross
        # LOGIN_CAPTCHA_AFTER_ATTEMPTS (or it was recently locked), the next
        # attempt must include a solved CAPTCHA before role/credentials are
        # even checked. A wrong CAPTCHA is logged but never counted (see
        # users.security.NO_CREDENTIAL_CHECK_REASONS), so locking someone
        # out takes a solved CAPTCHA per failure.
        if state.captcha_required:
            captcha_form = LoginCaptchaForm(request.POST)
            if not captcha_form.is_valid():
                security_logger.warning(
                    "Login blocked - invalid CAPTCHA for '%s' from IP %s",
                    audit_name(username),
                    ip_address,
                )
                record_attempt(username, ip_address, successful=False, reason="captcha_failed")

                return render(
                    request,
                    "users/login.html",
                    {
                        "error": "Incorrect CAPTCHA. Please try again.",
                        "next": next_url,
                        "captcha_form": LoginCaptchaForm(),
                    },
                )

        # Counted as a failure before the password is checked, atomically,
        # so concurrent guesses can't overshoot the limit; a correct
        # password takes the count back (throttle.settle_success).
        attempt = throttle.begin_attempt(username, ip_address)
        if not attempt.allowed:  # locked by a concurrent attempt meanwhile
            return _refuse_locked(
                request, username, ip_address, attempt.locked_scope, attempt.unlock_at, next_url,
            )

        if role not in PUBLIC_LOGIN_ROLES:
            security_logger.warning(
                "Login attempt with invalid role for '%s' from IP %s",
                audit_name(username),
                ip_address,
            )
            error = _record_failure_and_get_error(username, ip_address, "invalid_role", attempt)
            return render(
                request,
                "users/login.html",
                {"error": error, "next": next_url, "captcha_form": _maybe_captcha_form(username)},
            )

        user = _check_password(request, username, password)

        # Reject on missing user OR role mismatch, but always show the same
        # generic error - a role-specific message would let an attacker use
        # the login form to enumerate which role a given account holds.
        if user is None or user.role != role:
            security_logger.warning(
                "Failed login attempt for '%s' (role '%s') from IP %s",
                audit_name(username),
                audit_name(role),
                ip_address,
            )
            reason = "invalid_credentials" if user is None else "role_mismatch"
            error = _record_failure_and_get_error(username, ip_address, reason, attempt)
            return render(
                request,
                "users/login.html",
                {"error": error, "next": next_url, "captcha_form": _maybe_captcha_form(username)},
            )

        throttle.settle_success(attempt)
        record_attempt(username, ip_address, successful=True)
        login(request, user)
        logger.info("User logged in successfully: %s", user.username)

        safe_next = safe_next_url(request, next_url)

        # A fresh password login never carries an OTP verification with it,
        # so anyone with 2FA enabled (voluntarily or because their role
        # requires it) or still owing a mandatory enrollment is routed
        # there before anywhere else. See
        # users.middleware.TwoFactorEnforcementMiddleware for the backstop
        # that also covers logins that don't go through this view (e.g.
        # /admin/) and any later request in an unverified session.
        gate = two_factor_gate(user)
        if gate:
            two_factor_url = reverse(f"two_factor_{gate}")
            if safe_next:
                two_factor_url = f"{two_factor_url}?next={quote(safe_next)}"
            return redirect(two_factor_url)

        if safe_next:
            return redirect(safe_next)

        return redirect("home")

    return render(request, "users/login.html", {"next": next_url})


@require_POST
def logout_view(request):
    if request.user.is_authenticated:
        logger.info("User logged out: %s", audit_name(request.user.username))
        logout(request)
    else:
        # Not signed in under this key. If another request of the same
        # browser renewed the key a moment ago (a 2FA check, a password
        # change), the person still asked to be signed out: end that session.
        end_session(request.COOKIES.get(settings.SESSION_COOKIE_NAME))
    return redirect("home")


def _profile_page(request, form, **extra):
    user = request.user
    return render(
        request,
        'users/profile.html',
        {
            'form': form,
            'two_factor_enabled': user_has_2fa_enabled(user),
            'two_factor_required': user_requires_2fa(user),
            'recovery_codes_remaining': recovery_codes_remaining(user),
            'recovery_codes_legacy': mfa_secrets.has_legacy_codes(user),
            **_recovery_address_context(user),
            **extra,
        }
    )


AVATARS_PER_HOUR = 20  # of one account; each is decoded and written again


@never_cache
@login_required
@recovery_page
def profile(request):
    if request.method == "POST":
        if request.FILES and ratelimit.exceeded("avatar", request.user.pk, limit=AVATARS_PER_HOUR, window=3600):
            emit("request.rate_limited", DENIED, request=request, scope="avatar")
            return HttpResponse("Too many pictures. Please try again in an hour.", status=429,
                                content_type="text/plain", headers={"Retry-After": "3600"})
        form = ProfileUpdateForm(
            request.POST,
            request.FILES,
            instance=request.user
        )

        if form.is_valid():
            form.save()
            logger.info(f"Profile updated: {request.user.username}")
            return redirect('profile')
        else:
            security_logger.warning(
                f"Invalid profile update attempt by {request.user.username}"
            )
    else:
        form = ProfileUpdateForm(instance=request.user)

    return _profile_page(request, form)


@never_cache
@require_POST
@login_required
@recovery_page
def delete_account(request):
    """Delete the signed-in account. Permanent, so it needs the same fresh
    proof as a factor change: the password and, with 2FA on, a current code,
    under the step-up failure budget (users.twofactor.check_step_up)."""
    user = request.user

    def refused(message):
        return _profile_page(request, ProfileUpdateForm(instance=user), delete_error=message)

    ok, error = check_step_up(user, request.POST.get("password"), request.POST.get("code"))
    if not ok:
        audit.record("account_deleted", audit.DENIED, actor=user, target=user, ip=get_client_ip(request),
                     reason_code="step_up_failed")
        return refused(f"{error} Your account was not deleted.")

    if user.posts.exists():
        # Post.author is PROTECT (OI-1): deleting the account must not take
        # the articles with it. An editor reassigns or removes them first.
        emit("account.delete_refused", DENIED, request=request, reason="has_posts")
        return refused("Your account still has posts. Ask an editor to reassign or remove "
                       "them before deleting your account.")

    user_id, ip = user.pk, get_client_ip(request)
    try:
        with transaction.atomic():
            superusers.ensure_another_remains(user)
            audit.record("account_deleted", audit.SUCCESS, actor=user, target=user, ip=ip)
            logout(request)
            user.delete()
    except superusers.LastSuperuser as exc:
        emit("admin.last_superuser_refused", DENIED, request=request, target=user)
        return refused(str(exc))
    emit("account.delete", SUCCESS, actor=None, ip=None, deleted_user_id=user_id)
    logger.info("Account deleted: %s", user_id)

    messages.success(request, "Your account has been permanently deleted.")
    return redirect('home')


def _qr_data_uri(data):
    """A `data:image/png;base64,...` URI for the given otpauth:// URL."""
    img = qrcode.make(data, box_size=8, border=2)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def _manual_key(device):
    """The device's secret as the spaced base32 string authenticator apps
    expect for manual entry - the same value encoded in the QR code."""
    raw = b32encode(device.bin_key).decode("utf-8")
    return " ".join(raw[i:i + 4] for i in range(0, len(raw), 4))




def _window():
    return getattr(settings, "MFA_ATTEMPT_WINDOW_MINUTES", 15)


def _current_address(user):
    return RecoveryAddress.objects.filter(user=user).first()


def _recovery_address_context(user):
    address = _current_address(user)
    return {
        "recovery_address": address,
        "recovery_address_usable": address is not None and address.is_usable(),
    }


def _codes_response(request, context):
    """The page that shows recovery codes - once, never cached."""
    return mark_recovery_response(render(request, "users/two_factor_recovery_codes.html", context))


# --- enrollment (TM-26) -----------------------------------------------------------
#
# Activating an authenticator needs an enrollment authorisation
# (users.grants, ENROLL_MFA) redeemed into this session:
#   * privileged accounts (users.twofactor.is_privileged) with no trusted
#     factor: a one-time code from an operator (manage.py mfa_enrollment);
#   * ordinary accounts: a one-time link sent to their usable, verified
#     recovery address (or an operator code);
#   * replacing an existing authenticator: a step-up with the existing
#     factor (two_factor_replace).
# The TOTP secret is created and shown only after that, and only to that
# session; activation needs a valid code from it and consumes the
# authorisation in the same transaction, with the account row locked.

ENROLLMENT_REFUSED = "That enrollment code is not valid. Ask for a new one if it has expired."


@never_cache
@login_required
@recovery_page
def two_factor_setup(request):
    user = request.user
    session_key = request.session.session_key
    grant = grants.active_enrollment(user, session_key)

    if user_has_2fa_enabled(user) and not (grant is not None and grant.replaces_factor):
        messages.info(request, "Two-factor authentication is already enabled on your account.")
        return redirect("profile")

    next_url = safe_next_url(request, request.POST.get("next") or request.GET.get("next"))

    if grant is None:
        return _enrollment_authorisation(request, user, next_url)

    device = get_or_create_pending_totp_device(user)
    form = TwoFactorCodeForm(request.POST or None) if request.method == "POST" else TwoFactorCodeForm()

    if request.method == "POST" and form.is_valid():
        result = _activate(request, user, grant, form.cleaned_data["code"])
        if isinstance(result, list):
            return _codes_response(request, {"recovery_codes": result, "next": next_url, "just_enrolled": True})
        form.add_error("code", result)
        security_logger.warning(
            "2FA setup: activation refused for '%s' from IP %s", user.username, get_client_ip(request),
        )

    response = render(
        request,
        "users/two_factor_setup.html",
        {
            "form": form,
            "qr_data_uri": _qr_data_uri(device.config_url),
            "manual_key": _manual_key(device),
            "next": next_url,
            "required": user_requires_2fa(user),
            "replacing": grant.replaces_factor,
        },
    )
    response["Cache-Control"] = "no-store"
    return response


def _activate(request, user, grant, code):
    """Confirm the pending authenticator. Returns the new recovery codes, or
    an error message. Runs with the account row locked, so concurrent
    activations (two tabs, two sessions) cannot both confirm a device."""
    session_key = request.session.session_key
    with transaction.atomic():
        account = lock_account(user)
        if user_has_2fa_enabled(account) and not grant.replaces_factor:
            return "Two-factor authentication is already enabled on your account."
        device = TOTPDevice.objects.select_for_update().filter(user=account, confirmed=False).order_by("pk").first()
        if device is None:
            return "This setup has expired. Reload the page to start again."
        if not device.verify_token(code):
            return "Incorrect code. Check your authenticator app and try again."
        if not grants.consume_enrollment(grant, account, session_key):
            return "This setup authorisation is no longer valid. Start again."

        replaced = 0
        if grant.replaces_factor:
            replaced, _ = TOTPDevice.objects.filter(user=account, confirmed=True).delete()
        device.confirmed = True
        device.save(update_fields=["confirmed"])
        TOTPDevice.objects.filter(user=account, confirmed=False).exclude(pk=device.pk).delete()
        codes = generate_recovery_codes(account)
        ended = end_sessions(account, keep_session_key=session_key)
        grants.revoke_all(account, [grants.ENROLL_MFA])
        audit.record(
            "mfa_replaced" if grant.replaces_factor else "mfa_enrolled", audit.SUCCESS,
            actor=account, target=account, ip=get_client_ip(request),
            channel=grant.channel, sessions_ended=ended, replaced_factor=bool(replaced),
        )
        # Last, and inside the transaction: a session signed out meanwhile
        # undoes the enrollment (users.twofactor.rotate_session).
        otp_login(request, device)
        rotate_session(request)
        fresh_mfa.mark_fresh(request)
    logger.info("2FA enabled: %s", user.username)
    return codes


def _enrollment_authorisation(request, user, next_url):
    """The step before any secret is shown: redeem an operator code, or ask
    for an emailed link."""
    privileged = is_privileged(user)
    address = None if privileged else usable_recovery_address(user)
    error = None
    window = _window()

    if request.method == "POST" and request.POST.get("action") == "email_link" and address is not None:
        if recovery_limits.allow(recovery_limits.ENROLL_MAIL, str(user.pk), 3, window):
            _, token = grants.issue(
                user, grants.ENROLL_MFA, grants.Grant.CHANNEL_EMAIL, minutes=grants.enrollment_minutes(),
            )
            send_account_email(
                address.email, "users/two_factor_enroll_subject.txt", "users/two_factor_enroll_email.html",
                {"user": user, "link": absolute_url(reverse("two_factor_enroll_link", args=[token])),
                 "minutes": grants.enrollment_minutes()},
                purpose="authenticator enrollment",
            )
            audit.record("mfa_enrollment_link_sent", audit.SUCCESS, actor=user, target=user,
                         ip=get_client_ip(request), channel="email")
        messages.info(request, "If your recovery address can receive mail, a setup link is on its way. It expires in 15 minutes.")
        return redirect(request.path)

    if request.method == "POST" and "enrollment_code" in request.POST:
        limit = getattr(settings, "MFA_ENROLLMENT_CODE_MAX_FAILURES", 5)
        if recovery_limits.failures_exceeded(recovery_limits.ENROLL_CODE, str(user.pk), limit, window):
            error = "Too many invalid codes. Please wait a few minutes and try again."
        elif _redeem(request, user, request.POST.get("enrollment_code", "").strip()):
            return redirect(f"{reverse('two_factor_setup')}" + (f"?next={quote(next_url)}" if next_url else ""))
        else:
            recovery_limits.record_failure(recovery_limits.ENROLL_CODE, str(user.pk), window)
            error = ENROLLMENT_REFUSED

    response = render(
        request,
        "users/two_factor_authorise.html",
        {
            "privileged": privileged,
            "required": user_requires_2fa(user),
            "recovery_address": address,
            "settling_address": None if privileged or address else _current_address(user),
            "error": error,
            "next": next_url,
        },
    )
    response["Cache-Control"] = "no-store"
    return response


def _redeem(request, user, token):
    grant = grants.redeem_enrollment(user, token, request.session.session_key)
    if grant is None:
        audit.record("mfa_enrollment_redeem", audit.DENIED, actor=user, target=user, ip=get_client_ip(request))
        return False
    # A fresh secret, provisioned only now that the enrollment is authorised.
    fresh_pending_totp_device(user)
    audit.record("mfa_enrollment_redeem", audit.SUCCESS, actor=user, target=user,
                 ip=get_client_ip(request), channel=grant.channel)
    return True


ENROLL_LINK_SESSION_KEY = "_w1b_enroll_link"


@recovery_page
def two_factor_enroll_link(request, token):
    """Emailed enrollment link. Moves the token out of the URL into the
    session (as Django's reset view does) and asks for a POST to use it.
    Not login_required: a login redirect would carry the token in ?next=."""
    request.session[ENROLL_LINK_SESSION_KEY] = token
    return redirect("two_factor_enroll_confirm")


@login_required
@recovery_page
def two_factor_enroll_confirm(request):
    token = request.session.get(ENROLL_LINK_SESSION_KEY)
    if request.method == "POST" and token:
        request.session.pop(ENROLL_LINK_SESSION_KEY, None)
        if _redeem(request, request.user, token):
            return redirect("two_factor_setup")
        messages.error(request, ENROLLMENT_REFUSED)
        return redirect("two_factor_setup")
    return render(request, "users/two_factor_enroll_confirm.html", {"has_token": bool(token)})


# --- per-session verification ---------------------------------------------------------

@never_cache
@login_required
@recovery_page
def two_factor_verify(request):
    """
    Per-session OTP check for a user who already has a confirmed TOTP
    device. Accepts the authenticator app's current code or an unused
    recovery code (users.twofactor.verify_user_code: checked under a row
    lock, with a combined failure budget). A successful verification
    rotates the session key.
    """
    user = request.user
    if get_confirmed_totp_device(user) is None:
        return redirect("two_factor_setup")

    next_url = safe_next_url(request, request.POST.get("next") or request.GET.get("next"))

    if request.method == "POST":
        form = TwoFactorCodeForm(request.POST)
        if form.is_valid():
            with transaction.atomic():
                # Spending the code and raising the session go together: if
                # the session was signed out meanwhile, neither happens. The
                # account is locked first (lock order: users.twofactor).
                lock_account(user)
                device, error = verify_user_code(user, form.cleaned_data["code"])
                if device is not None:
                    otp_login(request, device)
                    if holds_single_session(user):
                        end_sessions(user, keep_session_key=request.session.session_key)
                    rotate_session(request)
                    fresh_mfa.mark_fresh(request)
            if device is not None:
                if isinstance(device, StaticDevice):
                    remaining = recovery_codes_remaining(user)
                    security_logger.warning(
                        "2FA verified with a recovery code for '%s' from IP %s (%d code(s) left)",
                        user.username, get_client_ip(request), remaining,
                    )
                    messages.warning(
                        request,
                        f"You signed in with a recovery code. {remaining} recovery "
                        "code(s) remain - regenerate them soon if you're running low.",
                    )
                else:
                    logger.info("2FA verified: %s", user.username)
                return redirect(next_url or "home")

            security_logger.warning(
                "2FA verification failed for '%s' from IP %s", user.username, get_client_ip(request),
            )
            form.add_error("code", error)
    else:
        form = TwoFactorCodeForm()

    return render(request, "users/two_factor_verify.html", {"form": form, "next": next_url})


# --- factor management (step-up required) -------------------------------------------------

def _step_up_or_message(request, action):
    ok, error = check_step_up(request.user, request.POST.get("password"), request.POST.get("code"))
    if not ok:
        audit.record(action, audit.DENIED, actor=request.user, target=request.user,
                     ip=get_client_ip(request), reason_code="step_up_failed")
        messages.error(request, error)
    return ok


@require_POST
@login_required
def two_factor_disable(request):
    """Voluntary opt-out, only for accounts that are not required to use
    2FA. Needs a step-up: the current password and a current code."""
    user = request.user

    if user_requires_2fa(user):
        security_logger.warning("Blocked 2FA disable attempt for privileged user '%s'", user.username)
        audit.record("mfa_disabled", audit.DENIED, actor=user, target=user,
                     ip=get_client_ip(request), reason_code="mandatory")
        messages.error(request, "Two-factor authentication is required for your role and can't be disabled.")
        return redirect("profile")

    if not _step_up_or_message(request, "mfa_disabled"):
        return redirect("profile")

    with transaction.atomic():
        removed = reset_2fa_for_user(user)
        revoked = grants.revoke_all(user, [grants.ENROLL_MFA])
        ended = end_sessions(user, keep_session_key=request.session.session_key)
        audit.record("mfa_disabled", audit.SUCCESS, actor=user, target=user, ip=get_client_ip(request),
                     devices_removed=removed, grants_revoked=revoked, sessions_ended=ended)
        request.session.pop(DEVICE_ID_SESSION_KEY, None)
        request.session.pop(fresh_mfa.SESSION_KEY, None)
        rotate_session(request)
    logger.info("2FA disabled: %s", user.username)
    messages.success(request, "Two-factor authentication has been disabled.")
    return redirect("profile")


@require_POST
@login_required
def two_factor_regenerate_codes(request):
    """Issues a fresh batch of recovery codes (atomically invalidating the
    old batch) after a step-up with the current password and code."""
    user = request.user

    if not user_has_2fa_enabled(user):
        messages.error(request, "Two-factor authentication isn't enabled on your account.")
        return redirect("profile")

    if not _step_up_or_message(request, "recovery_codes_regenerated"):
        return redirect("profile")

    with transaction.atomic():
        recovery_codes = generate_recovery_codes(user)
        audit.record("recovery_codes_regenerated", audit.SUCCESS, actor=user, target=user,
                     ip=get_client_ip(request))
        rotate_session(request)
    return _codes_response(request, {"recovery_codes": recovery_codes, "just_enrolled": False})


@require_POST
@login_required
def two_factor_replace(request):
    """Start replacing the authenticator: a step-up with the existing factor
    (current password and a code from the current app, or an unused
    recovery code) authorises a new enrollment for this session only."""
    user = request.user
    if not user_has_2fa_enabled(user):
        return redirect("two_factor_setup")
    if not _step_up_or_message(request, "mfa_replace_started"):
        return redirect("profile")
    grants.issue(
        user, grants.ENROLL_MFA, grants.Grant.CHANNEL_STEP_UP, minutes=grants.enrollment_minutes(),
        replaces_factor=True, session_key=request.session.session_key,
    )
    fresh_pending_totp_device(user)
    audit.record("mfa_replace_started", audit.SUCCESS, actor=user, target=user,
                 ip=get_client_ip(request), channel="step_up")
    return redirect("two_factor_setup")


# --- recovery address (users.recovery_address) -------------------------------------------
#
# Every link in an account email is exchanged on its first request: the view
# stores the token in the session (signed in or not - so no login redirect
# ever carries it in ?next=) and redirects to a clean URL. Nothing changes
# until the account holder, signed in, confirms with a POST, so a link
# preview or mail scanner fetching the link changes nothing.

ADDRESS_LINK_SESSION_KEY = "_w1b_address_link"
APPROVE_LINK_SESSION_KEY = "_w1b_address_approve"

ADDRESS_ROUTE_MESSAGES = {
    ROUTE_APPROVE: "We emailed your current recovery address. Approve the change from that email; "
                   "the new address is then asked to confirm.",
    ROUTE_REGISTRATION: "We sent a confirmation link to that address. Open it to finish.",
    ROUTE_FACTOR: "We sent a confirmation link to that address. Open it to finish.",
}
ADDRESS_OPERATOR_MESSAGE = (
    "To use a different address, first confirm your registration address, or turn on two-factor "
    "authentication - or ask an administrator to verify the change."
)


def _address_minutes():
    return getattr(settings, "RECOVERY_ADDRESS_VERIFY_MINUTES", 30)


def _send_verification(user, email, token):
    return send_account_email(
        email, "users/recovery_address_verify_subject.txt", "users/recovery_address_verify_email.html",
        {"user": user, "link": verification_link(token), "minutes": _address_minutes()},
        purpose="recovery address verification",
    )


@require_POST
@login_required
@recovery_page
def recovery_address_change(request):
    """Ask to set or replace the recovery address. Needs a step-up, then the
    proof `change_route` requires; nothing changes until the new address
    confirms. Any earlier pending change is cancelled."""
    user = request.user
    try:
        email = checked_address(request.POST.get("email"))
    except ValidationError:
        messages.error(request, "Enter a valid email address.")
        return redirect("profile")

    if not _step_up_or_message(request, "recovery_address_change_requested"):
        return redirect("profile")

    second_factor = bool(getattr(user, "is_verified", lambda: False)())
    route = change_route(user, email, second_factor=second_factor)
    ip = get_client_ip(request)
    if route is ROUTE_OPERATOR:
        audit.record("recovery_address_change_requested", audit.DENIED, actor=user, target=user, ip=ip,
                     reason_code="needs_operator")
        messages.error(request, ADDRESS_OPERATOR_MESSAGE)
        return redirect("profile")

    if recovery_limits.allow(recovery_limits.ADDRESS_VERIFY, str(user.pk), 3, _window()):
        if route == ROUTE_APPROVE:
            current = _current_address(user)
            _, token = grants.issue(
                user, grants.APPROVE_EMAIL, grants.Grant.CHANNEL_EMAIL, minutes=_address_minutes(),
                target_email=email, supersedes=grants.ADDRESS_CHANGE,
            )
            send_account_email(
                current.email, "users/recovery_address_approve_subject.txt",
                "users/recovery_address_approve_email.html",
                {"user": user, "link": approval_link(token), "minutes": _address_minutes(),
                 "new_address": email},
                purpose="recovery address change approval",
            )
        else:
            channel = (grants.Grant.CHANNEL_REGISTRATION if route == ROUTE_REGISTRATION
                       else grants.Grant.CHANNEL_STEP_UP)
            _, token = grants.issue(
                user, grants.VERIFY_EMAIL, channel, minutes=_address_minutes(), target_email=email,
                supersedes=grants.ADDRESS_CHANGE,
            )
            _send_verification(user, email, token)
        audit.record("recovery_address_change_requested", audit.SUCCESS, actor=user, target=user, ip=ip,
                     channel=route, notified_previous_address=route == ROUTE_APPROVE)
    messages.info(request, ADDRESS_ROUTE_MESSAGES[route])
    return redirect("profile")


@recovery_page
def recovery_address_approve_link(request, token):
    """Emailed approval link (to the current address): token into the session."""
    request.session[APPROVE_LINK_SESSION_KEY] = token
    return redirect("recovery_address_approve")


@login_required
@recovery_page
def recovery_address_approve(request):
    """The current address's holder, signed in, approves the change; only
    then is the new address asked to confirm."""
    user = request.user
    token = request.session.get(APPROVE_LINK_SESSION_KEY)
    grant = grants.peek(user, token, grants.APPROVE_EMAIL) if token else None
    if request.method != "POST" or not token:
        return render(request, "users/recovery_address_approve.html",
                      {"has_token": grant is not None, "new_address": grant.target_email if grant else ""})

    request.session.pop(APPROVE_LINK_SESSION_KEY, None)
    with transaction.atomic():
        account = lock_account(user)
        grant = grants.consume(account, token, grants.APPROVE_EMAIL)
        if grant is None:
            audit.record("recovery_address_change_approved", audit.DENIED, actor=account, target=account,
                         ip=get_client_ip(request))
            messages.error(request, "That approval link is not valid for your account, or has expired.")
            return redirect("profile")
        _, verify_token = grants.issue(
            account, grants.VERIFY_EMAIL, grants.Grant.CHANNEL_EMAIL, minutes=_address_minutes(),
            target_email=grant.target_email, supersedes=(grants.VERIFY_EMAIL,),
        )
        audit.record("recovery_address_change_approved", audit.SUCCESS, actor=account, target=account,
                     ip=get_client_ip(request), channel="email")
    _send_verification(user, grant.target_email, verify_token)
    messages.info(request, "Change approved. We sent a confirmation link to the new address.")
    return redirect("profile")


@recovery_page
def recovery_address_verify(request, token):
    """Emailed verification link (to the new address): token into the session."""
    request.session[ADDRESS_LINK_SESSION_KEY] = token
    return redirect("recovery_address_confirm")


@login_required
@recovery_page
def recovery_address_confirm(request):
    """POST-only confirmation of a verification link, as the account it was
    sent for. Records the address; ends the account's other sessions; makes
    every outstanding recovery authorisation obsolete."""
    user = request.user
    token = request.session.get(ADDRESS_LINK_SESSION_KEY)
    if request.method != "POST" or not token:
        return render(request, "users/recovery_address_confirm.html", {"has_token": bool(token)})

    request.session.pop(ADDRESS_LINK_SESSION_KEY, None)
    second_factor = bool(getattr(user, "is_verified", lambda: False)())
    with transaction.atomic():
        account = lock_account(user)
        grant = grants.consume_email_verification(account, token)
        address, previous = (None, None)
        if grant is not None:
            address, previous = record_verified_address(account, grant.target_email, second_factor_used=second_factor)
        if address is None:
            audit.record("recovery_address_verified", audit.DENIED, actor=account, target=account,
                         ip=get_client_ip(request))
            messages.error(request, "That confirmation link is not valid for your account, or has expired.")
            return redirect("profile")
        ended = end_sessions(account, keep_session_key=request.session.session_key)
        grants.revoke_all(account)
        audit.record("recovery_address_verified", audit.SUCCESS, actor=account, target=account,
                     ip=get_client_ip(request), sessions_ended=ended, channel=grant.channel,
                     settle_hours=0 if second_factor else settle_hours(),
                     notified_previous_address=bool(previous))
        rotate_session(request)
    # The previous recovery address - or, for a first address, the
    # registration address - is told.
    told = previous or (user.email if user.email and user.email.casefold() != address.email.casefold() else "")
    if told and told.casefold() != address.email.casefold():
        send_account_email(
            told, "users/recovery_address_notice_subject.txt", "users/recovery_address_notice_email.html",
            {"user": user, "event": "changed"}, purpose="recovery address change notice",
        )
    if address.is_usable():
        messages.success(request, "Your recovery address is confirmed.")
    else:
        messages.success(
            request,
            f"Your recovery address is confirmed. It can be used for account recovery from "
            f"{timezone.localtime(address.usable_after):%Y-%m-%d %H:%M}.",
        )
    return redirect("profile")


@login_required
@recovery_page
def two_factor_reauth(request):
    """Re-prove the password and a current authenticator code before a
    sensitive administrative action (users.fresh_mfa). Only for sessions
    that are already OTP-verified; it never replaces sign-in verification."""
    user = request.user
    next_url = safe_next_url(request, request.POST.get("next") or request.GET.get("next")) or reverse("profile")
    if not user_has_2fa_enabled(user) or not user.is_verified():
        return redirect("two_factor_verify")

    error = None
    if request.method == "POST":
        ok, error = check_step_up(user, request.POST.get("password"), request.POST.get("code"))
        if ok:
            fresh_mfa.mark_fresh(request)
            audit.record("mfa_reauth", audit.SUCCESS, actor=user, target=user, ip=get_client_ip(request))
            return redirect(next_url)
        audit.record("mfa_reauth", audit.DENIED, actor=user, target=user, ip=get_client_ip(request),
                     reason_code="step_up_failed")

    return render(request, "users/two_factor_reauth.html", {
        "next": next_url, "error": error,
        "window_minutes": fresh_mfa.window_seconds() // 60,
    })
