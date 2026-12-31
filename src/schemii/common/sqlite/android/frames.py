"""Private Android v1 stream framing and lossless SQLite scalar values."""

from __future__ import annotations

import base64
import json
import math
import re
import socket
import struct
from typing import NoReturn

MAX_FRAME = 8 * 1024 * 1024
MAX_INTEGER = (1 << 53) - 1
MAX_VALUE = 64 * 1024
_MAX_DEPTH = 64
_PREFIX = struct.Struct(">I")
_DOUBLE = struct.Struct(">d")
_SURROGATE = re.compile(r"[\ud800-\udfff]")


class ProtocolError(ValueError):
    """Fatal wire error. The session must discard the channel."""


def _length(prefix: bytes | bytearray) -> int:
    if len(prefix) != _PREFIX.size:
        raise ProtocolError("Incomplete frame header")
    (size,) = _PREFIX.unpack(prefix)
    if not 0 < size <= MAX_FRAME:
        raise ProtocolError("Invalid frame length")
    return size


def _unique(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ProtocolError("Duplicate JSON field")
    return result


def _reject_number(token: str) -> NoReturn:
    raise ProtocolError("Invalid JSON number")


def _integer(token: str) -> int:
    # Bound decimal conversion even on interpreters without a digit limit.
    if token == "-0" or len(token) > 17:
        raise ProtocolError("Invalid JSON integer")
    return int(token)


def _validate(value: object, remaining: int, depth: int = 0) -> int:
    """Check both directions, charging a lower bound before serializing a tree."""
    if remaining < 1:
        raise ProtocolError("Oversized frame")
    if type(value) is str:
        if len(value) > remaining or _SURROGATE.search(value):
            raise ProtocolError("Invalid JSON string")
        return remaining - len(value) - 2
    if value is None or type(value) is bool:
        return remaining - 4
    if type(value) is int and -MAX_INTEGER <= value <= MAX_INTEGER:
        return remaining - len(str(value))
    if depth >= _MAX_DEPTH:
        raise ProtocolError("Excessive JSON nesting")
    remaining -= 2
    if type(value) is dict:
        for key, child in value.items():
            if type(key) is not str:
                raise ProtocolError("Invalid JSON key")
            remaining = _validate(key, remaining, depth + 1)
            remaining = _validate(child, remaining, depth + 1)
    elif type(value) is list:
        for child in value:
            remaining = _validate(child, remaining, depth + 1)
    else:
        raise ProtocolError("Invalid JSON value")
    return remaining


def _document(value: object) -> dict:
    if type(value) is not dict:
        raise ProtocolError("Expected a JSON object")
    if _validate(value, MAX_FRAME) < 0:
        raise ProtocolError("Oversized frame")
    return value


def encode_frame(document: dict) -> bytes:
    body = json.dumps(
        _document(document), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    if len(body) > MAX_FRAME:
        raise ProtocolError("Oversized frame")
    return _PREFIX.pack(len(body)) + body


def _decode(body: bytes | bytearray) -> dict:
    # Pass text to loads. Its byte input mode also accepts BOMs and UTF-16/32.
    try:
        value = json.loads(
            body.decode("utf-8"),
            object_pairs_hook=_unique,
            parse_int=_integer,
            parse_float=_reject_number,
            parse_constant=_reject_number,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        raise ProtocolError("Invalid JSON frame") from None
    return _document(value)


def decode_frame(frame: bytes) -> dict:
    """Decode exactly one complete frame, with no trailing bytes."""
    if type(frame) is not bytes:
        raise ProtocolError("Expected frame bytes")
    size = _length(frame[: _PREFIX.size])
    if len(frame) != _PREFIX.size + size:
        raise ProtocolError("Frame length mismatch")
    return _decode(frame[_PREFIX.size :])


def _read(sock: socket.socket, size: int) -> bytearray:
    data = bytearray(size)
    view = memoryview(data)
    while view:
        # On Linux/Android a zero control buffer makes the kernel discard and
        # close all SCM_RIGHTS descriptors without installing any in this process.
        # recvmsg still reports MSG_CTRUNC, including on a fragmented body.
        count, _, flags, _ = sock.recvmsg_into([view], 0)
        if flags & (socket.MSG_CTRUNC | socket.MSG_TRUNC):
            raise ProtocolError("Unexpected control data or truncated message")
        if not count:
            raise ProtocolError("Unexpected end of stream")
        view = view[count:]
    return data


def receive_frame(sock: socket.socket) -> dict:
    """Read one frame from a connected local stream without consuming the next."""
    size = _length(_read(sock, _PREFIX.size))
    return _decode(_read(sock, size))


def _text(value: str) -> str:
    if (
        len(value) > MAX_VALUE
        or _SURROGATE.search(value)
        or len(value.encode()) > MAX_VALUE
    ):
        raise ProtocolError("Invalid text value")
    return value


def pack_value(value: object) -> list:
    if value is None:
        return ["null"]
    if type(value) is bool:
        return ["bool", value]
    if type(value) is str:
        return ["text", _text(value)]
    if type(value) is bytes and len(value) <= MAX_VALUE:
        return ["blob", base64.b64encode(value).decode("ascii")]
    if type(value) is int and -(1 << 63) <= value < 1 << 63:
        return ["integer", str(value)]
    if type(value) is float and math.isfinite(value):
        return ["real", _DOUBLE.pack(value).hex()]
    raise ProtocolError("Invalid scalar value")


def unpack_value(tagged: object) -> None | bool | bytes | str | int | float:
    if type(tagged) is not list or not tagged or type(tagged[0]) is not str:
        raise ProtocolError("Invalid scalar tag")
    tag = tagged[0]
    if tag == "null" and len(tagged) == 1:
        return None
    if len(tagged) != 2:
        raise ProtocolError("Invalid scalar arity")
    payload = tagged[1]
    if tag == "bool" and type(payload) is bool:
        return payload
    if type(payload) is not str:
        raise ProtocolError("Invalid scalar payload")
    if tag == "text":
        return _text(payload)
    if tag == "integer" and re.fullmatch(r"0|-?[1-9][0-9]{0,18}", payload):
        number = int(payload)
        if -(1 << 63) <= number < 1 << 63:
            return number
    if tag == "real" and re.fullmatch(r"[0-9a-f]{16}", payload):
        (real,) = _DOUBLE.unpack(bytes.fromhex(payload))
        if math.isfinite(real):
            return real
    if tag == "blob" and len(payload) <= 4 * ((MAX_VALUE + 2) // 3):
        try:
            blob = base64.b64decode(payload, validate=True)
        except ValueError:
            raise ProtocolError("Invalid blob encoding") from None
        # validate=True alone accepts nonzero padding bits.
        if pack_value(blob) == tagged:
            return blob
    raise ProtocolError("Invalid scalar payload")
