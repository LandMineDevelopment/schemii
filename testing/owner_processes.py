"""Spawn independent fixture owners. Only the controller emits a success record."""

import json
import sys
from contextlib import closing, contextmanager, suppress
from multiprocessing import get_context
from multiprocessing.connection import wait
from os import getpid
from secrets import token_hex
from signal import SIGKILL
from time import monotonic


class WorkerFailure(RuntimeError):
    """Only process identity, protocol stage and a redacted failure category."""


def _serve(channel, open_resource, args):
    with closing(channel):
        try:
            with open_resource(*args) as state:
                channel.send(("ready", getpid()))
                while request := channel.recv():
                    action, values = request
                    channel.send(("armed", None))
                    if channel.recv() != "go":
                        raise RuntimeError("broken barrier")
                    channel.send(("done", action(state, *values)))
            channel.send(("closed", None))
        except Exception as error:
            # Never send native diagnostics, target data or configuration to stdout.
            with suppress(OSError):
                origin = error.__cause__ or error
                trace, location = origin.__traceback__, ""
                while trace:
                    frame = trace.tb_frame
                    if not frame.f_globals["__name__"].startswith("psycopg"):
                        location = f" in {frame.f_code.co_name}:{trace.tb_lineno}"
                    trace = trace.tb_next
                label = f"{type(error).__name__}{location} ({type(origin).__name__})"
                channel.send(("error", label))
            raise SystemExit(1) from None


class Owners:
    """Bound all barriers and joins by one deadline within the runner's guard."""

    def __init__(self, open_resource, *args, deadline):
        self.open_resource = open_resource
        self.args = args
        self.deadline = deadline
        self._members = {}
        self.pids = {}
        self.reaped = False

    def __enter__(self):
        return self

    def _remaining(self):
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError
        return remaining

    def _collect(self, names, expected):
        pending = {self._members[k][1]: k for k in names}
        results = {}
        while pending:
            ready = wait(pending, self._remaining())
            if not ready:
                raise TimeoutError
            for channel in ready:
                key = pending.pop(channel)
                try:
                    event, value = channel.recv()
                except EOFError:
                    raise WorkerFailure(f"{key} closed before {expected}") from None
                if event != expected:
                    reason = value if event == "error" else "invalid reply"
                    raise WorkerFailure(f"{key} expected {expected}, received {reason}")
                results[key] = value
        return results

    def grow(self, size):
        ctx = get_context("spawn")
        added = []
        while len(self._members) < size:
            key = token_hex(8)
            assert key not in self.pids and key not in self._members
            parent, child = ctx.Pipe()
            process = ctx.Process(
                target=_serve, args=(child, self.open_resource, self.args)
            )
            try:
                process.start()
            except BaseException:
                parent.close()
                raise
            finally:
                child.close()
            self._members[key] = process, parent
            added.append(key)
        arrived = self._collect(added, "ready")
        for key, pid in arrived.items():
            assert pid == self._members[key][0].pid
        self.pids.update(arrived)
        return tuple(self._members)

    def call(self, keys, action, *args):
        # Every selected owner acknowledges the same command before any runs it.
        keys = tuple(keys)
        channels = [self._members[k][1] for k in keys]
        assert channels and len(set(channels)) == len(channels)
        for channel in channels:
            channel.send((action, args))
        self._collect(keys, "armed")
        for channel in channels:
            channel.send("go")
        return self._collect(keys, "done")

    def _join(self, key, code):
        process, channel = self._members[key]
        process.join(self._remaining())
        if process.is_alive():
            raise TimeoutError
        if process.exitcode != code:
            raise WorkerFailure(f"{key} exited {process.exitcode}")
        channel.close()
        process.close()
        del self._members[key]

    def lose(self, key):
        self._members[key][0].kill()
        self._join(key, -SIGKILL)
        return tuple(self._members)

    def retire(self, keys):
        selected = tuple(keys)
        assert len(selected) == len(set(selected))
        for key in selected:
            self._members[key][1].send(None)
        self._collect(selected, "closed")
        for key in selected:
            self._join(key, 0)
        return tuple(self._members)

    def __exit__(self, kind, *_):
        try:
            if kind is None:
                self.retire(self._members)
        finally:
            # Cover failed startup as well as broken or expired barriers.
            for process, channel in self._members.values():
                channel.close()
                if process.is_alive():
                    process.kill()
            for process, _ in self._members.values():
                process.join(1)
                process.close()
            self._members.clear()
            self.reaped = True


def run_scenario(count, suite, exercise):
    started = monotonic()
    report = dict(
        suite=suite,
        requested=count,
        status="failed",
        stage="setup",
        timings_ms={},
        cohorts={},
        workers_reaped=False,
    )

    @contextmanager
    def stage(name):
        report["stage"] = name
        begin = monotonic()
        print(
            json.dumps(dict(stage=name, elapsed_ms=round((begin - started) * 1000))),
            file=sys.stderr,
            flush=True,
        )
        try:
            yield
            report["last_completed"] = name
        finally:
            report["timings_ms"][name] = round((monotonic() - begin) * 1000, 3)

    try:
        if not __debug__ or count < 1:
            raise RuntimeError("requires assertions and a positive process count")
        exercise(report, stage, started + 22)
        report.update(status="passed", stage="complete")
    except Exception as error:
        report["error"] = type(error).__name__
        # Fixture teardown can reach a pipe already closed by a failed owner.
        # Keep the redacted original cause alongside the cleanup failure.
        worker = error.__context__ if isinstance(error, BrokenPipeError) else error
        if isinstance(worker, WorkerFailure):
            report["worker_error"] = str(worker)
        print(
            json.dumps(dict(stage=report["stage"], error=report["error"])),
            file=sys.stderr,
            flush=True,
        )
    report["elapsed_ms"] = round((monotonic() - started) * 1000, 3)
    print(json.dumps(report), flush=True)
    return int(report["status"] != "passed")
