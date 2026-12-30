"""List accounts whose names could be mixed up (Stage 12-E, E1; FR-01).

    manage.py username_conflicts            account ids only
    manage.py username_conflicts --names    with the names, for the operator's
                                            own screen

Reads only: nothing is renamed, merged or deleted. Three groups:

* names that differ only in letter case. The accounts work, separately, each
  with its own failure counter; no new one can be created (users migration
  0009). Rename one of them in the admin if people confuse them.
* names that are equal once letters are folded in the wider Unicode sense
  ("straße" and "strasse"). Allowed; listed because they look alike.
* names that are not in the form the login pages use (extra spaces, full-width
  letters), written around the forms by an import. Nobody can sign in to such
  an account until a superuser renames it.

Exits 0 whatever it finds: this is a report, not a check.
"""
from collections import defaultdict

from django.core.management.base import BaseCommand
from django.db.models.functions import Upper

from users.models import CustomUser
from users.usernames import canonical_username


class Command(BaseCommand):
    help = "Report account names that differ only in case, look alike, or cannot be signed in to. Read-only."

    def add_arguments(self, parser):
        parser.add_argument("--names", action="store_true", help="print the names, not only the account ids")

    def handle(self, *args, names=False, **options):
        by_case, by_fold, not_canonical = defaultdict(list), defaultdict(list), []
        rows = CustomUser.objects.annotate(upper=Upper("username")).order_by("pk")
        for pk, username, upper in rows.values_list("pk", "username", "upper").iterator():
            label = f"{pk} ({username!r})" if names else str(pk)
            by_case[upper].append(label)
            by_fold[canonical_username(username).casefold()].append((upper, label))
            if canonical_username(username) != username:
                not_canonical.append(label)

        same_letters = [labels for labels in by_case.values() if len(labels) > 1]
        look_alike = [
            [label for _, label in found] for found in by_fold.values()
            if len({upper for upper, _ in found}) > 1
        ]
        for title, groups in (
            ("differ only in letter case", same_letters),
            ("look alike", look_alike),
            ("cannot be signed in to as stored", [[label] for label in not_canonical]),
        ):
            self.stdout.write(f"{title}: {len(groups)}")
            for labels in groups:
                self.stdout.write("  accounts " + ", ".join(labels))
        self.stdout.write("Nothing was changed.")
