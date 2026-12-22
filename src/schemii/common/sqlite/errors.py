"""Fixed SQLite diagnostics. Never include file or driver details."""


class WorkingError(RuntimeError):
    """The HTTP layer supplies user-facing copy for these stable codes."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class SnapshotError(RuntimeError):
    _MESSAGES = {
        "sqlite_unavailable": "Install a SQLite runtime with the required read controls.",
        "snapshot_busy": "The snapshot is busy. Try again when the lock is released.",
        "snapshot_unavailable": "Check the snapshot mount, ownership and read permissions.",
        "snapshot_invalid": "Check the manifest and provision a clean offline SQLite backup.",
        "snapshot_limit": "Reduce the snapshot size, count or validation workload.",
        "snapshot_stale": "The snapshot changed. Verify and bind a new generation.",
    }

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(self._MESSAGES[code])
