"""
Structured, sanitised account-security audit events (W1-B).

Every account-security change - password reset, recovery-address change,
authenticator enrollment, replacement, disablement, administrative MFA
reset, operator enrollment authorisation, break-glass - is recorded as an
AccountSecurityEvent row and mirrored to the `security` log.

Only identifiers, outcomes and a free-text reason are kept: never a
password, OTP code, recovery code, TOTP secret, token, grant or session key.
Free text is passed through `clean_text`, so it cannot forge log lines.
"""
import logging

from django.utils import timezone

from .models import AccountSecurityEvent
from .security import audit_name

security_logger = logging.getLogger("security")

SUCCESS = "success"
DENIED = "denied"
FAILED = "failed"

# Keys a caller may put in `detail`. Anything else is dropped, so a secret
# can never be added to an audit row by accident.
ALLOWED_DETAIL_KEYS = frozenset({
    "channel", "purpose", "sessions_ended", "devices_removed", "grants_revoked",
    "replaced_factor", "via", "count", "settle_hours", "notified_previous_address",
    "reason_code", "fields_changed",
})


def clean_text(value, limit=200):
    """Printable, single-line, bounded text for audit rows and log lines."""
    text = "".join(ch if ch.isprintable() else "?" for ch in str(value or ""))
    return text.strip()[:limit]


def _label(user):
    return audit_name(getattr(user, "username", "")) if user is not None else ""


def record(action, outcome, *, actor=None, actor_label="", target=None, ip=None, reason="", **detail):
    """Write one audit event and log it. `actor` / `target` are users (or
    None); `actor_label` names a non-user actor such as an operator."""
    safe_detail = {
        key: value for key, value in detail.items()
        if key in ALLOWED_DETAIL_KEYS and isinstance(value, (str, int, bool, type(None)))
    }
    event = AccountSecurityEvent.objects.create(
        occurred_at=timezone.now(),
        action=clean_text(action, 48),
        outcome=clean_text(outcome, 16),
        actor=actor if getattr(actor, "pk", None) else None,
        actor_label=clean_text(actor_label or _label(actor), 64),
        target=target if getattr(target, "pk", None) else None,
        target_label=clean_text(_label(target), 64),
        ip_address=ip or None,
        reason=clean_text(reason),
        detail=safe_detail,
    )
    security_logger.info(
        "Account security event: %s %s (actor '%s', target '%s', ip %s)",
        event.action, event.outcome, event.actor_label, event.target_label, ip or "-",
    )
    return event
