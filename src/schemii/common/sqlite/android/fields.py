"""Common v1 field checks. Do not coerce JSON values across types."""

from __future__ import annotations

import re
from typing import TypeGuard

from .frames import MAX_INTEGER, ProtocolError


def require(condition: object) -> None:
    if not condition:
        raise ProtocolError("Invalid owner message")


def fields(obj: object, *names: str) -> None:
    require(type(obj) is dict and obj.keys() == set(names))


def digest(value: object) -> TypeGuard[str]:
    return type(value) is str and re.fullmatch("[0-9a-f]{64}", value) is not None


def integer(value: object, low: int = 1, high: int = MAX_INTEGER) -> TypeGuard[int]:
    return type(value) is int and low <= value <= high


def resource(value: object) -> TypeGuard[str]:
    return (
        type(value) is str
        and re.fullmatch("(snapshot|writable)_[0-9a-f]{32}", value) is not None
    )
