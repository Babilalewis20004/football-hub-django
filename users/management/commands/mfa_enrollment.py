"""
Operator-controlled MFA enrollment authorisation (W1-B, TM-26).

A privileged account (users.twofactor.is_privileged: admin/editor/author,
staff or superuser) with no working authenticator cannot activate one with
its password alone, and never through email. An operator with shell access
to the application container - the trust anchor of this local deployment -
issues a one-time enrollment code and hands it to the account holder over a
separate, trusted channel (in person, by phone). The code:

* is 256 random bits, shown once here and stored only as a SHA-256;
* works only for that account, only to enroll an authenticator, for at most
  15 minutes, once, in the one session it is entered into;
* stops working if the account's password, email, role, staff flags,
  recovery address or authenticators change before it is used.

Subcommands
-----------
  issue --user NAME --reason TEXT
      Authorise enrollment for an account that has no authenticator.
  break-glass --user NAME --reason TEXT --confirm NAME
      Loss of an authenticator with no usable recovery code (including the
      last administrator's): removes the account's authenticators and
      recovery codes, ends its sessions, revokes outstanding grants, and
      issues a new enrollment code. Grants nothing else: the holder still
      needs their password and must enroll a new authenticator.
  status --user NAME
      MFA state of one account (never any secret).
  report
      Read-only: accounts that must use MFA but have no authenticator.

Every action is recorded as an AccountSecurityEvent naming the operating-
system user who ran the command and the reason. Codes are printed to this
terminal only - never logged.
"""
import getpass

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from core.service import require_site_key
from users import audit, grants
from users.models import AccountSecurityGrant
from users.twofactor import (
    end_sessions,
    is_privileged,
    recovery_codes_remaining,
    reset_2fa_for_user,
    user_has_2fa_enabled,
    user_requires_2fa,
)

MIN_REASON = 10


def operator_label():
    try:
        name = getpass.getuser()
    except Exception:
        name = "unknown"
    return f"operator:{name}"[:64]


class Command(BaseCommand):
    help = "Issue one-time MFA enrollment codes, break-glass recovery, and MFA policy reports."

    def add_arguments(self, parser):
        sub = parser.add_subparsers(dest="action", required=True)
        for name in ("issue", "break-glass"):
            p = sub.add_parser(name)
            p.add_argument("--user", required=True)
            p.add_argument("--reason", required=True)
            if name == "break-glass":
                p.add_argument("--confirm", required=True, help="Repeat the username to confirm.")
        status = sub.add_parser("status")
        status.add_argument("--user", required=True)
        sub.add_parser("report")

    def _user(self, username):
        try:
            return get_user_model().objects.get(username=username)
        except get_user_model().DoesNotExist:
            raise CommandError("No such account.")

    def _reason(self, reason):
        reason = audit.clean_text(reason)
        if len(reason) < MIN_REASON:
            raise CommandError(f"Give a reason of at least {MIN_REASON} characters.")
        return reason

    def _print_code(self, user, token):
        minutes = grants.enrollment_minutes()
        self.stdout.write(
            f"One-time enrollment code for '{user.username}' (valid {minutes} minutes, single use):\n\n"
            f"    {token}\n\n"
            "Give it to the account holder over a separate trusted channel. They sign in with their\n"
            "password and enter it on the two-factor setup page. It is not stored and cannot be shown again."
        )

    def handle(self, *args, action, **options):
        if action == "report":
            return self._report()
        user = self._user(options["user"])
        if action == "status":
            return self._status(user)
        require_site_key()
        reason = self._reason(options["reason"])
        operator = operator_label()

        if action == "issue":
            if user_has_2fa_enabled(user):
                audit.record("mfa_enrollment_issued", audit.DENIED, actor_label=operator, target=user,
                             reason=reason, reason_code="already_enrolled")
                raise CommandError(
                    "The account already has an authenticator. Use the account's own replacement "
                    "flow, the admin MFA reset, or break-glass."
                )
            if not user.is_active:
                raise CommandError("The account is inactive.")
            _, token = grants.issue(
                user, grants.ENROLL_MFA, AccountSecurityGrant.CHANNEL_OPERATOR,
                minutes=grants.enrollment_minutes(), operator=operator, reason=reason,
            )
            audit.record("mfa_enrollment_issued", audit.SUCCESS, actor_label=operator, target=user,
                         reason=reason, channel="operator")
            return self._print_code(user, token)

        # break-glass
        if options["confirm"] != user.username:
            raise CommandError("--confirm must repeat the username exactly.")
        if not user.is_active:
            raise CommandError("The account is inactive.")
        with transaction.atomic():
            removed = reset_2fa_for_user(user)
            revoked = grants.revoke_all(user)
            ended = end_sessions(user)
            _, token = grants.issue(
                user, grants.ENROLL_MFA, AccountSecurityGrant.CHANNEL_OPERATOR,
                minutes=grants.enrollment_minutes(), operator=operator, reason=reason,
            )
            audit.record("mfa_break_glass", audit.SUCCESS, actor_label=operator, target=user, reason=reason,
                         devices_removed=removed, grants_revoked=revoked, sessions_ended=ended)
        self.stdout.write(f"Removed {removed} device(s), revoked {revoked} grant(s), ended {ended} session(s).")
        return self._print_code(user, token)

    def _status(self, user):
        self.stdout.write(
            f"{user.username}: mfa_required={user_requires_2fa(user)} privileged={is_privileged(user)} "
            f"mfa_enabled={user_has_2fa_enabled(user)} recovery_codes={recovery_codes_remaining(user)} "
            f"staff={user.is_staff} superuser={user.is_superuser} role={user.role} active={user.is_active}"
        )

    def _report(self):
        missing = [
            u for u in get_user_model().objects.filter(is_active=True).order_by("username")
            if user_requires_2fa(u) and not user_has_2fa_enabled(u)
        ]
        self.stdout.write(f"Active accounts that must use MFA but have no authenticator: {len(missing)}")
        for u in missing:
            self.stdout.write(f"  {u.username} (role={u.role}, staff={u.is_staff}, superuser={u.is_superuser})")
