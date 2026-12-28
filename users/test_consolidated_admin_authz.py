"""Consolidated remediation, workstream A (W1-C): role, permission and
object authorization in the admin, fresh MFA for privileged actions, role
seeding and reconciliation, and revocation on permission changes."""
import time
from io import StringIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType
from django.core.management import CommandError, call_command
from django.test import Client, TestCase
from django.urls import reverse
from django_otp.plugins.otp_totp.models import TOTPDevice

from . import fresh_mfa
from .models import AccountSecurityEvent
from .test_role_management import _admin_change_form_data
from .test_two_factor import _code_for, _mark_session_verified

User = get_user_model()
PASSWORD = "Str0ng-Test-Passphrase!"


def verified(user, fresh=True):
    device = TOTPDevice.objects.create(user=user, name="app", confirmed=True)
    client = Client()
    client.force_login(user)
    _mark_session_verified(client, device)
    if not fresh:
        session = client.session
        session[fresh_mfa.SESSION_KEY] = int(time.time()) - 3600
        session.save()
    return client, device


class AdminPrivilegeFieldTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        call_command("setup_roles", stdout=StringIO())

    def setUp(self):
        self.root = User.objects.create_superuser("root", "root@example.test", PASSWORD, role="admin")
        self.staff = User.objects.create_user("helpdesk", password=PASSWORD, role="reader", is_staff=True)
        self.staff.user_permissions.add(*Permission.objects.filter(
            content_type__app_label="users", codename__in=["change_customuser", "view_customuser"]))
        self.reader = User.objects.create_user("plain", password=PASSWORD, role="reader")

    def _post_change(self, client, target, **overrides):
        url = reverse("admin:users_customuser_change", args=[target.pk])
        form = client.get(url).context["adminform"].form
        return client.post(url, _admin_change_form_data(form, **overrides))

    def test_staff_cannot_make_itself_superuser(self):
        client, _ = verified(self.staff)
        self._post_change(client, self.staff, is_superuser="on", is_staff="on",
                          user_permissions=[p.pk for p in Permission.objects.all()[:5]])
        self.staff.refresh_from_db()
        self.assertFalse(self.staff.is_superuser)
        self.assertEqual(self.staff.user_permissions.count(), 2)

    def test_staff_cannot_change_a_superuser(self):
        client, _ = verified(self.staff)
        url = reverse("admin:users_customuser_change", args=[self.root.pk])
        response = client.post(url, {"username": self.root.username, "email": "taken@example.test"})
        self.assertEqual(response.status_code, 403)
        self.root.refresh_from_db()
        self.assertEqual(self.root.email, "root@example.test")

    def test_staff_cannot_set_a_superusers_password(self):
        client, _ = verified(self.staff)
        url = reverse("admin:auth_user_password_change", args=[self.root.pk])
        response = client.post(url, {"password1": "N3w-Passphrase-123!", "password2": "N3w-Passphrase-123!"})
        self.assertIn(response.status_code, (403, 302))
        self.root.refresh_from_db()
        self.assertTrue(self.root.check_password(PASSWORD))

    def test_role_change_needs_fresh_mfa(self):
        client, _ = verified(self.root, fresh=False)
        response = self._post_change(client, self.reader, role="editor")
        self.assertEqual(response.status_code, 200)  # form error
        self.reader.refresh_from_db()
        self.assertEqual(self.reader.role, "reader")

    def test_role_change_with_fresh_mfa_is_audited(self):
        client, _ = verified(self.root)
        self._post_change(client, self.reader, role="editor")
        self.reader.refresh_from_db()
        self.assertEqual(self.reader.role, "editor")
        event = AccountSecurityEvent.objects.get(action="admin_privilege_change")
        self.assertEqual(event.target_id, self.reader.pk)
        self.assertIn("role", event.detail.get("fields_changed", ""))

    def test_password_change_view_needs_fresh_mfa(self):
        client, _ = verified(self.root, fresh=False)
        url = reverse("admin:auth_user_password_change", args=[self.reader.pk])
        response = client.get(url)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.startswith(reverse("two_factor_reauth")))

    def test_no_bulk_delete_of_users(self):
        client, _ = verified(self.root)
        response = client.get(reverse("admin:users_customuser_changelist"))
        self.assertEqual(response.status_code, 200)
        # With delete_selected removed no action is left, and Django then
        # renders no action form at all; either way bulk delete is not offered.
        action_form = response.context["action_form"]
        choices = dict(action_form.fields["action"].choices) if action_form is not None else {}
        self.assertNotIn("delete_selected", choices)
        self.assertNotIn('value="delete_selected"', response.content.decode())

    def test_last_superuser_cannot_be_demoted(self):
        client, _ = verified(self.root)
        response = self._post_change(client, self.root, is_superuser="")
        self.assertEqual(response.status_code, 200)
        self.root.refresh_from_db()
        self.assertTrue(self.root.is_superuser)

    def test_superuser_cannot_delete_itself(self):
        client, _ = verified(self.root)
        response = client.post(reverse("admin:users_customuser_delete", args=[self.root.pk]), {"post": "yes"})
        self.assertEqual(response.status_code, 403)
        self.assertTrue(User.objects.filter(pk=self.root.pk).exists())


