from django.conf import settings
from django.contrib.auth.models import AbstractUser
from django.db import models
from django.db.models.functions import Lower, Upper
from django.utils import timezone

from core.media import UploadedImageField

# What the column holds until a picture is uploaded. There is no such file.
NO_AVATAR = 'avatars/default.jpg'


class CustomUser(AbstractUser):
    bio = models.TextField(
        blank=True,
        null=True
    )

    avatar = UploadedImageField(
        upload_to='avatars/',
        prefix='avatar',
        default=NO_AVATAR,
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

    class Meta(AbstractUser.Meta):
        # For the "same name in other letter case" checks: Django's `iexact`
        # and the trigger of migration 0009 both compare upper(username).
        # Not unique: accounts that already differ only in case stay.
        indexes = [models.Index(Upper("username"), name="users_username_upper")]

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
        user (users.session_policy): password, active flag, role, and the
        staff/superuser flags (consolidated brief A: a demoted staff account
        loses support-agent access to open sockets within the re-check)."""
        return tuple(self.__dict__.get(name) for name in
                     ("password", "is_active", "role", "is_staff", "is_superuser"))

    @property
    def avatar_url(self):
        """The uploaded picture's address, or "" when there is none and the
        page should show its placeholder."""
        return self.avatar.url if self.avatar and self.avatar.name != NO_AVATAR else ""

    def __str__(self):
        return self.username


class LoginAttempt(models.Model):
    """
    Audit trail of login attempts. Evidence only: lockouts are decided from
    LoginThrottle, so this table can be append-only for the application
    (core migration 0004). Stores the submitted username (not a FK), so
    attempts against names without an account are recorded like the others.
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

    `key` is a SHA-256 of the scope and the canonical username
    (users.usernames) or source network, so neither appears here in clear.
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



# --- W1-B: account recovery and MFA (TM-23, TM-26, TM-30 MFA reset) ----------

class RecoveryThrottle(models.Model):
    """
    Fixed-window request counter for recovery actions (users.recovery_limits):
    password-reset requests per address and per source, enrollment-code and
    step-up attempts. Deliberately separate from LoginThrottle: exceeding a
    recovery limit only stops further recovery requests for the rest of the
    window; it never locks the account's login.

    `key` is a SHA-256 of the scope and the normalised value (an email
    address, an account id, a client network), so none appears in clear.
    """

    scope = models.CharField(max_length=16)
    key = models.CharField(max_length=64)
    count = models.PositiveIntegerField(default=0)
    window_started_at = models.DateTimeField()
    updated_at = models.DateTimeField(auto_now=True, db_index=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["scope", "key"], name="users_recoverythrottle_scope_key"),
        ]

    def __str__(self):
        return f"{self.scope} {self.key[:12]}: {self.count}"


