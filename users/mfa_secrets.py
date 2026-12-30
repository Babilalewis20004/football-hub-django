"""Authenticator secrets at rest (RG-D; RFR-1 workstream A).

TOTP seeds
    Sealed with AES-256-GCM (the `cryptography` package's AESGCM) under a
    key from MFA_SEED_KEYS_FILE and stored in django-otp's own
    TOTPDevice.key column as

        enc2:<key id>:<base64url(nonce | ciphertext | tag)>

    The associated data binds a sealed seed to its account and its device
    row (b"fh-totp-v2|<user id>|<device pk>"): copied to another account, or
    to another device of the same account, it does not open (R-30). The
    older enc1 format, bound to the account only, is still read;
    `manage.py mfa_secrets migrate --apply` rewrites it.

Recovery codes
    20 characters (about 99 bits). Each code has a django-otp StaticToken,
    which now holds only a random handle, and a RecoveryCodeDigest with the
    full HMAC-SHA-256 of (account id, device pk, code) under a pepper from
    MFA_CODE_PEPPERS_FILE (R-27, IR-01). Older 12-character codes stored in
    StaticToken.token itself, as a truncated digest or in plain form, still
    work once each until they are used or regenerated.

    What is stored is never accepted as input: a digest or handle read from
    the database is not a code.

Key files (Compose secrets; docker-compose.secrets.yml)
    One key per line, `<id>:<base64 of 32 random bytes>`. Every key in the
    file can be *read* with. Which one is *written* with is recorded in the
    database (MfaKey), so all processes switch at the same moment and a
    process with an old file cannot keep writing under a retired key (R-25):
    a write whose active key is not in this process's file is refused, and a
    PostgreSQL trigger refuses any write under a retired key. The first line
    of the file is used only once, to register the first active key.
    A changed file is picked up without a restart when the container can
    see the change; see docs/security/mfa-key-management.md.

Failure behaviour (R-26)
    A configured keyring that is missing, empty, malformed or unreadable is
    never treated as "no encryption": writes raise SecretStorageUnavailable
    (HTTP 503, nothing stored) and reads of sealed values fail closed.
    With no keyring configured, writes are refused too, unless
    MFA_ALLOW_PLAINTEXT=True *and* DEBUG is on (local development).
    Errors name key ids and file names, never key material.

django-otp integration
    install() (UsersConfig.ready) replaces exactly three members of
    django-otp's models: TOTPDevice.bin_key (unseal), TOTPDevice.verify_token
    (fail closed on an unreadable seed) and StaticDevice.verify_token (digest
    lookup). Drift, replay window and throttling stay django-otp's own. A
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
from binascii import Error as BinasciiError
from binascii import unhexlify
from functools import lru_cache
from pathlib import Path

from django.conf import settings
from django.db import IntegrityError, connections, router, transaction

logger = logging.getLogger("security")

SEED = "seed"
PEPPER = "pepper"

SEALED_V1 = "enc1:"
SEALED_V2 = "enc2:"
SEALED_PREFIXES = (SEALED_V1, SEALED_V2)
DIGEST_PREFIX = "$"      # legacy digest inside StaticToken.token
HANDLE_PREFIX = "#2"     # random handle; the digest is in RecoveryCodeDigest
SEED_KEY_ID = re.compile(r"^[A-Za-z0-9]{1,8}$")
PEPPER_ID = re.compile(r"^[a-z0-9]$")
LEGACY_DIGEST_CHARS = 14
NONCE_BYTES = 12
RECOVERY_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # no 0/o, 1/l/i
RECOVERY_CODE_CHARS = 20
MAX_CODE_INPUT = 64


class SecretUnavailable(Exception):
    """An authenticator secret that cannot be read or written right now."""


class SecretStorageUnavailable(SecretUnavailable):
    """New secrets cannot be stored safely, so none is stored (R-26)."""


class KeyringError(Exception):
    """A configured key file that cannot be read or parsed."""


# --- keyrings -------------------------------------------------------------------

def _setting(kind):
    return "MFA_SEED_KEYS_FILE" if kind == SEED else "MFA_CODE_PEPPERS_FILE"


def _path(kind):
    value = getattr(settings, _setting(kind), "") or ""
    if not value:
        return None
    file = Path(value)
    return file if file.is_absolute() else Path(settings.BASE_DIR) / file


def configured(kind):
    return _path(kind) is not None


def plaintext_allowed():
    """Explicit opt-in for local development only; never with DEBUG off."""
    return bool(settings.DEBUG and getattr(settings, "MFA_ALLOW_PLAINTEXT", False))


@lru_cache(maxsize=8)
def _parse_keyring(path, kind, stamp):
    """`stamp` (mtime, size, inode) makes a changed file a new cache entry."""
    file = Path(path)
    id_pattern = SEED_KEY_ID if kind == SEED else PEPPER_ID
    try:
        lines = file.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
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
    if not keys:
        raise KeyringError(f"{file.name} holds no keys")
    return tuple(keys)


def keyring(kind):
    """((id, raw), ...) in file order; () when no file is configured. Raises
    KeyringError when one is configured but unusable."""
    file = _path(kind)
    if file is None:
        return ()
    try:
        info = file.stat()
    except OSError as exc:
        raise KeyringError(f"cannot read {file.name}: {type(exc).__name__}") from None
    return _parse_keyring(str(file), kind, (info.st_mtime_ns, info.st_size, info.st_ino))


def seed_keys():
    return keyring(SEED)


def code_peppers():
    return keyring(PEPPER)


def reset_caches():
    _parse_keyring.cache_clear()


def _readable(kind):
    """{id: raw} for reading. An unusable keyring opens nothing."""
    try:
        return dict(keyring(kind))
    except KeyringError as exc:
        logger.error("MFA %s keyring unusable (%s): reads fail closed", kind, exc)
        return {}


def fingerprint(raw):
    """Identifies key bytes without revealing them, so a file holding the
    right id with the wrong key is noticed."""
    return hmac.new(raw, b"fh-mfa-key-fingerprint", hashlib.sha256).hexdigest()[:16]


# --- the active (write) key ----------------------------------------------------------

def active_key(kind):
    """The (id, raw) to write with; None only in explicit local plaintext
    mode. Raises SecretStorageUnavailable in every other case where a secret
    could not be stored safely."""
    from .models import MfaKey

    try:
        keys = keyring(kind)
    except KeyringError as exc:
        raise SecretStorageUnavailable(f"{kind} keyring unusable: {exc}") from None
    if not keys:
        if plaintext_allowed():
            return None
        raise SecretStorageUnavailable(f"{_setting(kind)} is not configured")

    row = MfaKey.objects.filter(kind=kind, state=MfaKey.ACTIVE).first()
    if row is None:
        row = _register_first(kind, keys[0])
    raw = dict(keys).get(row.key_id)
    if raw is None:
        raise SecretStorageUnavailable(
            f"the active {kind} key {row.key_id!r} is not in this process's keyring")
    if fingerprint(raw) != row.fingerprint:
        raise SecretStorageUnavailable(
            f"{kind} key {row.key_id!r} in the keyring is not the registered key of that id")
    return row.key_id, raw


def _register_first(kind, key):
    """First use on this database: the file's first key becomes active."""
    from .models import MfaKey

    key_id, raw = key
    rows = list(MfaKey.objects.filter(kind=kind))
    if rows:
        # Another process may have registered it since the caller looked.
        active = next((row for row in rows if row.state == MfaKey.ACTIVE), None)
        if active is None:
            raise SecretStorageUnavailable(f"no {kind} key is active; run `manage.py mfa_secrets activate`")
        return active
    try:
        with transaction.atomic():
            return MfaKey.objects.create(
                kind=kind, key_id=key_id, state=MfaKey.ACTIVE, fingerprint=fingerprint(raw))
    except IntegrityError:  # another process registered it first
        row = MfaKey.objects.filter(kind=kind, state=MfaKey.ACTIVE).first()
        if row is None:
            raise SecretStorageUnavailable(f"no {kind} key is active") from None
        return row


