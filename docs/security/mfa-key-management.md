# MFA key management

How the keys that protect authenticator secrets are stored, rotated, kept and
recovered. This page is the reference; other documents point here.

## 1. What is stored where

| Item | Where | Protection |
|---|---|---|
| TOTP seed | `otp_totp_totpdevice.key` | AES-256-GCM under a *seed key*, bound to the account and the device row (`enc2:<key id>:…`) |
| Recovery code | `users_recoverycodedigest` | HMAC-SHA-256 of account, device and code under a *pepper*; the code itself is not stored |
| Seed keys | file named by `MFA_SEED_KEYS_FILE` | Compose secret, mounted read-only in `web` and `ops` only; the worker and the migration job never use it |
| Peppers | file named by `MFA_CODE_PEPPERS_FILE` | same |
| Which key is written with | table `users_mfakey` | id, state and a fingerprint; never key bytes |

A key file has one key per line: `<id>:<base64 of 32 random bytes>`. Seed key
ids are 1 to 8 letters or digits; a pepper id is one lower-case letter or
digit. Every key in the file can be *read* with. Which one is *written* with
is recorded in the database, so all processes switch at the same moment. The
order of lines matters once only: the first line becomes the first active key
of a new database.

Older formats stay readable: `enc1` seeds (bound to the account only),
plaintext seeds, plaintext codes and the earlier 14-character code digests.
`mfa_secrets migrate --apply` converts everything except the old digests,
whose codes are not known. Those work once each until used or regenerated;
their owners see a notice on the profile page.

`python docker/init_local_secrets.py` creates both files for a new
installation. The containers need them in the local demo as well as in the
hardened start.

## 2. Behaviour when a key is missing

* A key file that is missing, empty, malformed or unreadable is never treated
  as "no encryption". New secrets are refused (HTTP 503, nothing stored) and
  existing ones fail closed.
* Startup needs both files (`users.E011`, `users.E012`).
  `manage.py preflight`, which the web container runs before it serves
  anything, also fails if a stored record needs a key that is missing,
  different from the registered one, or retired. It names the key id and the
  number of records, never a value.
* The same check opens every sealed seed once. A seed that does not open under
  the right key was damaged or altered in the database: that is reported as a
  warning, and the account it belongs to cannot use its authenticator until it
  is reset. If nothing opens, the key itself is taken to be wrong and the start
  is refused.
* `MFA_ALLOW_PLAINTEXT=True` works only together with `DEBUG=True`
  and only when no file is configured. It exists for running `manage.py`
  directly on a development machine; the containers do not use it.

## 3. Rotation

Seed key example (`pepper` instead of `seed` for peppers). Users can sign in
throughout. Steps 3 to 6 are run as the owner of the database tables, because
the running application may not change which key is active or retired. In the
containers that is the `ops` service:

```text
docker compose run --rm ops python manage.py mfa_secrets <command>
```

1. **Stage.** `python docker/init_local_secrets.py --add-mfa-key seed k2`
   appends a key to the file without printing it. (`manage.py mfa_secrets
   generate-key --kind seed --id k2 --output <key file>` does the same for a
   file elsewhere.) Copy the new file to offline custody.
2. **Restart the web container** (every one of them, if there are several), so
   that all can read `k2`. They still write with `k1`.
3. **Activate.** `mfa_secrets activate --kind seed --id k2 --all-processes-restarted`.
   A process that missed step 2 can no longer store a secret, and codes for
   seeds already moved to `k2` fail there until it is restarted.
4. **Re-seal.** `mfa_secrets rotate --apply`, then `mfa_secrets status`.
   Recovery codes cannot be re-hashed: they move to the new pepper when they
   are regenerated.
5. **Retire**, when no record uses `k1`:
   `mfa_secrets retire --kind seed --id k1 --backups-checked`. From then on
   PostgreSQL itself refuses a value sealed under `k1`, including one from a
   stale process running the previous release.
6. Remove the `k1` line from the live file, restart, run `mfa_secrets preflight`.
   Keep `k1` offline: see section 4.

**Rolling back a rotation** before step 5: activate `k1` again and run
`rotate --apply`. After step 5 a retired key cannot be reactivated; rotate
forward to a new one.

**If a key may have leaked**, rotate at once. Someone who also has a database
copy could read the seeds sealed under it, so those users should set up their
authenticator again (`manage.py mfa_enrollment --help`).

## 4. Offline custody and backups

* Database backups do not contain the key files. `backup.sh` writes the *ids*
  a dump needs to `mfa-key-ids-<stamp>.txt`.
* Keep a copy of both key files offline, in a different place from the
  backups and under different access. A dump and its keys together reveal
  every seed.
* **Keep a retired key for as long as any backup that needs it is kept.**
  `restore_drill.sh` lists the ids a backup needs and, given the key files,
  fails if one is missing.
* Destroy a retired key only when the last backup naming its id has expired.

## 5. Restoring

* **Older backup, key since retired or removed:** add the old key's line back
  to the file before starting the restored database. The registry in the
  backup is from the time of the backup, so the old key is active there. Then
  rotate again as in section 3.
* **Seed key lost:** its seeds cannot be recovered. Affected users can sign in
  with a recovery code, or an operator issues an enrollment authorisation.
  Startup stays blocked while records need the missing key: remove those
  devices first. This is deliberate, so the loss cannot go unnoticed.
* **Pepper lost:** the codes hashed under it stop working. Authenticator apps
  are unaffected. Users regenerate their codes.
* **Both lost:** administrators recover through operator-issued enrollment.

## 6. Rolling back the release

A rollback of the Stage 12-E release alone changes nothing about keys, seeds
or codes: the release before it reads the same formats.

Releases before RFR-1 cannot read `enc2` seeds or the recovery codes issued
since. To go back that far:

1. Stop web and worker.
2. `mfa_secrets downgrade --apply` rewrites `enc2` seeds as `enc1`.
3. `manage.py migrate users 0007` (see section 11 of
   [operations-security.md](operations-security.md) for the whole order). It
   refuses to run while `enc2` seeds exist, and it deletes recovery codes in
   the new format: tell users to generate new ones.
4. Start the older image with the same key files. Its active key is the
   first line of the file.

## 7. Strength of recovery codes

Codes have 20 characters from a 31-character alphabet, about 99 bits. Attempts
are throttled per device and per account, and each code works once.

NIST SP 800-63B-4 was used as a benchmark, not as a compliance claim.
As we read section 3.1.2.2, look-up secrets are to be single-use, rate-limited
and stored hashed, and those below 112 bits are to be stored with a salt and a
password-hashing scheme. Codes here are below 112 bits and use a keyed hash
instead: HMAC-SHA-256 with a 256-bit pepper kept outside the database, bound to
the account and device. That is a difference from the text, not an
equivalence. Check the current wording before relying on this paragraph.
Codes of 24 characters (about 118 bits) would pass the threshold
(`RECOVERY_CODE_CHARS` in `users/mfa_secrets.py`).
