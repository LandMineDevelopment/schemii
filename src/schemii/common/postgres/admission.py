"""Short-lived authorization for synchronous, driver-bound discovery calls."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from weakref import ReferenceType, ref

from schemii.common.connections.models import ResolvedPostgresConnection

Check = Callable[[], None]
# Direct catalog clients and bound adapters pass the same resolved object.
# Never key authority by profile ID, or keep a credential alive through a task.
_checks: ContextVar[
    tuple[tuple[ReferenceType[ResolvedPostgresConnection], Check], ...]
] = ContextVar("postgres_admission_checks", default=())


@contextmanager
def admission_scope(
    connection: ResolvedPostgresConnection, check: Check
) -> Iterator[None]:
    token = _checks.set((*_checks.get(), (ref(connection), check)))
    try:
        yield
    finally:
        _checks.reset(token)


def admission_check(connection: ResolvedPostgresConnection) -> Check | None:
    for target, check in reversed(_checks.get()):
        if target() is connection:
            return check
    return None
