"""Private Android v2 inventory. Decoding supplies identities, never authority.

The trusted host supplies the installation and current pin independently of
the manifest. The native owner checks publication generation and verifies the
locked roots, every object mark and inode generation against live anchors.
"""

from __future__ import annotations

from datetime import datetime
from hashlib import sha256
import json
from unicodedata import normalize

from schemii.common.backends.files import WorkingError, WritableInfo
from schemii.common.backends.working import (
    AndroidFile,
    AndroidObject,
    StoreImage,
    read_object,
    require_distinct_objects,
)

from ..writable import MAX_ENTRIES, MAX_MANIFEST, STAMP
from .fields import digest, fields, integer, require
from .frames import _decode


def _domain(name: str, installation: str, root: AndroidObject) -> str:
    parts = [
        name,
        installation,
        root.device,
        root.inode,
        root.generation,
        root.creationId,
    ]
    return sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


def read_inventory(
    raw: bytes,
    *,
    installation: str,
    expected_pin: str,
    root: AndroidObject,
    backup_root: AndroidObject | None,
) -> StoreImage:
    """Check one attachment's exact manifest bytes against the host's selection."""
    try:
        require(type(raw) is bytes and 0 < len(raw) <= MAX_MANIFEST)
        require(digest(installation) and digest(expected_pin))
        require(sha256(raw).hexdigest() == expected_pin)
        doc = _decode(raw)
        fields(doc, "version", "root", "databases")
        require(integer(doc["version"], 2, 2))
        require(type(root) is AndroidObject and read_object(doc["root"]) == root)
        rows = doc["databases"]
        require(type(rows) is list and len(rows) <= MAX_ENTRIES)

        store = _domain("schemii.android.store.v2", installation, root)
        objects = [root]
        entries = []
        for row in rows:
            fields(row, "writable_id", "label", "created_at", "directory", "database")
            stamp = row["created_at"]
            require(
                type(stamp) is str
                and datetime.strptime(stamp, STAMP).strftime(STAMP) == stamp
            )
            info = WritableInfo(row["writable_id"], row["label"])
            directory = read_object(row["directory"])
            database = read_object(row["database"])
            require(directory.device == database.device == root.device)
            objects.extend((directory, database))
            entries.append(
                (info, AndroidFile(store, info.writable_id, directory, database))
            )

        # StoreImage cannot see the roots once they have been reduced to IDs.
        if backup_root is not None:
            objects.append(backup_root)
        require_distinct_objects(objects)
        backup = (
            None
            if backup_root is None
            else _domain("schemii.android.backup.v2", installation, backup_root)
        )
        image = StoreImage(tuple(entries), backup)
        labels = {normalize("NFKC", info.label).casefold() for info, _ in image.entries}
        require(len(labels) == len(entries))
        return image
    except ValueError:
        raise WorkingError("working_unavailable") from None
