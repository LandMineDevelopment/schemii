"""Operator-only deployment changes on the direct migration lane.

The session lock excludes bootstrap, single serving and short joins. Deployment
row locks serialize with live work. The committed maintenance gate outlives a
failed or disconnected upgrader, including across per-migration commits.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
import re
from typing import Any, Literal
from uuid import UUID

from schemii.common.metadata.database import (
    MetadataMigrationError,
    MetadataMigrator,
    packaged_migrations,
)
from schemii.common.metadata.membership import (
    SERVING_LOCK,
    BuildProtocols,
    ClusterContract,
    MemberRef,
    history_digest,
)

Profile = Literal["cluster", "single"]
VERSION_PATTERN = r"^[A-Za-z0-9_.:-]{1,128}$"


class UpgradeHold(RuntimeError):
    """Operator action is needed. Never reopen or replay implicitly."""


@dataclass(frozen=True)
class Change:
    request: UUID
    source: Profile
    destination: Profile
    before: ClusterContract
    after: ClusterContract

    def __post_init__(self) -> None:
        if (
            not self.request.int
            or (self.source, self.destination)
            not in {
                ("cluster", "cluster"),
                ("cluster", "single"),
                ("single", "cluster"),
            }
            or self.after.deployment_id != self.before.deployment_id
            or self.after.epoch != self.before.epoch + 1
            or not 1 <= self.after.epoch < 2**63
            or not all(
                isinstance(label, str) and re.fullmatch(VERSION_PATTERN, label)
                for label in (self.after.policy_version, self.after.key_version)
            )
        ):
            raise UpgradeHold("Expected one explicit deployment transition")
        if self.source != self.destination and (
            self.before.protocol != self.after.protocol
            or self.before.schema_digest != self.after.schema_digest
            or self.before.key_version != self.after.key_version
            or self.before.policy_version != self.after.policy_version
        ):
            raise UpgradeHold(
                "Change profiles separately on the same compatible release"
            )

    @property
    def binding(self):
        return (
            self.request,
            self.before.deployment_id,
            self.before.epoch,
            self.destination,
            self.after.protocol,
            self.after.schema_digest,
            self.after.policy_version,
            self.after.key_version,
        )


def withdraw(db, owner: MemberRef) -> None:
    """Stop selection of one exact incarnation. Never extend its heartbeat."""
    gate = db.execute(
        """SELECT 1 FROM metadata.deployment WHERE deployment_id=%s
             AND epoch=%s AND profile='cluster' AND phase='open' FOR SHARE""",
        (owner.deployment_id, owner.epoch),
    ).fetchone()
    if (
        not gate
        or db.execute(
            """UPDATE metadata.app_members SET state='draining',drain_started_at=statement_timestamp()
           WHERE epoch=%s AND route_id=%s AND incarnation=%s
             AND state='ready' AND expires_at>clock_timestamp()""",
            (owner.epoch, owner.route_id, owner.incarnation),
        ).rowcount
        != 1
    ):
        raise UpgradeHold("This application is not eligible for withdrawal")


def released(db, owner: MemberRef) -> bool:
    """Route removal also needs an exact retired row or external stop proof."""
    keys = dict(epoch=owner.epoch, route=owner.route_id, boot=owner.incarnation)
    return db.execute(
        """
       SELECT NOT EXISTS(SELECT FROM metadata.permit_grants WHERE epoch=%(epoch)s
                        AND route_id=%(route)s AND incarnation=%(boot)s)
          AND NOT EXISTS(SELECT FROM metadata.owner_routes WHERE epoch=%(epoch)s
                        AND route_id=%(route)s AND incarnation=%(boot)s
                        AND consumed_at IS NULL AND expires_at>clock_timestamp())
          AND NOT EXISTS(SELECT FROM metadata.query_controls WHERE runtime_id=%(boot)s AND finished_at IS NULL)
          AND NOT EXISTS(SELECT FROM metadata.pi_calls WHERE app_boot=%(boot)s AND NOT joined)
          AS released
    """,
        keys,
    ).fetchone()["released"]


def _history(plan: MetadataMigrator, db, expected: ClusterContract) -> None:
    try:
        installed = plan.installed_prefix(db)
    except MetadataMigrationError as error:
        raise UpgradeHold("Incompatible installed migration history") from error
    # Validation accepts the two historical 46/47 orders. Compare the
    # canonical prefix, including its length, to the exact deployed release.
    if history_digest(installed) != expected.schema_digest:
        raise UpgradeHold("Installed migrations differ from the deployment")


def _quiet(db) -> None:
    # Never delete evidence, infer termination from age or override a physical
    # writer fence. A quarantined terminal receipt remains quarantined.
    blocker = db.execute("""
        SELECT reason FROM (
           SELECT 'members' AS reason WHERE EXISTS (
               SELECT FROM metadata.app_members WHERE state <> 'retired')
           UNION ALL SELECT 'unconfirmed departure' WHERE EXISTS (
               SELECT FROM metadata.unconfirmed_members WHERE proof IS NULL)
           UNION ALL SELECT 'permits' WHERE EXISTS (SELECT FROM metadata.permit_grants)
           UNION ALL SELECT 'working storage' WHERE EXISTS (
               SELECT FROM metadata.store_custody WHERE state <> 'detached')
           UNION ALL SELECT 'handoff' WHERE EXISTS (
               SELECT FROM metadata.owner_routes WHERE consumed_at IS NULL AND expires_at>clock_timestamp())
           UNION ALL SELECT 'queries' WHERE EXISTS (
               SELECT FROM metadata.query_controls WHERE runtime_id IS NOT NULL AND finished_at IS NULL)
           UNION ALL SELECT 'bulk' WHERE EXISTS (SELECT FROM schemii.bulk_claims)
           UNION ALL SELECT 'turns' WHERE EXISTS (SELECT FROM metadata.ai_attempts)
           UNION ALL SELECT 'Pi' WHERE EXISTS (SELECT FROM metadata.pi_calls WHERE NOT joined)
           UNION ALL SELECT 'provider refresh' WHERE EXISTS (
               SELECT FROM metadata.ai_credentials WHERE refresh_attempt IS NOT NULL
               UNION ALL SELECT FROM metadata.ai_instance_provider_credentials WHERE refresh_attempt IS NOT NULL)
           UNION ALL SELECT 'transactions' WHERE EXISTS (
               SELECT FROM schemii.console_transactions WHERE status IN ('open','failed'))
           UNION ALL SELECT 'executions' WHERE EXISTS (
               SELECT FROM schemii.console_executions WHERE status IN ('reserved','running'))
           UNION ALL SELECT 'migrations' WHERE EXISTS (
               SELECT FROM schemii.migration_executions WHERE status IN ('reserved','applying'))
        ) work LIMIT 1
    """).fetchone()
    if blocker:
        raise UpgradeHold(f"Deployment still owns work: {blocker['reason']}")


class Upgrader:
    def __init__(self, migration: Callable[[], Any], packages: tuple[str, ...]):
        self._migration = migration
        self._packages = packages

    @contextmanager
    def _exclusive(self) -> Iterator[Any]:
        with closing(self._migration()) as db:
            row = db.execute(
                """SELECT session_user AS login, pg_backend_pid() AS pid,
                        pg_try_advisory_lock(%s) AS acquired""",
                (SERVING_LOCK,),
            ).fetchone()
            if (
                not row["acquired"]
                or row["login"] != "schemii_metadata_migration"
                or row["pid"] != db.info.backend_pid
                or db.autocommit
            ):
                raise UpgradeHold("An exclusive direct migration session is required")
            yield db
            db.commit()

    def _verify_target(self, change: Change) -> MetadataMigrator:
        target = change.after
        BuildProtocols().require(target.protocol)
        installed = ClusterContract.for_packages(
            self._packages,
            deployment_id=target.deployment_id,
            epoch=target.epoch,
            key_version=target.key_version,
            policy_version=target.policy_version,
        )
        if target != installed:
            raise UpgradeHold("Unrecognized destination build")
        return MetadataMigrator(packaged_migrations(self._packages))

    @staticmethod
    def _gate(db, change: Change, phase: str):
        c = change.before
        row = db.execute(
            """
            SELECT 1 FROM metadata.deployment WHERE deployment_id=%s AND epoch=%s
             AND profile=%s AND phase=%s
             AND ((profile='single' AND protocol IS NULL AND schema_digest IS NULL
                   AND policy_version IS NULL AND key_version IS NULL) OR (protocol=%s AND schema_digest=%s
                   AND policy_version=%s AND key_version=%s)) FOR UPDATE""",
            (
                c.deployment_id,
                c.epoch,
                change.source,
                phase,
                c.protocol,
                c.schema_digest,
                c.policy_version,
                c.key_version,
            ),
        ).fetchone()
        if not row:
            raise UpgradeHold("Deployment state or epoch changed")
        if phase != "open":
            record = db.execute(
                """
                SELECT stopped_proof FROM metadata.deployment_changes
                 WHERE request=%s AND deployment_id=%s AND epoch=%s AND destination=%s
                   AND protocol=%s AND schema_digest=%s AND policy_version=%s AND key_version=%s
                   AND outcome IS NULL FOR UPDATE""",
                change.binding,
            ).fetchone()
            if not record:
                raise UpgradeHold("Wrong maintenance attempt")
            return record["stopped_proof"]
        return None

    def begin(self, change: Change) -> None:
        """Close joins and new claims. Existing owners can finish and retire."""
        plan = self._verify_target(change)
        with self._exclusive() as db:
            self._gate(db, change, "open")
            _history(plan, db, change.before)
            db.execute(
                """INSERT INTO metadata.deployment_changes
                         (request,deployment_id,epoch,destination,protocol,schema_digest,policy_version,key_version)
                         VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                change.binding,
            )
            db.execute("UPDATE metadata.deployment SET phase='draining'")
            db.execute(
                "UPDATE metadata.app_members SET state='draining',drain_started_at=statement_timestamp() WHERE state='ready'"
            )

    def abandon_drain(self, change: Change) -> None:
        """Only before migration. Withdrawn owners must still finish retirement."""
        with self._exclusive() as db:
            self._gate(db, change, "draining")
            db.execute(
                "UPDATE metadata.deployment_changes SET outcome='withdrawn' WHERE request=%s",
                (change.request,),
            )
            db.execute("UPDATE metadata.deployment SET phase='open'")

    def confirm_stop(self, owner: MemberRef, proof: UUID) -> None:
        """Record externally verified process termination, never an observation of expiry."""
        if not proof.int or proof == owner.incarnation:
            raise UpgradeHold("Expected independent termination evidence")
        with self._exclusive() as db:
            if not db.execute(
                """SELECT 1 FROM metadata.deployment WHERE deployment_id=%s
                    AND epoch=%s AND profile='cluster' AND phase IN ('open','draining') FOR UPDATE""",
                (owner.deployment_id, owner.epoch),
            ).fetchone():
                raise UpgradeHold("Wrong deployment for termination proof")
            key = (owner.epoch, owner.route_id, owner.incarnation)
            if db.execute(
                """UPDATE metadata.app_members SET state='retired',retired_at=statement_timestamp()
                 WHERE epoch=%s AND route_id=%s AND incarnation=%s
                   AND state<>'retired' AND expires_at<=clock_timestamp()""",
                key,
            ).rowcount:
                db.execute(
                    """INSERT INTO metadata.unconfirmed_members(epoch,route_id,incarnation,proof)
                              VALUES (%s,%s,%s,%s)""",
                    (*key, proof),
                )
            elif (
                db.execute(
                    """UPDATE metadata.unconfirmed_members SET proof=%s
                    WHERE epoch=%s AND route_id=%s AND incarnation=%s AND proof IS NULL""",
                    (proof, *key),
                ).rowcount
                != 1
            ):
                raise UpgradeHold("No matching unconfirmed departure")
            # No callback can return from this exact process. That proves
            # neither successful delivery nor the outcome of a native write.
            db.execute(
                """UPDATE metadata.query_controls
                      SET finished_at=statement_timestamp(), outcome='unconfirmed',
                          expires_at=statement_timestamp()+interval '5 minutes'
                    WHERE runtime_id=%s AND finished_at IS NULL""",
                (owner.incarnation,),
            )

    def apply(
        self, change: Change, stopped_proof: UUID, *, resume: bool = False
    ) -> None:
        """One control operation per approved attempt; explicit resume on lost acknowledgement."""
        if not stopped_proof.int or stopped_proof == change.request:
            raise UpgradeHold("Expected a verified deployment stop record")
        plan = self._verify_target(change)
        with self._exclusive() as db:
            if resume:
                if self._gate(db, change, "upgrading") != stopped_proof:
                    raise UpgradeHold("Stop evidence changed")
                _quiet(db)
            else:
                self._gate(db, change, "draining")
                _history(plan, db, change.before)
                _quiet(db)
                db.execute(
                    "UPDATE metadata.deployment_changes SET stopped_proof=%s WHERE request=%s",
                    (stopped_proof, change.request),
                )
                db.execute("UPDATE metadata.deployment SET phase='upgrading'")
            # Every later failure, including native connection loss, leaves a
            # committed, closed deployment. A retry must match the same request.
            db.commit()
            plan.migrate(db)
            if self._gate(db, change, "upgrading") != stopped_proof:
                raise UpgradeHold("Stop evidence changed")
            _history(plan, db, change.after)
            _quiet(db)
            if change.destination == "cluster":
                absent = db.execute(
                    """SELECT lane FROM unnest(%s::text[]) AS policy(lane)
                    WHERE NOT EXISTS (SELECT FROM metadata.permit_policy p WHERE p.lane=policy.lane)
                    LIMIT 1""",
                    (list(REQUIRED_LANES),),
                ).fetchone()
                if absent:
                    raise UpgradeHold("Missing shared admission policy")
            c = change.after
            db.execute(
                """UPDATE metadata.deployment SET profile=%s,epoch=%s,phase='open',
                        protocol=%s,schema_digest=%s,policy_version=%s,key_version=%s""",
                (
                    change.destination,
                    c.epoch,
                    c.protocol,
                    c.schema_digest,
                    c.policy_version,
                    c.key_version,
                ),
            )
            db.execute(
                "UPDATE metadata.deployment_changes SET outcome='applied' WHERE request=%s",
                (change.request,),
            )


REQUIRED_LANES = frozenset(
    {"target", "monitor", "retained", "report", "report-export", "bulk", "ai-turn"}
)
