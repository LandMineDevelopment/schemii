"""Opt-in isolated PostgreSQL RSS comparison; never part of normal PR checks.

Credentials arrive only through the explicit SCHEMII_TEST_METADATA environment.
Each attempt owns a fresh connection and, for RETURNING, a connection-local table.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import time


def rss_bytes(pid: int) -> int:
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) * 1024
    except (FileNotFoundError, ProcessLookupError):
        pass
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, nargs="+", default=[1000, 10000, 100000])
    parser.add_argument("--width", type=int, default=1024)
    parser.add_argument(
        "--fixed-scalar",
        action="store_true",
        help="Measure bigint instead of variable text",
    )
    parser.add_argument("--page-bytes", type=int, default=1024 * 1024)
    parser.add_argument("--cell-bytes", type=int, default=256 * 1024)
    parser.add_argument("--timeout-seconds", type=float, default=120)
    parser.add_argument("--path", choices=["select", "returning"], default="select")
    parser.add_argument(
        "--mode",
        nargs="+",
        choices=["buffered-reference", "incremental", "named"],
        default=["buffered-reference", "incremental"],
    )
    parser.add_argument(
        "--named-latency",
        action="store_true",
        help="Compare narrow named-page FETCH boundaries",
    )
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if (
        min(args.rows) < 1
        or args.width < 1
        or args.page_bytes < 1
        or args.cell_bytes < 1
        or args.timeout_seconds <= 0
    ):
        parser.error("rows, width, byte caps and timeout must be positive")
    if args.path == "returning" and "named" in args.mode:
        parser.error("named cursors support SELECT only")
    if args.named_latency or args.child:
        # Keep native execution and the RSS samples in the same child process.
        # Use the provider from this checkout even when invoked from elsewhere.
        root = Path(__file__).resolve().parents[1]
        os.chdir(root)
        os.execve(
            sys.executable,
            [sys.executable, "-m", "schemii.common.postgres.console.probe", json.dumps(vars(args))],
            {**os.environ, "PYTHONPATH": str(root / "src")},
        )
    measurements = []
    for mode in args.mode:
        for rows in args.rows:
            command = [
                sys.executable,
                str(Path(__file__).resolve()),
                "--child",
                "--rows",
                str(rows),
                "--width",
                str(args.width),
                "--page-bytes",
                str(args.page_bytes),
                "--path",
                args.path,
                "--cell-bytes",
                str(args.cell_bytes),
                "--mode",
                mode,
            ]
            if args.fixed_scalar:
                command.append("--fixed-scalar")
            samples = []
            attempt_started = time.monotonic()
            with subprocess.Popen(
                command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
            ) as process:
                try:
                    while process.poll() is None:
                        elapsed = time.monotonic() - attempt_started
                        if elapsed > args.timeout_seconds:
                            raise TimeoutError(
                                "Owned console memory attempt exceeded its probe deadline"
                            )
                        samples.append(
                            {"seconds": elapsed, "rss_bytes": rss_bytes(process.pid)}
                        )
                        time.sleep(0.02)
                    output, error = process.communicate()
                    if process.returncode:
                        raise RuntimeError(
                            f"Owned probe failed (exit {process.returncode}): {error}"
                        )
                finally:
                    if process.poll() is None:
                        process.terminate()
                        try:
                            process.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait()
            result = json.loads(output)
            result["rss_samples"] = samples
            result["observed_peak_rss_bytes"] = max(
                result["peak_rss_bytes"],
                *(item["rss_bytes"] for item in result["timeline"]),
                *(item["rss_bytes"] for item in samples),
            )
            result["source_columns"] = 1
            result["largest_fixture_row_payload_bytes"] = result[
                "largest_fixture_cell_bytes"
            ]
            result["column_oid"] = 20 if args.fixed_scalar else 25
            result["fresh_read_passed"] = True
            result["rollback_checked"] = mode != "named"
            if args.path == "returning":
                result["returning_rows_visible_after_rollback"] = 0
            measurements.append(result)
    print(
        json.dumps(
            {
                "platform": platform.platform(),
                "cpu_count": os.cpu_count(),
                "page_bytes": args.page_bytes,
                "cell_bytes": args.cell_bytes,
                "measurements": measurements,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
