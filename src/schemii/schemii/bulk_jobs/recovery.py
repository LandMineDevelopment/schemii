"""Owner-local Stop delivery and bounded recovery of expired bulk attempts."""

from threading import Event, Thread
from time import monotonic
from uuid import UUID
import logging

from psycopg.errors import LockNotAvailable

from . import claims
from .claims import changed, coordinates, single
from .repository import _interrupt


class Recovery:
    def __init__(self, service, serving):
        self.service = service
        self.serving = serving
        self.ledger = service.ledger
        self.store = service.repository
        self.control = self.ledger.control if self.ledger else self.store.factory
        self.closed = Event()
        self.thread = None
        self.after = None

    def start(self):
        if self.control and self.service.workers.slots and not self.thread:
            self.thread = Thread(target=self._run, name="bulk-watch", daemon=True)
            self.thread.start()

    def close(self):
        self.closed.set()
        if self.thread:
            self.thread.join()

    def guard(self, cursor, *, role="bulk", existing=False):
        if not existing:
            cursor.execute("SET LOCAL lock_timeout = '75ms'")
        if self.ledger:
            self.ledger.require_live()
            self.ledger.owner.guard(cursor, role=role, existing=existing)
        else:
            single(cursor, self.serving)

    def _run(self):
        next_scan = 0.0
        while not self.closed.wait(0.25):
            with self.service.lock:
                watched = {
                    key: claim
                    for key, (signal, claim) in self.service.active.items()
                    if not signal.is_set()
                }
            try:
                self.deliver(watched)
            except Exception as error:
                # A lost control connection must stop only the observed attempts.
                for key in watched:
                    self.service.interrupt(key)
                logging.getLogger(__name__).warning(
                    "Bulk controls unavailable (%s)", type(error).__name__
                )
            if monotonic() >= next_scan and not self.service.closed:
                try:
                    self.sweep()
                except Exception as error:
                    logging.getLogger(__name__).warning(
                        "Bulk recovery unavailable (%s)", type(error).__name__
                    )
                next_scan = monotonic() + 1

    def deliver(self, watched):
        """Batch this incarnation's active IDs. Persisted Stop is level-triggered."""
        active = {UUID(key[2]): key for key in watched}
        due = []
        if not active:
            return
        with self.store._cursor(self.control) as cursor:
            self.guard(cursor, existing=True)
            owner = self.ledger.ref.incarnation if self.ledger else None
            cursor.execute(
                """
                SELECT c.attempt,
                       c.expires_at<=clock_timestamp()+make_interval(secs=>%s) AS due
                FROM schemii.bulk_claims c
                JOIN schemii.bulk_jobs j ON c.job_id=j.id
                LEFT JOIN metadata.permit_grants g ON g.generation=c.generation AND g.operation=c.attempt
                WHERE c.attempt=ANY(%s) AND c.expires_at>clock_timestamp()
                  AND j.state='running'
                  AND ((c.generation IS NULL AND %s::uuid IS NULL)
                       OR (g.incarnation=%s AND g.lane='bulk' AND NOT g.blocked))
            """,
                (claims.LEASE_SECONDS * 2 / 3, list(active), owner, owner),
            )
            for row in cursor.fetchall():
                key = active.pop(row["attempt"])
                if row["due"]:
                    due.append(key)
        for key in active.values():
            self.service.interrupt(key)
        # One watcher per worker pool. Close the observation transaction
        # before renewing, so Stop and the watcher never contend with their
        # own per-batch work for reserved metadata slots.
        for key in due:
            try:
                if self.service.renew(watched[key]):
                    continue
            except Exception as error:
                logging.getLogger(__name__).warning(
                    "Bulk heartbeat unavailable (%s)", type(error).__name__
                )
            self.service.interrupt(key)

    def sweep(self):
        """Take expired claims out of circulation. Never dispatch SQL or enqueue a retry."""
        with self.store._cursor(self.control) as cursor:
            self.guard(cursor)
            cursor.execute(
                """
                SELECT j.owner_id,j.workspace_id,c.job_id,c.attempt,c.expires_at
                  FROM schemii.bulk_claims c JOIN schemii.bulk_jobs j ON j.id=c.job_id
                 WHERE c.expires_at<=clock_timestamp() AND (c.generation IS NOT NULL)=%s
                   AND (c.expires_at,c.job_id)>(%s::timestamptz,%s)
                 ORDER BY c.expires_at,c.job_id LIMIT 8 FOR UPDATE OF c SKIP LOCKED
            """,
                (self.ledger is not None, *(self.after or ("-infinity", ""))),
            )
            stale = cursor.fetchall()
        for item in stale:
            self.after = (item["expires_at"], item["job_id"])
            try:
                self.expire(item)
            except LockNotAvailable:
                # A busy workspace must not stall other owners' controls.
                continue
        if len(stale) < 8:
            self.after = None

    def expire(self, row):
        owner, workspace, identifier = (
            row["owner_id"],
            row["workspace_id"],
            row["job_id"],
        )
        attempt = row["attempt"]
        with self.store._write(owner, workspace, self) as (cursor, _):
            job = self.store._read(cursor, owner, workspace, identifier, lock=True)
            if (
                not job
                or job.get("attempt") != attempt.hex
                or job["status"] not in ("running", "cancelling")
            ):
                return
            index, phase = coordinates(job)
            if (
                phase == "claimed"
                and index < len(job["batches"])
                and job["batches"][index]["status"] != "pending"
            ):
                raise changed()
            cursor.execute(
                """
                DELETE FROM schemii.bulk_claims
                 WHERE job_id=%s AND attempt=%s AND batch_index=%s AND phase=%s
                   AND expires_at<=clock_timestamp()
                RETURNING generation
            """,
                (identifier, attempt, index, phase),
            )
            expired = cursor.fetchone()
            if not expired:
                return
            generation = expired["generation"]
            if self.ledger:
                if (
                    not generation
                    or job.get("permitGeneration", generation.hex) != generation.hex
                ):
                    raise changed()
                job["permitGeneration"] = generation.hex
                self.ledger.settle_in(
                    cursor,
                    "bulk",
                    attempt,
                    generation,
                    disposition="fenced" if phase == "claimed" else "uncertain",
                )
            elif generation:
                raise changed()
            _interrupt(job)
            self.store.save(cursor, job)
            self.guard(cursor)

    def resolve(self, cursor, job):
        """A positive, checked provider outcome releases only its own blocked generation."""
        generation = job.get("permitGeneration")
        if "permitGeneration" not in job and self.ledger:
            # Pre-upgrade terminal claims can have left a blocked generation
            # keyed only by their globally unique dispatch attempt.
            cursor.execute(
                """
                SELECT generation FROM metadata.permit_grants
                 WHERE operation=%s AND lane='bulk' AND blocked AND deployment_id=%s
                 FOR UPDATE
            """,
                (UUID(job["attempt"]), self.ledger.ref.deployment_id),
            )
            legacy = cursor.fetchone()
            generation = legacy["generation"].hex if legacy else None
        if generation:
            if not self.ledger:
                raise changed()
            self.ledger.settle_in(
                cursor,
                "bulk",
                UUID(job["attempt"]),
                UUID(generation),
                disposition="reconciled",
            )
