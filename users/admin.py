# Register your models here.
from django import forms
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

from core.admin_mixins import SuperuserReadOnlyAdmin
from core.security_events import DENIED, SUCCESS, emit

from . import audit, fresh_mfa, grants, superusers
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


# Fields that change what an account may do. Only superusers edit them, and
# only with a fresh MFA proof (users.fresh_mfa); every change is audited.
PRIVILEGE_FIELDS = ("is_active", "is_staff", "is_superuser", "role", "user_permissions")
SUPERUSER_ONLY_FIELDS = ("is_staff", "is_superuser", "user_permissions")


def is_privileged_account(user):
    """Accounts only a superuser may change, deactivate or delete."""
    return bool(user.is_superuser or user.is_staff or user.role == "admin")


class _PrivilegeGuardMixin:
    """Mixed into the admin's user forms by CustomUserAdmin.get_form, which
    sets `_request`. Refuses privilege changes without a fresh MFA proof and
    any change that would leave no active superuser."""

    _request = None

    def privilege_changes(self):
        return [name for name in PRIVILEGE_FIELDS if name in self.changed_data]

    def clean_username(self):
        """Django checks for a name that differs only in letter case when an
        account is created, not when one is renamed. The database refuses
        both (users migration 0009); this says so on the form."""
        inherited = getattr(super(), "clean_username", None)
        username = inherited() if inherited else self.cleaned_data.get("username")
        if (username and self.instance.pk and "username" in self.changed_data
                and CustomUser.objects.filter(username__iexact=username).exclude(pk=self.instance.pk).exists()):
            raise forms.ValidationError(self.instance.unique_error_message(CustomUser, ["username"]))
        return username

    def clean(self):
        cleaned = super().clean()
        request = self._request
        if (request is not None and not request.user.is_superuser
                and "role" in self.changed_data and cleaned.get("role") == "admin"):
            # Server-side backstop for the restricted choice list above:
            # only a superuser assigns the Admin role.
            emit("admin.role_escalation_refused", DENIED, request=request, target=self.instance)
            raise forms.ValidationError("Only a superuser can assign the Admin role.")
        changes = self.privilege_changes()
        if changes and request is not None and not fresh_mfa.is_fresh(request):
            emit("admin.fresh_mfa_required", DENIED, request=request, target=self.instance,
                 action="privilege_change")
            raise forms.ValidationError(format_html(
                'Changing roles, staff status, superuser status, permissions or the active flag '
                'needs a fresh authenticator check. <a href="{}">Confirm it\'s you</a>, then submit again.',
                fresh_mfa.reauth_url(request.get_full_path()),
            ))
        instance = self.instance
        if instance.pk and instance.is_superuser and instance.is_active:
            loses = (
                ("is_superuser" in cleaned and not cleaned["is_superuser"])
                or ("is_active" in cleaned and not cleaned["is_active"])
            )
            if loses:
                # Checked under a lock held until the admin's transaction
                # ends, so two superusers demoted at once cannot both pass
                # (IR-05). The database trigger enforces the same rule.
                try:
                    superusers.ensure_another_remains(instance)
                except superusers.LastSuperuser as exc:
                    emit("admin.last_superuser_refused", DENIED, request=request, target=instance)
                    raise forms.ValidationError(str(exc)) from None
        return cleaned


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
        # Subclass first: ModelFormMetaclass rebuilds base_fields for the new
        # class from the model, so a restriction applied to the parent's
        # fields would be lost (consolidated Phase 3 F-12).
        form = type(form.__name__, (_PrivilegeGuardMixin, form), {"_request": request})
        role_field = form.base_fields.get("role")
        if role_field is not None and not request.user.is_superuser:
            role_field.choices = NON_ADMIN_ROLE_CHOICES
        return form

    # --- object-level authority (consolidated brief A) ------------------------

    def get_readonly_fields(self, request, obj=None):
        readonly = tuple(super().get_readonly_fields(request, obj))
        if obj is not None and request.user.is_superuser:
            readonly += ("mfa_controls",)
        if not request.user.is_superuser:
            # The stock Permissions fieldset would let any account holding
            # users.change_customuser make itself (or anyone) staff or
            # superuser, or grant itself arbitrary permissions.
            readonly += SUPERUSER_ONLY_FIELDS
        return readonly

    def has_change_permission(self, request, obj=None):
        if not super().has_change_permission(request, obj):
            return False
        if obj is None or request.user.is_superuser:
            return True
        # A non-superuser may edit ordinary accounts and their own (with the
        # privilege fields read-only), never another privileged account -
        # which would include setting its password.
        return obj.pk == request.user.pk or not is_privileged_account(obj)

    def has_delete_permission(self, request, obj=None):
        if not super().has_delete_permission(request, obj):
            return False
        if obj is None:
            return True
        if obj.pk == request.user.pk:
            return False
        if is_privileged_account(obj) and not request.user.is_superuser:
            return False
        if obj.is_superuser and obj.is_active and not superusers.others_exist(obj):
            return False
        return True

    def get_actions(self, request):
        # Django's bulk delete checks only the model permission, not each
        # selected account; deletion is one account at a time.
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)
        return actions

    def _require_fresh(self, request, action):
        if fresh_mfa.is_fresh(request):
            return None
        emit("admin.fresh_mfa_required", DENIED, request=request, action=action)
        self.message_user(request, "Confirm it's you before this action.", messages.WARNING)
        return redirect(fresh_mfa.reauth_url(request.get_full_path()))

    def add_view(self, request, form_url="", extra_context=None):
        return self._require_fresh(request, "user_add") or super().add_view(request, form_url, extra_context)

    def delete_view(self, request, object_id, extra_context=None):
        return self._require_fresh(request, "user_delete") or super().delete_view(request, object_id, extra_context)

    def user_change_password(self, request, id, form_url=""):
        return self._require_fresh(request, "password_change") or super().user_change_password(request, id, form_url)

    def save_model(self, request, obj, form, change):
        changes = form.privilege_changes() if hasattr(form, "privilege_changes") else []
        super().save_model(request, obj, form, change)
        if changes:
            audit.record("admin_privilege_change", audit.SUCCESS, actor=request.user, target=obj,
                         ip=get_client_ip(request), fields_changed=",".join(changes))
        emit("admin.user_change", SUCCESS, request=request, target=obj,
             created=not change, privilege_fields=",".join(changes))

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        if "user_permissions" in getattr(form, "changed_data", ()):
            # The m2m is written after save_model; the socket re-check from
            # users.signals covers it, this records who did it.
            emit("admin.user_change", SUCCESS, request=request, target=form.instance,
                 privilege_fields="user_permissions")

    def delete_model(self, request, obj):
        # Inside delete_view's transaction; see _PrivilegeGuardMixin.clean.
        try:
            superusers.ensure_another_remains(obj)
        except superusers.LastSuperuser:
            emit("admin.last_superuser_refused", DENIED, request=request, target=obj)
            raise PermissionDenied from None
        audit.record("admin_user_delete", audit.SUCCESS, actor=request.user, target=obj, ip=get_client_ip(request))
        emit("admin.user_delete", SUCCESS, request=request, target=obj)
        super().delete_model(request, obj)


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
class LoginAttemptAdmin(SuperuserReadOnlyAdmin, admin.ModelAdmin):
    """Evidence: names and addresses of everybody who tried to sign in. The
    database refuses changes by the site (core migration 0004); old rows go
    through `manage.py prune_audit_records`."""

    allow_delete = False
    list_display = ("username", "successful", "reason", "ip_address", "timestamp")
    list_filter = ("successful", "reason")
    search_fields = ("username", "ip_address")
    ordering = ("-timestamp",)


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


