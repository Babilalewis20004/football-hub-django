# Register your models here.
from django.contrib import admin, messages
from django.contrib.auth.admin import UserAdmin
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.decorators import method_decorator
from django.utils.html import format_html
from django.views.decorators.cache import never_cache

# Imported first so django-otp's own device admins are registered before
# they are replaced below (autodiscover would otherwise register them after).
import django_otp.plugins.otp_static.admin as otp_static_admin
import django_otp.plugins.otp_totp.admin as otp_totp_admin
from django_otp.plugins.otp_static.models import StaticDevice
from django_otp.plugins.otp_totp.models import TOTPDevice

from . import audit, grants
from .forms import LockoutAwareAdminAuthenticationForm
from .headers import mark_recovery_response
from .models import AccountSecurityEvent, CustomUser, LoginAttempt
from .security import get_client_ip
from .twofactor import (
    check_step_up,
    end_sessions,
    reset_2fa_for_user,
    user_has_2fa_enabled,
    user_requires_2fa,
)

MFA_RESET_MIN_REASON = 10

# Applies the same 5-attempt / 2-minute lockout used by the public login
# view to /admin/ - see LockoutAwareAdminAuthenticationForm.
admin.site.login_form = LockoutAwareAdminAuthenticationForm


# Roles a non-superuser admin is allowed to hand out through the ordinary
# "Application role" selector on the user change form. "admin" is
# deliberately excluded: promoting someone to Admin stays restricted to
# Django superusers (see CustomUserAdmin.get_form), matching the project's
# existing convention of pairing role="admin" with is_staff/is_superuser by
# hand rather than exposing it as a routine, self-service dropdown choice.
NON_ADMIN_ROLE_CHOICES = tuple(
    choice for choice in CustomUser.ROLE_CHOICES if choice[0] != "admin"
)


def _drop_groups_field(fieldsets):
    """
    UserAdmin's stock "Permissions" fieldset includes a raw `groups`
    multi-select. Django admin's ModelForm machinery saves *every* m2m
    field present on the form after save_model() runs (form.save_m2m(),
    called from ModelAdmin.save_related) - so if `groups` stayed on this
    form, submitting the change page would silently re-apply whatever
    Group list was showing when the page loaded, overwriting the
    Reader/Contributor/Author/Editor/Admin Group that `role` (via
    users.signals.sync_role_group) had just been synced to by save_model().
    Dropping it from the form entirely - rather than leaving it editable
    alongside `role` - is what makes `role` the single, authoritative
    selector the admin UI actually uses for application-role management,
    instead of two controls that can disagree with each other.
    """
    rebuilt = []
    for name, options in fieldsets:
        options = dict(options)
        if "groups" in options.get("fields", ()):
            options["fields"] = tuple(f for f in options["fields"] if f != "groups")
        rebuilt.append((name, options))
    return tuple(rebuilt)


