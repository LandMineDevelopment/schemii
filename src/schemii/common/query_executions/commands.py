"""Single-use admission for stream, page, form download or command Stop."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from threading import Lock
from typing import Any
from uuid import UUID, uuid4

from schemii.common.backends.errors import ConsoleCancelledError
from .cancellation import QueryCancellationRegistry, check_query_stop, cancellable_query
from .errors import ConsoleServiceError
from .watcher import ControlWatcher, Handle, Intent, Observation


def _absent():
    return ConsoleServiceError(
        404, "control_unavailable", "The request control was not found."
    )


@dataclass
class _Row:
    id: str
    actor: str
    action: str
    expires_at: datetime
    runtime_id: UUID | None = None
    generation: UUID | None = None
    requested_at: datetime | None = None
    observed_at: datetime | None = None
    finished_at: datetime | None = None
    outcome: str | None = None

    def finish(self, now, outcome):
        self.finished_at, self.outcome = now, outcome
        self.expires_at = now + timedelta(minutes=5)


def _busy():
    return ConsoleServiceError(
        429, "control_capacity", "Finish an active request before starting another."
    )


class Commands:
    """Share the same state transitions for single-server and durable coordination."""

    def __init__(
        self,
        *,
        transaction: Callable[[], AbstractContextManager[Any]] | None = None,
        runtime_id: UUID | None = None,
        epoch: int | None = None,
        watcher: ControlWatcher | None = None,
    ):
        self._runtime = runtime_id or uuid4()
        self._epoch = epoch
        self._tx = transaction
        self._watcher = watcher
        self._rows: dict[str, _Row] = {}
        self._lock = Lock()
        self._callbacks = QueryCancellationRegistry()

    def reserve(self, actor: str, action: str) -> str:
        key = "ctl_" + uuid4().hex
        if self._tx is None:
            with self._lock:
                now = datetime.now(timezone.utc)
                self._rows = {k: r for k, r in self._rows.items() if r.expires_at > now}
                if (
                    len(self._rows) >= 16384
                    or sum(
                        r.actor == actor and not r.outcome for r in self._rows.values()
                    )
                    >= 64
                ):
                    raise _busy()
                self._rows[key] = _Row(key, actor, action, now + timedelta(seconds=90))
        else:
            with self._tx() as c:
                c.execute("""DELETE FROM metadata.query_controls WHERE id IN
                          (SELECT id FROM metadata.query_controls WHERE expires_at<=clock_timestamp()
                           ORDER BY expires_at LIMIT 128 FOR UPDATE SKIP LOCKED)""")
                c.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 75))", (actor,)
                )
                c.execute(
                    """INSERT INTO metadata.query_controls(id,actor,action,expires_at)
                           SELECT %s,%s,%s,clock_timestamp()+interval '90 seconds'
                           WHERE (SELECT count(*) FROM metadata.query_controls
                                  WHERE actor=%s AND finished_at IS NULL AND expires_at>clock_timestamp())<64
                           RETURNING id""",
                    (key, actor, action, actor),
                )
                if not c.fetchone():
                    raise _busy()
        return key

    @contextmanager
    def _access(self, actor: str, key: str, *, change: bool = False):
        if self._tx is None:
            with self._lock:
                now = datetime.now(timezone.utc)
                item = self._rows.get(key)
                if item is None or item.actor != actor or item.expires_at <= now:
                    raise _absent()
                yield item, now, False
            return
        with self._tx() as c:
            c.execute(
                """SELECT q.*,clock_timestamp() AS moment, q.runtime_id IS NOT NULL AND
                       q.finished_at IS NULL AND NOT EXISTS (
                         SELECT 1 FROM metadata.app_members m
                         WHERE m.incarnation=q.runtime_id AND m.epoch=%s
                           AND m.state IN ('ready','draining') AND m.expires_at>clock_timestamp()
                       ) AS lost
                       FROM metadata.query_controls q WHERE q.actor=%s AND q.id=%s
                       AND q.expires_at>clock_timestamp()"""
                + (" FOR UPDATE" if change else ""),
                (self._epoch, actor, key),
            )
            data = c.fetchone()
            if not data:
                raise _absent()
            now, lost = data.pop("moment"), data.pop("lost")
            item = _Row(**data)
            yield item, now, lost
            if change:
                c.execute(
                    """UPDATE metadata.query_controls SET runtime_id=%s,generation=%s,requested_at=%s,
                            observed_at=%s,finished_at=%s,outcome=%s,expires_at=%s WHERE id=%s""",
                    (
                        item.runtime_id,
                        item.generation,
                        item.requested_at,
                        item.observed_at,
                        item.finished_at,
                        item.outcome,
                        item.expires_at,
                        key,
                    ),
                )

    def status(self, actor: str, key: str, *, stop: bool = False) -> str:
        with self._access(actor, key, change=stop) as (item, now, lost):
            if lost:
                return "unconfirmed"
            if stop and not item.outcome:
                item.requested_at = item.requested_at or now
                if item.runtime_id is None:
                    # Cannot be consumed after this transaction commits.
                    item.observed_at = now
                    item.finish(now, "confirmed")
            state = item.outcome or ("requested" if item.requested_at else "active")
        if stop and state == "requested" and item.runtime_id == self._runtime:
            self._callbacks.cancel(actor, key, str(item.generation))
        return state

    def claim(self, actor: str, key: str, action: str) -> Live:
        generation = uuid4()
        with self._access(actor, key, change=True) as (item, now, lost):
            if item.action != action:
                raise _absent()
            if lost or item.runtime_id or item.requested_at or item.outcome:
                raise ConsoleServiceError(
                    409,
                    "control_consumed",
                    "The request is stopped or has already started.",
                )
            item.runtime_id, item.generation = self._runtime, generation
            item.expires_at = now + timedelta(hours=6)
        return Live(self, actor, Handle(key, generation))


_current: ContextVar[Live | None] = ContextVar("request_control", default=None)


def registered(cancel, status, *, delivery=False):
    """Remember only the request's receipt, including a not-yet-run background job."""
    live = _current.get()
    if live is not None:
        live.cancel, live.status, live.delivery = cancel, status, delivery


