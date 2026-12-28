from django.apps import AppConfig


class UsersConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'users'

    def ready(self):
        from . import checks, mfa_secrets, signals  # noqa: F401

        # Sealed TOTP seeds and hashed recovery codes (RG-D, brief K).
        mfa_secrets.install()
