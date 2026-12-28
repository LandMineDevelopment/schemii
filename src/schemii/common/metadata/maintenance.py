"""One interruptible metadata page per keyed task, with its own commit fence."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import logging
from time import monotonic
from typing import Any

from .permits import Owner

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class Page:
    affected: int
    more: bool = False


Work = Callable[[Any], Page]


class Maintenance:
    """Run only database work on the borrowed cursor. Never hold it for I/O."""

    def __init__(self, owner: Owner, connect: Callable[[], Any]):
        self.owner = owner
        self.connect = connect

    def advance(self, pending: dict[str, Work]) -> bool:
        """Remove a selected key even on failure so independent work can pass."""
        with self.connect() as connection, connection.cursor() as cursor:
            # The ordinary lane may already have tighter operator deadlines.
            cursor.execute("""
                SELECT set_config(s.name, LEAST(NULLIF(s.setting::int, 0), b.ms)::text, true)
                  FROM pg_settings s JOIN (VALUES
                    ('lock_timeout', 150), ('statement_timeout', 1500),
                    ('idle_in_transaction_session_timeout', 2000)
                  ) b(name, ms) ON b.name = s.name
            """)
            self.owner.guard(cursor, role="api")
            cursor.execute(
                """
                SELECT task FROM metadata.maintenance_tasks
                 WHERE task = ANY(%s) AND due_at <= statement_timestamp()
                 ORDER BY due_at, task LIMIT 1 FOR UPDATE SKIP LOCKED
                """,
                (list(pending),),
            )
            row = cursor.fetchone()
            if not row:
                return False
            task = row["task"]
            start = monotonic()
            page = pending.pop(task)(cursor)
            elapsed = int((monotonic() - start) * 1000)
            if elapsed >= 2000 or page.affected < 0:
                raise RuntimeError("Maintenance page exceeded its bounds")
            cursor.execute(
                """
                UPDATE metadata.maintenance_tasks
                   SET due_at = statement_timestamp() + %s * interval '1 second',
                       last_completed_at = statement_timestamp(),
                       last_duration_ms = %s, completions = completions + 1,
                       affected = affected + %s
                 WHERE task = %s
                """,
                (1 if page.more else 60, elapsed, page.affected, task),
            )
            self.owner.guard(cursor, role="api")
        return True

    def sweep(self, work: Mapping[str, Work]) -> None:
        pending = dict(work)
        while pending:
            before = set(pending)
            try:
                if not self.advance(pending):
                    return
            except Exception:
                failed = before.difference(pending)
                if not failed:
                    raise
                # No payloads, owner identifiers or exception details.
                LOGGER.warning("Maintenance page did not complete: %s", failed.pop())
