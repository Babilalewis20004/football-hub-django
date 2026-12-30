"""
Redaction of one-time account-recovery tokens from log output (W1-B-R1).

Password-reset, recovery-address and authenticator-enrollment links carry a
one-time token in their URL path. The views exchange it for a clean URL on
the first request (the token moves into the session), but that first request
line still reaches several logs: Daphne's access log, Django's request and
exception logs, CSP violation reports (document-uri / referrer) and anything
else that formats a URL. This module masks those tokens, and secret-looking
query parameters, wherever they appear in a log line - plain or URL-encoded -
and leaves the rest of the line intact so request and security logging stays
useful.

Used by:
  * every handler in settings.LOGGING (RedactingFilter);
  * config.daphne_server, Daphne's access log;
  * docker/nginx/default.conf mirrors the same patterns in nginx syntax.

No Django imports: logging is configured before the app registry is ready.
"""
import logging
import re

MASK = "[redacted]"

# A path separator, plain or URL-encoded (e.g. inside ?next=...).
_SEP = r"(?:/|%2[Ff])"
# One path segment, plain or URL-encoded.
_SEG = r"[^/\s?&#\"'%]+(?:%(?!2[Ff])[0-9A-Fa-f]{2}[^/\s?&#\"'%]*)*"

_PATH_PATTERNS = [
    # /password-reset/confirm/<uidb64>/<token>/ ; "set-password" is the clean URL.
    re.compile(
        rf"(?P<keep>{_SEP}password-reset{_SEP}confirm{_SEP}{_SEG}{_SEP})(?!set-password\b)(?P<secret>{_SEG})"
    ),
    # /users/recovery-address/verify/<token>/ and /approve/<token>/
    re.compile(rf"(?P<keep>{_SEP}recovery-address{_SEP}(?:verify|approve){_SEP})(?P<secret>{_SEG})"),
    # /users/2fa/enroll/<token>/ ; "confirm" is the clean URL.
    re.compile(rf"(?P<keep>{_SEP}2fa{_SEP}enroll{_SEP})(?!confirm\b)(?P<secret>{_SEG})"),
]

# Query parameters that may carry a secret.
_QUERY_PATTERN = re.compile(
    r"(?P<keep>[?&;](?:token|code|enrollment_code|key|secret|password|otp)=)(?P<secret>[^&#\s\"']*)",
    re.IGNORECASE,
)


def redact(text):
    """`text` with recovery tokens and secret query values masked."""
    if not text or not isinstance(text, str):
        return text
    for pattern in _PATH_PATTERNS:
        text = pattern.sub(lambda m: m.group("keep") + MASK, text)
    return _QUERY_PATTERN.sub(lambda m: m.group("keep") + MASK, text)


class RedactingFilter(logging.Filter):
    """Masks recovery tokens in a record's final message (and any formatted
    traceback) before a handler writes it. Never drops a record."""

    def filter(self, record):
        try:
            message = record.getMessage()
        except Exception:  # a broken record is logged as-is, never lost
            return True
        cleaned = redact(message)
        if cleaned != message:
            record.msg, record.args = cleaned, None
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = redact(record.exc_text)
        return True
