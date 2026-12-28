"""Authenticator secrets at rest (RG-D, consolidated brief K).

TOTP seeds
    Sealed with AES-256-GCM (the `cryptography` package's AESGCM) under a
    key from MFA_SEED_KEYS_FILE and stored in django-otp's own
    TOTPDevice.key column as

        enc1:<key id>:<base64url(nonce | ciphertext | tag)>

    The associated data binds a sealed seed to its account
    (b"fh-totp-v1|<user id>"), so a sealed value copied onto another
    device row does not decrypt. A 20-byte seed seals to 78 characters at
    most, inside the column's 80.

Recovery codes
    Stored in django-otp's StaticToken.token as an HMAC-SHA-256 digest
    under a pepper from MFA_CODE_PEPPERS_FILE:

        $<pepper id><first 14 base32 characters of the HMAC>   (16 chars)

    A database read alone yields neither a usable seed nor a usable code.

Key files (Compose secrets; docker-compose.secrets.yml)
    One key per line, `<id>:<base64 of 32 random bytes>`; the first line is
    the active key, later lines are older keys still accepted for reading.
    Seed key ids are 1-8 characters [A-Za-z0-9]; pepper ids exactly one
    character [a-z0-9] (the digest must fit the 16-character column).
    `manage.py mfa_secrets generate-key` writes a new line to a file without
    printing it.

Compatibility and migration
    Reading is dual: a plaintext (hex) seed or plaintext code still works,
    so turning this on changes nothing for existing users until
    `manage.py mfa_secrets migrate --apply` seals/hashes their rows. With no
    key file configured nothing is sealed and the system check warns
    (users.W010). A sealed row whose key id is missing from the keyring
    cannot be read: verification fails closed (never a 500), a security
    event is logged, and `mfa_secrets status` reports the row; the check
    errors (users.E011) when the configured keyring cannot be parsed.

django-otp integration
    install() (UsersConfig.ready) replaces exactly three members of
    django-otp's models: TOTPDevice.bin_key (unseal), TOTPDevice.verify_token
    (fail closed on an unreadable seed) and StaticDevice.verify_token (digest
    lookup). Everything else - drift, replay window, throttling, the device
    tables, the signals other code relies on - is django-otp's own. A
    pre_save receiver seals a new seed before it is first written, whatever
    code path created the device.
"""
import base64
import hashlib
import hmac
import logging
import os
import re
import secrets as _secrets
from binascii import unhexlify
from functools import lru_cache
from pathlib import Path

from django.conf import settings

logger = logging.getLogger("security")

SEALED_PREFIX = "enc1:"
DIGEST_PREFIX = "$"
SEED_KEY_ID = re.compile(r"^[A-Za-z0-9]{1,8}$")
PEPPER_ID = re.compile(r"^[a-z0-9]$")
DIGEST_CHARS = 14
NONCE_BYTES = 12
RECOVERY_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # no 0/o, 1/l/i
RECOVERY_CODE_CHARS = 12


class SecretUnavailable(Exception):
    """A sealed seed whose key is not in the keyring, or that fails to open."""


class KeyringError(Exception):
    """A configured key file that cannot be read or parsed."""


# --- keyrings -------------------------------------------------------------------

