"""Deployment checks for the consolidated remediation (brief C, D, J).

Run by `manage.py check` (and `check --deploy`); errors stop the process
from starting under Django's normal startup checks, `manage.py preflight`
(which docker/entrypoint.sh runs) and refuse_unsafe_start() below.
"""
from django.conf import settings
from django.core.checks import ERROR, Error, Tags, Warning, register
from django.core.exceptions import ImproperlyConfigured

LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "[::1]", "::1", ".localhost", "testserver"}


@register(Tags.security, deploy=True)
def check_hosts_and_origins(app_configs, **kwargs):
    problems = []
    if not settings.DEBUG and "*" in settings.ALLOWED_HOSTS:
        problems.append(Error(
            "ALLOWED_HOSTS contains '*': any Host header is accepted (host-header poisoning of "
            "password-reset and absolute links).",
            hint="List the site's host names explicitly.", id="core.E001",
        ))
    for origin in getattr(settings, "CSRF_TRUSTED_ORIGINS", []):
        if "*" in origin:
            problems.append(Error(
                f"CSRF_TRUSTED_ORIGINS entry {origin!r} contains a wildcard.",
                hint="Trust exact origins only.", id="core.E002",
            ))
        elif settings.SECURE_SSL_REDIRECT and origin.startswith("http://"):
            problems.append(Error(
                f"CSRF_TRUSTED_ORIGINS entry {origin!r} is plain HTTP while HTTPS is enforced.",
                id="core.E003",
            ))
    if getattr(settings, "USE_X_FORWARDED_HOST", False):
        problems.append(Error("USE_X_FORWARDED_HOST must stay False: the proxy does not overwrite "
                              "X-Forwarded-Host, so it would be client-controlled.", id="core.E004"))
    return problems


@register(Tags.security, deploy=True)
def check_tls_settings(app_configs, **kwargs):
    problems = []
    if settings.SECURE_SSL_REDIRECT and not getattr(settings, "SECURE_PROXY_SSL_HEADER", None):
        problems.append(Warning(
            "SECURE_SSL_REDIRECT is on but SECURE_PROXY_SSL_HEADER is unset: behind a TLS-terminating "
            "proxy every request looks like HTTP and redirects forever.",
            hint="Set TRUST_X_FORWARDED_PROTO=True when nginx terminates TLS.", id="core.W001",
        ))
    if settings.SECURE_SSL_REDIRECT and not (settings.SESSION_COOKIE_SECURE and settings.CSRF_COOKIE_SECURE):
        problems.append(Warning("HTTPS is enforced but the session or CSRF cookie is not marked Secure.",
                                id="core.W002"))
    return problems


@register()
def check_job_queue(app_configs, **kwargs):
    queues = getattr(settings, "RQ_QUEUES", {})
    name = getattr(settings, "RQ_JOB_QUEUE", "fh_jobs")
    config = queues.get(name)
    if config is None:
        return [Error(f"RQ_QUEUES has no {name!r} queue (RQ_JOB_QUEUE).", id="core.E010")]
    if config.get("SERIALIZER") != "rq.serializers.JSONSerializer":
        return [Error(
            f"Queue {name!r} must use rq.serializers.JSONSerializer: a pickled job payload runs "
            "code when the worker loads it (W0-R2, brief D).", id="core.E011",
        )]
    return []


@register(Tags.security, deploy=True)
def check_production_posture(app_configs, **kwargs):
    """With PRODUCTION on (the default without DEBUG) an insecure setting is
    an error, so the site does not start with it (RFR-1 workstream F; FR-02)."""
    if not getattr(settings, "PRODUCTION", False):
        problems = []
        if not settings.DEBUG:
            problems.append(Warning(
                "PRODUCTION=False: the local profile. Plain HTTP and cookies without Secure are allowed, and "
                "insecure transport settings are only warned about.",
                hint="Use it on this machine only. The hardened start is docker-compose.tls.yml (docs/docker.md).",
                id="core.W020",
            ))
        elsewhere = sorted(set(settings.ALLOWED_HOSTS) - LOOPBACK_HOSTS)
        if elsewhere:
            problems.append(Warning(
                f"PRODUCTION=False is for this machine only, but ALLOWED_HOSTS lists {', '.join(elsewhere)}.",
                hint="Serve other machines with the hardened files only (docs/docker.md).", id="core.W021",
            ))
        return problems
    from users.recovery_address import email_origin

    tls = "Add -f docker-compose.secrets.yml -f docker-compose.tls.yml to the start command (docs/docker.md)"
    rules = (
        (settings.DEBUG, "DEBUG is on", "core.E020", "Remove DEBUG=True."),
        (not settings.SECURE_SSL_REDIRECT, "SECURE_SSL_REDIRECT is off", "core.E021", "Remove the setting."),
        (not settings.SESSION_COOKIE_SECURE, "SESSION_COOKIE_SECURE is off", "core.E022", "Remove the setting."),
        (not settings.CSRF_COOKIE_SECURE, "CSRF_COOKIE_SECURE is off", "core.E023", "Remove the setting."),
        (settings.SECURE_HSTS_SECONDS <= 0, "SECURE_HSTS_SECONDS is 0", "core.E024",
         "Remove the setting (the default is 300), or give a number of seconds."),
        (not getattr(settings, "SECURE_PROXY_SSL_HEADER", None), "nothing says that HTTPS is terminated in front "
         "(TRUST_X_FORWARDED_PROTO is off)", "core.E025",
         f"{tls}, or set it when another proxy that overwrites X-Forwarded-Proto is the only way in."),
        ((email_origin() or ("",))[0] != "https", "ACCOUNT_EMAIL_ORIGIN is not an https:// origin", "core.E026",
         "Set ACCOUNT_EMAIL_ORIGIN=https://<host> in .env."),
        (not getattr(settings, "CONTENT_SECURITY_POLICY", None), "the Content-Security-Policy is not enforced",
         "core.E027", "Remove CSP_ENFORCE=False."),
    )
    return [Error(f"PRODUCTION is on but {what}.", hint=hint, id=check_id)
            for broken, what, check_id, hint in rules if broken]


def refuse_unsafe_start():
    """For config/asgi.py and config/wsgi.py: a server started without
    `manage.py preflight` does not serve with an unsafe setting either."""
    problems = [message for message in check_hosts_and_origins(None) + check_production_posture(None)
                if message.level >= ERROR and not message.is_silenced()]
    if problems:
        raise ImproperlyConfigured("Not starting: " + " ".join(f"{m.id}: {m.msg} {m.hint or ''}".strip()
                                                               for m in problems))
