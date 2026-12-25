"""Native child of the opt-in, isolated Console memory diagnostic."""

from argparse import Namespace
import json
import os
from pathlib import Path
import resource
import statistics
import sys
import time

import psycopg
from psycopg import pq
from psycopg.rows import dict_row

from schemii.common.backends.errors import ConsoleLimitError
from schemii.common.backends.results import Statement
from schemii.common.query_executions.cancellation import check_query_authority as _check

from .execution import ConsoleValueLimitError, json_console_value
from .gateway import Portals
from .incremental import execute_console_statements


def child(args: Namespace) -> None:
    timeline: list[dict[str, object]] = []
    started = time.monotonic()

    def sample(phase: str) -> None:
        try:
            status = Path("/proc/self/status").read_text().splitlines()
            rss = next(
                (
                    int(line.split()[1]) * 1024
                    for line in status
                    if line.startswith("VmRSS:")
                ),
                0,
            )
        except FileNotFoundError:
            rss = 0
        timeline.append(
            {
                "phase": phase,
                "seconds": time.monotonic() - started,
                "rss_bytes": rss,
            }
        )

    sample("before_connect")
    count = args.rows[0]
    width = len(str(count)) if args.fixed_scalar else args.width
    with psycopg.connect(
        os.environ["SCHEMII_TEST_METADATA_DSN"],
        password=os.environ["SCHEMII_TEST_METADATA_PASSWORD"],
        row_factory=dict_row,
    ) as connection:
        server_version = connection.info.server_version
        if args.path == "returning":
            connection.execute(
                "CREATE TEMP TABLE memory_marker (id integer, visits integer)"
            )
            connection.execute(
                "INSERT INTO memory_marker SELECT n, 0 FROM generate_series(1, %s) n",
                (count,),
            )
            connection.commit()
            statement = (
                "UPDATE memory_marker SET visits = visits + 1 RETURNING id::bigint"
                if args.fixed_scalar
                else f"UPDATE memory_marker SET visits = visits + 1 RETURNING repeat('x', {width})"
            )
        else:
            statement = (
                f"SELECT n::bigint FROM generate_series(1, {count}) AS n"
                if args.fixed_scalar
                else f"SELECT repeat('x', {width}) FROM generate_series(1, {count})"
            )
        sample("before_query")
        outcome = "complete"
        observed: int | None = None
        try:
            if args.mode[0] == "buffered-reference":
                # Reproduce the old execute-before-limit ownership boundary,
                # including its native PGresult retained during bounded fetches.
                used = 0
                with connection.cursor(row_factory=psycopg.rows.tuple_row) as cursor:
                    cursor.execute(statement)
                    sample("after_buffered_execute")
                    while batch := cursor.fetchmany(100):
                        for row in batch:
                            converted = tuple(
                                json_console_value(value, maximum_bytes=args.cell_bytes)
                                for value in row
                            )
                            used += len(json.dumps(converted).encode())
                            if used > args.page_bytes:
                                observed = used
                                raise ConsoleLimitError(
                                    "preview memory cap",
                                    statement_index=0,
                                    limit=args.page_bytes,
                                    observed=used,
                                )
            elif args.mode[0] == "named":
                if args.path != "select":
                    raise ValueError("named cursors cannot own DML RETURNING")
                portals = Portals(connection, args.page_bytes, args.cell_bytes)
                try:
                    portals.prepare((Statement(statement),), _check)
                    page = portals.page(0, 0, 1000, export=False, check=_check)
                    outcome = "page"
                    observed = len(page)
                    sample("after_named_page")
                finally:
                    portals.close()
            else:
                execute_console_statements(
                    connection,
                    (Statement(statement),),
                    check=_check,
                    maximum_result_bytes=args.page_bytes,
                    maximum_cell_bytes=args.cell_bytes,
                )
        except (ConsoleLimitError, ConsoleValueLimitError) as error:
            outcome = "limit"
            observed = getattr(error, "observed", observed)
        if args.mode[0] != "named":
            sample("after_query")
            connection.rollback()
            if args.path == "returning":
                visits = connection.execute(
                    "SELECT sum(visits) AS visits FROM memory_marker"
                ).fetchone()
                assert visits == {"visits": 0}
            assert connection.execute("SELECT 1 AS healthy").fetchone() == {
                "healthy": 1
            }
            sample("after_rollback_and_fresh_read")
    if args.mode[0] == "named":
        with psycopg.connect(
            os.environ["SCHEMII_TEST_METADATA_DSN"],
            password=os.environ["SCHEMII_TEST_METADATA_PASSWORD"],
        ) as fresh:
            assert fresh.execute("SELECT 1").fetchone() == (1,)
    sample("after_close")
    print(
        json.dumps(
            {
                "mode": args.mode[0],
                "path": args.path,
                "rows": count,
                "width": width,
                "outcome": outcome,
                "observed": observed,
                "server_version": server_version,
                "psycopg": psycopg.__version__,
                "libpq": pq.version(),
                "peak_rss_bytes": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
                * 1024,
                "timeline": timeline,
                "largest_fixture_cell_bytes": width,
                "connection_closed": connection.closed,
            }
        )
    )


