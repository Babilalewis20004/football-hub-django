"""Structured security events (TM-10, TM-13; brief E).

    emit("post.publish", "success", actor=request.user, request=request, post_id=7)

writes one JSON object to the `security` logger:

    {"event": "post.publish", "event_id": "...", "outcome": "success",
     "actor_id": 3, "actor": "editor1", "target_id": null, "request_id": "...",
     "ip": "198.51.100.7", "fields": {"post_id": 7}}

* `event` must be a registered name (EVENTS) - stable identifiers that
  alerting can match on; an unknown name is a programming error.
* Field values are restricted to str/int/bool/None, strings are bounded and
  control characters escaped, and any key that looks like a credential
  (password, token, code, otp, secret, cookie, session, key, seed) is
  dropped, so a secret cannot be logged by accident. Message bodies (chat,
  assistant, comments) are never passed here; callers pass ids and lengths.
* Account-security changes are also stored in the database by
  users.audit.record (AccountSecurityEvent); this module is the log-side
  event stream for everything else.
"""
import json
import logging
import re
import uuid

from .request_context import current_request_id

logger = logging.getLogger("security")

SUCCESS = "success"
DENIED = "denied"
FAILED = "failed"

EVENTS = frozenset({
    # editorial workflow (B)
    "post.create", "post.update", "post.submit", "post.withdraw", "post.approve",
    "post.request_changes", "post.publish", "post.unpublish", "post.delete", "post.edit_denied",
    "post.transition_denied", "comment.create", "comment.delete", "comment.rate_limited",
    # privileged access (A)
    "admin.user_change", "admin.user_delete", "admin.password_change", "admin.group_change",
    "admin.denied", "admin.fresh_mfa_required", "admin.reauth", "admin.role_escalation_refused",
    "roles.reconcile",
    "account.delete", "account.delete_refused",
    # chat and support (F)
    "chat.claim", "chat.access_denied", "chat.close", "chat.socket_policy", "chat.socket_quota",
    "chat.supervisor_view",
    # assistant (G, H)
    "assistant.handoff", "assistant.handoff_refused", "assistant.budget_refused",
    "assistant.reservation_expired", "assistant.unpriced_model", "assistant.reconcile",
    # audit records and private conversations: retention, and what a superuser deletes (E)
    "audit.prune", "conversation.prune", "admin.record_delete",
    # jobs and outbox (D)
    "job.refused", "job.legacy_migrated", "outbox.failed", "outbox.unclear", "outbox.retry", "outbox.settle",
    # uploads and inputs (C)
    "upload.rejected", "request.rate_limited",
    # MFA secrets (K)
    "mfa.secret_unreadable", "mfa.secrets_migrate", "mfa.secrets_rotate",
    "mfa.storage_unavailable", "mfa.key_state",
    # availability of the limits themselves, last superuser, budget (RFR-1)
    "limit.degraded", "admin.last_superuser_refused", "assistant.usage_adjusted",
})

_SENSITIVE_KEY = re.compile(r"pass|token|code|otp|secret|cookie|session|key|seed|pepper", re.IGNORECASE)
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\u200e\u200f\u202a-\u202e\u2066-\u2069]")


def _escape(text, limit):
    text = str(text)[:limit]
    return _CONTROL.sub(lambda m: f"\\u{ord(m.group()):04x}", text)


def _clean_fields(fields):
    clean = {}
    for key, value in fields.items():
        if _SENSITIVE_KEY.search(key):
            continue
        if isinstance(value, str):
            value = _escape(value, 200)
        elif not isinstance(value, (int, bool, type(None))):
            continue
        clean[_escape(key, 40)] = value
    return clean


def _user_parts(user):
    if user is None or not getattr(user, "is_authenticated", False):
        return None, ""
    return user.pk, _escape(getattr(user, "username", ""), 64)


def emit(event, outcome, *, actor=None, target=None, request=None, ip=None, **fields):
    if event not in EVENTS:
        raise ValueError(f"unregistered security event {event!r}")
    if ip is None and request is not None:
        from users.security import get_client_ip

        ip = get_client_ip(request)
    actor_id, actor_name = _user_parts(actor if actor is not None else getattr(request, "user", None))
    target_id, target_name = _user_parts(target)
    record = {
        "event": event,
        "event_id": uuid.uuid4().hex,
        "outcome": _escape(outcome, 16),
        "actor_id": actor_id,
        "actor": actor_name,
        "target_id": target_id,
        "target": target_name,
        "request_id": getattr(request, "request_id", "") or current_request_id(),
        "ip": ip or "",
        "fields": _clean_fields(fields),
    }
    level = logging.WARNING if outcome in (DENIED, FAILED) else logging.INFO
    logger.log(level, "security_event %s", json.dumps(record, sort_keys=True, ensure_ascii=True))
    return record
