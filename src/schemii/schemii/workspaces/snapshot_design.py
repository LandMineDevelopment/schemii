"""Private desired SQLite state, independent of the immutable catalog."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import re

from schemii.common.backends import BackendUnavailableError
from schemii.common.backends.registry import design_dialect
from schemii.common.connections.operations import TargetBinding

from .snapshot_models import SnapshotWorkspace, _schema_fields


@dataclass(frozen=True, slots=True)
class SnapshotDesignState:
    workspace: SnapshotWorkspace
    design_json: str | None = field(repr=False)


_MAX_DESIGN_BYTES = 16 * 1024 * 1024


def _design_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = _schema_fields(pairs)
    if fields.keys() & {"identity", "binding", "eligibility"}:
        raise ValueError("Invalid snapshot design fields")
    return fields


def _invalid_constant(value: str) -> None:
    raise ValueError("Invalid JSON number")


def validate_design_json(binding: TargetBinding, design_json: str) -> None:
    """Check only the envelope of a server-validated document. Never reserialize it."""
    if (
        type(design_json) is not str
        or len(design_json) > _MAX_DESIGN_BYTES
        or len(design_json.encode()) > _MAX_DESIGN_BYTES
    ):
        raise ValueError("Invalid snapshot design size")
    try:
        document = json.loads(
            design_json,
            object_pairs_hook=_design_fields,
            parse_constant=_invalid_constant,
        )
    except (ValueError, RecursionError):
        raise ValueError("Invalid snapshot design JSON") from None
    if (
        not isinstance(document, dict)
        or document.keys()
        != {"version", "engine", "namespace", "objects", "warnings", "fingerprint"}
        or document["engine"] != binding.identity.resource.backend
        or document["namespace"] != "main"
        or not isinstance(document["objects"], list)
        or not all(isinstance(item, dict) for item in document["objects"])
        or not isinstance(document["warnings"], list)
        or not all(isinstance(item, str) for item in document["warnings"])
        or not isinstance(document["fingerprint"], str)
        or not re.fullmatch(r"[0-9a-f]{64}", document["fingerprint"])
    ):
        raise ValueError("Invalid snapshot design envelope")
    try:
        design_dialect(document)
    except BackendUnavailableError:
        raise ValueError("Invalid snapshot design dialect") from None
