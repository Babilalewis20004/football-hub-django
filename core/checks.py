"""Deployment checks for the consolidated remediation (brief C, D, J).

Run by `manage.py check` (and `check --deploy`); errors stop the process
from starting under Django's normal startup checks.
"""
from django.conf import settings
from django.core.checks import Error, Tags, Warning, register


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
    """With PRODUCTION=True an insecure setting is an error, so `manage.py
    preflight` keeps the site from starting with it (RFR-1 workstream F)."""
    if not getattr(settings, "PRODUCTION", False):
        if settings.DEBUG:
            return []
        return [Warning(
            "DEBUG is off but PRODUCTION is not set, so insecure transport settings are only warned about.",
            hint="Set PRODUCTION=True on the real deployment (docker-compose.tls.yml does).", id="core.W020",
        )]
    from users.recovery_address import email_origin

    rules = (
        (settings.DEBUG, "DEBUG is on", "core.E020"),
        (not settings.SECURE_SSL_REDIRECT, "SECURE_SSL_REDIRECT is off", "core.E021"),
        (not settings.SESSION_COOKIE_SECURE, "SESSION_COOKIE_SECURE is off", "core.E022"),
        (not settings.CSRF_COOKIE_SECURE, "CSRF_COOKIE_SECURE is off", "core.E023"),
        (settings.SECURE_HSTS_SECONDS <= 0, "SECURE_HSTS_SECONDS is 0", "core.E024"),
        (not getattr(settings, "SECURE_PROXY_SSL_HEADER", None), "TRUST_X_FORWARDED_PROTO is off", "core.E025"),
        ((email_origin() or ("",))[0] != "https", "ACCOUNT_EMAIL_ORIGIN is not an https:// origin",
         "core.E026"),
    )
    return [Error(f"PRODUCTION=True but {what}.", id=check_id) for broken, what, check_id in rules if broken]
