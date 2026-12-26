"""Server-side evidence for assistant disclosures, retaining exact per-source grants."""

from dataclasses import dataclass, field, replace

from schemii.common.ai.pi import PiError
from schemii.common.ai.targets import fingerprint
from schemii.common.api.errors import ApiProblem
from schemii.common.backends import TargetOperation
from schemii.common.connections.routes import discovery_errors


_OPERATIONS = {op.value for op in TargetOperation}


def granted_operations(connections, profile, binding, requested, *, grant=None, report_only=False) -> tuple[str, ...]:
    """Check only requested operations against this single current profile.

    A page can contain independent answers about the same profile. Withhold
    only the answers that require a revoked operation.
    """
    allowed = []
    for name in sorted(requested):
        try:
            with discovery_errors():
                connections.check_profile_operation(
                    binding.actor_id,
                    binding.product,
                    profile,
                    TargetOperation(name),
                    expected=binding,
                    grant=grant,
                    report_only=report_only,
                )
        except ApiProblem:
            continue
        allowed.append(name)
    return tuple(allowed)


def covers(current, expected) -> bool:
    return all(
        key in current and current[key].covers(entry) for key, entry in expected.items()
    )


def requirements(*sources, records=()) -> dict[str, set[str]]:
    """Collect the operations to check in one joint metadata decision."""
    requested: dict[str, set[str]] = {}
    for entries in sources:
        for key, entry in entries.items():
            requested.setdefault(key, set()).update(entry.operations)
    for record in records:
        for key, names in (TurnInventory.requirements(record) or {}).items():
            requested.setdefault(key, set()).update(names)
    return requested


@dataclass(frozen=True)
class InventoryEntry:
    authority: str
    revision: int
    layout_revision: int | None = None
    explore_revision: int | None = None
    operations: tuple[str, ...] = ()

    def covers(self, required: "InventoryEntry") -> bool:
        return (
            set(required.operations).issubset(self.operations)
            and replace(self, operations=required.operations) == required
        )

    @classmethod
    def from_item(cls, item, authority):
        return cls(
            authority,
            item["revision"],
            item.get("layoutRevision"),
            item.get("exploreRevision"),
        )


class Inventory(list):
    """The provider sees a JSON list. Only the server retains its evidence."""

    def __init__(self):
        super().__init__()
        self.evidence: dict[str, InventoryEntry] = {}

    def add(self, item, authority, operations=()):
        self.append(item)
        self.evidence[item["id"]] = replace(
            InventoryEntry.from_item(item, authority), operations=operations
        )


@dataclass
class TurnInventory:
    """Record only entries actually disclosed, once across all rounds and reviews."""

    entries: dict[str, InventoryEntry] = field(default_factory=dict)
    temporary: bool = False
    deleted_model: str | None = None

    def proof(self):
        # Persist only opaque IDs, required operation names and a digest of
        # the original grants, identities and revisions. No tool output.
        return {
            "requirements": {
                key: list(entry.operations) for key, entry in self.entries.items()
            },
            "temporary": self.temporary,
            "digest": fingerprint(self),
        }

    @staticmethod
    def requirements(record):
        proof = record.get("sourceProof")
        if not isinstance(proof, dict):
            return None
        required = proof.get("requirements")
        if (
            not isinstance(required, dict)
            or not isinstance(proof.get("temporary"), bool)
            or not isinstance(proof.get("digest"), str)
            or any(
                not isinstance(key, str)
                or not isinstance(names, list)
                or not all(
                    isinstance(name, str) and name in _OPERATIONS for name in names
                )
                for key, names in required.items()
            )
        ):
            return None  # A legacy review cannot prove the contributing operations.
        return required

    @classmethod
    def verified(cls, record, current):
        required = cls.requirements(record)
        if required is None:
            return None
        proof = record["sourceProof"]
        candidate = cls(temporary=proof["temporary"])
        for key, names in required.items():
            if key not in current or not set(names).issubset(current[key].operations):
                return None
            candidate.entries[key] = replace(current[key], operations=tuple(names))
        return candidate if candidate.proof() == proof else None

    def retain(self, key, entry):
        previous = self.entries.get(key)
        if previous is not None:
            if replace(previous, operations=entry.operations) != entry:
                raise PiError("permission_changed", status=409)
            entry = replace(
                entry,
                operations=tuple(
                    sorted(set(previous.operations).union(entry.operations))
                ),
            )
        self.entries[key] = entry

    def require(self, key, entry, operations):
        # Results and diagnostics of an operation-gated action must not
        # survive as unguarded history, even when the action is a write.
        names = tuple(sorted({op.value for op in operations}))
        self.temporary |= bool(names)
        self.retain(key, replace(entry, operations=names))

    def observe(self, result, *, selected=()):
        if not isinstance(result, dict):
            return
        for listing in result.values():
            if isinstance(listing, Inventory):
                for key, entry in listing.evidence.items():
                    self.retain(key, entry)
                    if key not in selected:
                        self.temporary = True

    def observe_source(self, binding, operations=()):
        # Live source data and secondary models are temporary even with lists off.
        self.temporary = True
        authority = fingerprint(binding)
        self.require(
            binding.identity.profile_id,
            InventoryEntry(authority, binding.identity.revision),
            operations,
        )
        return authority

    def record_revision(self, operation, result, *, model_id=None, secondary=None):
        # Only a successful write by this turn can advance an observed revision.
        # Never replace other entries or unrelated revisions with a fresh list.
        if not isinstance(result, dict):
            return
        if (
            operation == "delete_model"
            and model_id
            and result.get("status") == "succeeded"
        ):
            self.entries.pop(model_id, None)
            self.deleted_model = model_id
            return
        fields = {
            "update_model": ("revision", "revision"),
            "patch_model": ("revision", "revision"),
            "update_layout": ("layout_revision", "layoutRevision"),
            "update_explore": ("explore_revision", "exploreRevision"),
            "update_dashboard": ("revision", "dashboardRevision"),
        }
        key = result.get("dashboardId" if operation == "update_dashboard" else "id")
        if not isinstance(key, str):
            return
        if secondary and (
            operation in fields
            or operation in {"get_model", "create_model", "duplicate_model"}
        ):
            # An independent layout/definition edit must block subsequent delivery,
            # without turning the receipt for a committed write into a failure.
            self.entries.setdefault(key, InventoryEntry.from_item(result, secondary))
        if operation not in fields:
            return
        entry = self.entries.get(key)
        field, receipt = fields[operation]
        if entry is None:
            return
        previous = getattr(entry, field)
        if previous is not None and result.get(receipt) == previous + 1:
            self.entries[key] = replace(entry, **{field: result[receipt]})
