"""Durable app membership. Only trusted composition supplies offers and policy."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

from schemii.common.errors import MetadataStorageUnavailableError

from .database import (
    MetadataConnectionFactory,
    Migration,
    packaged_migrations,
    transaction_active,
)

# Bootstrap, upgrade and single-serving all exclude a concurrent join. Cluster
# members release their shared advisory lock at the end of the join transaction.
SERVING_LOCK = 0x534348454D5356
LEASE_SECONDS = 15


class MembershipLost(MetadataStorageUnavailableError):
    """This deployment or process is no longer eligible for the requested work."""


def history_digest(history: tuple[Migration, ...]) -> str:
    manifest = "\n".join(f"{m.version}:{m.name}:{m.checksum}" for m in history)
    return hashlib.sha256(manifest.encode()).hexdigest()


@dataclass(frozen=True)
class ClusterContract:
    deployment_id: UUID
    epoch: int
    protocol: int
    schema_digest: str
    policy_version: str
    key_version: str

    @classmethod
    def for_packages(
        cls,
        packages: tuple[str, ...],
        *,
        deployment_id: UUID,
        epoch: int,
        policy_version: str,
        key_version: str,
    ) -> ClusterContract:
        return cls(
            deployment_id,
            epoch,
            1,
            history_digest(packaged_migrations(packages)),
            policy_version,
            key_version,
        )


@dataclass(frozen=True)
class BuildProtocols:
    """Versions this build implements, independent of its release label.

    The deployment pins a single overlapping protocol suite. Rolling updates
    must retain the pinned behavior and assets until every old owner retires.
    """

    api: tuple[int, ...] = (1,)
    adapters: tuple[int, ...] = (1,)
    assets: tuple[int, ...] = (1,)
    controls: tuple[int, ...] = (1,)
    pi: tuple[int, ...] = (1,)

    def require(self, suite: int) -> None:
        if any(suite not in values for values in vars(self).values()):
            raise MembershipLost("Build does not implement the deployment suite")


@dataclass(frozen=True)
class MemberIdentity:
    """Authenticated service and route supplied by discovery, never an HTTP header."""

    service_id: UUID
    route_id: UUID
    roles: tuple[str, ...]
    protocols: BuildProtocols = BuildProtocols()

    def __post_init__(self) -> None:
        if (
            not self.roles
            or len(set(self.roles)) != len(self.roles)
            or not all(
                re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", role) for role in self.roles
            )
        ):
            raise ValueError("Expected distinct application roles")


@dataclass(frozen=True)
class MemberRef:
    deployment_id: UUID
    epoch: int
    route_id: UUID
    incarnation: UUID


class Membership:
    """Short transactions only. Expiry withdraws authority, never proves termination."""

    def __init__(
        self,
        connections: MetadataConnectionFactory,
        contract: ClusterContract,
        *,
        lifecycle: MetadataConnectionFactory | None = None,
        ordinary: MetadataConnectionFactory | None = None,
    ):
        self.connections = connections
        self.ordinary = ordinary or connections
        # A full request-control pool must not prevent its own owner draining.
        self._lifecycle = lifecycle or connections
        self.contract = contract

    def _gate(self, cursor: Any, *, existing: bool = False) -> None:
        c = self.contract
        cursor.execute(
            """
            SELECT 1 FROM metadata.deployment
             WHERE profile = 'cluster' AND (phase = 'open' OR (%s AND phase = 'draining'))
               AND deployment_id = %s AND epoch = %s AND protocol = %s
               AND schema_digest = %s AND policy_version = %s AND key_version = %s
             FOR SHARE
            """,
            (
                existing,
                c.deployment_id,
                c.epoch,
                c.protocol,
                c.schema_digest,
                c.policy_version,
                c.key_version,
            ),
        )
        if not cursor.fetchone():
            raise MembershipLost("Incompatible or closed deployment")

    def join(self, identity: MemberIdentity) -> MemberRef:
        c = self.contract
        identity.protocols.require(c.protocol)
        ref = MemberRef(c.deployment_id, c.epoch, identity.route_id, uuid4())
        with self._lifecycle() as db, db.cursor() as cursor:
            cursor.execute(
                "SELECT pg_try_advisory_xact_lock_shared(%s) AS admitted",
                (SERVING_LOCK,),
            )
            if not cursor.fetchone()["admitted"]:
                raise MembershipLost("Deployment is locked")
            self._gate(cursor)
            cursor.execute(
                """
                INSERT INTO metadata.app_members AS current_member
                    (route_id, epoch, incarnation, service_id, roles, state, expires_at)
                VALUES (%s, %s, %s, %s, %s, 'joining',
                        clock_timestamp() + make_interval(secs => %s))
                ON CONFLICT (route_id) DO UPDATE SET
                    epoch = EXCLUDED.epoch, incarnation = EXCLUDED.incarnation,
                    service_id = EXCLUDED.service_id, roles = EXCLUDED.roles,
                    state = 'joining', expires_at = EXCLUDED.expires_at,
                    drain_started_at = NULL, retired_at = NULL
                WHERE current_member.state = 'retired'
                   OR current_member.expires_at <= clock_timestamp()
                RETURNING incarnation
                """,
                (
                    ref.route_id,
                    ref.epoch,
                    ref.incarnation,
                    identity.service_id,
                    list(identity.roles),
                    LEASE_SECONDS,
                ),
            )
            if not cursor.fetchone():
                raise MembershipLost("Route already has an owner")
        return ref

    def _check_ref(self, ref: MemberRef) -> None:
        if (
            ref.deployment_id != self.contract.deployment_id
            or ref.epoch != self.contract.epoch
        ):
            raise MembershipLost("Member belongs to another deployment epoch")

    def _change(
        self, ref: MemberRef, states: tuple[str, ...], target: str | None
    ) -> str:
        self._check_ref(ref)
        with self._lifecycle() as db, db.cursor() as cursor:
            self._gate(cursor, existing=target != "ready")
            # Check database time *after* we hold the row. A waiter must not
            # revive a lease that expired while another transaction held it.
            cursor.execute(
                """
                SELECT 1 FROM metadata.app_members
                 WHERE route_id = %s AND epoch = %s AND incarnation = %s
                   AND state = ANY(%s)
                 FOR UPDATE
                """,
                (ref.route_id, ref.epoch, ref.incarnation, list(states)),
            )
            if not cursor.fetchone():
                raise MembershipLost("Member is no longer eligible")
            cursor.execute(
                """
                UPDATE metadata.app_members
                   SET state = COALESCE(%s, state),
                       drain_started_at = CASE WHEN %s = 'draining'
                           THEN COALESCE(drain_started_at,statement_timestamp()) ELSE drain_started_at END,
                       retired_at = CASE WHEN %s = 'retired'
                           THEN statement_timestamp() ELSE retired_at END,
                       expires_at = clock_timestamp() + make_interval(secs => %s)
                 WHERE route_id = %s AND expires_at > clock_timestamp()
                 RETURNING state
                """,
                (target, target, target, LEASE_SECONDS, ref.route_id),
            )
            row = cursor.fetchone()
            if row is None:
                raise MembershipLost("Member lease expired")
            return row["state"]

    def activate(self, ref: MemberRef) -> None:
        self._change(ref, ("joining",), "ready")

    def renew(self, ref: MemberRef) -> str:
        return self._change(ref, ("joining", "ready", "draining"), None)

    def drain(self, ref: MemberRef) -> None:
        self._change(ref, ("ready", "draining"), "draining")

    def acknowledge_drain(self, ref: MemberRef) -> None:
        with self._lifecycle() as db, db.cursor() as cursor:
            self.guard(cursor, ref, existing=True)
            cursor.execute(
                """
                UPDATE metadata.app_members SET drain_observed_at=clock_timestamp()
                 WHERE incarnation=%s AND state='draining' AND expires_at>clock_timestamp()
                """,
                (ref.incarnation,),
            )
            if cursor.rowcount != 1:
                raise MembershipLost("Drain no longer belongs to this member")

    def retire(self, ref: MemberRef) -> None:
        self._change(ref, ("joining", "draining"), "retired")

    def guard(
        self,
        cursor: Any,
        ref: MemberRef,
        *,
        role: str | None = None,
        existing: bool = False,
    ) -> None:
        """Guard a short mutation in its own transaction, before operation locks.

        A draining owner can finish existing work only. The caller still checks
        the actor, grants, binding and operation generation under its own locks.
        """
        self._check_ref(ref)
        self._gate(cursor, existing=existing)
        if not transaction_active(cursor):
            raise MembershipLost("A fenced action requires a transaction")
        cursor.execute(
            """
            WITH member AS MATERIALIZED (
                SELECT expires_at FROM metadata.app_members
                 WHERE epoch = %s AND route_id = %s AND incarnation = %s
                   AND (state = 'ready' OR (%s AND state = 'draining'))
                   AND (%s::text IS NULL OR %s = ANY(roles))
                 FOR SHARE
            )
            SELECT 1 FROM member WHERE expires_at > clock_timestamp()
            """,
            (ref.epoch, ref.route_id, ref.incarnation, existing, role, role),
        )
        if not cursor.fetchone():
            raise MembershipLost("Member cannot authorize this operation")

    def offers(
        self, role: str, *, after: UUID | None = None, limit: int = 64
    ) -> tuple[MemberRef, ...]:
        """Page potential routes. A selection always requires a fresh guard."""
        if limit <= 0:
            raise ValueError("Invalid page size")
        c = self.contract
        with self.connections() as db, db.cursor() as cursor:
            self._gate(cursor)
            cursor.execute(
                """
                SELECT route_id, incarnation FROM metadata.app_members
                 WHERE epoch = %s AND state = 'ready' AND expires_at > clock_timestamp()
                   AND %s = ANY(roles) AND (%s::uuid IS NULL OR route_id > %s)
                 ORDER BY route_id LIMIT %s
                """,
                (c.epoch, role, after, after, limit),
            )
            return tuple(
                MemberRef(c.deployment_id, c.epoch, r["route_id"], r["incarnation"])
                for r in cursor.fetchall()
            )
