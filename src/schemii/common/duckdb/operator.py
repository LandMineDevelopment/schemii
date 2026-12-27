"""Create a new database from trusted SQL on the launcher's offline staging mount."""

from contextlib import closing
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from . import DATABASE, SETTINGS


def main() -> None:
    import duckdb

    os.umask(0o077)
    with TemporaryDirectory(dir=DATABASE.parent) as directory:
        staged = Path(directory) / DATABASE.name
        with closing(duckdb.connect(str(staged), config=SETTINGS)) as db:
            db.execute("SET lock_configuration = true")
            db.execute(sys.stdin.read())
            db.execute("CHECKPOINT")
        # Publish only a closed database, never replace an existing generation.
        os.link(staged, DATABASE)


if __name__ == "__main__":
    main()
