"""Run the launcher's Python probe with simulated image identity and real SQLite."""

from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from schemii.common.sqlite import writable
from tests.test_sqlite_writable import mounted as mounted
from tests.test_writable_provisioning import ROOT, primary as primary, seed as seed

PAYLOAD = (
    (ROOT / "dev/sqlite-writable.sh")
    .read_text()
    .split("<<'PY'\n")[1]
    .split("\nPY\n")[0]
)


@pytest.fixture
def image(mounted, monkeypatch):
    root = mounted.parent.parent
    monkeypatch.setenv("SQLITE_TMPDIR", "/tmp")
    monkeypatch.setattr(os, "geteuid", lambda: 10001)
    monkeypatch.setattr(os, "getegid", lambda: 10001)
    monkeypatch.setattr(os, "getgroups", lambda: [root.stat().st_gid])
    monkeypatch.setattr(
        os,
        "statvfs",
        lambda path: SimpleNamespace(f_flag=0, f_blocks=4096, f_frsize=4096),
    )
    return mounted


def probe():
    exec(compile(PAYLOAD, "writable_probe_image", "exec"), {})


def test_packaged_probe_opens_working_file_without_create_and_rolls_back_elsewhere(
    image, monkeypatch, capsys
):
    before = image.stat()
    original = image.read_bytes()
    op = os.open
    connect = sqlite3.connect
    flags, queries, files = [], [], []

    def track(path, mode, *args, **kwargs):
        if path == image:
            flags.append(mode)
        return op(path, mode, *args, **kwargs)

    def observe(path, *args, **kwargs):
        if path != ":memory:":
            assert path.parent.parent == image.parent
            assert not path.exists()
            files.append(path)
        db = connect(path, *args, **kwargs)
        db.set_trace_callback(queries.append)
        return db

    monkeypatch.setattr(os, "open", track)
    monkeypatch.setattr(sqlite3, "connect", observe)
    probe()
    assert flags and all(
        f & os.O_RDWR and f & os.O_NOFOLLOW and not f & (os.O_CREAT | os.O_TRUNC)
        for f in flags
    )
    assert "BEGIN IMMEDIATE" in queries and "ROLLBACK" in queries
    assert files and all(not f.parent.exists() for f in files)
    assert set(image.parent.iterdir()) == {image}
    assert (
        image.read_bytes() == original
        and before.st_ctime_ns == image.stat().st_ctime_ns
    )
    assert capsys.readouterr() == (
        f"SQLite {sqlite3.sqlite_version} writable storage probe passed\n",
        "",
    )


@pytest.mark.parametrize(
    "bad",
    ["identity", "readonly", "scratch", "mount", "pin", "database", "scratch-size"],
)
def test_incompatible_image_aborts_without_private_details(
    image, monkeypatch, capsys, bad
):
    if bad == "identity":
        monkeypatch.setattr(os, "getegid", lambda: 10)
    elif bad == "readonly":
        monkeypatch.setattr(
            os, "statvfs", lambda path: SimpleNamespace(f_flag=os.ST_RDONLY)
        )
    elif bad == "scratch":
        monkeypatch.setenv("SQLITE_TMPDIR", str(image.parent))
    elif bad == "mount":
        monkeypatch.delenv("SCHEMII_SQLITE_WRITABLE_ROOT")
    elif bad == "pin":
        monkeypatch.setenv("SCHEMII_SQLITE_WRITABLE_PIN", "0" * 64)
    elif bad == "database":
        image.unlink()
    elif bad == "scratch-size":
        monkeypatch.setattr(
            os,
            "statvfs",
            lambda path: SimpleNamespace(f_flag=0, f_blocks=4097, f_frsize=4096),
        )
    with pytest.raises(SystemExit) as exc:
        probe()
    assert (
        exc.value.code == "SQLite writable feature, mount or storage validation failed"
    )
    assert capsys.readouterr() == ("", "")
    if bad == "database":
        assert not image.exists()


def test_probe_leaves_hot_journal_for_sqlite_recovery(image, monkeypatch):
    # Force dirty pages out of cache and exit without normal connection close.
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute("PRAGMA cache_size=2")
db.execute("BEGIN IMMEDIATE")
db.execute("CREATE TABLE interrupted(x)")
db.execute("INSERT INTO interrupted VALUES (zeroblob(100000))")
os._exit(0)
""",
            image,
        ],
        check=True,
        timeout=10,
    )
    journal = image.with_name(writable.JOURNAL)
    assert journal.stat().st_size > 512
    dirty = image.read_bytes(), journal.read_bytes()
    assert dirty[1][:8] == bytes.fromhex("d9d505f920a163d7")
    lstat = Path.lstat

    def image_owner(path):
        info = lstat(path)
        if path == journal:
            # The subprocess used our real UID. Simulate only the image UID
            # that owns the journal inside the actual sticky directory.
            fields = list(info)
            fields[4] = 10001
            return os.stat_result(fields)
        return info

    with monkeypatch.context() as app:
        app.setattr(Path, "lstat", image_owner)
        probe()
    assert dirty == (image.read_bytes(), journal.read_bytes())
    with closing(sqlite3.connect(image)) as recovered:
        assert recovered.execute("SELECT name FROM sqlite_schema").fetchall() == [
            ("items",)
        ]
        assert recovered.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    assert not journal.exists()