class RecoveryAddress(models.Model):
    """
    An email address the account holder has proved they receive mail at
    (users.recovery_address). Only this address, once usable, receives
    recovery links for a privileged account. CustomUser.email is left as it
    is: it was never verified, so it is not trusted for recovery by itself.

    `usable_after` delays recovery use of an address that was set by a
    session without a second factor (RECOVERY_ADDRESS_SETTLE_HOURS), so a
    password alone cannot install an address and recover through it at once.
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="recovery_address",
    )
    email = models.EmailField()
    verified_at = models.DateTimeField()
    usable_after = models.DateTimeField()
    previous_email = models.EmailField(blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(Lower("email"), name="users_recoveryaddress_email_ci_unique"),
        ]

    def is_usable(self, at=None):
        return (at or timezone.now()) >= self.usable_after

    def __str__(self):
        return f"recovery address of user {self.user_id}"


class AccountSecurityGrant(models.Model):
    """
    A one-time authorisation (users.grants): verifying a recovery address,
    or enrolling an authenticator. Only a SHA-256 of the random token is
    stored. A grant is bound to one account and one purpose, expires, is
    invalidated by any change to the account's security state (password,
    email, role, staff flags, recovery address, confirmed devices) through
    `state_fingerprint`, and is consumed by one conditional UPDATE.

    An enrollment grant is first redeemed into exactly one session
    (`session_binding`); only that session can then see the new secret and
    activate the authenticator.
    """

    PURPOSE_VERIFY_EMAIL = "verify_email"
    PURPOSE_APPROVE_EMAIL = "approve_email"
    PURPOSE_ENROLL_MFA = "enroll_mfa"
    PURPOSE_CHOICES = (
        (PURPOSE_VERIFY_EMAIL, "Verify recovery address"),
        (PURPOSE_APPROVE_EMAIL, "Approve recovery-address change"),
        (PURPOSE_ENROLL_MFA, "Enroll authenticator"),
    )

    CHANNEL_EMAIL = "email"
    CHANNEL_OPERATOR = "operator"
    CHANNEL_STEP_UP = "step_up"
    CHANNEL_REGISTRATION = "registration"
    CHANNEL_CHOICES = (
        (CHANNEL_EMAIL, "Verified recovery address"),
        (CHANNEL_OPERATOR, "Operator-issued"),
        (CHANNEL_STEP_UP, "Existing factor (step-up)"),
        (CHANNEL_REGISTRATION, "Registration address (transition)"),
    )

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    purpose = models.CharField(max_length=16, choices=PURPOSE_CHOICES)
    channel = models.CharField(max_length=16, choices=CHANNEL_CHOICES)
    token_hash = models.CharField(max_length=64, unique=True)
    target_email = models.EmailField(blank=True)
    replaces_factor = models.BooleanField(default=False)
    state_fingerprint = models.CharField(max_length=64)
    session_binding = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField()
    expires_at = models.DateTimeField(db_index=True)
    redeemed_at = models.DateTimeField(null=True, blank=True)
    consumed_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    issued_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+",
    )
    issued_by_operator = models.CharField(max_length=64, blank=True)
    reason = models.CharField(max_length=200, blank=True)

    class Meta:
        indexes = [models.Index(fields=["user", "purpose"], name="users_grant_user_purpose")]

    def __str__(self):
        return f"{self.purpose} grant for user {self.user_id}"


class AccountSecurityEvent(models.Model):
    """
    Append-only audit record of an account-security change (users.audit):
    who acted, on which account, what, with what outcome and why. Never
    holds a password, code, token, secret or session key.
    """

    occurred_at = models.DateTimeField(db_index=True)
    action = models.CharField(max_length=48, db_index=True)
    outcome = models.CharField(max_length=16)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+",
    )
    actor_label = models.CharField(max_length=64, blank=True)
    target = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+",
    )
    target_label = models.CharField(max_length=64, blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    reason = models.CharField(max_length=200, blank=True)
    detail = models.JSONField(default=dict, blank=True)
    # The account ids as they were when the event was written. A database
    # trigger sets them (core migration 0003); unlike the foreign keys they
    # survive account deletion and can never be cleared by the application
    # role (IR-06). Pseudonymous: an id alone names nobody once the account
    # is gone.
    actor_uid = models.BigIntegerField(null=True, blank=True, editable=False)
    target_uid = models.BigIntegerField(null=True, blank=True, editable=False)

    class Meta:
        ordering = ["-occurred_at"]

    def __str__(self):
        return f"{self.action} {self.outcome} @ {self.occurred_at:%Y-%m-%d %H:%M}"


class MfaKey(models.Model):
    """State of an authenticator-secret key (users.mfa_secrets). Holds the
    key's id and a fingerprint, never the key: that lives in the key files.

    One key per kind is active (written with); others are readable, or
    retired, in which case a trigger refuses any write under them (R-25)."""

    ACTIVE = "active"
    READABLE = "readable"
    RETIRED = "retired"
    STATE_CHOICES = [(ACTIVE, "Active"), (READABLE, "Readable"), (RETIRED, "Retired")]

    kind = models.CharField(max_length=8, choices=[("seed", "TOTP seed key"), ("pepper", "Recovery-code pepper")])
    key_id = models.CharField(max_length=8)
    state = models.CharField(max_length=8, choices=STATE_CHOICES)
    fingerprint = models.CharField(max_length=16)
    changed_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["kind", "key_id"], name="users_mfakey_kind_id"),
            models.UniqueConstraint(fields=["kind"], condition=models.Q(state="active"),
                                    name="users_mfakey_one_active"),
        ]

    def __str__(self):
        return f"{self.kind} key {self.key_id} ({self.state})"


class RecoveryCodeDigest(models.Model):
    """Digest of one unused recovery code (R-27): HMAC-SHA-256 over the
    account, the recovery device and the code. Deleted with its StaticToken
    when the code is used or replaced. `pepper_id` is empty only for codes
    stored in explicit local development mode."""

    token = models.OneToOneField(
        "otp_static.StaticToken", on_delete=models.CASCADE, primary_key=True, related_name="recovery_digest",
    )
    pepper_id = models.CharField(max_length=8, blank=True, db_index=True)
    digest = models.CharField(max_length=64)

    def __str__(self):
        return f"recovery code {self.pk}"
