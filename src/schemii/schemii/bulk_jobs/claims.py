"""One authority for reservation, heartbeat and fenced progress."""

from dataclasses import asdict, dataclass
import hashlib
import json
from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

from psycopg.errors import LockNotAvailable
from schemii.common.api.errors import ApiProblem
from schemii.common.backends import BackendUnavailableError, TargetOperation
from schemii.common.backends.placement import SessionTrait
from schemii.common.connections.postgres_store import PostgresConnectionRepository
from schemii.common.connections.service import LockedConnection
from schemii.common.connections.store import ConnectionNotFoundError
from schemii.common.connections.policy import ConnectionTargetForbiddenError
from schemii.common.metadata.membership import MembershipLost
from schemii.common.metadata.permits import (
    PermitBusy,
    PermitLedger,
    Ticket,
    require_ticket,
)


LEASE_SECONDS = 30


def changed():
    return ApiProblem(409, "bulk_claim_lost", "Bulk job ownership changed.")


def coordinates(job):
    for index, batch in enumerate(job["batches"]):
        if batch["status"] != "committed":
            phase = {"running": "dispatching", "committing": "committing"}
            return index, phase.get(batch["status"], "claimed")
    return len(job["batches"]), "claimed"


def timestamp():
    return datetime.now(timezone.utc).isoformat()


def start(job, attempt):
    job.update(status="running", activeSince=timestamp(), attempt=attempt.hex)
    job["revision"] += 1
    job["updatedAt"] = job["activeSince"]


def plan(connections, owner, identifier, **checks):
    return connections.plan_operation(
        owner,
        identifier,
        TargetOperation.BULK_IMPORT,
        traits=frozenset({SessionTrait.SQL_BATCH}),
        **checks,
    )


