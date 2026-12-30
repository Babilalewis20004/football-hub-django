"""At least one active superuser always remains (IR-05).

The rule is enforced by a PostgreSQL trigger on the user table
(users migration 0008), so it holds for the admin, account deletion,
management commands, queryset updates and plain SQL alike. The functions
here check the same rule first, under the same lock, so people get a
message instead of a database error.

Lock order: the account row, then LOCK_KEY - the order the trigger takes
them in. Under the lock, concurrent demotions run one after another and the
second one sees the first one's result.

Break-glass, for the schema owner only, inside one transaction:
    SET LOCAL fh.allow_no_superuser = 'on';
"""
from django.contrib.auth import get_user_model
from django.db import connection, transaction

# pg_advisory_xact_lock key ("FH" + 3). 0x46480001: blog.roles;
# 0x46480002: assistant.ledger.
LOCK_KEY = 0x46480003

MESSAGE = "This is the last active superuser; it cannot be demoted, deactivated or deleted."


class LastSuperuser(Exception):
    def __init__(self):
        super().__init__(MESSAGE)


def others_exist(user):
    """Unlocked read, for deciding what to show. Not a safe check."""
    return get_user_model().objects.filter(is_superuser=True, is_active=True).exclude(pk=user.pk).exists()


def ensure_another_remains(user):
    """Call inside the transaction that removes `user`'s superuser authority.
    Raises LastSuperuser if no other active superuser would be left. The lock
    is held until that transaction ends."""
    if not transaction.get_connection().in_atomic_block:
        raise transaction.TransactionManagementError("ensure_another_remains() needs a transaction")
    current = get_user_model().objects.select_for_update().filter(pk=user.pk).first()
    if current is None or not (current.is_superuser and current.is_active):
        return
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [LOCK_KEY])
    if not others_exist(user):
        raise LastSuperuser
