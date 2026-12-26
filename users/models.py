from django.db import models
from django.contrib.auth.models import AbstractUser


class CustomUser(AbstractUser):
    bio = models.TextField(
        blank=True,
        null=True
    )

    avatar = models.ImageField(
        upload_to='avatars/',
        default='avatars/default.jpg',
        blank=True
    )

    favorite_team = models.CharField(
        max_length=100,
        blank=True
    )

    ROLE_CHOICES = (
        ('admin', 'Admin'),
        ('editor', 'Editor'),
        ('author', 'Author'),
        ('contributor', 'Contributor'),
        ('reader', 'Reader'),
    )

    role = models.CharField(
        max_length=20,
        choices=ROLE_CHOICES,
        default='reader'
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Captured on both load-from-DB and in-memory construction, so the
        # role-group sync signal can tell "role actually changed" apart
        # from an unrelated save (e.g. login's last_login update) and
        # avoid clobbering group membership that wasn't touched.
        self._loaded_role = self.role
        # What the WebSocket revocation signal (users.signals) compares
        # against after a save. Read from __dict__ so a deferred field is
        # never fetched here.
        self._loaded_auth_state = self.auth_state()

    def auth_state(self):
        """The fields whose change must re-check every open socket of this
        user (users.session_policy): password, active flag, role."""
        return tuple(self.__dict__.get(name) for name in ("password", "is_active", "role"))

    def __str__(self):
        return self.username


class LoginAttempt(models.Model):
    """
    Audit trail of login attempts, also used to derive account lockout
    state. Stores the raw submitted username (not a FK) so attempts against
    usernames that don't map to a real account are recorded and counted the
    same way as attempts against real ones - this keeps the lockout
    response indistinguishable regardless of whether the account exists,
    which avoids turning "account locked" into a username-enumeration
    oracle.
    """

    username = models.CharField(max_length=150, db_index=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    successful = models.BooleanField(default=False)
    reason = models.CharField(max_length=32, blank=True)
    timestamp = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-timestamp"]

    def __str__(self):
        status = "success" if self.successful else "failed"
        return f"{self.username} - {status} @ {self.timestamp:%Y-%m-%d %H:%M}"


class LoginThrottle(models.Model):
    """
    Failed-login counter for one account name or one client source
    (users.throttle, TM-03). Separate from the LoginAttempt audit trail so it
    can be updated atomically: rows are read and written under a row lock.

    `key` is a SHA-256 of the scope and the normalised username or source
    network, so neither appears here in clear.
    """

    SCOPE_ACCOUNT = "account"
    SCOPE_SOURCE = "source"
    SCOPE_CHOICES = ((SCOPE_ACCOUNT, "Account"), (SCOPE_SOURCE, "Source"))

    scope = models.CharField(max_length=8, choices=SCOPE_CHOICES)
    key = models.CharField(max_length=64)
    failures = models.PositiveIntegerField(default=0)
    window_started_at = models.DateTimeField()
    locked_until = models.DateTimeField(null=True, blank=True)
    lockouts = models.PositiveIntegerField(default=0)
    last_locked_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True, db_index=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["scope", "key"], name="users_loginthrottle_scope_key"),
        ]

    def __str__(self):
        return f"{self.scope} {self.key[:12]}: {self.failures} failures"

