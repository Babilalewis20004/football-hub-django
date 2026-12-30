"""
Login-attempt auditing, lockout helpers and client-address resolution.

Throttling itself (per-account lockout and the per-source limit) lives in
users.throttle, whose counters are updated atomically. This module keeps the
LoginAttempt audit trail, the user-facing messages and the helpers the login
views share.

Lockout is keyed on the submitted username (its canonical form,
users.usernames) rather than on whether it maps to a real CustomUser, so
nonexistent usernames lock out the same way real ones do - the response is
identical either way, so it can't be used to enumerate valid accounts.
"""
import ipaddress
import logging
import math
import socket
import time
from datetime import timedelta

from django.conf import settings
from django.utils.http import url_has_allowed_host_and_scheme

from . import throttle
from .models import LoginAttempt
from .usernames import printable_username

security_logger = logging.getLogger("security")

MAX_FAILED_ATTEMPTS = getattr(settings, "LOGIN_MAX_FAILED_ATTEMPTS", 5)
LOCKOUT_DURATION = timedelta(minutes=getattr(settings, "LOGIN_LOCKOUT_MINUTES", 2))
CAPTCHA_AFTER_ATTEMPTS = getattr(settings, "LOGIN_CAPTCHA_AFTER_ATTEMPTS", 2)

LOCKOUT_MESSAGE_TEMPLATE = (
    "Too many failed login attempts. This account has been temporarily "
    "locked for security reasons. Please try again in {minutes} minute(s)."
)
SOURCE_LOCKOUT_MESSAGE_TEMPLATE = (
    "Too many failed login attempts from your network. Please try again in "
    "{minutes} minute(s)."
)


# Failed attempts in which no password was checked: a wrong CAPTCHA, or a
# submission refused because the account or source was already locked. They
# stay in the audit trail but never touch the throttle counters - otherwise
# anyone could keep any account locked without solving a single CAPTCHA, or
# push the unlock time back by hammering a locked account.
NO_CREDENTIAL_CHECK_REASONS = (
    "captcha_failed",
    "admin_captcha_failed",
    "locked_out",
    "admin_locked_out",
)


# --- client address ----------------------------------------------------------

# A proxy name's answer is reused for this long. Short, because a proxy that
# is removed or recreated leaves its old address trusted until the next
# lookup.
_PROXY_CACHE_SECONDS = 10
# A peer that isn't in the cached set may be a proxy that was just recreated
# with a new address: look the names up again, but at most this often.
_PROXY_MISS_REFRESH_SECONDS = 5
_proxy_cache = {"expires": 0.0, "spec": None, "networks": (), "resolved_at": 0.0, "has_names": False}


def _normalise_ip(value):
    """`value` as a canonical IP string, or None if it isn't exactly one IP
    address (a list such as "1.2.3.4, 5.6.7.8" is rejected)."""
    try:
        address = ipaddress.ip_address((value or "").strip())
    except ValueError:
        return None
    if address.version == 6 and address.ipv4_mapped:
        address = address.ipv4_mapped
    return str(address)


def _trusted_proxy_networks(force=False):
    """settings.TRUSTED_PROXY_IPS as networks. Entries may be addresses,
    CIDR ranges or host names (e.g. the Compose service name "nginx");
    names are resolved at most every _PROXY_CACHE_SECONDS (or when
    `force`d).

    A name that fails to resolve is trusted at nothing until a later lookup
    succeeds (retried after _PROXY_MISS_REFRESH_SECONDS). Docker's DNS
    answers a removed container with the same "temporary failure" as a
    real outage, so keeping the old answer would leave the old address
    trusted for whoever is given it next. Failing closed only means
    requests are attributed to the proxy's own address meanwhile."""
    spec = getattr(settings, "TRUSTED_PROXY_IPS", ())
    if isinstance(spec, str):
        spec = [part.strip() for part in spec.split(",")]
    spec = tuple(part for part in spec if part)

    cache = _proxy_cache
    if not force and cache["spec"] == spec and time.monotonic() < cache["expires"]:
        return cache["networks"]

    networks, has_names, failed = [], False, False
    for entry in spec:
        try:
            networks.append(ipaddress.ip_network(entry, strict=False))
            continue
        except ValueError:
            has_names = True
        try:
            infos = socket.getaddrinfo(entry, None, proto=socket.IPPROTO_TCP)
        except OSError:
            security_logger.warning(
                "Trusted proxy host %r could not be resolved; not trusting it until it is", entry,
            )
            failed = True
            continue
        for info in infos:
            address = _normalise_ip(info[4][0])
            if address:
                networks.append(ipaddress.ip_network(address))

    now = time.monotonic()
    ttl = _PROXY_MISS_REFRESH_SECONDS if failed else _PROXY_CACHE_SECONDS
    cache.update(
        spec=spec, networks=tuple(set(networks)), expires=now + ttl,
        resolved_at=now, has_names=has_names,
    )
    return cache["networks"]