class _CountedCursor:
    def __init__(self, cursor: psycopg.RawServerCursor):
        self.cursor = cursor
        self.fetch_sizes: list[int] = []

    def fetchmany(self, size: int):
        self.fetch_sizes.append(size)
        return self.cursor.fetchmany(size)

    def close(self):
        self.cursor.close()


def named_latency(args: Namespace) -> None:
    measurements = []
    modes = ("one-row-reference", "bounded-fixed", "old-batch-reference")
    durations: dict[str, list[float]] = {mode: [] for mode in modes}
    server_version = None
    for trial in range(7):
        for mode in modes if trial % 2 == 0 else reversed(modes):
            with psycopg.connect(
                os.environ["SCHEMII_TEST_METADATA_DSN"],
                password=os.environ["SCHEMII_TEST_METADATA_PASSWORD"],
                row_factory=dict_row,
            ) as connection:
                server_version = connection.info.server_version
                portals = Portals(connection, args.page_bytes, args.cell_bytes)
                portals.prepare(
                    (Statement("SELECT n::bigint FROM generate_series(1, 1000) AS n"),),
                    _check,
                )
                reader = portals.readers[0]
                if mode == "one-row-reference":
                    reader.fixed_row_memory_bytes = None
                if reader.cursor is None:
                    raise RuntimeError("Expected a streaming SELECT portal")
                cursor = _CountedCursor(reader.cursor)
                reader.cursor = cursor
                try:
                    started = time.perf_counter()
                    if mode == "old-batch-reference":
                        # Faithful 77af33c boundary: one FETCH then a straight
                        # conversion/byte-check loop, without new carry costs.
                        raw_rows = cursor.fetchmany(1000)
                        rows = []
                        used_bytes = 0
                        for raw_row in raw_rows:
                            converted = tuple(
                                json_console_value(value, maximum_bytes=args.cell_bytes)
                                for value in raw_row
                            )
                            row_bytes = len(
                                json.dumps(converted, ensure_ascii=False).encode(
                                    "utf-8"
                                )
                            )
                            assert used_bytes + row_bytes <= args.page_bytes
                            rows.append(converted)
                            used_bytes += row_bytes
                        page = tuple(rows)
                    else:
                        page = portals.page(0, 0, 1000, export=False, check=_check)
                    elapsed = time.perf_counter() - started
                    assert len(page) == 1000 and sum(row[0] for row in page) == 500500
                    durations[mode].append(elapsed)
                    measurements.append(
                        {
                            "trial": trial,
                            "mode": mode,
                            "seconds": elapsed,
                            "source_rows": 1000,
                            "source_columns": 1,
                            "column_oid": 20,
                            "largest_cell_bytes": 4,
                            "serialized_page_bytes": sum(
                                len(json.dumps(row).encode()) for row in page
                            ),
                            "fetch_calls": len(cursor.fetch_sizes),
                            "largest_fetch_rows": max(cursor.fetch_sizes),
                        }
                    )
                finally:
                    portals.close()
    print(
        json.dumps(
            {
                "topology": "Shared-host disposable PostgreSQL loopback; alternating fresh snapshots",
                "page_bytes": args.page_bytes,
                "server_version": server_version,
                "psycopg": psycopg.__version__,
                "libpq": pq.version(),
                "measurements": measurements,
                "median_seconds": {
                    mode: statistics.median(times) for mode, times in durations.items()
                },
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    request = Namespace(**json.loads(sys.argv[1]))
    if not all(
        type(value) is int and value > 0
        for value in (
            request.rows[0],
            request.width,
            request.cell_bytes,
            request.page_bytes,
        )
    ):
        raise ValueError("Probe dimensions must be positive integers")
    if request.named_latency:
        named_latency(request)
    else:
        child(request)
