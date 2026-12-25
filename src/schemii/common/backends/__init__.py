"""Public target identities and operation names. No runtime discovery on import."""

from dataclasses import dataclass
from enum import Enum


class TargetOperation(Enum):
    TEST_CONNECTION = "test_connection"
    LIST_NAMESPACES = "list_namespaces"
    INSPECT_CATALOG = "inspect_catalog"
    INSPECT_READABLE = "inspect_readable"
    BROWSE_ROWS = "browse_rows"
    UPDATE_ROW = "update_row"
    CONSOLE_READ = "console_read"
    EXPLAIN = "explain"
    RAW_SESSION = "raw_session"
    MIGRATION_REVIEW = "migration_review"
    MIGRATION_APPLY = "migration_apply"
    BULK_IMPORT = "bulk_import"
    CSV_EXPORT = "csv_export"
    MODEL_READ = "model_read"
    REPORT_READ = "report_read"
    REPORT_EXPORT = "report_export"
    AI_READ = "ai_read"
    AI_WRITE = "ai_write"
    ASSIGN_ROLE = "assign_role"


@dataclass(frozen=True)
class TargetResource:
    """Configured destination independent of login. Live servers lack a generation."""

    backend: str
    parts: tuple[str | int, ...]
    generation: int | None = None


@dataclass(frozen=True)
class TargetIdentity:
    """Non-secret profile and role evidence. Equality does not confer access."""

    resource: TargetResource
    owner_id: str | None
    profile_id: str
    revision: int
    role: str


class BackendUnavailableError(RuntimeError):
    code = "target_backend_unavailable"

    def __init__(self) -> None:
        super().__init__("The requested database backend is unavailable")