class GroupAdminTests(TestCase):

    def setUp(self):
        call_command("setup_roles", stdout=StringIO())
        self.root = User.objects.create_superuser("root", "root@example.test", PASSWORD, role="admin")
        self.staff = User.objects.create_user("groupie", password=PASSWORD, role="reader", is_staff=True)
        self.staff.user_permissions.add(*Permission.objects.filter(
            content_type__app_label="auth", codename__in=["change_group", "view_group", "add_group"]))

    def test_non_superuser_cannot_open_groups(self):
        client, _ = verified(self.staff)
        self.assertEqual(client.get(reverse("admin:auth_group_changelist")).status_code, 403)

    def test_role_groups_are_read_only_even_for_superusers(self):
        client, _ = verified(self.root)
        editor = Group.objects.get(name="Editor")
        everything = list(Permission.objects.values_list("pk", flat=True))
        response = client.post(reverse("admin:auth_group_change", args=[editor.pk]),
                               {"name": "Editor", "permissions": everything})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(editor.permissions.count(), 7)

    def test_other_group_changes_need_fresh_mfa(self):
        client, _ = verified(self.root, fresh=False)
        response = client.post(reverse("admin:auth_group_add"), {"name": "Moderators"})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Group.objects.filter(name="Moderators").exists())


class RoleReconciliationTests(TestCase):

    def test_manifest_is_exact_by_app_label(self):
        # A same-named codename in another app must not leak into a role.
        ct = ContentType.objects.get_for_model(Group)
        impostor = Permission.objects.create(codename="add_post", name="impostor", content_type=ct)
        call_command("setup_roles", stdout=StringIO())
        self.assertFalse(Group.objects.get(name="Author").permissions.filter(pk=impostor.pk).exists())

    def test_drift_is_reported_and_repaired(self):
        call_command("setup_roles", stdout=StringIO())
        author = Group.objects.get(name="Author")
        author.permissions.add(Permission.objects.get(content_type__app_label="blog", codename="change_post"))

        with self.assertRaises(CommandError):
            call_command("setup_roles", "--check", stdout=StringIO())
        self.assertTrue(author.permissions.filter(codename="change_post").exists())  # check changes nothing

        out = StringIO()
        call_command("setup_roles", stdout=out)
        self.assertIn("blog.change_post", out.getvalue())
        self.assertFalse(author.permissions.filter(codename="change_post").exists())

    def test_check_passes_when_in_sync(self):
        call_command("setup_roles", stdout=StringIO())
        call_command("setup_roles", "--check", stdout=StringIO())


class ReauthViewTests(TestCase):

    def setUp(self):
        self.user = User.objects.create_user("reauth", password=PASSWORD, role="editor")
        self.client, self.device = verified(self.user, fresh=False)

    def test_wrong_password_does_not_refresh(self):
        self.client.post(reverse("two_factor_reauth"), {"password": "nope", "code": _code_for(self.device)})
        self.assertLess(self.client.session[fresh_mfa.SESSION_KEY], time.time() - 600)

    def test_success_refreshes_and_only_redirects_on_site(self):
        response = self.client.post(reverse("two_factor_reauth"), {
            "password": PASSWORD, "code": _code_for(self.device), "next": "https://evil.example/",
        })
        self.assertEqual(response.status_code, 302)
        self.assertFalse(response.url.startswith("https://evil.example"))
        self.assertGreater(self.client.session[fresh_mfa.SESSION_KEY], time.time() - 60)


class RevocationOnPermissionChangeTests(TestCase):

    def setUp(self):
        call_command("setup_roles", stdout=StringIO())
        self.user = User.objects.create_user("perm-change", password=PASSWORD, role="reader")

    def test_auth_state_covers_staff_and_superuser_flags(self):
        before = self.user.auth_state()
        self.user.is_staff = True
        self.assertNotEqual(before, self.user.auth_state())

    def test_group_and_direct_permission_changes_recheck_sockets(self):
        with mock.patch("users.signals.notify_user_changed") as notify:
            self.user.groups.add(Group.objects.get(name="Editor"))
            self.user.user_permissions.add(Permission.objects.get(codename="view_post"))
            Group.objects.get(name="Editor").user_set.remove(self.user)
        notified = [c.args[0] for c in notify.call_args_list]
        self.assertGreaterEqual(notified.count(self.user.pk), 3)

    def test_group_permission_change_rechecks_members(self):
        editor = Group.objects.get(name="Editor")
        self.user.groups.add(editor)
        with mock.patch("users.signals.notify_user_changed") as notify:
            editor.permissions.remove(Permission.objects.get(content_type__app_label="blog", codename="change_post"))
        self.assertIn(self.user.pk, [c.args[0] for c in notify.call_args_list])

    def test_staff_account_holds_a_single_session(self):
        from .signals import holds_single_session

        self.user.is_staff = True
        self.assertTrue(holds_single_session(self.user))
