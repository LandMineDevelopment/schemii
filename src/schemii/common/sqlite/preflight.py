"""Launcher-only image probes for the selected fixed mounts and runtime."""

from __future__ import annotations

import os
import sys
from time import monotonic


def _snapshots() -> str:
    from schemii.common.backends.budgets import ReadBudget
    from schemii.common.backends.files import QUERY_SECONDS

    from .provider import SNAPSHOT_MOUNT
    from .reader import admit, probe
    from .snapshots import SnapshotRegistry, probe_sqlite

    root = SNAPSHOT_MOUNT
    scratch = os.statvfs(os.environ["SQLITE_TMPDIR"])
    if (
        (os.geteuid(), os.getegid()) != (10001, 10001)
        or os.environ["SCHEMII_SQLITE_SNAPSHOT_ROOT"] != str(root)
        or root.stat().st_gid not in {os.getegid(), *os.getgroups()}
        or not os.statvfs(root).f_flag & os.ST_RDONLY
        or os.environ["SQLITE_TMPDIR"] != "/tmp"
        or not os.access("/tmp", os.W_OK)
        or not 0 < scratch.f_blocks * scratch.f_frsize <= 16 * 1024**2
    ):
        raise ValueError
    version = probe_sqlite()
    registry = SnapshotRegistry(root)
    items = registry.list_snapshots()
    if not items:
        raise ValueError
    for item in items:
        # Fixed version query only. No user profile, credentials or grant.
        budget = ReadBudget.start()
        with admit(budget, "image-preflight", item.snapshot_id):
            digest = registry.fingerprint(item.snapshot_id, item.generation)
            with registry.open_readonly(
                item.snapshot_id,
                item.generation,
                expected_sha256=digest,
                deadline=budget.deadline,
                check=budget.check,
            ) as db:
                limit = min(budget.deadline, monotonic() + QUERY_SECONDS)
                if probe(db, ReadBudget.start(limit, budget.cancel)) != version:
                    raise ValueError
            if registry.fingerprint(item.snapshot_id, item.generation) != digest:
                raise ValueError
    return version


if __name__ == "__main__":
    if sys.argv[1:] == ["snapshots"]:
        try:
            print(f"SQLite {_snapshots()} read-only snapshot probe passed")
        except Exception:
            sys.exit("SQLite feature, mount or snapshot validation failed")
    elif sys.argv[1:] == ["writable"]:
        try:
            from .writable import mounted_image

            with mounted_image() as (version, _):
                print(f"SQLite {version} writable storage probe passed")
        except Exception:
            sys.exit("SQLite writable feature, mount or storage validation failed")
    else:
        sys.exit("Expected snapshots or writable")