def _is_trusted_proxy(peer):
    if not peer:
        return False
    address = ipaddress.ip_address(peer)
    if any(address in network for network in _trusted_proxy_networks()):
        return True
    cache = _proxy_cache
    if cache["has_names"] and time.monotonic() - cache["resolved_at"] >= _PROXY_MISS_REFRESH_SECONDS:
        return any(address in network for network in _trusted_proxy_networks(force=True))
    return False


def get_client_ip(request):
    """
    The client's address, for throttling and the audit log.

    By default the TCP peer (REMOTE_ADDR), which can't be forged. Behind a
    reverse proxy that is the proxy itself, so settings.CLIENT_IP_HEADER can
    name a header the proxy *overwrites* with the real peer - in production
    Nginx sets X-Real-IP to $remote_addr (docker/nginx/default.conf).

    The header is honoured only on requests whose peer is listed in
    settings.TRUSTED_PROXY_IPS, and only if it holds exactly one valid
    address; otherwise anyone able to reach the application directly could
    pick their own address, dodging the per-source limit or blaming someone
    else in the audit log. X-Forwarded-For is never used: Nginx appends to
    it, so its first entry is whatever the client chose to send.
    """
    peer = _normalise_ip(request.META.get("REMOTE_ADDR"))
    header = getattr(settings, "CLIENT_IP_HEADER", "")
    if header and _is_trusted_proxy(peer):
        raw = request.META.get(header, "")
        client = _normalise_ip(raw)
        if client:
            return client
        if raw:
            security_logger.warning(
                "Ignoring malformed %s from trusted proxy %s", header, peer,
            )
    return peer


def audit_name(username):
    """A submitted username made safe for a log line: control characters
    replaced, length bounded."""
    text = "".join(ch if ch.isprintable() else "?" for ch in (username or "")[:64])
    return text + ("..." if username and len(username) > 64 else "")


# --- audit trail and lockout helpers ----------------------------------------

def record_attempt(username, ip_address, successful, reason=""):
    return LoginAttempt.objects.create(
        username=printable_username(username),
        ip_address=ip_address,
        successful=successful,
        reason=reason,
    )


def check_lockout(username):
    """
    Returns (is_locked, unlock_at) for the account name. `unlock_at` is None
    when not locked. (The per-source limit is in users.throttle.status.)
    """
    state = throttle.status(username)
    if state.locked_scope == throttle.ACCOUNT:
        return True, state.unlock_at
    return False, None


def requires_captcha(username):
    """
    Whether the next login attempt for `username` must include a valid
    CAPTCHA: after LOGIN_CAPTCHA_AFTER_ATTEMPTS failures, and after any
    recent lockout. Kicks in before the account locks out, so a human gets
    a chance to prove they're human before being locked out entirely.
    """
    return throttle.status(username).captcha_required


def throttle_message(scope, unlock_at):
    if scope == throttle.SOURCE:
        return SOURCE_LOCKOUT_MESSAGE_TEMPLATE.format(minutes=minutes_remaining(unlock_at))
    return lockout_message(unlock_at)


def safe_next_url(request, candidate):
    """
    `candidate` if it's a safe, same-site relative URL to redirect to after
    login (or after the 2FA step that follows it), otherwise None. Never
    redirect straight to a user-supplied URL unchecked - that's an
    open-redirect vector (e.g. ?next=https://evil.example.com). Text without
    a slash is no address: redirect() would look for a view of that name.
    """
    if candidate and "/" in candidate and url_has_allowed_host_and_scheme(
        url=candidate,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return candidate
    return None


def minutes_remaining(unlock_at):
    return max(1, math.ceil((unlock_at - throttle.now()).total_seconds() / 60))


def lockout_message(unlock_at):
    return LOCKOUT_MESSAGE_TEMPLATE.format(minutes=minutes_remaining(unlock_at))
