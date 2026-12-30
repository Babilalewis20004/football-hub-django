"""Small text rules shared by the inputs and logs of several apps."""
import traceback
from pathlib import PurePath

# Of one exception: its last calls, and how many of its causes.
OUTLINE_FRAMES, OUTLINE_CAUSES = 6, 4


def exception_outline(exc):
    """What failed, for a log: types, HTTP status and the last calls of an
    exception and its causes, on one line.

    Without the exceptions' own text, because the errors of a model provider
    or a validator can quote what a person wrote (ACA-LOG).
    """
    parts, seen = [], set()
    while exc is not None and id(exc) not in seen and len(parts) < OUTLINE_CAUSES:
        seen.add(id(exc))
        names = [type(exc).__name__]
        if isinstance(exc, BaseExceptionGroup):
            names += [type(inner).__name__ for inner in exc.exceptions[:3]]
        status = getattr(exc, "status_code", None)
        if type(status) is int:
            names.append(str(status))
        calls = traceback.extract_tb(exc.__traceback__)[-OUTLINE_FRAMES:]
        where = " > ".join(f"{PurePath(call.filename).name}:{call.lineno}" for call in calls)
        parts.append(" ".join(names) + (f" at {where}" if where else ""))
        exc = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    return "; from ".join(parts)


def storable(value):
    """`value` as PostgreSQL can store it; anything else ends in an error 500
    (N-28). Django's form fields see to that themselves; JSON bodies, sockets,
    raw POST values and what a model writes do not pass through one.

    U+0000 is dropped. JSON can also carry half of a character that takes two
    UTF-16 units, such as an emoji cut by a length limit: two halves that
    follow each other are joined, a single one becomes U+FFFD."""
    return value.replace("\x00", "").encode("utf-16", "surrogatepass").decode("utf-16", "replace")
