"""Exclusive authority over one complete, locally locked mutable store."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from threading import Lock
from typing import Any, Protocol, TYPE_CHECKING, runtime_checkable
from uuid import UUID, uuid4

from schemii.common.backends import BackendUnavailableError, TargetResource
from schemii.common.backends.placement import Locality, SessionTrait
from schemii.common.backends.working import StoreImage, WorkingFile

from .membership import MemberRef, MembershipLost
from .routing import Routes

if TYPE_CHECKING:
    from schemii.common.backends.registry import Registration


@runtime_checkable
class ExclusiveStorage(Protocol):
    """Only the provider can attest to its mount, sidecars and backup domain."""

    def inspect_store(self, *, handoff: bool) -> StoreImage: ...
    def detach_store(self) -> None: ...


@dataclass(frozen=True)
class Assignment:
    authority: UUID
    generation: int
    owner: MemberRef

    def key(self) -> tuple[object, ...]:
        owner = self.owner
        return (
            self.authority,
            self.generation,
            owner.deployment_id,
            owner.epoch,
            owner.route_id,
            owner.incarnation,
        )


@dataclass(frozen=True)
class FencingProof:
    assignment: Assignment
    event: UUID


_MATCH = """
    authority=%s AND generation=%s AND deployment_id=%s AND epoch=%s
    AND route_id=%s AND incarnation=%s
