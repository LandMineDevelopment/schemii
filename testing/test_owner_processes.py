"""Offline lifecycle checks, without a database or access to any deployment."""

from contextlib import contextmanager, redirect_stderr, redirect_stdout
from io import StringIO
import json
from multiprocessing import active_children
from os import getpid
from time import monotonic
from unittest import TestCase, main
from unittest.mock import patch

from owner_processes import Owners, WorkerFailure
from test_owners import run, sizes


@contextmanager
def local():
    yield []


def append(history, value):
    history.append(value)
    return getpid(), tuple(history)


def reject(_):
    raise ValueError("do not return diagnostic text")


class OwnersTest(TestCase):
    def test_growth_and_replacement(self):
        self.assertEqual(
            [sizes(n) for n in (1, 2, 3, 7)], [[1], [1, 2], [1, 3], [1, 3, 7]]
        )
        with Owners(local, deadline=monotonic() + 5) as owners:
            for n in sizes(4):
                keys = owners.grow(n)
                self.assertEqual(len(keys), n)
            self.assertEqual(len(set(owners.pids.values())), 4)
            owners.call(keys, append, 1)
            retained = owners.lose(keys[-1])
            new = owners.grow(4)
            values = owners.call(new, append, 2)
            self.assertNotIn(keys[-1], values)
            for key in new:
                self.assertEqual(
                    values[key], (owners.pids[key], (1, 2) if key in retained else (2,))
                )
            remaining = owners.retire(retained)
            self.assertEqual(len(remaining), 1)
            self.assertNotIn(remaining[0], keys)
            self.assertEqual(owners.call(remaining, append, 3)[remaining[0]][1], (2, 3))
        self.assertTrue(owners.reaped)

    def test_failure_is_redacted(self):
        owners = Owners(local, deadline=monotonic() + 5)
        with self.assertRaisesRegex(WorkerFailure, r"ValueError in reject:\d+") as error:
            with owners:
                owners.call(owners.grow(3), reject)
        self.assertNotIn("diagnostic text", str(error.exception))
        self.assertTrue(owners.reaped)

    def test_timeout_receipt_identifies_the_unfinished_stage(self):
        def timeout(report, stage, deadline):
            with stage("start"):
                pass
            with stage("blocked"):
                raise TimeoutError("private text")

        out, err = StringIO(), StringIO()
        with (
            patch("test_owners.exercise", timeout),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            self.assertEqual(run(3), 1)
        receipt = json.loads(out.getvalue())
        self.assertEqual(receipt["status"], "failed")
        self.assertEqual(receipt["stage"], "blocked")
        self.assertEqual(receipt["last_completed"], "start")
        self.assertEqual(receipt["error"], "TimeoutError")
        self.assertNotIn("private text", out.getvalue() + err.getvalue())

    def test_expired_barrier_reaps_children(self):
        owners = Owners(local, deadline=monotonic() + 5)
        with self.assertRaises(TimeoutError):
            with owners:
                keys = owners.grow(3)
                owners.deadline = monotonic()
                owners.call(keys, append, 1)
        self.assertTrue(owners.reaped)
        self.assertTrue(
            set(owners.pids.values()).isdisjoint(p.pid for p in active_children())
        )


if __name__ == "__main__":
    main()
