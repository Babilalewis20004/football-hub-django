"""
Account-recovery maintenance and operator-assisted recovery (W1-B, W1-B-R1).

  manage.py account_recovery prune [--grant-days N]
  manage.py account_recovery approve-address --user U --email E --reason R
  manage.py account_recovery send-reset --user U --reason R --confirm U

prune
    Deletes recovery rate-limit counters whose windows have ended (users.
    recovery_limits.prune: untouched for at least a day) and one-time grants
    that ended more than N days ago (default 7; users.grants.prune). The
    audit trail (AccountSecurityEvent) is never touched. Idempotent; safe to
    run on a schedule alongside `login_throttle prune`.

approve-address
    The operator has verified the account holder by an independent channel
    and approves a recovery address the holder could not prove from their own
    session (no address yet and no second factor, or the current address is
    lost). Sends a one-time verification link to the NEW address; nothing
    changes until the holder, signed in, confirms it. Audited.

send-reset
    For an ordinary account whose holder cannot sign in and has no usable
    recovery address (the unverified-registration-address fallback is off by
    default): after verifying the holder independently, the operator sends
    one standard reset link to the registration address (or to the usable
    recovery address, if there is one). Refused for privileged accounts:
    they recover with `changepassword` after identity verification, and
    their MFA requirement is unchanged. Audited.
"""
import getpass

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.core.validators import validate_email
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

from users import audit, grants, recovery_limits
from users.models import AccountSecurityGrant
from users.password_reset import recovery_token_generator
from users.recovery_address import (
    email_origin,
    send_account_email,
    usable_recovery_address,
    verification_link,
)
from users.twofactor import is_privileged

MIN_REASON = 10


def operator_label():
    try:
        name = getpass.getuser()
    except Exception:
        name = "unknown"
    return f"operator:{name}"[:64]


class Command(BaseCommand):
    help = "Prune account-recovery state; operator-assisted recovery-address approval and password reset."

    def add_arguments(self, parser):
        sub = parser.add_subparsers(dest="action", required=True)
        prune = sub.add_parser("prune")
        prune.add_argument("--grant-days", type=int, default=7)
        approve = sub.add_parser("approve-address")
        approve.add_argument("--user", required=True)
        approve.add_argument("--email", required=True)
        approve.add_argument("--reason", required=True)
        reset = sub.add_parser("send-reset")
        reset.add_argument("--user", required=True)
        reset.add_argument("--reason", required=True)
        reset.add_argument("--confirm", required=True, help="Repeat the username to confirm.")

    def handle(self, *args, action, **options):
        if action == "prune":
            counters = recovery_limits.prune()
            old_grants = grants.prune(options["grant_days"])
            self.stdout.write(f"Pruned {counters} recovery counter(s) and {old_grants} grant(s).")
            return
        if email_origin() is None:
            raise CommandError("ACCOUNT_EMAIL_ORIGIN is not configured, so no account email can be sent.")
        user = self._user(options["user"])
        reason = audit.clean_text(options["reason"])
        if len(reason) < MIN_REASON:
            raise CommandError(f"Give a reason of at least {MIN_REASON} characters.")
        if action == "approve-address":
            return self._approve_address(user, options["email"].strip(), reason)
        return self._send_reset(user, reason, options["confirm"])

    def _user(self, username):
        try:
            user = get_user_model().objects.get(username=username)
        except get_user_model().DoesNotExist:
            raise CommandError("No such account.")
        if not user.is_active:
            raise CommandError("The account is inactive.")
        return user

    def _approve_address(self, user, email, reason):
        try:
            validate_email(email)
        except ValidationError:
            raise CommandError("Not a valid email address.")
        operator = operator_label()
        minutes = getattr(settings, "RECOVERY_ADDRESS_VERIFY_MINUTES", 30)
        _, token = grants.issue(
            user, grants.VERIFY_EMAIL, AccountSecurityGrant.CHANNEL_OPERATOR, minutes=minutes,
            target_email=email, operator=operator, reason=reason, supersedes=grants.ADDRESS_CHANGE,
        )
        sent = send_account_email(
            email, "users/recovery_address_verify_subject.txt", "users/recovery_address_verify_email.html",
            {"user": user, "link": verification_link(token), "minutes": minutes},
            purpose="recovery address verification (operator)",
        )
        audit.record("recovery_address_change_requested", audit.SUCCESS if sent else audit.FAILED,
                     actor_label=operator, target=user, reason=reason, channel="operator")
        if not sent:
            raise CommandError("The verification email could not be sent; see the security log.")
        self.stdout.write(
            f"Verification link sent to the new address for '{user.username}' (valid {minutes} minutes). "
            "The account holder must open it while signed in and confirm."
        )

    def _send_reset(self, user, reason, confirm):
        operator = operator_label()
        if confirm != user.username:
            raise CommandError("--confirm must repeat the username exactly.")
        if is_privileged(user):
            audit.record("password_reset_operator", audit.DENIED, actor_label=operator, target=user,
                         reason=reason, reason_code="privileged")
            raise CommandError(
                "Refused for a privileged account. Verify the holder, then use `manage.py changepassword`; "
                "the account's MFA requirement still applies."
            )
        if not user.has_usable_password():
            raise CommandError("The account has no usable password.")
        address = usable_recovery_address(user)
        to_address = address.email if address is not None else (user.email or "").strip()
        if not to_address:
            raise CommandError("The account has no email address to send a reset link to.")
        sent = send_account_email(
            to_address, "users/password_reset_subject.txt", "users/password_reset_email.html",
            {"email": to_address, "user": user, "uid": urlsafe_base64_encode(force_bytes(user.pk)),
             "token": recovery_token_generator.make_token(user)},
            purpose="password reset (operator)",
        )
        audit.record("password_reset_operator", audit.SUCCESS if sent else audit.FAILED, actor_label=operator,
                     target=user, reason=reason,
                     channel="recovery_address" if address is not None else "registration")
        if not sent:
            raise CommandError("The reset email could not be sent; see the security log.")
        self.stdout.write(
            f"Reset link sent for '{user.username}' to its "
            f"{'recovery' if address is not None else 'registration'} address (valid 30 minutes)."
        )
