"""One spelling per account name (Stage 12-E, E1; FR-01).

Every place that turns a typed name into "which account is this about" goes
through canonical_username(): the public and admin login forms, the login
throttle, the audit trail and the operator commands. The result is exactly
the string Django compares with the username column, so the failure counter
an attempt is charged to is always the counter of the account whose password
it checks, and of no other.

* Surrounding whitespace is dropped and the name is NFKC-normalised, as
  Django's UsernameField and UserManager do ("ｍａｌｌｏｒｙ" is "mallory").
* Letter case is kept. Django authenticates with an exact, case-sensitive
  match, so "Alice" and "alice" can be two accounts. Counting them together
  let the holder of one clear the other's failures by signing in.
* A name longer than the column is returned as it was typed: no account can
  have it, and normalising long text is slow on some platforms.

New names that differ from an existing one only in case are refused by
Django's registration form and by a database trigger (users migration 0009).
Accounts that already differ only in case keep working, separately;
`manage.py username_conflicts` lists them.
"""
import unicodedata

from django.contrib.auth import get_user_model

NUL = "\x00"


def max_length():
    return get_user_model()._meta.get_field("username").max_length


def canonical_username(value):
    name = (value or "").strip()
    if len(name) > max_length():
        return name
    # Normalising can expose a space (U+3000 becomes U+0020): trim again.
    return unicodedata.normalize("NFKC", name).strip()


def possible_username(name):
    """Whether any account could have this canonical name. One that could not
    (empty, too long, a NUL) is never sent to the database: PostgreSQL
    refuses a NUL with an error, not with "no such row"."""
    return bool(name) and len(name) <= max_length() and NUL not in name


def printable_username(value):
    """A submitted name in a form the audit table can store: NUL replaced,
    bounded to the column."""
    return canonical_username(value).replace(NUL, "\ufffd")[:max_length()]