@admin.register(CustomUser)
class CustomUserAdmin(UserAdmin):
    list_display = (
        "username",
        "email",
        "role",
        "is_active",
        "is_staff",
        "date_joined",
        "has_2fa_enabled",
        "requires_2fa",
    )
    list_filter = UserAdmin.list_filter + ("role",)
    fieldsets = _drop_groups_field(UserAdmin.fieldsets) + (
        ("Application role", {"fields": ("role",)}),
    )

    def get_form(self, request, obj=None, **kwargs):
        """
        Restricts the "Application role" dropdown to Reader/Contributor/
        Author/Editor for anyone who isn't a Django superuser, so the
        routine role-management UI can never be used to grant (or,
        indirectly, to self-grant) the Admin role - see NON_ADMIN_ROLE_CHOICES.
        Superusers keep the full choice list, which is the deliberate,
        existing path for creating/promoting Admins in this project.
        """
        form = super().get_form(request, obj, **kwargs)
        role_field = form.base_fields.get("role")
        if role_field is not None and not request.user.is_superuser:
            role_field.choices = NON_ADMIN_ROLE_CHOICES
        return form

    @admin.display(boolean=True, description="2FA enabled")
    def has_2fa_enabled(self, obj):
        return user_has_2fa_enabled(obj)

    @admin.display(boolean=True, description="2FA required")
    def requires_2fa(self, obj):
        return user_requires_2fa(obj)

    # --- administrative MFA reset (W1-B; TM-30's MFA-reset part) ---------------
    #
    # The old "Reset 2FA enrollment for selected users" bulk action needed only
    # the user change permission and checked no target. It is gone. A reset is
    # now one account at a time, through reset_mfa_view, and only by a
    # superuser whose own session is OTP-verified, who gives a reason and
    # re-confirms with their password and a current code. A superuser cannot
    # reset their own MFA here (see the break-glass procedure). The reset
    # removes the target's authenticators and recovery codes, revokes their
    # enrollment authorisations and ends all their sessions (sockets close
    # after commit). It grants nothing: the account must re-enroll through
    # the normal authorised enrollment (users.views.two_factor_setup).

    def get_urls(self):
        return [
            path(
                "<int:user_id>/reset-mfa/",
                self.admin_site.admin_view(self.reset_mfa_view),
                name="users_customuser_reset_mfa",
            ),
        ] + super().get_urls()

    def get_fieldsets(self, request, obj=None):
        fieldsets = super().get_fieldsets(request, obj)
        if obj is not None and request.user.is_superuser:
            fieldsets = tuple(fieldsets) + (("Two-factor authentication", {"fields": ("mfa_controls",)}),)
        return fieldsets

    def get_readonly_fields(self, request, obj=None):
        readonly = tuple(super().get_readonly_fields(request, obj))
        if obj is not None and request.user.is_superuser:
            readonly += ("mfa_controls",)
        return readonly

    @admin.display(description="MFA")
    def mfa_controls(self, obj):
        state = "enabled" if user_has_2fa_enabled(obj) else "not enabled"
        return format_html(
            '{} &mdash; <a href="{}">Reset MFA&hellip;</a>',
            state, reverse("admin:users_customuser_reset_mfa", args=[obj.pk]),
        )

    def _refuse_reset(self, request, target, reason_code):
        audit.record("admin_mfa_reset", audit.DENIED, actor=request.user, target=target,
                     ip=get_client_ip(request), reason_code=reason_code)
        raise PermissionDenied

    @method_decorator(never_cache)
    def reset_mfa_view(self, request, user_id):
        target = get_object_or_404(CustomUser, pk=user_id)
        actor = request.user
        if not (actor.is_active and actor.is_superuser):
            self._refuse_reset(request, target, "not_superuser")
        if not getattr(actor, "is_verified", lambda: False)():
            self._refuse_reset(request, target, "actor_not_verified")
        if target.pk == actor.pk:
            self._refuse_reset(request, target, "self_reset")

        error = None
        if request.method == "POST":
            reason = audit.clean_text(request.POST.get("reason"))
            if len(reason) < MFA_RESET_MIN_REASON:
                error = f"Give a reason of at least {MFA_RESET_MIN_REASON} characters."
            else:
                ok, error = check_step_up(actor, request.POST.get("password"), request.POST.get("code"))
                if not ok:
                    audit.record("admin_mfa_reset", audit.DENIED, actor=actor, target=target,
                                 ip=get_client_ip(request), reason=reason, reason_code="step_up_failed")
                else:
                    with transaction.atomic():
                        removed = reset_2fa_for_user(target)
                        revoked = grants.revoke_all(target)
                        ended = end_sessions(target)
                        audit.record("admin_mfa_reset", audit.SUCCESS, actor=actor, target=target,
                                     ip=get_client_ip(request), reason=reason, devices_removed=removed,
                                     grants_revoked=revoked, sessions_ended=ended)
                    self.message_user(
                        request,
                        f"MFA reset for {target.username}: {ended} session(s) ended. The account must "
                        "re-enroll with a new enrollment authorisation.",
                        messages.SUCCESS,
                    )
                    return redirect("admin:users_customuser_change", target.pk)

        context = {
            **self.admin_site.each_context(request),
            "title": f"Reset MFA for {target.username}",
            "target": target,
            "target_has_mfa": user_has_2fa_enabled(target),
            "error": error,
            "opts": self.model._meta,
            "min_reason": MFA_RESET_MIN_REASON,
        }
        return mark_recovery_response(
            TemplateResponse(request, "admin/users/customuser/reset_mfa.html", context)
        )


@admin.register(LoginAttempt)
class LoginAttemptAdmin(admin.ModelAdmin):
    list_display = ("username", "successful", "reason", "ip_address", "timestamp")
    list_filter = ("successful", "reason")
    search_fields = ("username", "ip_address")
    ordering = ("-timestamp",)
    readonly_fields = [f.name for f in LoginAttempt._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


# --- django-otp device admins (W1-B) -----------------------------------------------
#
# django-otp registers editable admins for TOTPDevice and StaticDevice. With
# only the generic model permissions, a staff account could add an
# authenticator with a key it chose to any other account, change one, or
# delete one (an unaudited MFA reset). They are replaced by read-only views
# that only superusers can open; device changes go through enrollment or the
# audited reset above.

class ReadOnlySuperuserDeviceAdmin:
    def has_module_permission(self, request):
        return request.user.is_active and request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_active and request.user.is_superuser

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


for _model, _base in (
    (TOTPDevice, otp_totp_admin.TOTPDeviceAdmin),
    (StaticDevice, otp_static_admin.StaticDeviceAdmin),
):
    if admin.site.is_registered(_model):
        admin.site.unregister(_model)
    admin.site.register(_model, type(f"ReadOnly{_base.__name__}", (ReadOnlySuperuserDeviceAdmin, _base), {}))


@admin.register(AccountSecurityEvent)
class AccountSecurityEventAdmin(admin.ModelAdmin):
    list_display = ("occurred_at", "action", "outcome", "actor_label", "target_label", "ip_address")
    list_filter = ("action", "outcome")
    search_fields = ("actor_label", "target_label", "action")
    ordering = ("-occurred_at",)
    readonly_fields = [f.name for f in AccountSecurityEvent._meta.fields]

    def has_module_permission(self, request):
        return request.user.is_active and request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_active and request.user.is_superuser

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
