"""Operator lifecycle on independent, disposable SQLite files."""

from contextlib import closing, redirect_stdout
import importlib.util
from io import StringIO
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory

import pytest

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "dev/sqlite-writable.py"
spec = importlib.util.spec_from_file_location("operator_writable", HELPER)
assert spec and spec.loader
operator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(operator)


@pytest.fixture
def primary():
    # /tmp can be tmpfs. Exercise the actual persistence requirement.
    state = ROOT / ".schemii"
    state.mkdir(mode=0o700, exist_ok=True)
    with TemporaryDirectory(dir=state) as directory:
        yield Path(directory)


@pytest.fixture
def seed(primary):
    source = primary / "private source #1?.sqlite3"
    with closing(sqlite3.connect(source)) as db:
        db.execute("CREATE TABLE items(id INTEGER PRIMARY KEY)")
    return source


def invoke(primary, *args, name="", success=True):
    output = StringIO()
    with redirect_stdout(output):
        if success:
            operator.manage(primary, name, *map(str, args))
        else:
            with pytest.raises(
                (
                    operator.InvalidStorage,
                    operator.writable.InvalidStorage,
                    sqlite3.Error,
                    OSError,
                )
            ):
                operator.manage(primary, name, *map(str, args))
            assert not output.getvalue()
    return output.getvalue().strip()


