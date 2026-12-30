"""Log-forging protection (TM-10, AWS code review F7).

Line-based log files trust a newline to end an entry. A username, search
query or header containing CR/LF (or ANSI escapes, or bidi overrides that
reorder what an operator sees) could otherwise fake whole entries.
ControlCharacterFilter rewrites every record's final message with such
characters escaped as \\uXXXX, so one record is always exactly one line.
Formatted tracebacks (exc_text) keep their newlines: they come from the
interpreter, not from request data, and their content is masked by
config.log_redaction.

No Django imports: logging is configured before the app registry is ready.
"""
import logging
import re

_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\u200e\u200f\u202a-\u202e\u2066-\u2069]")


def escape_controls(text):
    if not isinstance(text, str):
        return text
    return _CONTROL.sub(lambda m: f"\\u{ord(m.group()):04x}", text)


class WithoutTraceback(logging.Filter):
    """For a logger whose records describe the caller's mistake, not ours:
    the line stays, the traceback behind it goes. Never drops a record."""

    def filter(self, record):
        record.exc_info = record.exc_text = None
        return True


class ControlCharacterFilter(logging.Filter):
    """Never drops a record; only rewrites its message when needed."""

    def filter(self, record):
        try:
            message = record.getMessage()
        except Exception:  # a broken record is logged as-is, never lost
            return True
        cleaned = escape_controls(message)
        if cleaned != message:
            record.msg, record.args = cleaned, None
        return True
