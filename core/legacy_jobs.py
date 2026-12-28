"""Read jobs left on the legacy pickle queue without unpickling them (W0-R2,
brief D).

RQ stored a job's data as zlib(pickle((func_name, instance, args, kwargs))).
pickle.loads on that runs whatever the payload says, so it is never called
here. parse_payload() walks the opcodes with pickletools and evaluates only
constants and tuple/list/dict construction; any opcode that imports, calls
or builds an object (GLOBAL, STACK_GLOBAL, REDUCE, BUILD, NEWOBJ, INST,
OBJ, EXT*, PERSID...) rejects the payload. The result is then checked
against core.jobs.ALLOWED_JOBS like any new job.
"""
import pickletools
import zlib

_MAX_PAYLOAD = 64 * 1024
_MARK = object()

_CONST = {
    "NONE": lambda arg: None,
    "NEWTRUE": lambda arg: True,
    "NEWFALSE": lambda arg: False,
}
_SCALAR_OPS = {
    "SHORT_BINUNICODE", "BINUNICODE", "BINUNICODE8", "UNICODE",
    "SHORT_BINSTRING", "BINSTRING", "STRING",
    "BININT", "BININT1", "BININT2", "INT", "LONG", "LONG1", "LONG4",
    "BINFLOAT", "FLOAT", "SHORT_BINBYTES", "BINBYTES", "BINBYTES8",
}
_IGNORED = {"PROTO", "FRAME", "MEMOIZE", "BINPUT", "LONG_BINPUT", "PUT", "STOP"}


class UnsafePayload(Exception):
    pass


def parse_payload(data):
    if not isinstance(data, (bytes, bytearray)) or len(data) > _MAX_PAYLOAD:
        raise UnsafePayload("missing or oversized payload")
    try:
        # Bounded: a compressed bomb cannot expand past the limit.
        data = zlib.decompressobj().decompress(bytes(data), _MAX_PAYLOAD + 1)
    except zlib.error:
        pass  # not compressed
    if len(data) > _MAX_PAYLOAD:
        raise UnsafePayload("oversized payload")
    stack, memo = [], {}
    try:
        ops = list(pickletools.genops(data))
    except Exception:  # noqa: BLE001 - malformed is simply not migratable
        raise UnsafePayload("malformed pickle") from None
    for opcode, arg, _pos in ops:
        name = opcode.name
        if name in _CONST:
            stack.append(_CONST[name](arg))
        elif name in _SCALAR_OPS:
            stack.append(arg)
        elif name in ("EMPTY_TUPLE",):
            stack.append(())
        elif name in ("EMPTY_LIST",):
            stack.append([])
        elif name in ("EMPTY_DICT",):
            stack.append({})
        elif name in ("TUPLE1", "TUPLE2", "TUPLE3"):
            n = int(name[-1])
            if len(stack) < n:
                raise UnsafePayload("stack underflow")
            items = tuple(stack[-n:])
            del stack[-n:]
            stack.append(items)
        elif name == "MARK":
            stack.append(_MARK)
        elif name in ("TUPLE", "LIST"):
            if _MARK not in stack:
                raise UnsafePayload("no mark")
            i = len(stack) - 1 - stack[::-1].index(_MARK)
            items = stack[i + 1:]
            del stack[i:]
            stack.append(tuple(items) if name == "TUPLE" else list(items))
        elif name in ("APPENDS", "SETITEMS"):
            if _MARK not in stack:
                raise UnsafePayload("no mark")
            i = len(stack) - 1 - stack[::-1].index(_MARK)
            items = stack[i + 1:]
            del stack[i:]
            target = stack[-1] if stack else None
            if name == "APPENDS" and isinstance(target, list):
                target.extend(items)
            elif name == "SETITEMS" and isinstance(target, dict) and len(items) % 2 == 0:
                target.update(zip(items[::2], items[1::2]))
            else:
                raise UnsafePayload("bad container op")
        elif name in ("APPEND", "SETITEM"):
            raise UnsafePayload("single-item container ops are not expected")
        elif name in ("BINGET", "LONG_BINGET", "GET"):
            raise UnsafePayload("memo references are not expected in a job tuple")
        elif name in _IGNORED:
            if name == "STOP":
                break
        else:
            raise UnsafePayload(f"opcode {name} is not allowed")
    del memo
    if len(stack) != 1 or not isinstance(stack[0], tuple) or len(stack[0]) != 4:
        raise UnsafePayload("not an RQ job tuple")
    func_name, instance, args, kwargs = stack[0]
    if not isinstance(func_name, str) or not isinstance(args, (tuple, list)) or not isinstance(kwargs, dict):
        raise UnsafePayload("not an RQ job tuple")
    return func_name, instance, tuple(args), kwargs