def binding_key(binding):
    return hashlib.sha256(
        json.dumps(asdict(binding), sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def review(planned):
    return dict(
        role=planned.role_id,
        grant=planned.grant_revision,
        version=planned.requirement.profile_version,
    )


def single(cursor, serving):
    if not serving or not serving.live:
        raise MembershipLost("No exclusive serving owner")
    cursor.execute(
        "SELECT 1 FROM metadata.deployment WHERE profile='single' AND phase='open' FOR SHARE"
    )
    if not cursor.fetchone():
        raise MembershipLost("Single-server admission is unavailable")


@dataclass(frozen=True)
class Claim:
    key: tuple[str, str, str]
    attempt: UUID
    ledger: PermitLedger | None
    ticket: Ticket | None
    serving: Any
    factory: Any = None

    @property
    def control(self):
        return self.ledger.control if self.ledger else None

    def guard(self, cursor):
        if self.ledger is not None:
            if self.ticket is None or self.ledger.owner.ref != self.ticket.owner:
                raise MembershipLost("Wrong bulk owner")
            self.ledger.owner.guard(cursor, role="bulk", existing=True)
        else:
            single(cursor, self.serving)

    def pin(self, cursor):
        if self.ticket is not None:
            require_ticket(cursor, self.ticket, lane="bulk")

    def confirm(self, phase, index):
        if not self.ledger and not self.serving:
            return
        with self.factory() as db, db.cursor() as cursor:
            self.guard(cursor)
            self.pin(cursor)
            cursor.execute(
                """
                SELECT 1 FROM schemii.bulk_claims c JOIN schemii.bulk_jobs j ON j.id=c.job_id
                 WHERE job_id=%s AND attempt=%s AND c.generation IS NOT DISTINCT FROM %s::uuid
                   AND batch_index=%s AND phase=%s AND expires_at>clock_timestamp()
                   AND j.state='running'
            """,
                (
                    self.key[2],
                    self.attempt,
                    self.ticket.generation if self.ticket else None,
                    index,
                    phase,
                ),
            )
            if not cursor.fetchone():
                raise changed()

    def transition(self, cursor, previous, job, renew):
        if job.get("attempt") != self.attempt.hex or job["status"] == "queued":
            raise changed()
        if cursor is None:
            return
        terminal = job["status"] not in {"running", "cancelling"}
        match = """
            WHERE job_id=%s AND attempt=%s AND generation IS NOT DISTINCT FROM %s::uuid
              AND batch_index=%s AND phase=%s AND expires_at>clock_timestamp()
        """
        params = (
            self.key[2],
            self.attempt,
            self.ticket.generation if self.ticket else None,
            *previous,
        )
        if terminal:
            cursor.execute("DELETE FROM schemii.bulk_claims " + match, params)
        else:
            cursor.execute(
                """UPDATE schemii.bulk_claims SET batch_index=%s, phase=%s,
                expires_at=CASE WHEN %s THEN clock_timestamp()+make_interval(secs=>%s)
                                ELSE expires_at END """
                + match,
                (*coordinates(job), renew, LEASE_SECONDS, *params),
            )
        if cursor.rowcount != 1:
            raise changed()
        if terminal and self.ticket and self.ledger:
            if not self.ledger.finish_in(
                cursor,
                self.ticket,
                confirmed=job["status"] != "reconciliation_required",
            ):
                raise changed()
            self.ledger.owner.guard(cursor, role="bulk", existing=True)
        else:
            self.guard(cursor)


def authorize(cursor, job, workspace, connections):
    """Pin profile, workspace, grant generation and preferences in the claim transaction."""
    target = job["target"]["profile"]
    owner = job["ownerId"]
    profile_owner = target.get("connection_owner_id") or owner
    if (
        workspace["revision"] != job["workspaceRevision"]
        or workspace["connection_id"] != target["connection_id"]
        or workspace["database_name"] != target["database"]
        or workspace["namespace"] != target["namespace"]
        or workspace["connection_owner_id"] != profile_owner
    ):
        raise changed()
    cursor.execute(
        "SELECT revision FROM schemii.console_preferences WHERE owner_id=%s FOR SHARE NOWAIT",
        (owner,),
    )
    settings = cursor.fetchone()
    if (settings["revision"] if settings else 1) != job["settingsRevision"]:
        raise changed()
    cursor.execute(
        "SELECT * FROM metadata.postgres_connections WHERE owner_id=%s AND id=%s FOR SHARE NOWAIT",
        (profile_owner, target["connection_id"]),
    )
    row = cursor.fetchone()
    if not row:
        raise changed()
    profile = PostgresConnectionRepository.profile_from_row(
        dict(row, credential_stored=False)
    )
    result = plan(
        connections, owner, profile.id, locked=LockedConnection(cursor, profile)
    )
    if review(result) != job.get("review") or job["target"]["binding"] != binding_key(
        result.binding
    ):
        raise changed()
    return result.requirement.resource.backend


def claim_one(store, cursor, candidate, ledger, serving, connections):
    owner, workspace, identifier = key = tuple(
        candidate[k] for k in ("owner_id", "workspace_id", "id")
    )
    cursor.execute("SET LOCAL lock_timeout = '100ms'")
    if ledger:
        ledger.owner.guard(cursor, role="bulk")
    else:
        single(cursor, serving)
    cursor.execute(
        """
        SELECT w.revision,t.connection_id,t.connection_owner_id,t.database_name,t.namespace
          FROM schemii.workspaces w JOIN schemii.workspace_targets t
            ON t.owner_id=w.owner_id AND t.workspace_id=w.id
         WHERE w.owner_id=%s AND w.id=%s FOR SHARE SKIP LOCKED
    """,
        (owner, workspace),
    )
    current = cursor.fetchone()
    if not current:
        return None
    cursor.execute(
        "SELECT pg_try_advisory_xact_lock(hashtextextended(%s,0)) AS held",
        ("bulk-jobs:" + owner,),
    )
    if not cursor.fetchone()["held"]:
        return None
    cursor.execute(
        """
        SELECT document FROM schemii.bulk_jobs
         WHERE id=%s AND owner_id=%s AND workspace_id=%s AND state='queued'
           AND placement=%s AND enqueued_at=%s FOR UPDATE SKIP LOCKED
    """,
        (
            identifier,
            owner,
            workspace,
            candidate["placement"],
            candidate["enqueued_at"],
        ),
    )
    row = cursor.fetchone()
    if not row:
        return None
    job = row["document"]
    try:
        if (
            not job.get("physicalTarget")
            or not job.get("review")
            or authorize(cursor, job, current, connections) != candidate["placement"]
        ):
            raise changed()
    except (ApiProblem, ConnectionNotFoundError, ConnectionTargetForbiddenError):
        job.update(
            status="paused",
            errorMessage="Review the current permissions and target before resuming.",
            updatedAt=timestamp(),
            revision=job["revision"] + 1,
        )
        store.save(cursor, job)
        return None
    attempt = uuid4()
    ticket = (
        ledger.reserve(
            cursor,
            "bulk",
            actor=owner,
            resource=job["physicalTarget"],
            operation=attempt,
        )
        if ledger
        else None
    )
    start(job, attempt)
    job["permitGeneration"] = ticket.generation.hex if ticket else None
    store.save(cursor, job)
    cursor.execute(
        """
        INSERT INTO schemii.bulk_claims(job_id,attempt,generation,batch_index,phase,expires_at)
        VALUES (%s,%s,%s,%s,%s,clock_timestamp()+make_interval(secs=>%s))
    """,
        (
            identifier,
            attempt,
            ticket.generation if ticket else None,
            *coordinates(job),
            LEASE_SECONDS,
        ),
    )
    claim = Claim(
        key,
        attempt,
        ledger,
        ticket,
        serving,
        ledger.control if ledger else store.factory,
    )
    claim.guard(cursor)
    claim.pin(cursor)
    return claim


class Scan:
    """Freeze the arrival cutoff per pass so new jobs cannot starve skipped rows."""

    def __init__(self):
        self.after = self.cutoff = None

    def next(self, store, registry, ledger, serving, connections):
        if not store.factory:
            with store.lock:
                for job in store.memory.values():
                    if job["status"] == "queued":
                        attempt = uuid4()
                        start(job, attempt)
                        return Claim(
                            (job["ownerId"], job["workspaceId"], job["id"]),
                            attempt,
                            None,
                            None,
                            None,
                        )
                return None
        with store._cursor() as cursor:
            cursor.execute(
                """
                SELECT placement,enqueued_at,id,owner_id,workspace_id,statement_timestamp() AS cutoff
                  FROM schemii.bulk_jobs
                 WHERE state='queued' AND placement=ANY(%s)
                   AND enqueued_at<=COALESCE(%s::timestamptz,statement_timestamp())
                   AND (placement,enqueued_at,id)>(%s,%s::timestamptz,%s)
                 ORDER BY placement,enqueued_at,id LIMIT 16
            """,
                (
                    registry.bulk_providers(),
                    self.cutoff,
                    *(self.after or ("", "-infinity", "")),
                ),
            )
            candidates = cursor.fetchall()
        for candidate in candidates:
            if len(candidates) < 16 and candidate is candidates[-1]:
                self.after = self.cutoff = None
            else:
                self.cutoff = self.cutoff or candidate["cutoff"]
                self.after = tuple(
                    candidate[k] for k in ("placement", "enqueued_at", "id")
                )
            try:
                with store._cursor() as cursor:
                    result = claim_one(
                        store, cursor, candidate, ledger, serving, connections
                    )
                if result:
                    return result
            except (LockNotAvailable, PermitBusy, BackendUnavailableError):
                continue
        if not candidates:
            self.after = self.cutoff = None
        return None
