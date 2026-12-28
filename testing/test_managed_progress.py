"""Offline restart diagnostics. Run with PYTHONPATH=src python testing/test_managed_progress.py."""

import json
import unittest
from concurrent.futures import Future
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

import adapter_fixtures as managed


class ManagedProgressTest(unittest.TestCase):
    def test_failed_restart_reports_only_successful_workers(self):
        providers = [
            SimpleNamespace(engine=name, seed=True) for name in ("first", "second")
        ]
        error = RuntimeError("private detail")
        failed, done, other = Future(), Future(), Future()
        failed.set_exception(error)
        done.set_result(None)
        other.set_exception(RuntimeError("secondary failure"))
        for name, submissions, survivor in (
            ("failure first", [failed, done], "second"),
            ("failure last", [done, failed], "first"),
            ("both failed", [failed, other], None),
            ("submit failed", [done, error], "first"),
            ("abort failed", [failed, done], "second"),
        ):
            progress = managed.ManagedProgress()
            progress.stage = "restart"
            with (
                self.subTest(name),
                patch.object(managed, "FIXTURES", providers),
                patch.object(managed, "mounted_files", return_value=providers),
                patch.object(managed, "ProcessPoolExecutor") as pool,
                patch.object(managed, "get_context") as context,
                patch.object(
                    managed, "as_completed", iter
                ),  # Fix the order of already resolved futures.
                redirect_stderr(StringIO()) as log,
                redirect_stdout(StringIO()) as output,
            ):
                pool.return_value.__enter__.return_value.submit.side_effect = (
                    submissions
                )
                abort = context.return_value.Barrier.return_value.abort
                if name == "abort failed":
                    abort.side_effect = RuntimeError("broken barrier")
                with self.assertRaises(RuntimeError) as caught:
                    managed._restart_files(
                        None, None, {}, {}, {"first": (), "second": ()}, progress
                    )
                self.assertIs(caught.exception, error)
                abort.assert_called_once()
                self.assertEqual(output.getvalue(), "")
                self.assertNotIn("private detail", log.getvalue())
                events = map(json.loads, log.getvalue().splitlines())
                completed = [
                    e for e in events if e["engine"] and e["event"] == "complete"
                ]
                expected = (
                    [(survivor, "worker-stop"), (survivor, "provider")]
                    if survivor
                    else []
                )
                self.assertEqual(
                    [(e["engine"], e["step"]) for e in completed], expected
                )
                for event in completed:
                    self.assertGreaterEqual(event["provider_elapsed_ms"], 0)


if __name__ == "__main__":
    unittest.main()
