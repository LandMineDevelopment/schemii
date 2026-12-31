"""Private, one-request authority transfer. No route, provider or writer admission."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
import json
import re
from secrets import compare_digest, token_hex
import time
from typing import TYPE_CHECKING, Any

from schemii.common.auth.sessions import SessionEndedError, WriteSession
from schemii.common.backends import TargetOperation as Op
from schemii.common.backends.placement import Locality
from schemii.common.metadata.database import transaction_active

from .handoff import Action
from .models import SCHEMII_CONNECTION_OWNER_ID
from .operations import FILE_WRITES, OperationPlacement

if TYPE_CHECKING:
    from schemii.common.auth.service import AuthService

_VERBS = frozenset({"OPEN_READ", "CALL", "NEXT", "PLAN", "MUTATE", "VALIDATE_DESIGN"})


def _hex(value: object) -> bool:
    return type(value) is str and re.fullmatch("[0-9a-f]{64}", value) is not None


def _digest(*values: object) -> bytes:
    return sha256(json.dumps(values, separators=(",", ":")).encode()).digest()


@dataclass(frozen=True, slots=True, repr=False)
class OwnerBinding:
    """Both ends derive this from the authenticated channel and exact typed request."""

    installation: str
    epoch: str
    seq: int
    handle: str | None
    verb: str
    input_digest: str
    deadline_ms: int

    def __post_init__(self) -> None:
        if (
            not all(_hex(v) for v in (self.installation, self.epoch, self.input_digest))
            or any(
                type(v) is not int or not 0 < v < 2**53
                for v in (self.seq, self.deadline_ms)
            )
            or type(self.verb) is not str
            or self.verb not in _VERBS
            or (
                self.handle is not None
                if self.verb == "VALIDATE_DESIGN"
                else not _hex(self.handle)
            )
        ):
            raise ValueError("Invalid owner binding")

    def evidence(self) -> bytes:
        return _digest(
            self.installation,
            self.epoch,
            self.seq,
            self.handle,
            self.verb,
            self.input_digest,
            self.deadline_ms,
        )

    def remaining_ms(self) -> int:
        # CLOCK_MONOTONIC stops during suspend. Do not substitute a different clock.
        remaining = (
            self.deadline_ms - time.clock_gettime_ns(time.CLOCK_BOOTTIME) // 1_000_000
        )
        if remaining <= 0:
            raise TimeoutError
        return remaining


@dataclass(frozen=True, slots=True, repr=False)
class OwnerScope:
    """Fresh local placement plus digests of the applicable versioned evidence."""

    plan: OperationPlacement
    resource_digest: str
    workspace_digest: str | None = None
    review_digest: str | None = None
    approval_digest: str | None = None
    custody_digest: str | None = None

    def evidence(self, actor: str, binding: OwnerBinding) -> bytes:
        plan = self.plan
        target = plan.binding.identity
        need = plan.requirement
        versions = (
            self.workspace_digest,
            self.review_digest,
            self.approval_digest,
            self.custody_digest,
        )
        if (
            plan.revoked
            or plan.binding.actor_id != actor
            or (not plan.role_id and plan.binding.product != "admin")
            or target.owner_id != SCHEMII_CONNECTION_OWNER_ID
            or target.resource != need.resource
            or need.resource.backend != "sqlite"
            or need.locality not in (Locality.IMMUTABLE, Locality.EXCLUSIVE)
            or plan.primary not in need.operations
            or Op.RAW_SESSION in need.operations
            or not _hex(self.resource_digest)
            or any(v is not None and not _hex(v) for v in versions)
            or binding.verb == "VALIDATE_DESIGN"
        ):
            raise PermissionError
        if binding.verb in ("PLAN", "MUTATE"):
            if (
                need.locality is not Locality.EXCLUSIVE
                or plan.binding.product != "schemii"
            ):
                raise PermissionError
            if binding.verb == "PLAN":
                if (
                    plan.primary not in (Op.MIGRATION_REVIEW, Op.BULK_IMPORT)
                    or not self.workspace_digest
                ):
                    raise PermissionError
            elif (
                plan.primary not in FILE_WRITES
                or need.operations & FILE_WRITES != {plan.primary}
                or (
                    plan.primary is not Op.UPDATE_ROW
                    and not (self.workspace_digest and self.review_digest)
                )
            ):
                raise PermissionError
            if Op.AI_WRITE in need.operations and not self.approval_digest:
                raise PermissionError
        elif need.operations & (FILE_WRITES | {Op.AI_WRITE}):
            raise PermissionError
        # Action covers actor, product, profile, resource, grant and operation set.
        return _digest(
            Action(plan, "").evidence().hex(),
            target.role,
            plan.require_schema,
            self.resource_digest,
            *versions,
        )


@dataclass(frozen=True, slots=True, repr=False)
class DesignScope:
    """File-free validation cannot convey target privileges."""

    grant_revision: int
    workspace_digest: str

    def evidence(self, actor: str, binding: OwnerBinding) -> bytes:
        if (
            binding.verb != "VALIDATE_DESIGN"
            or not _hex(self.workspace_digest)
            or type(self.grant_revision) is not int
            or self.grant_revision < 0
        ):
            raise PermissionError
        return _digest(actor, "schemii", self.grant_revision, self.workspace_digest)


Resolve = Callable[
    [Any, str, WriteSession, OwnerBinding], OwnerScope | DesignScope | None
]


@dataclass(frozen=True, slots=True, repr=False)
class Redeemed:
    actor: str
    session: WriteSession
    scope: OwnerScope | DesignScope


class OwnerHandoffs:
    """Each trusted composition root supplies its own login and resolver.

    Resolve the exact typed operation on this cursor using local code and live
    grants, proofs and approvals. Missing evidence denies the request. Successful
    redemption still requires the ordinary claim, commit and delivery guards.
    """

    def __init__(self, installation: str, auth: AuthService, resolve: Resolve):
        if not _hex(installation) or not auth.enabled or auth.store.factory is None:
            raise PermissionError
        self.installation = installation
        self.auth = auth
        self.resolve = resolve

    def _check(self, binding: OwnerBinding) -> None:
        if (
            type(binding) is not OwnerBinding
            or binding.installation != self.installation
        ):
            raise PermissionError
        binding.remaining_ms()

    def _scope(
        self,
        cursor: Any,
        session: WriteSession,
        binding: OwnerBinding,
        expiry: datetime | None = None,
    ) -> tuple[Redeemed, bytes]:
        self._check(binding)
        if cursor.connection.autocommit:
            raise PermissionError
        reference = session._handoff_reference(self.auth)
        cursor.execute(
            "SELECT * FROM owner_handoff.pin_session(%s, %s)",
            (self.installation, reference),
        )
        row = cursor.fetchone()
        if not row:
            raise SessionEndedError
        actor = row["actor"]
        binding.remaining_ms()
        scope = self.resolve(cursor, actor, session, binding)
        binding.remaining_ms()
        if type(scope) is not OwnerScope and type(scope) is not DesignScope:
            raise PermissionError
        if not transaction_active(cursor):
            raise PermissionError
        proof = _digest(reference, scope.evidence(actor, binding).hex())
        end = min(row["expires_at"], expiry) if expiry else row["expires_at"]
        cursor.execute("SELECT clock_timestamp() < %s AS live", (end,))
        if not cursor.fetchone()["live"]:
            raise PermissionError
        binding.remaining_ms()
        return Redeemed(actor, session, scope), proof

    def issue(self, session: WriteSession, binding: OwnerBinding) -> str:
        self._check(binding)
        if type(session) is not WriteSession:
            raise PermissionError
        reference = session._handoff_reference(self.auth)
        permit = token_hex(32)
        with self.auth.store.factory() as connection, connection.cursor() as cursor:
            _, proof = self._scope(cursor, session, binding)
            cursor.execute(
                "SELECT owner_handoff.issue(%s,%s,%s,%s,%s,%s,%s,%s) AS issued",
                (
                    self.installation,
                    binding.epoch,
                    binding.seq,
                    sha256(bytes.fromhex(permit)).digest(),
                    binding.evidence(),
                    proof,
                    reference,
                    min(binding.remaining_ms(), 15_000),
                ),
            )
            if not cursor.fetchone()["issued"]:
                raise PermissionError
            binding.remaining_ms()
        binding.remaining_ms()
        return permit

    def redeem(self, permit: str, binding: OwnerBinding) -> Redeemed:
        self._check(binding)
        if not _hex(permit):
            raise PermissionError
        with self.auth.store.factory() as connection, connection.cursor() as cursor:
            binding.remaining_ms()
            cursor.execute(
                "SELECT * FROM owner_handoff.redeem(%s,%s,%s)",
                (
                    self.installation,
                    sha256(bytes.fromhex(permit)).digest(),
                    binding.evidence(),
                ),
            )
            row = cursor.fetchone()
            if not row:
                raise PermissionError
            # A failed recheck must never roll back consumption. A lost commit
            # acknowledgement cannot release a scope to the executor.
            connection.commit()
            session = WriteSession._from_handoff(self.auth, row["session_ref"])
            current, proof = self._scope(cursor, session, binding, row["expires_at"])
            if not compare_digest(proof, row["authority"]):
                raise PermissionError
        binding.remaining_ms()
        return current
