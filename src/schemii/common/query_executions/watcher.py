"""One process-owned wakeup loop for durable query control, never per query."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
from itertools import islice
from dataclasses import dataclass
import logging
from threading import Condition, Thread
from uuid import UUID


@dataclass(frozen=True)
class Handle:
    id: str
    generation: UUID


@dataclass(frozen=True)
class Intent:
    stop: bool = False
    closed: tuple[str, ...] = ()


@dataclass(frozen=True)
class Observation:
    stopped: bool = False
    closed: tuple[str, ...] = ()
    finished: bool = False


class ControlWatcher:
    """Snapshot under a lock. Do all database and native work outside that lock."""

    def __init__(
        self,
        poll: Callable[[tuple[Handle, ...]], dict[Handle, Intent]],
        publish: Callable[[dict[Handle, Observation]], None],
    ):
        self._poll, self._publish = poll, publish
        self._active: OrderedDict[Handle, Callable[[Intent], Observation]] = (
            OrderedDict()
        )
        self._condition = Condition()
        self._closed = False
        self._thread: Thread | None = None

    def track(self, handle: Handle, visit: Callable[[Intent], Observation]) -> None:
        with self._condition:
            if self._closed or handle in self._active:
                raise RuntimeError("Invalid control registration")
            self._active[handle] = visit
            if self._thread is None:
                self._thread = Thread(
                    target=self._run, name="query-controls", daemon=True
                )
                self._thread.start()
            self._condition.notify()

    def forget(self, handle: Handle) -> None:
        """Remove a request after all its consumers have joined."""
        with self._condition:
            self._active.pop(handle, None)

    def _run(self) -> None:
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._closed or bool(self._active))
                if self._closed:
                    return
                # Keep an oversized cohort fair without unbounded SQL parameters.
                current = dict(islice(self._active.items(), 128))
                for handle in current:
                    self._active.move_to_end(handle)
            try:
                intents = self._poll(tuple(current))
            except Exception:
                logging.getLogger(__name__).warning(
                    "Control lookup lost, interrupting local work"
                )
                intents = {}
            changes = {}
            for handle, visit in current.items():
                try:
                    observed = visit(intents.get(handle, Intent(stop=True)))
                    if observed != Observation():
                        changes[handle] = observed
                except Exception:
                    logging.getLogger(__name__).error(
                        "Native control could not be observed"
                    )
            try:
                if changes:
                    self._publish(changes)
            except Exception:
                # Unacknowledged intents remain durable. No new operation is issued.
                logging.getLogger(__name__).warning(
                    "Control observation remains unconfirmed"
                )
            else:
                with self._condition:
                    for handle, observed in changes.items():
                        if observed.finished:
                            self._active.pop(handle, None)
            with self._condition:
                self._condition.wait_for(lambda: self._closed, timeout=0.25)

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._active.clear()
            self._condition.notify_all()
        if self._thread:
            self._thread.join()
