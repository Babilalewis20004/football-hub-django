"""Test-only MFA key files (used by conftest.py and by `manage.py test`).

Authenticator secrets cannot be stored without key files (users.E012), so
every test run gets its own random ones in a temporary directory, unless the
environment already names some.
"""
import atexit
import base64
import os
import shutil
import tempfile

from django.test.runner import DiscoverRunner


def provision_keyrings():
    from django.conf import settings

    if settings.MFA_SEED_KEYS_FILE and settings.MFA_CODE_PEPPERS_FILE:
        return
    directory = tempfile.mkdtemp(prefix="fh-test-keys-")
    atexit.register(shutil.rmtree, directory, True)
    for name, key_id in (("MFA_SEED_KEYS_FILE", "t1"), ("MFA_CODE_PEPPERS_FILE", "t")):
        path = os.path.join(directory, name.lower())
        with open(path, "w", encoding="ascii") as fh:
            fh.write(f"{key_id}:{base64.b64encode(os.urandom(32)).decode('ascii')}\n")
        setattr(settings, name, path)


class KeyringRunner(DiscoverRunner):
    def setup_test_environment(self, **kwargs):
        provision_keyrings()
        super().setup_test_environment(**kwargs)
