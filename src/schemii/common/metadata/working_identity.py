"""Map a verified file binding to the mutually exclusive 0060 / 0083 evidence."""

from __future__ import annotations

from dataclasses import asdict
import json
from typing import Any

from schemii.common.backends.files import WorkingError
from schemii.common.backends.working import (
    AndroidFile,
    WorkingFile,
    WorkingIdentity,
    read_file,
)


def file_columns(file: WorkingIdentity) -> tuple[int, int, str | None, str | None]:
    """Device, inode, Linux birth and the complete tagged alternative, in order."""
    if type(file) is WorkingFile:
        return file.device, file.inode, file.birth, None
    if type(file) is not AndroidFile:
        raise WorkingError("working_unavailable")
    obj = file.database
    return (
        int(obj.device),
        int(obj.inode),
        None,
        json.dumps(asdict(file), separators=(",", ":"), sort_keys=True),
    )


def stored_file(store: str, row: dict[str, Any]) -> WorkingIdentity:
    """A custody record must agree with its parent store and every index column."""
    resource = row["writable_id"]
    device, inode = int(row["device"]), int(row["inode"])
    if row["android_file"] is None:
        return WorkingFile(store, resource, device, inode, row["birth"])
    file = read_file(row["android_file"])
    if (
        type(file) is not AndroidFile
        or row["birth"] is not None
        or (file.store, file.resource) != (store, resource)
        or (file.database.device, file.database.inode) != (str(device), str(inode))
    ):
        raise WorkingError("working_unavailable")
    return file
