"""One absolute deadline and sticky cancellation across waits and delivery."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from math import isfinite
from threading import Event, Lock
from time import monotonic

from .files import SnapshotReadError


class ReadCancellation:
    """Interrupt only the current lease, including cancellation before attach."""

    def __init__(self) -> None:
        self._stopped = Event()
        self._lock = Lock()
        self._interrupt: Callable[[], None] | None = None

    @property
    def cancelled(self) -> bool:
        return self._stopped.is_set()

    def cancel(self) -> None:
        with self._lock:
            if not self.cancelled:
                self._stopped.set()
                if self._interrupt is not None:
                    self._interrupt()

    @contextmanager
    def attach(self, interrupt: Callable[[], None]) -> Iterator[None]:
        with self._lock:
            if self._interrupt is not None:
                raise SnapshotReadError("snapshot_busy")
            if self.cancelled:
                interrupt()
            self._interrupt = interrupt
        try:
            yield
        finally:
            # Closing or reusing the native lease must wait for an in-flight stop.
            with self._lock:
                self._interrupt = None


@dataclass(frozen=True, slots=True)
class ReadBudget:
    deadline: float
    cancel: ReadCancellation

    @classmethod
    def start(
        cls, deadline: float | None = None, cancel: ReadCancellation | None = None
    ) -> ReadBudget:
        if (
            deadline is not None
            and type(deadline) is not int
            and (type(deadline) is not float or not isfinite(deadline))
        ):
            raise SnapshotReadError("snapshot_timeout")
        limit = monotonic() + 10.0
        budget = cls(
            limit if deadline is None else min(limit, deadline),
            cancel if cancel is not None else ReadCancellation(),
        )
        budget.check()
        return budget

    def check(self) -> None:
        if self.cancel.cancelled:
            raise SnapshotReadError("snapshot_cancelled")
        if monotonic() >= self.deadline:
            raise SnapshotReadError("snapshot_timeout")
