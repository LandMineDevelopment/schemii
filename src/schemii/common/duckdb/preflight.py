"""Launcher-only probe in the built application image under its real reader UID."""

from schemii.common.backends.files import SnapshotReadError

from .storage import DuckFiles

if __name__ == "__main__":
    try:
        print(DuckFiles().publication)
    except SnapshotReadError as exc:
        raise SystemExit(exc.code) from None
