import logging

from django import forms
from django.contrib.admin.forms import AdminAuthenticationForm
from django.contrib.auth.forms import UserCreationForm
from django.core.exceptions import ValidationError

from captcha.fields import CaptchaField

from .models import CustomUser
from . import throttle
from .security import (
    audit_name,
    get_client_ip,
    record_attempt,
    throttle_message,
)
from .usernames import canonical_username, possible_username

logger = logging.getLogger("users")
security_logger = logging.getLogger("security")


class RegisterForm(UserCreationForm):

    email = forms.EmailField()
    captcha = CaptchaField()

    class Meta:
        model = CustomUser

        fields = (
            'username',
            'email',
            'password1',
            'password2'
        )


class LoginCaptchaForm(forms.Form):
    """
    Standalone CAPTCHA-only form used by the public login view. Kept
    separate from username/password (which login_view reads straight off
    request.POST) because it's only instantiated - and only needs to
    validate - once users.security.requires_captcha() says the username
    being attempted has enough recent failures to warrant one.
    """

    captcha = CaptchaField()


class TwoFactorCodeForm(forms.Form):
    """
    A single code field used both when confirming a brand-new TOTP device
    (setup) and when verifying an already-enrolled one (login). Accepts
    either a 6-digit authenticator code or a recovery code (20 characters
    in groups of four; older ones are shorter) -
    the view tries both against the user's devices, so this form doesn't
    need to know which kind was entered.
    """

    code = forms.CharField(
        label="Authentication code",
        max_length=40,
        widget=forms.TextInput(attrs={
            "autocomplete": "one-time-code",
            "inputmode": "numeric",
            "autofocus": True,
            "class": "form-control login-input",
        }),
    )


class ProfileUpdateForm(forms.ModelForm):
    bio = forms.CharField(required=False, max_length=2000, widget=forms.Textarea, empty_value=None)

    class Meta:
        model = CustomUser

        fields = (
            'avatar',
            'bio',
            'favorite_team'
        )


class LockoutAwareAdminAuthenticationForm(AdminAuthenticationForm):
    """
    Applies the same failed-attempt lockout as the public login view
    (users.security) to the Django admin login, so /admin/ can't be used
    to route around it. Lockout state is shared with the public view -
    it's keyed on the submitted username (users.usernames), not on which
    form was used - since both are attempts against the same account.

    Also mirrors the public view's progressive CAPTCHA: once a username
    has enough recent failures (users.security.requires_captcha), a
    `captcha` field is added to the form and must be solved correctly
    before credentials are even checked. See templates/admin/login.html
    for the matching template override that renders it.
    """

    def __init__(self, request=None, *args, **kwargs):
        super().__init__(request=request, *args, **kwargs)
        username = canonical_username(self.data.get("username")) if self.data else ""
        ip_address = get_client_ip(request) if request is not None else None
        self._throttle_status = throttle.status(username, ip_address)
        if self._throttle_status.captcha_required:
            self.fields["captcha"] = CaptchaField()

    def _refuse_locked(self, username, ip_address, scope, unlock_at):
        # Audited but never counted, so refusals can't move the lock.
        record_attempt(username, ip_address, successful=False, reason="admin_locked_out")
        security_logger.warning(
            "Admin login blocked - %s locked: '%s' from IP %s (unlocks %s)",
            scope,
            audit_name(username),
            ip_address,
            unlock_at.isoformat(),
        )
        raise ValidationError(throttle_message(scope, unlock_at), code="locked_out")

    def clean(self):
        username = canonical_username(self.data.get("username"))
        ip_address = get_client_ip(self.request)

        state = throttle.status(username, ip_address)
        if state.locked:
            self._refuse_locked(username, ip_address, state.locked_scope, state.unlock_at)

        # Checked separately from the rest of field validation so a wrong
        # CAPTCHA never lets execution reach super().clean() - that call
        # authenticates against real credentials, which we don't want to
        # attempt at all until the CAPTCHA has been solved. Logged, but not
        # counted towards the lockout (users.security.NO_CREDENTIAL_CHECK_REASONS).
        if self.errors.get("captcha"):
            record_attempt(username, ip_address, successful=False, reason="admin_captcha_failed")
            security_logger.warning(
                "Admin login blocked - invalid CAPTCHA for '%s' from IP %s",
                audit_name(username),
                ip_address,
            )
            raise ValidationError("Incorrect CAPTCHA. Please try again.", code="invalid_captcha")

        # A submission missing a field never reaches authenticate(): nothing
        # to count or to settle (the field errors are already on the form).
        if not username or not self.cleaned_data.get("password"):
            return super().clean()

        # Same atomic count-then-check as the public login view.
        attempt = throttle.begin_attempt(username, ip_address)
        if not attempt.allowed:
            self._refuse_locked(username, ip_address, attempt.locked_scope, attempt.unlock_at)

        try:
            if not possible_username(username):
                # Django's clean() returns without a word when the name field
                # was refused; only a checked password may count as success.
                CustomUser().set_password(self.cleaned_data["password"])
                raise self.get_invalid_login_error()
            self.cleaned_data["username"] = username
            cleaned_data = super().clean()
            if self.get_user() is None:
                raise self.get_invalid_login_error()
        except ValidationError:
            record_attempt(username, ip_address, successful=False, reason="admin_invalid_login")
            security_logger.warning(
                "Failed admin login attempt for '%s' from IP %s", audit_name(username), ip_address,
            )

            # This failure may have just set a lock - surface that
            # immediately instead of waiting for one more try.
            if attempt.locked_scope:
                security_logger.warning(
                    "Admin login locked (%s) after repeated failures: '%s' from IP %s",
                    attempt.locked_scope,
                    audit_name(username),
                    ip_address,
                )
                raise ValidationError(
                    throttle_message(attempt.locked_scope, attempt.unlock_at), code="locked_out",
                )
            raise

        throttle.settle_success(attempt)
        record_attempt(username, ip_address, successful=True, reason="admin_success")
        logger.info("Admin login successful: %s", audit_name(username))
        return cleaned_data
