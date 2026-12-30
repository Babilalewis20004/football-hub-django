import getpass
import logging

from django.core.management.base import BaseCommand, CommandError

from users import throttle
from users.models import CustomUser, LoginAttempt
from users.security import audit_name
from users.usernames import canonical_username, possible_username, printable_username

security_logger = logging.getLogger("security")

# LoginAttempt.reason values written by this command (audit trail only;
# throttling never reads LoginAttempt).
REASON_UNLOCK_ACCOUNT = "operator_unlock_account"
REASON_UNLOCK_SOURCE = "operator_unlock_source"


def _operator():
    try:
        return getpass.getuser()
    except Exception:  # no passwd entry, e.g. an arbitrary container uid
        return "unknown"


class Command(BaseCommand):
    help = (
        "Manage login throttling (users.throttle): unlock one account name or "
        "one client address before its lock expires, or prune stale counters. "
        "Unlocks are written to the security log and the LoginAttempt audit trail."
    )

    def add_arguments(self, parser):
        sub = parser.add_subparsers(dest="action", required=True)
        unlock = sub.add_parser("unlock", help="Clear one account's or one source's counter and lock.")
        target = unlock.add_mutually_exclusive_group(required=True)
        target.add_argument("--username", help="Account name to unlock, in the exact letter case it is spelled with.")
        target.add_argument("--ip", help="Client address to unlock (IPv6: its whole /64).")
        unlock.add_argument("--reason", required=True, help="Why, for the audit trail (e.g. a ticket id).")
        sub.add_parser(
            "prune",
            help="Delete counters whose window, lock and escalation memory have all lapsed. Safe to run hourly.",
        )

    def handle(self, *args, **options):
        if options["action"] == "prune":
            removed = throttle.prune()
            security_logger.info("Login throttle prune removed %d expired counter(s)", removed)
            self.stdout.write(f"Pruned {removed} login throttle counter(s).")
            return

        reason = (options.get("reason") or "").strip()
        if not reason:
            raise CommandError("--reason must not be empty.")
        operator = _operator()

        if options.get("username") is not None:
            username = canonical_username(options["username"])
            if not username:
                raise CommandError("--username must not be empty.")
            removed = throttle.clear_account_throttle(username)
            LoginAttempt.objects.create(
                username=printable_username(username), ip_address=None, successful=False,
                reason=REASON_UNLOCK_ACCOUNT,
            )
            security_logger.warning(
                "Operator %s cleared the login throttle for account '%s' (%d row(s)); reason: %s",
                audit_name(operator), audit_name(username), removed, audit_name(reason),
            )
            self.stdout.write(f"Account counter cleared ({removed} row(s)).")
            if not removed:
                # Letter case counts: "Alice" and "alice" have a counter each.
                known = possible_username(username) and CustomUser.objects.filter(username=username).exists()
                self.stdout.write("There was no counter under that name" + (
                    ": the account is not locked." if known else
                    ", and no account is spelled that way. Letter case counts; check the exact name."))
            return

        ip = options["ip"]
        network = throttle.source_network(ip)
        if network is None:
            raise CommandError("--ip is not a valid IP address.")
        removed = throttle.clear_source_throttle(ip)
        LoginAttempt.objects.create(
            username="", ip_address=network.split("/")[0], successful=False,
            reason=REASON_UNLOCK_SOURCE,
        )
        security_logger.warning(
            "Operator %s cleared the login throttle for source %s (%d row(s)); reason: %s",
            audit_name(operator), network, removed, audit_name(reason),
        )
        self.stdout.write(f"Source counter cleared ({removed} row(s)).")
