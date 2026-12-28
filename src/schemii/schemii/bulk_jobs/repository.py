"""Bulk jobs, checkpoints and admissions share the same transaction boundary."""

import copy
import json
import threading
from contextlib import contextmanager
from datetime import datetime

from schemii.common.api.errors import ApiProblem
from schemii.schemii.workspaces.store import WorkspaceNotFoundError

from .claims import changed, coordinates, timestamp
from .evidence import archive_record
from .submissions import Submission, SubmissionStore, fingerprint

ACTIVE = ("queued", "running", "cancelling")


class JobRepository:
    def __init__(self, connection_factory, workspaces, *, memory_depth=256):
        self.factory = connection_factory
        self.workspaces = workspaces
        self.memory = {}
        self.lock = threading.RLock()
        self.memory_depth = memory_depth
        self.submissions = SubmissionStore()
        self.archives = {}

    @contextmanager
    def _cursor(self, factory=None):
        with (factory or self.factory)() as connection, connection.cursor() as cursor:
            if connection.autocommit:
                raise RuntimeError("Bulk job storage requires a transaction")
            yield cursor

    @contextmanager
    def _write(self, owner, workspace, claim=None, *, recovery=None, renew=False):
        """Order workspace, owner, job. Never acquire a target under these locks."""
        if self.factory:
            # Per-batch work cannot consume the reserved control lane.
            control = recovery.control if recovery else claim.control if renew else None
            with self._cursor(control) as cursor:
                if recovery:
                    recovery.guard(cursor, role="api", existing=True)
                if claim:
                    claim.guard(cursor)
                cursor.execute(
                    """SELECT revision FROM schemii.workspaces
                       WHERE owner_id=%s AND id=%s FOR SHARE""",
                    (owner, workspace),
                )
                row = cursor.fetchone()
                if not row:
                    raise ApiProblem(404, "workspace_not_found", "Workspace not found")
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    ("bulk-jobs:" + owner,),
                )
                yield cursor, row["revision"]
            return
        try:
            with self.workspaces.execution_claim_guard(owner, workspace), self.lock:
                revision = self.workspaces.get_target(owner, workspace).revision
                yield None, revision
        except WorkspaceNotFoundError as error:
            raise ApiProblem(
                404, "workspace_not_found", "Workspace not found"
            ) from error

    def list(self, owner, workspace):
        if self.factory:
            with self._cursor() as cursor:
                cursor.execute(
                    """SELECT (document - 'batches') || jsonb_build_object('batches',
                       (SELECT jsonb_agg(batch - 'sql') FROM
                        jsonb_array_elements(document->'batches') AS batch)) AS document
                       FROM schemii.bulk_jobs WHERE owner_id=%s AND workspace_id=%s
                       ORDER BY updated_at DESC LIMIT 50""",
                    (owner, workspace),
                )
                return [row["document"] for row in cursor.fetchall()]
        with self.lock:
            return copy.deepcopy(
                [
                    v
                    for v in self.memory.values()
                    if v["ownerId"] == owner and v["workspaceId"] == workspace
                ]
            )

    def _read(self, cursor, owner, workspace, identifier, *, lock=False):
        if cursor is None:
            value = self.memory.get(identifier)
            if (
                value
                and value["ownerId"] == owner
                and value["workspaceId"] == workspace
            ):
                return copy.deepcopy(value)
            return None
        cursor.execute(
            "SELECT document FROM schemii.bulk_jobs WHERE id=%s AND owner_id=%s AND workspace_id=%s"
            + (" FOR UPDATE" if lock else ""),
            (identifier, owner, workspace),
        )
        row = cursor.fetchone()
        return row["document"] if row else None

    def get(self, owner, workspace, identifier):
        """Observe the last committed checkpoint without competing with its writer."""
        if self.factory:
            with self._cursor() as cursor:
                value = self._read(cursor, owner, workspace, identifier)
        else:
            with self.lock:
                value = self._read(None, owner, workspace, identifier)
        self._validate(value, None)
        return value

    @staticmethod
    def _validate(value, revision):
        if value is None:
            raise ApiProblem(404, "bulk_job_not_found", "Bulk job not found")
        if revision is not None and value["revision"] != revision:
            raise ApiProblem(
                409,
                "bulk_job_changed",
                "The bulk job changed. Refresh its status before continuing.",
            )

    def _room(self, cursor, owner, creating):
        if cursor is None:
            # The in-memory store has no FK cascade. Drop jobs from deleted
            # workspaces before counting this owner's bounded history.
            mine = []
            for identifier, job in list(self.memory.items()):
                if job["ownerId"] != owner:
                    continue
                try:
                    self.workspaces.get_target(owner, job["workspaceId"])
                except WorkspaceNotFoundError:
                    del self.memory[identifier]
                else:
                    mine.append(job)
            count, active = len(mine), any(v["status"] in ACTIVE for v in mine)
        else:
            cursor.execute(
                """SELECT count(*) AS count, bool_or(state IN ('queued','running','cancelling')) AS active
                   FROM schemii.bulk_jobs WHERE owner_id=%s""",
                (owner,),
            )
            row = cursor.fetchone()
            count, active = row["count"], row["active"]
        if creating and count >= 50:
            raise ApiProblem(
                409,
                "bulk_job_limit",
                "Delete a finished bulk job before creating another (limit 50 per user).",
            )
        if active:
            raise ApiProblem(
                409,
                "bulk_job_already_active",
                "Wait for your current bulk job to stop before starting another.",
            )
        if cursor is None:
            full = (
                sum(v["status"] == "queued" for v in self.memory.values())
                >= self.memory_depth
            )
        else:
            # A separate statement takes a fresh read-committed snapshot after
            # waiting for earlier admissions. Dequeues can only create room.
            cursor.execute(
                "SELECT depth FROM schemii.bulk_queue WHERE singleton FOR UPDATE"
            )
            row = cursor.fetchone()
            if not row:
                raise ApiProblem(
                    503, "bulk_queue_unavailable", "Bulk job admission is unavailable."
                )
            cursor.execute(
                """SELECT count(*) AS queued FROM (
                     SELECT 1 FROM schemii.bulk_jobs
                     WHERE state='queued' AND enqueued_at IS NOT NULL LIMIT %s
                   ) AS jobs""",
                (row["depth"],),
            )
            full = cursor.fetchone()["queued"] >= row["depth"]
        if full:
            raise ApiProblem(
                409,
                "bulk_queue_full",
                "The bulk queue is full. Review again when space is available.",
            )

    def duplicate(self, owner, workspace, body, identifier):
        key = Submission(owner, workspace, body.submission_key)
        with self._write(owner, workspace) as (cursor, _):
            return self._duplicate(cursor, key, fingerprint(body, identifier))

    def _duplicate(self, cursor, key, digest):
        owner, workspace = key.owner, key.workspace
        receipt = self.submissions.lookup(cursor, key)
        if receipt:
            if receipt["request_digest"] is None:
                raise ApiProblem(
                    409,
                    "bulk_submission_closed",
                    "This submission was closed before acceptance.",
                )
            if receipt["request_digest"] != digest:
                raise ApiProblem(
                    409,
                    "bulk_submission_changed",
                    "Review changed. Use a new submission key.",
                )
            saved = self._read(cursor, owner, workspace, receipt["job_id"])
            if saved is None:
                raise ApiProblem(
                    410,
                    "bulk_submission_deleted",
                    "The job was deleted. No work was repeated.",
                )
            return saved
        return None

    def submit(
        self,
        owner,
        workspace,
        body,
        placement,
        review,
        *,
        identifier=None,
        available=True,
    ):
        """Return the current job and whether this call alone may schedule it."""
        key = Submission(owner, workspace, body.submission_key)
        digest = fingerprint(body, identifier)
        with self._write(owner, workspace) as (cursor, revision):
            saved = self._duplicate(cursor, key, digest)
            if saved is not None:
                return saved, False
            if revision != body.expected_workspace_revision:
                raise ApiProblem(
                    409,
                    "console_workspace_changed",
                    "Workspace changed after the Console loaded.",
                )
            saved = None
            if identifier is not None:
                saved = self._read(cursor, owner, workspace, identifier, lock=True)
                self._validate(saved, body.expected_revision)
            if not available:
                raise ApiProblem(
                    409,
                    "bulk_job_capacity",
                    "No bulk worker is enabled on this server.",
                )
            value = review(saved)
            self._room(cursor, owner, saved is None)
            if cursor is None:
                self.memory[value["id"]] = copy.deepcopy(value)
            elif saved is None:
                cursor.execute(
                    """INSERT INTO schemii.bulk_jobs(id,owner_id,workspace_id,document,placement,enqueued_at)
                       VALUES (%s,%s,%s,%s::jsonb,%s,clock_timestamp())""",
                    (value["id"], owner, workspace, json.dumps(value), placement),
                )
            else:
                cursor.execute(
                    """UPDATE schemii.bulk_jobs SET document=%s::jsonb, placement=%s,
                       enqueued_at=clock_timestamp(), updated_at=clock_timestamp() WHERE id=%s""",
                    (json.dumps(value), placement, identifier),
                )
            self.submissions.save(cursor, key, value["id"], digest)
            return value, True

    def resolve(self, owner, workspace, submission_key):
        """Seal a missing key under the submission lock. A late POST cannot race recovery."""
        key = Submission(owner, workspace, submission_key)
        with self._write(owner, workspace) as (cursor, _):
            receipt = self.submissions.lookup(cursor, key)
            if not receipt:
                self.submissions.save(cursor, key)
            if not receipt or receipt["job_id"] is None:
                return {"status": "not_accepted"}
            job_id = receipt["job_id"]
            if self._read(cursor, owner, workspace, job_id) is None:
                return {"status": "deleted"}
            return {"status": "accepted", "jobId": job_id}

    def save(self, cursor, value):
        if cursor is None:
            self.memory[value["id"]] = copy.deepcopy(value)
        else:
            cursor.execute(
                """UPDATE schemii.bulk_jobs SET document=%s::jsonb,updated_at=clock_timestamp()
                   WHERE id=%s""",
                (json.dumps(value), value["id"]),
            )

    def change(
        self,
        owner,
        workspace,
        identifier,
        update,
        revision=None,
        *,
        claim=None,
        renew=False,
        recovery=None,
    ):
        with self._write(owner, workspace, claim, recovery=recovery, renew=renew) as (
            cursor,
            _,
        ):
            value = self._read(cursor, owner, workspace, identifier, lock=True)
            # Take the permit after the job lock. An overlapping heartbeat
            # must not hold a shared permit while completion tries to retire it.
            if claim:
                if claim.key != (owner, workspace, identifier):
                    raise changed()
                if (
                    not value
                    or value.get("attempt") != claim.attempt.hex
                    or value["status"] not in ("running", "cancelling")
                ):
                    if renew:
                        return None
                    raise changed()
                claim.pin(cursor)
                previous = coordinates(value)
            self._validate(value, revision)
            original = (
                archive_record(value)
                if value["status"] == "reconciliation_required"
                else None
            )
            update(value)
            if value["status"] == "archived":
                if original is None:
                    raise ApiProblem(
                        409,
                        "bulk_archive_unavailable",
                        "Only unresolved jobs can be archived.",
                    )
                if cursor is None:
                    self.archives[identifier] = original
                else:
                    cursor.execute(
                        """INSERT INTO schemii.bulk_archives(job_id,owner_id,workspace_id,checkpoint)
                           VALUES (%s,%s,%s,%s::jsonb)""",
                        (identifier, owner, workspace, json.dumps(original)),
                    )
            if value["status"] == "queued":
                raise RuntimeError("Only a reviewed submission can queue a bulk job")
            self.save(cursor, value)
            if recovery and cursor is not None:
                if original and value["status"] in ("completed", "paused"):
                    recovery.resolve(cursor, original)
                recovery.guard(cursor, role="api", existing=True)
            if claim:
                claim.transition(cursor, previous, value, renew)
            return value

    def delete(self, owner, workspace, identifier, revision):
        with self._write(owner, workspace) as (cursor, _):
            value = self._read(cursor, owner, workspace, identifier, lock=True)
            self._validate(value, revision)
            if value["status"] in (*ACTIVE, "reconciliation_required"):
                raise ApiProblem(
                    409,
                    "bulk_job_active",
                    "Resolve or stop this job before deleting its checkpoints.",
                )
            if cursor is None:
                del self.memory[identifier]
            else:
                cursor.execute(
                    "DELETE FROM schemii.bulk_jobs WHERE id=%s", (identifier,)
                )

    def recover(self, serving):
        """Exclusive single-server startup only. Cluster membership never authorizes a sweep."""
        if self.factory:
            with serving.transaction() as connection, connection.cursor() as cursor:
                cursor.execute(
                    "DELETE FROM schemii.bulk_claims WHERE generation IS NULL"
                )
                cursor.execute(
                    """SELECT id,document FROM schemii.bulk_jobs j
                       WHERE (state IN ('running','cancelling')
                         OR (state='queued' AND (enqueued_at IS NULL OR NOT document ? 'review')))
                       AND NOT EXISTS (SELECT 1 FROM schemii.bulk_claims c WHERE c.job_id=j.id)
                       FOR UPDATE"""
                )
                for row in cursor.fetchall():
                    value = row["document"]
                    _interrupt(value)
                    cursor.execute(
                        "UPDATE schemii.bulk_jobs SET document=%s::jsonb WHERE id=%s",
                        (json.dumps(value), row["id"]),
                    )
        else:
            with self.lock:
                for value in self.memory.values():
                    if value["status"] in ACTIVE:
                        _interrupt(value)


def _interrupt(value):
    uncertain = False
    for batch in value["batches"]:
        if batch["status"] in {"running", "committing", "uncertain"}:
            batch["status"] = "uncertain"
            uncertain = True
    if value["activeSince"]:
        # Last durable heartbeat bounds active time. Never count downtime.
        elapsed = datetime.fromisoformat(value["updatedAt"]) - datetime.fromisoformat(
            value["activeSince"]
        )
        value["elapsedMs"] += max(0, int(elapsed.total_seconds() * 1000))
    value["activeSince"] = None
    value["revision"] += 1
    value["updatedAt"] = timestamp()
    if uncertain:
        value.update(
            status="reconciliation_required",
            errorMessage="The worker stopped during a batch. Check the database outcome before resuming.",
        )
    elif value["batches"] and all(
        batch["status"] == "committed" for batch in value["batches"]
    ):
        value.update(status="completed", errorMessage=None)
    else:
        value.update(
            status="paused",
            errorMessage="The worker stopped before the next batch. Review the remaining batches to resume.",
        )