# --- Groups (consolidated brief A) ---------------------------------------------------
#
# Group membership is how roles carry permissions (blog.roles). The stock
# GroupAdmin lets anyone with auth.change_group add any permission to any
# group - including the groups every editor or author belongs to. Groups are
# superuser-only here; the five role groups are read-only (their permissions
# come from blog.roles through `manage.py setup_roles`), and changes to other
# groups need a fresh MFA proof and are audited.

from django.contrib.auth.admin import GroupAdmin as _StockGroupAdmin  # noqa: E402
from django.contrib.auth.models import Group  # noqa: E402

from blog.roles import ROLE_GROUP_NAMES  # noqa: E402


class SecuredGroupAdmin(_StockGroupAdmin):
    def _superuser(self, request):
        return request.user.is_active and request.user.is_superuser

    def has_module_permission(self, request):
        return self._superuser(request)

    def has_view_permission(self, request, obj=None):
        return self._superuser(request)

    def has_add_permission(self, request):
        return self._superuser(request)

    def has_change_permission(self, request, obj=None):
        return self._superuser(request) and (obj is None or obj.name not in ROLE_GROUP_NAMES)

    def has_delete_permission(self, request, obj=None):
        return self._superuser(request) and (obj is None or obj.name not in ROLE_GROUP_NAMES)

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)  # would bypass the role-group rule
        return actions

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        if request.method == "POST" and not fresh_mfa.is_fresh(request):
            emit("admin.fresh_mfa_required", DENIED, request=request, action="group_change")
            self.message_user(request, "Confirm it's you before changing groups.", messages.WARNING)
            return redirect(fresh_mfa.reauth_url(request.get_full_path()))
        return super().changeform_view(request, object_id, form_url, extra_context)

    def delete_view(self, request, object_id, extra_context=None):
        if not fresh_mfa.is_fresh(request):
            return redirect(fresh_mfa.reauth_url(request.get_full_path()))
        return super().delete_view(request, object_id, extra_context)

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        emit("admin.group_change", SUCCESS, request=request, group_id=obj.pk, created=not change)


if admin.site.is_registered(Group):
    admin.site.unregister(Group)
admin.site.register(Group, SecuredGroupAdmin)