def upload_outcome(*, accepted: bool):
    """A signal cannot revoke acknowledgement or resolve an ambiguous write."""
    live = _current.get()
    if live:
        live.accepted = accepted
        live.uncertain = not accepted


@contextmanager
def interruptible(cancel):
    live = _current.get()

    def stop():
        cancel()
        if live:
            live.stopped = True

    try:
        with cancellable_query(stop):
            yield
    except ConsoleCancelledError:
        if live:
            live.stopped = True
        raise


def checkpoint():
    """Call outside pins, before dispatch and after waits or native work."""
    live = _current.get()
    if live:
        live.check()


@dataclass
class Live:
    controls: Commands
    actor: str
    handle: Handle
    stopped: bool = False
    uncertain: bool = False
    completed: bool = False
    accepted: bool = False
    delivery: bool = False
    cancel: Callable | None = None
    status: Callable | None = None

    def _observe(self, intent: Intent):
        if intent.stop:
            self.controls._callbacks.cancel(
                self.actor, self.handle.id, str(self.handle.generation)
            )
        return Observation()

    def _match(self, item, lost):
        return (
            not lost
            and not item.outcome
            and item.runtime_id == self.controls._runtime
            and item.generation == self.handle.generation
        )

    def check(self):
        if self.uncertain or self.stopped:
            raise ConsoleCancelledError()
        try:
            with self.controls._access(self.actor, self.handle.id) as (item, _, lost):
                if not self._match(item, lost):
                    self.uncertain = True
                elif item.requested_at:
                    self.stopped = True
        except Exception:
            self.uncertain = True
        if self.uncertain or self.stopped:
            raise ConsoleCancelledError()

    @contextmanager
    def listen(self):
        watcher = self.controls._watcher
        token = _current.set(self)
        try:
            with self.controls._callbacks.scope(
                self.actor, self.handle.id, str(self.handle.generation)
            ):
                if watcher:
                    watcher.track(self.handle, self._observe)
                try:
                    yield
                finally:
                    if watcher:
                        watcher.forget(self.handle)
                    # A cancelled driver can exit via an error response, with no
                    # more frames to checkpoint. Inspect this exact scope on join.
                    try:
                        check_query_stop()
                    except ConsoleCancelledError:
                        self.stopped = True
        finally:
            _current.reset(token)

    def finish(self, dispatched=True):
        # Run only after the producer and every registered signal have joined.
        # No other metadata checkout while the command row is locked.
        try:
            if not self.completed and self.cancel:
                self.cancel()
            if (
                self.status
                and self.controls.status(self.actor, self.handle.id) == "requested"
            ):
                status = self.status()
                if status == "cancelled":
                    self.stopped, self.completed = True, False
                # A completed source query can still have unsent rows. Only
                # the joined HTTP response proves that delivery completed.
                elif status == "succeeded" and not self.delivery:
                    self.completed = True
                elif status in {"reserved", "running", "uncertain"}:
                    self.uncertain, self.completed = True, False
        except ConsoleServiceError:
            self.uncertain, self.completed = True, False
        with self.controls._access(self.actor, self.handle.id, change=True) as (
            item,
            now,
            lost,
        ):
            if not self._match(item, lost):
                return
            outcome = "unconfirmed"
            if not dispatched:
                item.observed_at = now
                outcome = "confirmed"
            elif self.accepted or self.completed:
                outcome = "completed"
            elif item.requested_at and self.stopped and not self.uncertain:
                item.observed_at = now
                outcome = "confirmed"
            item.finish(now, outcome)