# --- TOTP seeds -------------------------------------------------------------------

def _aad(version, user_id, device_id):
    if version == SEALED_V1:
        return f"fh-totp-v1|{user_id}".encode()
    return f"fh-totp-v2|{user_id}|{device_id}".encode()


def _b64e(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64d(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def is_sealed(value):
    return isinstance(value, str) and value.startswith(SEALED_PREFIXES)


def sealed_version(value):
    return value[:5] if is_sealed(value) else None


def sealed_key_id(value):
    return value[5:].split(":", 1)[0] if is_sealed(value) else None


def seal(hex_key, user_id, device_id, key, version=SEALED_V2):
    """Seal a hex seed for one account and device under `key` (id, raw)."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if not user_id or (version == SEALED_V2 and not device_id):
        raise SecretStorageUnavailable("a seed is sealed for a saved account and device only")
    key_id, raw = key
    nonce = os.urandom(NONCE_BYTES)
    sealed = AESGCM(raw).encrypt(nonce, unhexlify(hex_key.encode()), _aad(version, user_id, device_id))
    value = f"{version}{key_id}:{_b64e(nonce + sealed)}"
    if len(value) > 80:
        raise SecretStorageUnavailable("sealed seed would not fit the key column")
    return value


def unseal(value, user_id, device_id=None):
    """Raw seed bytes from a sealed or plaintext (hex) value."""
    if not is_sealed(value):
        try:
            return unhexlify((value or "").encode())
        except (BinasciiError, ValueError):
            raise SecretUnavailable("stored seed has an unknown format") from None
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    version, (key_id, _, payload) = sealed_version(value), value[5:].partition(":")
    raw = _readable(SEED).get(key_id)
    if raw is None:
        raise SecretUnavailable(f"seed key {key_id!r} is not in the keyring")
    try:
        blob = _b64d(payload)
        return AESGCM(raw).decrypt(blob[:NONCE_BYTES], blob[NONCE_BYTES:], _aad(version, user_id, device_id))
    except (InvalidTag, ValueError):
        raise SecretUnavailable("sealed seed does not open with its key") from None


# --- recovery codes ----------------------------------------------------------------

def normalize_code(code):
    return re.sub(r"[\s-]", "", (code or "")).lower()


def new_recovery_code():
    raw = "".join(_secrets.choice(RECOVERY_ALPHABET) for _ in range(RECOVERY_CODE_CHARS))
    return "-".join(raw[i:i + 4] for i in range(0, RECOVERY_CODE_CHARS, 4))


def code_digest(code, user_id, device_id, raw):
    """Full HMAC-SHA-256, bound to the account and its recovery device."""
    message = f"fh-recovery-v2|{user_id}|{device_id}|{normalize_code(code)}".encode()
    return hmac.new(raw, message, hashlib.sha256).hexdigest()


def legacy_digest(code, pepper):
    """The pre-RFR-1 stored form; only ever compared against, never written."""
    pepper_id, raw = pepper
    mac = hmac.new(raw, b"fh-recovery-v1|" + normalize_code(code).encode(), hashlib.sha256).digest()
    return DIGEST_PREFIX + pepper_id + base64.b32encode(mac).decode("ascii").lower()[:LEGACY_DIGEST_CHARS]


def is_legacy_digest(value):
    return isinstance(value, str) and value.startswith(DIGEST_PREFIX)


def is_handle(value):
    return isinstance(value, str) and value.startswith(HANDLE_PREFIX)


# Key for digests written in explicit local plaintext mode (no pepper file).
# Not a secret: it only keeps the storage format the same as in production.
_UNPEPPERED = b"fh-recovery-unpeppered-development"


def _new_handle():
    return HANDLE_PREFIX + base64.b32encode(os.urandom(10)).decode("ascii").lower()[:14]


def store_code(device, code, *, token=None):
    """Store `code` for `device` (a saved StaticDevice) as a digest, or
    convert the existing plaintext StaticToken `token` in place."""
    from django_otp.plugins.otp_static.models import StaticToken

    from .models import RecoveryCodeDigest

    pepper = active_key(PEPPER)
    pepper_id, raw = pepper if pepper is not None else ("", _UNPEPPERED)
    with transaction.atomic():
        if token is None:
            token = StaticToken.objects.create(device=device, token=_new_handle())
        else:
            StaticToken.objects.filter(pk=token.pk).update(token=_new_handle())
        RecoveryCodeDigest.objects.create(
            token=token, pepper_id=pepper_id, digest=code_digest(code, device.user_id, device.pk, raw))
    return token


def find_code(device, code):
    """The device's unused StaticToken that `code` belongs to, or None.

    Every stored code of the device is compared, in constant time, whether
    or not an earlier one matched. Only the code itself matches: a handle or
    digest typed in as a code does not."""
    normalized = normalize_code(code)
    if not normalized or len(normalized) > MAX_CODE_INPUT:
        return None
    peppers = _readable(PEPPER)
    match, unreadable = None, set()
    for token in device.token_set.select_related("recovery_digest").order_by("pk"):
        digest = getattr(token, "recovery_digest", None)
        if digest is not None:
            raw = peppers.get(digest.pepper_id) if digest.pepper_id else _UNPEPPERED
            if raw is None:
                unreadable.add(digest.pepper_id)
                continue
            expected, stored = code_digest(normalized, device.user_id, device.pk, raw), digest.digest
        elif is_handle(token.token):
            continue  # a handle without its digest matches nothing
        elif is_legacy_digest(token.token):
            pepper_id = token.token[1:2]
            if pepper_id not in peppers:
                unreadable.add(pepper_id)
                continue
            expected, stored = legacy_digest(normalized, (pepper_id, peppers[pepper_id])), token.token
        else:
            expected, stored = normalized, normalize_code(token.token)
        if hmac.compare_digest(expected.encode(), stored.encode()):
            match = token
    if match is None and unreadable:
        _emit_unreadable(device, ",".join(sorted(unreadable)))
    return match


def has_legacy_codes(user):
    """Whether any unused code of `user` is in a pre-RFR-1 format."""
    from django_otp.plugins.otp_static.models import StaticToken

    return StaticToken.objects.filter(device__user=user, recovery_digest__isnull=True).exists()


# --- django-otp integration ------------------------------------------------------

def _emit_unreadable(device, key_ids):
    from core.security_events import FAILED, emit

    # "kid": field names containing "key" are dropped by emit().
    emit("mfa.secret_unreadable", FAILED, actor=None, device_id=device.pk, kid=key_ids)


def _bin_key(self):
    return unseal(self.key, self.user_id, self.pk)


def _make_totp_verify(original):
    def verify_token(self, token):
        try:
            return original(self, token)
        except SecretUnavailable:
            _emit_unreadable(self, sealed_key_id(self.key) or "")
            return False
    verify_token.__wrapped__ = original
    return verify_token


def _static_verify_token(self, token):
    """django-otp's StaticDevice.verify_token, with the match found by
    find_code(). The DELETE's row count decides, so a code is accepted once
    even if two callers reach it without the device lock."""
    verify_allowed, _ = self.verify_is_allowed()
    accepted = False
    if verify_allowed:
        match = find_code(self, token)
        if match is not None:
            accepted = match.delete()[1].get("otp_static.StaticToken", 0) == 1
        if accepted:
            self.throttle_reset(commit=False)
            self.set_last_used_timestamp(commit=False)
            self.save()
        else:
            self.throttle_increment()
    return accepted


def _allocate_pk(model, using):
    """The next primary key from the table's own sequence. A sealed seed is
    bound to its device row, so the key must exist before the INSERT."""
    connection = connections[using]
    if connection.vendor != "postgresql":
        raise SecretStorageUnavailable("sealing a new device needs PostgreSQL")
    with connection.cursor() as cursor:
        cursor.execute("SELECT nextval(pg_get_serial_sequence(%s, %s))",
                       [connection.ops.quote_name(model._meta.db_table), model._meta.pk.column])
        return cursor.fetchone()[0]


def seal_on_save(sender, instance, raw=False, using=None, update_fields=None, **kwargs):
    """pre_save for TOTPDevice: a plaintext seed is sealed before it is
    written, or the save is refused (SecretStorageUnavailable)."""
    if raw or not instance.user_id or is_sealed(instance.key):
        return
    if update_fields is not None and "key" not in update_fields:
        return
    key = active_key(SEED)
    if key is None:
        return
    if instance.pk is None:
        instance.pk = _allocate_pk(sender, using or router.db_for_write(sender, instance=instance))
    instance.key = seal(instance.key, instance.user_id, instance.pk, key)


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


# --- inventory (status, preflight) --------------------------------------------------

def inventory(open_seeds=False):
    """What the stored secrets need: counts per format and key id, and the
    problems found. Ids and counts only, never a value.

    With `open_seeds` every sealed seed is also authenticated, by opening it
    (CR-02). Seeds that do not open under a key that is itself the right one
    are damaged or were altered in the database: a warning, because only
    those accounts are affected, and they fail closed. If nothing opens and
    the key was never registered, the key is taken to be wrong: a problem.

    Returns {"seeds": {...}, "codes": {...}, "problems": [...], "warnings": [...]}.
    """
    from collections import Counter

    from django_otp.plugins.otp_static.models import StaticToken
    from django_otp.plugins.otp_totp.models import TOTPDevice

    from .models import MfaKey

    problems, warnings, rings = [], [], {}
    for kind in (SEED, PEPPER):
        try:
            rings[kind] = dict(keyring(kind))
        except KeyringError as exc:
            rings[kind] = {}
            problems.append(f"{_setting(kind)}: {exc}")
        else:
            if not rings[kind] and not plaintext_allowed():
                problems.append(f"{_setting(kind)} is not configured")

    seeds, used = Counter(), {SEED: Counter(), PEPPER: Counter()}
    for pk, user_id, value in TOTPDevice.objects.values_list("pk", "user_id", "key").iterator():
        if not is_sealed(value):
            seeds["plaintext"] += 1
            continue
        key_id = sealed_key_id(value)
        used[SEED][key_id] += 1
        seeds[f"{sealed_version(value)[:-1]}:{key_id}"] += 1
        if open_seeds and key_id in rings[SEED]:
            try:
                unseal(value, user_id, pk)
            except SecretUnavailable:
                seeds[f"unreadable:{key_id}"] += 1
    codes = Counter()
    for value, pepper_id in StaticToken.objects.values_list("token", "recovery_digest__pepper_id").iterator():
        if pepper_id is not None:
            codes[f"v2:{pepper_id or 'unpeppered'}"] += 1
            if pepper_id:
                used[PEPPER][pepper_id] += 1
        elif is_legacy_digest(value):
            codes[f"legacy:{value[1:2]}"] += 1
            used[PEPPER][value[1:2]] += 1
        else:
            codes["orphan" if is_handle(value) else "plaintext"] += 1

    registry = {(k.kind, k.key_id): k for k in MfaKey.objects.all()}
    for kind, ring in rings.items():
        for key_id, count in sorted(used[kind].items()):
            if key_id not in ring:
                problems.append(f"{kind} key {key_id!r} is needed by {count} record(s) but is not in the keyring")
            row = registry.get((kind, key_id))
            if row is not None and row.state == MfaKey.RETIRED:
                problems.append(f"{kind} key {key_id!r} is retired but {count} record(s) still use it")
        for (row_kind, key_id), row in sorted(registry.items()):
            if row_kind != kind:
                continue
            if key_id in ring and fingerprint(ring[key_id]) != row.fingerprint:
                problems.append(f"{kind} key {key_id!r} in the keyring is not the registered key of that id")
            if row.state == MfaKey.ACTIVE and key_id not in ring and ring:
                problems.append(f"the active {kind} key {key_id!r} is not in the keyring")
    for key_id, total in sorted(used[SEED].items()):
        bad = seeds[f"unreadable:{key_id}"]
        if not bad:
            continue
        row = registry.get((SEED, key_id))
        key_is_right = row is not None and fingerprint(rings[SEED][key_id]) == row.fingerprint
        if bad == total and not key_is_right:
            problems.append(f"none of the {total} seed(s) sealed under key {key_id!r} opens with it")
        else:
            warnings.append(f"{bad} of {total} seed(s) sealed under key {key_id!r} do not open: damaged or altered. "
                            "Those accounts cannot pass their authenticator check until their MFA is reset")
    if seeds["plaintext"]:
        warnings.append(f"{seeds['plaintext']} TOTP seed(s) are stored in plaintext: run migrate --apply")
    old = sum(n for state, n in seeds.items() if state.startswith("enc1:"))
    if old:
        warnings.append(f"{old} TOTP seed(s) are bound to the account only (enc1): run migrate --apply")
    if codes["plaintext"]:
        warnings.append(f"{codes['plaintext']} recovery code(s) are stored in plaintext: run migrate --apply")
    legacy = sum(n for state, n in codes.items() if state.startswith("legacy:"))
    if legacy:
        warnings.append(f"{legacy} recovery code(s) use the older digest until used or regenerated")
    if codes["v2:unpeppered"]:
        warnings.append(f"{codes['v2:unpeppered']} recovery code(s) were stored without a pepper")
    return {"seeds": dict(+seeds), "codes": dict(+codes), "used": {k: dict(v) for k, v in used.items()},
            "unreadable_seeds": sum(n for state, n in seeds.items() if state.startswith("unreadable:")),
            "problems": problems, "warnings": warnings}