"""


def _require(condition: object) -> None:
    if not condition:
        raise MembershipLost("Mutable storage is unavailable")


def _files(cursor: Any, authority: UUID, store: str) -> tuple[WorkingFile, ...]:
    cursor.execute(
        """
        SELECT writable_id, device, inode, birth FROM metadata.store_resources
        WHERE authority=%s ORDER BY writable_id COLLATE "C" FOR SHARE
    """,
        (authority,),
    )
    return tuple(
        WorkingFile(
            store,
            row["writable_id"],
            int(row["device"]),
            int(row["inode"]),
            row["birth"],
        )
        for row in cursor.fetchall()
    )


class Custody:
    """The application injects the durable receipt check for every writer."""

    def __init__(
        self,
        routes: Routes,
        require_clear: Callable[[Any, tuple[WorkingFile, ...]], None],
    ):
        self.routes = routes
        self.require_clear = require_clear

    def _guard(self, cursor: Any, *, existing: bool = False) -> None:
        self.routes.local.guard(cursor, role="custody", existing=existing)

    def lookup(self, authority: UUID) -> tuple[Assignment, str] | None:
        """Recover an operator's exact handoff reference after a restart."""
        local = self.routes.local.ref
        if not local:
            raise MembershipLost("Storage controller is offline")
        with self.routes.transaction() as cursor:
            self._guard(cursor, existing=True)
            cursor.execute(
                """
                SELECT epoch,route_id,incarnation,generation,state
                  FROM metadata.store_custody WHERE deployment_id=%s AND authority=%s
            """,
                (local.deployment_id, authority),
            )
            row = cursor.fetchone()
            if not row:
                return None
            owner = MemberRef(
                local.deployment_id, row["epoch"], row["route_id"], row["incarnation"]
            )
            return Assignment(authority, row["generation"], owner), row["state"]

    def attach(
        self,
        authority: UUID,
        provider: Registration,
        *,
        previous: Assignment | None = None,
    ) -> Custodian:
        """First assignment or explicit reattachment after a proven release."""
        owner = self.routes.local.ref
        storage = provider.files
        if (
            owner is None
            or type(authority) is not UUID
            or provider.placement.locality is not Locality.EXCLUSIVE
            or not isinstance(storage, ExclusiveStorage)
        ):
            raise BackendUnavailableError()
        # No metadata checkout while probing the physically exclusive store.
        image = storage.inspect_store(handoff=previous is not None)
        store = image.files[0].store
        offer = provider.offer(
            TargetResource(provider.backend, (image.files[0].resource,))
        )
        _require((image.backup is not None) == (SessionTrait.BACKUP in offer.traits))
        generation = previous.generation + 1 if previous else 1
        stamp = Assignment(authority, generation, owner)
        with self.routes.transaction() as cursor:
            self._guard(cursor)
            self.routes.local.guard(cursor, role="api")
            ops = sorted(op.value for op in offer.operations)
            traits = sorted(t.value for t in offer.traits)
            if previous is None:
                cursor.execute(
                    """
                    INSERT INTO metadata.store_custody
                        (authority,generation,deployment_id,epoch,route_id,incarnation,
                         backend,profile_version,store_id,backup_id,operations,traits,state)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'serving')
                    ON CONFLICT DO NOTHING
                """,
                    (
                        *stamp.key(),
                        provider.backend,
                        provider.profile_version,
                        store,
                        image.backup,
                        ops,
                        traits,
                    ),
                )
                _require(cursor.rowcount == 1)
                for info, item in image.entries:
                    cursor.execute(
                        """
                        INSERT INTO metadata.store_resources
                            (authority,writable_id,device,inode,birth,public_label)
                        VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING
                    """,
                        (
                            authority,
                            item.resource,
                            item.device,
                            item.inode,
                            item.birth,
                            info.label,
                        ),
                    )
                    _require(cursor.rowcount == 1)
            else:
                _require(
                    previous.authority == authority
                    and owner.deployment_id == previous.owner.deployment_id
                )
                _require(image.backup is not None)
                cursor.execute(
                    """
                    UPDATE metadata.store_custody
                    SET generation=generation+1,epoch=%s,route_id=%s,incarnation=%s,
                        operations=%s,traits=%s,backup_id=%s,state='serving',changed_at=clock_timestamp()
                    WHERE """
                    + _MATCH
                    + """
                    AND state='detached' AND backend=%s AND profile_version=%s
                    AND store_id=%s AND (backup_id IS NULL OR backup_id=%s)
                """,
                    (
                        owner.epoch,
                        owner.route_id,
                        owner.incarnation,
                        ops,
                        traits,
                        image.backup,
                        *previous.key(),
                        provider.backend,
                        provider.profile_version,
                        store,
                        image.backup,
                    ),
                )
                _require(cursor.rowcount == 1)
                _require(_files(cursor, authority, store) == image.files)
                # A label can change offline without redefining file identity.
                cursor.execute(
                    """
                    UPDATE metadata.store_resources f SET public_label=v.label
                      FROM unnest(%s::text[],%s::text[]) v(writable_id,label)
                     WHERE f.authority=%s AND f.writable_id=v.writable_id
                       AND f.public_label<>v.label
                """,
                    (
                        [info.writable_id for info, _ in image.entries],
                        [info.label for info, _ in image.entries],
                        authority,
                    ),
                )
            self.require_clear(cursor, image.files)
            self._guard(cursor)
        return Custodian(self, provider, storage, stamp, image)

    def fence(
        self, stamp: Assignment, verify: Callable[[Assignment], FencingProof | None]
    ) -> None:
        """After physical isolation only. A missed lease cannot substitute for proof."""
        local = self.routes.local.ref
        _require(local is not None and local.deployment_id == stamp.owner.deployment_id)
        with self.routes.transaction() as cursor:
            self._guard(cursor)
            self._inactive(cursor, stamp)
            cursor.execute(
                "SELECT 1 FROM metadata.store_custody WHERE "
                + _MATCH
                + " AND state<>'detached' FOR SHARE",
                stamp.key(),
            )
            _require(cursor.fetchone() is not None)
        proof = verify(stamp)
        if (
            type(proof) is not FencingProof
            or proof.assignment != stamp
            or type(proof.event) is not UUID
        ):
            raise MembershipLost("Storage fencing unverified")
        with self.routes.transaction() as cursor:
            self._guard(cursor)
            self._inactive(cursor, stamp)
            self._release(cursor, stamp, proof.event, "fenced")

    @staticmethod
    def _inactive(cursor: Any, stamp: Assignment) -> None:
        cursor.execute(
            """
            SELECT 1 FROM metadata.app_members
             WHERE route_id=%s AND incarnation=%s AND state<>'retired'
               AND expires_at>clock_timestamp() FOR SHARE
        """,
            (stamp.owner.route_id, stamp.owner.incarnation),
        )
        _require(cursor.fetchone() is None)

    def _release(
        self, cursor: Any, stamp: Assignment, event: UUID, reason: str
    ) -> None:
        # The exclusive row lock excludes new reservations across all aliases.
        cursor.execute(
            """
            UPDATE metadata.store_custody SET state='detached',changed_at=clock_timestamp()
             WHERE """
            + _MATCH
            + """ AND state<>'detached' RETURNING store_id
        """,
            stamp.key(),
        )
        row = cursor.fetchone()
        if not row:
            raise MembershipLost("Storage assignment changed")
        self.require_clear(cursor, _files(cursor, stamp.authority, row["store_id"]))
        cursor.execute(
            """
            INSERT INTO metadata.store_releases
                (authority,generation,epoch,route_id,incarnation,proof,reason)
            VALUES (%s,%s,%s,%s,%s,%s,%s)
        """,
            (
                stamp.authority,
                stamp.generation,
                stamp.owner.epoch,
                stamp.owner.route_id,
                stamp.owner.incarnation,
                event,
                reason,
            ),
        )
        self._guard(cursor, existing=reason == "detached")


