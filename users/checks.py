from django.conf import settings
from django.core.checks import Error, Warning, register


@register()
def client_ip_header_needs_trusted_proxies(app_configs, **kwargs):
    """CLIENT_IP_HEADER is ignored unless the request comes from one of
    TRUSTED_PROXY_IPS (users.security.get_client_ip). With the header set and
    no proxies listed, every client behind the proxy shares the proxy's
    address, and so a single per-source login limit (users.throttle)."""
    if getattr(settings, "CLIENT_IP_HEADER", "") and not getattr(settings, "TRUSTED_PROXY_IPS", None):
        return [
            Warning(
                "CLIENT_IP_HEADER is set but TRUSTED_PROXY_IPS is empty, so the header is ignored.",
                hint=(
                    "List the reverse proxy in TRUSTED_PROXY_IPS (an address, CIDR range or "
                    "host name such as 'nginx'), or unset CLIENT_IP_HEADER."
                ),
                id="users.W001",
            )
        ]
    return []


@register()
def account_email_origin_configured(app_configs, **kwargs):
    """Account emails (password reset, recovery-address and enrollment links)
    are built from ACCOUNT_EMAIL_ORIGIN only, never from the request's Host
    (users.recovery_address), and so are the links in Telegram announcements
    (blog.workflow). Without a usable origin none is sent."""
    from .recovery_address import email_origin

    if settings.SERVICE in ("migrate", "ops"):  # they send neither
        return []
    if email_origin() is None:
        return [
            Warning(
                "ACCOUNT_EMAIL_ORIGIN is not set to an absolute http(s) origin, so no password-reset, "
                "recovery-address or enrollment email and no announcement is sent.",
                hint="Set ACCOUNT_EMAIL_ORIGIN to the site's public origin, e.g. https://footballhub.example.",
                id="users.W002",
            )
        ]
    return []


@register()
def account_email_delivery_configured(app_configs, **kwargs):
    """With DEBUG off the default EMAIL_BACKEND discards mail (so recovery
    tokens never reach the console log); say so instead of failing silently.
    Not in the services without the site's key: they can send no account
    email (core.service) and are not given the mail settings."""
    if settings.SERVICE in settings.SERVICES_WITHOUT_SITE_KEY:
        return []
    if not settings.DEBUG and settings.EMAIL_BACKEND == "django.core.mail.backends.dummy.EmailBackend":
        return [
            Warning(
                "EMAIL_BACKEND discards all mail: password-reset, recovery-address and enrollment "
                "emails are not delivered.",
                hint="Set EMAIL_BACKEND (SMTP or a local mail catcher) to deliver account email.",
                id="users.W003",
            )
        ]
    return []


# Backends that write whole messages - one-time recovery links included - to
# logs or files instead of delivering them.
LOGGING_EMAIL_BACKENDS = (
    "django.core.mail.backends.console.EmailBackend",
    "django.core.mail.backends.filebased.EmailBackend",
)


@register()
def account_email_not_logged(app_configs, **kwargs):
    """W1-B-R1: with DEBUG off, account email must not be written to the
    console (container logs) or to files. Recovery is never "read the reset
    link out of the logs"; use a real mail server or a mail catcher."""
    if not settings.DEBUG and settings.EMAIL_BACKEND in LOGGING_EMAIL_BACKENDS:
        return [
            Error(
                f"EMAIL_BACKEND is {settings.EMAIL_BACKEND} with DEBUG off: password-reset, recovery-address "
                "and enrollment links would be written to logs or files.",
                hint="Use an SMTP backend (or a local mail catcher in test stacks), or leave EMAIL_BACKEND "
                     "unset to discard mail.",
                id="users.E001",
            )
        ]
    return []


SMTP_BACKEND = "django.core.mail.backends.smtp.EmailBackend"


@register(deploy=True)
def smtp_credentials_encrypted(app_configs, **kwargs):
    """W1-B-R1: SMTP credentials are not sent in clear text (deploy check)."""
    if (settings.EMAIL_BACKEND == SMTP_BACKEND and settings.EMAIL_HOST_USER
            and not (settings.EMAIL_USE_TLS or settings.EMAIL_USE_SSL)):
        return [
            Warning(
                "SMTP credentials are configured without EMAIL_USE_TLS or EMAIL_USE_SSL: the mail password "
                "would cross the network unencrypted.",
                hint="Set EMAIL_USE_TLS=True (port 587) or EMAIL_USE_SSL=True (port 465).",
                id="users.W004",
            )
        ]
    return []


@register()
def mfa_secret_keyrings(app_configs, **kwargs):
    """Authenticator secrets need MFA_SEED_KEYS_FILE and MFA_CODE_PEPPERS_FILE
    (R-26). Without them nothing can be stored, so it is an error, except in
    explicit local plaintext mode (a warning). A configured file that cannot
    be used is always an error. Whether the *stored records* match the keys
    needs the database: `manage.py mfa_secrets preflight`. The Compose
    services that never touch these secrets (settings.
    SERVICES_WITHOUT_MFA_KEYS) are not given the files and not asked."""
    from . import mfa_secrets

    problems = []
    if getattr(settings, "MFA_ALLOW_PLAINTEXT", False) and not settings.DEBUG:
        problems.append(Error(
            "MFA_ALLOW_PLAINTEXT is set with DEBUG off. It is for local development only and is ignored.",
            hint="Remove it and create the key files: python docker/init_local_secrets.py", id="users.E013",
        ))
    if settings.SERVICE in settings.SERVICES_WITHOUT_MFA_KEYS:
        return problems
    for kind, name in ((mfa_secrets.SEED, "MFA_SEED_KEYS_FILE"), (mfa_secrets.PEPPER, "MFA_CODE_PEPPERS_FILE")):
        try:
            if mfa_secrets.keyring(kind):
                continue
        except mfa_secrets.KeyringError as exc:
            problems.append(Error(f"{name}: {exc}", id="users.E011"))
            continue
        if mfa_secrets.plaintext_allowed():
            problems.append(Warning(
                f"{name} is not set: authenticator secrets are stored unprotected (local development mode).",
                id="users.W010",
            ))
        else:
            problems.append(Error(
                f"{name} is not set, so no authenticator or recovery code can be stored.",
                hint="Create the key files (python docker/init_local_secrets.py) and point the setting at "
                     "them; docker-compose.yml does that for the containers.",
                id="users.E012",
            ))
    return problems