def test_cli_errors_keep_source_and_storage_paths_private(primary, seed):
    seed.unlink()
    result = subprocess.run(
        [sys.executable, "-I", HELPER, primary, "", "--writable-add", seed, "Demo"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode and not result.stdout and not seed.exists()
    assert "provisioning failed" in result.stderr and "Traceback" not in result.stderr
    assert str(primary) not in result.stderr and seed.name not in result.stderr


def add(primary, seed, label="Demo", name=""):
    published = invoke(primary, "--writable-add", seed, label, name=name)
    assert re.fullmatch("Published writable_[0-9a-f]{32}", published)
    return published.split()[1]


def active(primary, name=""):
    return Path(invoke(primary, "--mount", name=name).split("\t")[2])


def test_seed_is_never_the_working_database_or_implicitly_restored(primary, seed):
    original = seed.read_bytes()
    key = add(primary, seed)
    root = active(primary)
    assert root == primary / ".schemii/sqlite-writable/canonical/active"
    manifest = root / "manifest.json"
    database = root / key / "database.sqlite3"
    assert set(root.iterdir()) == {manifest, database.parent}
    assert set(database.parent.iterdir()) == {database}
    assert not database.samefile(seed)
    assert seed.name not in manifest.read_text()
    assert json.loads(manifest.read_bytes())["databases"][0]["writable_id"] == key
    for path, mode in [
        (root, 0o750),
        (manifest, 0o440),
        (database.parent, 0o3770),
        (database, 0o660),
    ]:
        assert stat.S_IMODE(path.stat().st_mode) == mode
        assert path.stat().st_uid == os.geteuid()
    listing = invoke(primary, "--writable-list")
    assert re.fullmatch(key + r"\t[0-9T:Z-]+\twritable\tDemo", listing)
    with closing(sqlite3.connect(database)) as db:
        db.execute("INSERT INTO items DEFAULT VALUES")
        db.commit()
    assert seed.read_bytes() == original and database.read_bytes() != original
    assert invoke(primary, "--writable-list") == listing and active(primary) == root
    other = add(primary, seed, "Other")
    assert other != key
    backup = primary / "backup.sqlite3"
    backup.write_bytes(database.read_bytes())
    invoke(primary, "--writable-retire", key)
    retained = root.parent / "retired" / key / database.name
    assert retained.read_bytes() == backup.read_bytes()
    assert key not in invoke(primary, "--writable-list")
    invoke(primary, "--writable-retire", key, success=False)
    replacement = add(primary, backup)
    assert replacement not in (key, other)
    assert (
        active(primary) / replacement / database.name
    ).read_bytes() == backup.read_bytes()
    invoke(primary, "--writable-retire", replacement)
    invoke(primary, "--writable-retire", other)
    assert not invoke(primary, "--writable-list")
    invoke(primary, "--mount", success=False)


def test_registration_reuse_preserves_detached_storage(primary, seed):
    registration = primary / ".schemii/isolated/alpha"
    registration.mkdir(parents=True)
    first = add(primary, seed, name="alpha")
    root = active(primary, "alpha")
    assert root.parent.name.startswith("alpha-")
    assert not root.is_relative_to(registration)
    assert first != add(primary, seed)
    invoke(primary, "--writable-retire", first, success=False)
    registration.rename(registration.parent / "detached")
    registration.mkdir()
    invoke(primary, "--mount", name="alpha", success=False)
    second = add(primary, seed, name="alpha")
    assert second != first and root != active(primary, "alpha")
    assert (root / first / "database.sqlite3").read_bytes() == seed.read_bytes()


@pytest.mark.parametrize(
    "bad",
    [
        "-journal",
        "-wal",
        "-shm",
        "wal-mode",
        "hardlink",
        "symlink",
        "fifo",
        "missing",
        "trailing-page",
        "empty",
        "invalid",
        "managed",
        "relative",
        "uri",
    ],
)
def test_unsafe_source_rejected_without_changing_selection(primary, seed, bad):
    key = add(primary, seed)
    root = active(primary)
    working = root / key / "database.sqlite3"
    if bad.startswith("-"):
        Path(str(seed) + bad).touch()
    elif bad == "wal-mode":
        with closing(sqlite3.connect(seed)) as db:
            db.execute("PRAGMA journal_mode=WAL")
    elif bad == "hardlink":
        (primary / "alias").hardlink_to(seed)
    elif bad == "symlink":
        alternate = primary / "alias"
        alternate.symlink_to(seed)
        seed = alternate
    elif bad == "fifo":
        seed = primary / "pipe"
        os.mkfifo(seed)
    elif bad == "missing":
        seed.unlink()
    elif bad == "trailing-page":
        seed.write_bytes(seed.read_bytes() + bytes(4096))
    elif bad == "empty":
        seed.write_bytes(b"")
    elif bad == "invalid":
        seed.write_bytes(seed.read_bytes()[:100] + bytes(seed.stat().st_size - 100))
    elif bad == "managed":
        seed = working
    elif bad == "relative":
        seed = Path("relative")
    elif bad == "uri":
        seed = Path(seed.as_uri())
    before = seed.read_bytes() if seed.is_file() else None
    invoke(primary, "--writable-add", seed, "Other", success=False)
    assert active(primary) == root
    assert list(root.glob("writable_*")) == [working.parent]
    if before is not None:
        assert seed.read_bytes() == before
    elif bad == "missing":
        assert not seed.exists()


@pytest.mark.parametrize(
    "label", ["Ｓtrasse", "file:private", "a／b", " trailing", "", ".."]
)
def test_labels_use_snapshot_rules(primary, seed, label):
    add(primary, seed, "Straße")
    invoke(primary, "--writable-add", seed, label, success=False)


def test_preserve_suspect_file_and_journal_for_offline_repair(primary, seed):
    key = add(primary, seed)
    root = active(primary)
    database = root / key / "database.sqlite3"
    journal = database.with_name(database.name + "-journal")
    journal.write_bytes(b"reserved recovery material")
    database.unlink()
    invoke(primary, "--mount", success=False)
    assert not database.exists()
    invoke(primary, "--writable-retire", key)
    assert (
        root.parent / "retired" / key / journal.name
    ).read_bytes() == b"reserved recovery material"
    assert add(primary, seed) != key


def test_publication_interruption_restores_the_previous_directory(
    primary, seed, monkeypatch
):
    key = add(primary, seed)
    root = active(primary)
    database = root / key / "database.sqlite3"
    info = database.stat()
    selected = (root / "manifest.json").read_bytes()

    def interrupt(path, destination):
        assert destination == root / "manifest.json"
        raise OSError("interrupted publication")

    monkeypatch.setattr(Path, "replace", interrupt)
    for action in [("--writable-retire", key), ("--writable-add", str(seed), "Other")]:
        with pytest.raises(OSError, match="interrupted publication"):
            operator.manage(primary, "", *action)
        assert (root / "manifest.json").read_bytes() == selected
        assert active(primary) == root and os.path.samestat(info, database.stat())


def test_overlay_is_app_only_and_never_creates_missing_storage():
    overlay = (ROOT / "dev/compose.writable.yaml").read_text()
    base = (ROOT / "compose.test.yaml").read_text()
    assert "SCHEMII_SQLITE_WRITABLE" not in base and "/run/schemii/writable" not in base
    assert re.findall(r"^  (\S+):$", overlay, re.MULTILINE) == ["schemii"]
    assert "read_only: false" in overlay and "create_host_path: false" in overlay
    assert "target: /run/schemii/writable" in overlay
    assert "SCHEMII_SQLITE_WRITABLE_ROOT: /run/schemii/writable" in overlay
    assert "SQLITE_TMPDIR: /tmp" in overlay and "SCHEMII_WRITABLE_GID:?" in overlay
    assert (
        "SCHEMII_WRITABLE_DIRECTORY:?" in overlay
        and "SCHEMII_SQLITE_WRITABLE_PIN:?" in overlay
    )