class Custodian:
    """One non-transferable local attachment. Count scopes until native teardown."""

    def __init__(
        self,
        control: Custody,
        provider: Registration,
        storage: ExclusiveStorage,
        stamp: Assignment,
        image: StoreImage,
    ):
        self.control, self.provider, self.storage = control, provider, storage
        self.stamp, self.image = stamp, image
        self._gate = Lock()
        self._active = 0
        self._accepting = True
        self._detached = False

    def require_live(self) -> None:
        local = self.control.routes.local
        _require(local.live and local.ref == self.stamp.owner and not self._detached)

    def pin(self, cursor: Any, *, existing: bool) -> None:
        self.require_live()
        self.control._guard(cursor, existing=existing)
        cursor.execute(
            "SELECT 1 FROM metadata.store_custody WHERE "
            + _MATCH
            + """
            AND (state='serving' OR (%s AND state='draining')) FOR SHARE
        """,
            (*self.stamp.key(), existing),
        )
        _require(cursor.fetchone() is not None)
        self.control._guard(cursor, existing=existing)

    @contextmanager
    def use(self, resource: TargetResource) -> Iterator[CustodyPin]:
        with self._gate:
            self.require_live()
            _require(self._accepting)
            source = next(
                (
                    f
                    for f in self.image.files
                    if resource == TargetResource(self.provider.backend, (f.resource,))
                ),
                None,
            )
            if source is None:
                raise BackendUnavailableError()
            self._active += 1
        try:
            with self.control.routes.transaction(delivery=True) as cursor:
                self.pin(cursor, existing=False)
            yield CustodyPin(self, source)
        finally:
            with self._gate:
                self._active -= 1

    def withdraw(self) -> None:
        """Stop routing now. Existing work may finish under its original identity."""
        with self._gate:
            self._accepting = False
        with self.control.routes.transaction() as cursor:
            self.control._guard(cursor, existing=True)
            cursor.execute(
                """
                UPDATE metadata.store_custody SET state='draining',changed_at=clock_timestamp()
                WHERE """
                + _MATCH
                + """ AND state IN ('serving','draining')
            """,
                self.stamp.key(),
            )
            _require(cursor.rowcount == 1)

    def detach(self) -> None:
        """Quiesce, return the physical lock, then publish the release."""
        self.withdraw()
        with self._gate:
            _require(not self._active)
            if not self._detached:
                with self.control.routes.transaction() as cursor:
                    self.pin(cursor, existing=True)
                    self.control.require_clear(cursor, self.image.files)
                self.storage.detach_store()
                self._detached = True
        with self.control.routes.transaction() as cursor:
            self.control._guard(cursor, existing=True)
            self.control._release(cursor, self.stamp, uuid4(), "detached")


@dataclass(frozen=True)
class CustodyPin:
    holder: Custodian
    file: WorkingFile

    def require_live(self) -> None:
        self.holder.require_live()

    def pin(self, cursor: Any, file: WorkingFile, *, existing: bool = True) -> None:
        _require(self.file == file)
        self.holder.pin(cursor, existing=existing)