def _read_keyring(path, id_pattern):
    if not path:
        return ()
    file = Path(path)
    if not file.is_absolute():
        file = Path(settings.BASE_DIR) / file
    try:
        lines = file.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise KeyringError(f"cannot read {file.name}: {type(exc).__name__}") from None
    keys = []
    seen = set()
    for number, line in enumerate(lines, 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key_id, sep, encoded = line.partition(":")
        if not sep or not id_pattern.match(key_id) or key_id in seen:
            raise KeyringError(f"{file.name} line {number}: bad or duplicate key id")
        try:
            raw = base64.b64decode(encoded, validate=True)
        except ValueError:
            raise KeyringError(f"{file.name} line {number}: key is not base64") from None
        if len(raw) != 32:
            raise KeyringError(f"{file.name} line {number}: key must be 32 bytes")
        seen.add(key_id)
        keys.append((key_id, raw))
    return tuple(keys)


@lru_cache(maxsize=8)
def _cached_keyring(path, kind):
    return _read_keyring(path, SEED_KEY_ID if kind == "seed" else PEPPER_ID)


def seed_keys():
    return _cached_keyring(getattr(settings, "MFA_SEED_KEYS_FILE", "") or "", "seed")


def code_peppers():
    return _cached_keyring(getattr(settings, "MFA_CODE_PEPPERS_FILE", "") or "", "pepper")


def reset_caches():
    """For tests and `mfa_secrets` after writing a key file."""
    _cached_keyring.cache_clear()


def _safe(callable_):
    try:
        return callable_()
    except KeyringError:
        logger.error("MFA keyring unreadable; see `manage.py check`")
        return ()


# --- TOTP seeds -------------------------------------------------------------------

def _aad(user_id):
    return f"fh-totp-v1|{user_id}".encode()


def _b64e(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64d(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def is_sealed(value):
    return isinstance(value, str) and value.startswith(SEALED_PREFIX)


def seal(hex_key, user_id, key=None):
    """Seal a hex seed under the active key (or `key` = (id, raw))."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if key is None:
        keys = seed_keys()
        if not keys:
            raise SecretUnavailable("no seed key configured")
        key = keys[0]
    key_id, raw = key
    nonce = os.urandom(NONCE_BYTES)
    sealed = AESGCM(raw).encrypt(nonce, unhexlify(hex_key.encode()), _aad(user_id))
    value = f"{SEALED_PREFIX}{key_id}:{_b64e(nonce + sealed)}"
    if len(value) > 80:
        raise SecretUnavailable("sealed seed would not fit the key column")
    return value


def sealed_key_id(value):
    return value[len(SEALED_PREFIX):].split(":", 1)[0] if is_sealed(value) else None


def unseal(value, user_id):
    """Raw seed bytes from a sealed or plaintext (hex) value."""
    if not is_sealed(value):
        return unhexlify(value.encode())
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    key_id, _, payload = value[len(SEALED_PREFIX):].partition(":")
    raw = dict(_safe(seed_keys)).get(key_id)
    if raw is None:
        raise SecretUnavailable(f"seed key {key_id!r} is not in the keyring")
    try:
        blob = _b64d(payload)
        return AESGCM(raw).decrypt(blob[:NONCE_BYTES], blob[NONCE_BYTES:], _aad(user_id))
    except (InvalidTag, ValueError):
        raise SecretUnavailable("sealed seed does not open with its key") from None


# --- recovery codes ----------------------------------------------------------------

def normalize_code(code):
    return re.sub(r"[\s-]", "", (code or "")).lower()


def new_recovery_code():
    raw = "".join(_secrets.choice(RECOVERY_ALPHABET) for _ in range(RECOVERY_CODE_CHARS))
    return "-".join(raw[i:i + 4] for i in range(0, RECOVERY_CODE_CHARS, 4))


def digest_code(code, pepper):
    pepper_id, raw = pepper
    mac = hmac.new(raw, b"fh-recovery-v1|" + normalize_code(code).encode(), hashlib.sha256).digest()
    return DIGEST_PREFIX + pepper_id + base64.b32encode(mac).decode("ascii").lower()[:DIGEST_CHARS]


def is_digest(value):
    return isinstance(value, str) and value.startswith(DIGEST_PREFIX)


def stored_form(code):
    """What to store for a new code: a digest under the active pepper, or
    the normalized plaintext when no pepper is configured (users.W010)."""
    peppers = _safe(code_peppers)
    return digest_code(code, peppers[0]) if peppers else normalize_code(code)


def lookup_forms(code):
    """Every stored form `code` could have: digests under each configured
    pepper, plus the legacy plaintext (raw and normalized)."""
    normalized = normalize_code(code)
    forms = {digest_code(normalized, pepper) for pepper in _safe(code_peppers)}
    if normalized and len(normalized) <= 16:
        forms.add(normalized)
    raw = (code or "").strip()
    if raw and len(raw) <= 16:
        forms.add(raw)
    return forms


# --- django-otp integration ------------------------------------------------------

def _bin_key(self):
    return unseal(self.key, self.user_id)


def _make_totp_verify(original):
    def verify_token(self, token):
        try:
            return original(self, token)
        except SecretUnavailable:
            from core.security_events import FAILED, emit

            # "kid": field names containing "key" are dropped by emit().
            emit("mfa.secret_unreadable", FAILED, actor=None, device_id=self.pk,
                 kid=sealed_key_id(self.key) or "")
            return False
    verify_token.__wrapped__ = original
    return verify_token


def _static_verify_token(self, token):
    """django-otp's StaticDevice.verify_token, with the match found among the
    code's possible stored forms (digest or legacy plaintext)."""
    verify_allowed, _ = self.verify_is_allowed()
    match = None
    if verify_allowed:
        forms = lookup_forms(token)
        match = self.token_set.filter(token__in=forms).first() if forms else None
        if match is not None:
            match.delete()
            self.throttle_reset(commit=False)
            self.set_last_used_timestamp(commit=False)
            self.save()
        else:
            self.throttle_increment()
    return match is not None


def seal_on_save(sender, instance, raw=False, **kwargs):
    """pre_save for TOTPDevice: seal a plaintext seed before it is written,
    when a key is configured."""
    if raw or is_sealed(instance.key) or not instance.user_id:
        return
    if not _safe(seed_keys):
        return
    instance.key = seal(instance.key, instance.user_id)


_installed = False


def install():
    global _installed
    if _installed:
        return
    from django.db.models.signals import pre_save
    from django_otp.plugins.otp_static.models import StaticDevice
    from django_otp.plugins.otp_totp.models import TOTPDevice

    if not isinstance(TOTPDevice.__dict__.get("bin_key"), property):
        raise RuntimeError("django-otp TOTPDevice.bin_key changed; review users.mfa_secrets")
    TOTPDevice.bin_key = property(_bin_key, doc="The seed as bytes (unsealed, users.mfa_secrets).")
    TOTPDevice.verify_token = _make_totp_verify(TOTPDevice.verify_token)
    StaticDevice.verify_token = _static_verify_token
    pre_save.connect(seal_on_save, sender=TOTPDevice, dispatch_uid="fh_seal_totp_seed")
    _installed = True
