"""What every test run needs (used by conftest.py and by `manage.py test`).

* MFA key files. Authenticator secrets cannot be stored without them
  (users.E012), so every run gets its own random ones in a temporary
  directory, unless the environment already names some.
* The local profile. The test client speaks plain HTTP, and outside DEBUG
  the defaults are those of an HTTPS deployment (config/settings.py,
  PRODUCTION). Tests about the hardened profile set it themselves.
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


def use_local_profile():
    from django.conf import settings

    settings.PRODUCTION = False
    settings.SECURE_SSL_REDIRECT = False
    settings.SESSION_COOKIE_SECURE = False
    settings.CSRF_COOKIE_SECURE = False
    settings.SECURE_HSTS_SECONDS = 0


class KeyringRunner(DiscoverRunner):
    def setup_test_environment(self, **kwargs):
        provision_keyrings()
        use_local_profile()
        super().setup_test_environment(**kwargs)
