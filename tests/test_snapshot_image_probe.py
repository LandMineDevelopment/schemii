"""Run only the image probe's Python payload against disposable SQLite files."""

import os
import pathlib
import sqlite3
from types import SimpleNamespace

import pytest

from schemii.common.sqlite import policy
from schemii.common.sqlite.reader import SnapshotReader
from tests.test_sqlite_snapshots import _OTHER, _manifest, _snapshot, root as root

_SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "dev/sqlite-snapshots.sh"
_MOUNT = "/run/schemii/snapshots"


def _run_probe(root, monkeypatch):
    payload = _SCRIPT.read_text().split("<<'PY'\n")[1].split("\nPY\n")[0]

    def mount(path):
        assert path == _MOUNT
        return root

    # Simulate only the container's identity, bind and scratch space. The registry,
    # reader, policy and SQLite driver all operate on the real test files.
    with monkeypatch.context() as image:
        image.setenv("SCHEMII_SQLITE_SNAPSHOT_ROOT", _MOUNT)
        image.setenv("SQLITE_TMPDIR", "/tmp")
        image.setattr(pathlib, "Path", mount)
        image.setattr(os, "geteuid", lambda: 10001)
        image.setattr(os, "getegid", lambda: 10001)
        image.setattr(os, "getgroups", lambda: [root.stat().st_gid])
        image.setattr(
            os, "access", lambda path, mode: (path, mode) == ("/tmp", os.W_OK)
        )
        image.setattr(
            os,
            "statvfs",
            lambda path: SimpleNamespace(
                f_flag=os.ST_RDONLY if path == root else 0,
                f_blocks=4096,
                f_frsize=4096,
            ),
        )
        exec(compile(payload, "snapshot_probe_image", "exec"), {})


def test_image_probes_each_pinned_generation_under_the_reader_policy(
    root, monkeypatch, capsys
):
    entries = [_snapshot(root), _snapshot(root, "B", 7, _OTHER)]
    _manifest(root, entries)
    probe = SnapshotReader.probe
    install = policy.install
    bindings = []
    queries = []

    def observe(reader, check, *, expected_sha256):
        resource = check().identity.resource
        bindings.append((resource.parts, resource.generation, expected_sha256))
        return probe(reader, check, expected_sha256=expected_sha256)

    def trace(connection, scope):
        install(connection, scope)
        connection.set_trace_callback(
            lambda sql: queries.append((connection.in_transaction, scope, sql))
        )

    monkeypatch.setattr(SnapshotReader, "probe", observe)
    monkeypatch.setattr(policy, "install", trace)
    _run_probe(root, monkeypatch)
    assert bindings == [
        ((entry["snapshot_id"],), entry["generation"], entry["sha256"])
        for entry in entries
    ]
    assert queries == [(True, policy.Scope.PROBE, "SELECT sqlite_version()")] * 2
    assert capsys.readouterr() == (
        f"SQLite {sqlite3.sqlite_version} read-only snapshot probe passed\n",
        "",
    )


@pytest.mark.parametrize("missing", ["authorizer", "setlimit", "ineffective_limit"])
def test_image_rejects_callable_but_unusable_controls(
    root, monkeypatch, capsys, missing
):
    _manifest(root, [_snapshot(root)])
    connect = sqlite3.connect

    class Incompatible(sqlite3.Connection):
        def set_authorizer(self, handler, /):
            if missing == "authorizer" and handler is not None:
                raise sqlite3.NotSupportedError("private driver detail")
            return super().set_authorizer(handler)

        def setlimit(self, category, limit, /):
            if missing == "setlimit" and category == sqlite3.SQLITE_LIMIT_EXPR_DEPTH:
                raise sqlite3.NotSupportedError("private driver detail")
            return super().setlimit(category, limit)

        def getlimit(self, category, /):
            if (
                missing == "ineffective_limit"
                and category == sqlite3.SQLITE_LIMIT_EXPR_DEPTH
            ):
                return 0  # The build has no expression depth limit.
            return super().getlimit(category)

    monkeypatch.setattr(
        sqlite3,
        "connect",
        lambda *args, **kwargs: connect(*args, **kwargs, factory=Incompatible),
    )
    with pytest.raises(SystemExit) as error:
        _run_probe(root, monkeypatch)
    assert error.value.code == "SQLite feature, mount or snapshot validation failed"
    assert capsys.readouterr() == ("", "")
