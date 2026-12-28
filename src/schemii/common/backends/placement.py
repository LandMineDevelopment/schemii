"""Provider placement in process. The directory owns membership and publication leases."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

from . import BackendUnavailableError, TargetOperation as Op, TargetResource


class Locality(Enum):
    NETWORK = "network"
    IMMUTABLE = "immutable"
    EXCLUSIVE = "exclusive"


class SessionTrait(Enum):
    RETAINED = "retained"
    PINNED_REPORT = "pinned_report"
    RAW = "raw"
    COPY = "copy"
    SQL_BATCH = "sql_batch"
    TYPED_IMPORT = "typed_import"
    DDL = "ddl"
    REBUILD = "rebuild"
    BACKUP = "backup"


_REPORT = frozenset({Op.REPORT_READ, Op.REPORT_EXPORT})
_MIGRATION = frozenset({Op.MIGRATION_REVIEW, Op.MIGRATION_APPLY})
_IMPORT = frozenset({SessionTrait.SQL_BATCH, SessionTrait.TYPED_IMPORT})
_DDL = frozenset({SessionTrait.DDL, SessionTrait.REBUILD})
_READ = frozenset({Op.CONSOLE_READ, Op.MODEL_READ})


@dataclass(frozen=True, slots=True)
class PlacementPolicy:
    """A registration's maximum capabilities, independent of local storage."""

    locality: Locality
    operations: frozenset[Op]
    traits: frozenset[SessionTrait]
    backup_for: frozenset[Op] = frozenset()

    def __post_init__(self) -> None:
        if (
            type(self.locality) is not Locality
            or type(self.operations) is not frozenset
            or not self.operations
            or not all(type(op) is Op for op in self.operations)
            or type(self.traits) is not frozenset
            or not all(type(trait) is SessionTrait for trait in self.traits)
            or type(self.backup_for) is not frozenset
            or not self.backup_for <= self.operations
            or bool(self.backup_for) != (SessionTrait.BACKUP in self.traits)
            or bool(self.operations & _REPORT)
            != (SessionTrait.PINNED_REPORT in self.traits)
            or (SessionTrait.RETAINED in self.traits and not self.operations & _READ)
            or (Op.RAW_SESSION in self.operations) != (SessionTrait.RAW in self.traits)
            or (
                SessionTrait.COPY in self.traits and SessionTrait.RAW not in self.traits
            )
            or (Op.BULK_IMPORT in self.operations) != bool(_IMPORT & self.traits)
            or bool(_MIGRATION & self.operations) != bool(_DDL & self.traits)
        ):
            raise BackendUnavailableError()

    def offer(
        self,
        resource: TargetResource,
        version: int,
        operations: frozenset[Op],
    ) -> ResourceOffer:
        """Intersect this provider with this owner's active storage capabilities."""
        if not operations <= self.operations:
            raise BackendUnavailableError()
        traits = set(self.traits)
        if not operations & self.backup_for:
            traits.discard(SessionTrait.BACKUP)
        if not operations & _MIGRATION:
            traits.difference_update(_DDL)
        if Op.BULK_IMPORT not in operations:
            traits.difference_update(_IMPORT)
        if Op.RAW_SESSION not in operations:
            traits.difference_update({SessionTrait.RAW, SessionTrait.COPY})
        if not operations & _READ:
            traits.discard(SessionTrait.RETAINED)
        if not operations & _REPORT:
            traits.discard(SessionTrait.PINNED_REPORT)
        return ResourceOffer(
            resource, version, self.locality, operations, frozenset(traits)
        )

    def required(
        self,
        operations: frozenset[Op],
        requested: frozenset[SessionTrait],
    ) -> frozenset[SessionTrait] | None:
        """Return None for unsupported operation/trait combinations, before lookup."""
        if (
            type(operations) is not frozenset
            or not operations
            or not operations <= self.operations
            or type(requested) is not frozenset
            or not requested <= self.traits
        ):
            return None
        traits: set[SessionTrait] = set()
        if operations & _READ and SessionTrait.RETAINED in requested:
            traits.add(SessionTrait.RETAINED)
        if Op.RAW_SESSION in operations:
            traits.add(SessionTrait.RAW)
            if operations & {Op.BULK_IMPORT, Op.CSV_EXPORT}:
                traits.add(SessionTrait.COPY)
        # A caller must name its import contract. The shared grant cannot choose it.
        if Op.BULK_IMPORT in operations and SessionTrait.COPY not in traits:
            request = requested & _IMPORT
            if len(request) != 1:
                return None
            traits.update(request)
        if _MIGRATION & operations:
            strategy = requested & _DDL or self.traits & _DDL
            if len(strategy) != 1:
                return None
            traits.update(strategy)
        if _REPORT & operations:
            traits.add(SessionTrait.PINNED_REPORT)
        if self.backup_for & operations:
            traits.add(SessionTrait.BACKUP)
        return frozenset(traits) if requested <= traits <= self.traits else None


@dataclass(frozen=True, slots=True)
class ResourceOffer:
    """Private capabilities of one provider for one resource, never a grant."""

    resource: TargetResource = field(repr=False)
    profile_version: int
    locality: Locality
    operations: frozenset[Op]
    traits: frozenset[SessionTrait]

    def __post_init__(self) -> None:
        if (
            type(self.resource) is not TargetResource
            or type(self.resource.backend) is not str
            or not self.resource.backend
            or type(self.resource.parts) is not tuple
            or not self.resource.parts
            or any(type(part) not in (int, str) for part in self.resource.parts)
            or type(self.profile_version) is not int
            or self.profile_version <= 0
            or type(self.locality) is not Locality
            or type(self.operations) is not frozenset
            or not self.operations
            or not all(type(op) is Op for op in self.operations)
            or type(self.traits) is not frozenset
            or not all(type(trait) is SessionTrait for trait in self.traits)
        ):
            raise BackendUnavailableError()
        version = self.resource.generation
        if (version is None and self.locality is Locality.IMMUTABLE) or (
            version is not None and (type(version) is not int or version <= 0)
        ):
            raise BackendUnavailableError()


@dataclass(frozen=True, slots=True)
class PlacementRequirement(ResourceOffer):
    """Only a single offer may satisfy an indivisible operation."""

    def accepts(self, offer: ResourceOffer) -> bool:
        return (
            type(offer) is ResourceOffer
            and self.resource == offer.resource
            and self.profile_version == offer.profile_version
            and self.locality is offer.locality
            and self.operations <= offer.operations
            and self.traits <= offer.traits
        )

    def require(self, offer: ResourceOffer) -> None:
        if not self.accepts(offer):
            raise BackendUnavailableError()
