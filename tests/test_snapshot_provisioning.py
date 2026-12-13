"""Offline controls for the operator helper. All files are temporary test-owned copies."""

from __future__ import annotations

from contextlib import closing, redirect_stdout
import hashlib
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

import pytest

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "dev/sqlite-snapshots.py"
spec = importlib.util.spec_from_file_location("snapshot_operator", HELPER)
assert spec and spec.loader
operator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(operator)


@pytest.fixture
def source(tmp_path):
    path = tmp_path / "unpublished #1?.sqlite3"
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("CREATE TABLE sample(id INTEGER PRIMARY KEY)")
    yield path
    # Restore owner access for pytest cleanup, including relocated test sets.
    # fwalk skips the intentionally unsafe symlinks in substitution cases.
    for _, _, _, fd in os.fwalk(tmp_path, follow_symlinks=False):
        os.fchmod(fd, 0o700)


def run(primary, action, *args, name="", success=True):
    output = StringIO()
    with redirect_stdout(output):
        if success:
            operator.manage(primary, name, action, *map(str, args))
        else:
            with pytest.raises((operator.InvalidSnapshot, OSError, sqlite3.Error)):
                operator.manage(primary, name, action, *map(str, args))
            assert not output.getvalue()
    return output.getvalue().strip()


def test_operator_cli_sanitizes_failures_and_lists_no_private_data(tmp_path, source):
    def invoke(*args):
        return subprocess.run(
            [sys.executable, "-I", HELPER, tmp_path, "", *args],
            text=True,
            capture_output=True,
            timeout=10,
            check=False,
        )

    added = invoke("--snapshot-add", source, "Demo")
    listed = invoke("--snapshot-list")
    failed = invoke("--snapshot-add", tmp_path / "private-missing", "Another")
    assert added.returncode == listed.returncode == 0
    assert "read_only\tDemo" in listed.stdout
    assert (
        failed.returncode
        and not failed.stdout
        and "provisioning failed" in failed.stderr
    )
    for result in (added, listed, failed):
        text = result.stdout + result.stderr
        assert "Traceback" not in text and str(tmp_path) not in text
        assert "private-missing" not in text and source.name not in text
        assert hashlib.sha256(source.read_bytes()).hexdigest() not in text


def add(primary, source, label="Demo", name=""):
    result = run(primary, "--snapshot-add", source, label, name=name)
    assert re.fullmatch(r"Published snapshot_[a-f0-9]{32} generation 1", result)
    return result.split()[1]


def active(primary, name=""):
    return Path(run(primary, "--mount", name=name))


def entries(root):
    return json.loads((root / "manifest.json").read_bytes())["snapshots"]


def test_publish_refresh_and_retire_keep_source_and_prior_set_intact(tmp_path, source):
    original = source.read_bytes()
    key = add(tmp_path, source, "Démonstration")
    first = active(tmp_path)
    assert first == active(tmp_path)
    assert first.parent == tmp_path / ".schemii/sqlite-snapshots/canonical"
    assert first.resolve() == first
    assert stat.S_IMODE(first.stat().st_mode) == 0o550
    assert stat.S_IMODE(first.parent.stat().st_mode) == 0o700
    manifest = first / "manifest.json"
    body = json.loads(manifest.read_text(encoding="utf-8"))
    (record,) = body["snapshots"]
    assert body == {"version": 1, "snapshots": [record]}
    digest = hashlib.sha256(original).hexdigest()
    assert record == {
        "label": "Démonstration",
        "snapshot_id": key,
        "generation": 1,
        "refreshed_at": record["refreshed_at"],
        "sha256": digest,
    }
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", record["refreshed_at"])
    assert (
        run(tmp_path, "--snapshot-list")
        == f"{key}\t1\t{record['refreshed_at']}\tread_only\tDémonstration"
    )
    copied = first / f"{key}.1.sqlite3"
    assert set(first.iterdir()) == {manifest, copied}
    assert not copied.samefile(source)
    for path in (manifest, copied):
        info = path.stat()
        assert stat.S_IMODE(info.st_mode) == 0o440
        assert info.st_uid == os.geteuid() == first.stat().st_uid
        assert info.st_gid == operator.GID == first.stat().st_gid
        assert info.st_nlink == 1

    # Equal bytes in independent files are valid. An ID always names its own copy.
    other = add(tmp_path, source, "Second")
    updated = tmp_path / "revised.sqlite3"
    updated.write_bytes(original)
    with closing(sqlite3.connect(updated)) as db:
        db.execute("CREATE TABLE second(id INTEGER)")
    revised = updated.read_bytes()
    run(tmp_path, "--snapshot-refresh", key, updated)
    refreshed = active(tmp_path)
    assert refreshed != first
    assert (refreshed / f"{key}.2.sqlite3").read_bytes() == revised
    assert not (refreshed / copied.name).exists()
    assert (refreshed / f"{other}.1.sqlite3").read_bytes() == original
    assert [entry["generation"] for entry in entries(refreshed)] == [2, 1]
    run(tmp_path, "--snapshot-retire", key)
    assert [entry["snapshot_id"] for entry in entries(active(tmp_path))] == [other]
    run(tmp_path, "--snapshot-refresh", key, source, success=False)
    run(tmp_path, "--snapshot-retire", other)
    assert not run(tmp_path, "--snapshot-list")
    run(tmp_path, "--mount", success=False)
    assert source.read_bytes() == copied.read_bytes() == original
    assert updated.read_bytes() == revised


def test_isolated_store_survives_detached_and_is_never_reused_by_name(tmp_path, source):
    registry = tmp_path / ".schemii/isolated"
    registration = registry / "alpha"
    registration.mkdir(parents=True)
    (registry / "beta").mkdir()
    key = add(tmp_path, source, name="alpha")
    first = active(tmp_path, "alpha")
    assert not first.is_relative_to(registry)
    assert first.parent.name.startswith("alpha-")
    assert key != add(tmp_path, source, name="beta")
    add(tmp_path, source)
    assert len({first, active(tmp_path, "beta"), active(tmp_path)}) == 3
    run(tmp_path, "--snapshot-retire", key, name="beta", success=False)
    registration.rename(registry / "detached")
    registration.mkdir()
    run(tmp_path, "--mount", name="alpha", success=False)
    add(tmp_path, source, name="alpha")
    assert active(tmp_path, "alpha") != first
    assert (first / f"{key}.1.sqlite3").read_bytes() == source.read_bytes()


@pytest.mark.parametrize(
    "label",
    [
        "",
        " ",
        " leading",
        "trailing ",
        "x\n",
        "x" * 129,
        "..",
        "．",
        "a/b",
        "a\\b",
        "file:x",
        "a／b",
        "a：b",
    ],
)
def test_public_labels_are_printable_and_path_free(tmp_path, source, label):
    run(tmp_path, "--snapshot-add", source, label, success=False)


@pytest.mark.parametrize("alias", ["STRASSE", "Straße", "Ｓtrasse"])
def test_duplicate_normalized_labels_rejected(tmp_path, source, alias):
    add(tmp_path, source, "Straße")
    first = active(tmp_path)
    run(tmp_path, "--snapshot-add", source, alias, success=False)
    assert active(tmp_path) == first


@pytest.mark.parametrize(
    "bad",
    [
        "-journal",
        "-wal",
        "-shm",
        "dangling",
        "wal-header",
        "link",
        "hardlink",
        "parent-link",
        "missing",
        "fifo",
        "relative",
        "uri",
        "size",
        "corrupt",
        "truncated",
        "empty",
    ],
)
def test_bad_inputs_never_replace_a_live_set(tmp_path, source, bad):
    key = add(tmp_path, source)
    first = active(tmp_path)
    if bad.startswith("-"):
        Path(str(source) + bad).touch()
    elif bad == "dangling":
        Path(str(source) + "-wal").symlink_to(tmp_path / "absent")
    elif bad == "wal-header":
        with closing(sqlite3.connect(source)) as connection:
            connection.execute("PRAGMA journal_mode=WAL")
    elif bad == "link":
        link = tmp_path / "link"
        link.symlink_to(source)
        source = link
    elif bad == "hardlink":
        (tmp_path / "alias").hardlink_to(source)
    elif bad == "parent-link":
        link = tmp_path / "alias"
        link.symlink_to(tmp_path, target_is_directory=True)
        source = link / source.name
    elif bad == "missing":
        source = tmp_path / "missing"
    elif bad == "fifo":
        source = tmp_path / "pipe"
        os.mkfifo(source)
    elif bad == "relative":
        source = Path("relative.sqlite3")
    elif bad == "uri":
        source = Path(source.as_uri())
    elif bad == "size":
        with source.open("r+b") as stream:
            stream.truncate(64 * 1024**2 + 1)
    elif bad == "corrupt":
        with source.open("r+b") as stream:
            stream.seek(100)
            stream.write(b"\0" * 50)
    elif bad == "truncated":
        source.write_bytes(source.read_bytes()[:-1])
    else:
        source.write_bytes(b"")
    run(tmp_path, "--snapshot-refresh", key, source, success=False)
    assert active(tmp_path) == first
    if bad == "missing":
        assert not source.exists()


@pytest.mark.parametrize("action", ["--snapshot-add", "--snapshot-refresh"])
def test_trailing_whole_page_cannot_replace_a_valid_selection(tmp_path, source, action):
    key = add(tmp_path, source)
    selected = active(tmp_path)
    original = source.read_bytes()
    with closing(sqlite3.connect(source)) as db:
        page_size = db.execute("PRAGMA page_size").fetchone()[0]
    padded = tmp_path / "padded.sqlite3"
    padded.write_bytes(original + bytes(page_size))
    # SQLite can ignore a complete trailing page even during integrity checks.
    with closing(sqlite3.connect(padded)) as db:
        assert db.execute("PRAGMA integrity_check(1)").fetchone() == ("ok",)
        pages = db.execute("PRAGMA page_count").fetchone()[0]
        assert pages * page_size == len(original)

    args = (str(padded), "Extra") if action == "--snapshot-add" else (key, str(padded))
    with pytest.raises(operator.InvalidSnapshot, match="page count"):
        operator.manage(tmp_path, "", action, *args)
    assert active(tmp_path) == selected
    assert (selected / f"{key}.1.sqlite3").read_bytes() == original
    assert padded.read_bytes() == original + bytes(page_size)


@pytest.mark.parametrize(
    "problem",
    [
        "symlink",
        "hardlink",
        "missing",
        "write",
        "digest",
        "extra",
        "manifest",
        "duplicate",
        "permissions",
        "selector",
        "root-link",
        "store-link",
    ],
)
def test_tampered_managed_storage_fails_closed(tmp_path, source, problem):
    key = add(tmp_path, source)
    root = active(tmp_path)
    manifest = root / "manifest.json"
    copied = root / f"{key}.1.sqlite3"
    root.chmod(0o700)
    if problem == "symlink":
        copied.unlink()
        copied.symlink_to(source)
    elif problem == "hardlink":
        (tmp_path / "alias").hardlink_to(copied)
    elif problem == "missing":
        copied.unlink()
    elif problem == "write":
        copied.chmod(0o640)
    elif problem == "digest":
        copied.chmod(0o600)
        copied.write_bytes(b"changed")
        copied.chmod(0o440)
    elif problem == "extra":
        (root / "unexpected").touch()
    elif problem in ("manifest", "duplicate"):
        manifest.chmod(0o600)
        manifest.write_bytes(
            b"x" * 65537
            if problem == "manifest"
            else b'{"version":1,"version":1,"snapshots":[]}'
        )
        manifest.chmod(0o440)
    elif problem == "selector":
        (root.parent / "current").write_text("../escape")
    if problem != "permissions":
        root.chmod(0o550)
    if problem in ("root-link", "store-link"):
        original = root if problem == "root-link" else root.parent
        moved = original.rename(original.parent / "moved")
        original.symlink_to(moved, target_is_directory=True)
    run(tmp_path, "--mount", success=False)
    run(tmp_path, "--snapshot-refresh", key, source, success=False)


def test_source_substituted_between_stat_and_open_is_rejected(
    tmp_path, source, monkeypatch
):
    swap = tmp_path / "swap.sqlite3"
    swap.write_bytes(source.read_bytes())
    original = os.open

    def substitute(path, *args, **kwargs):
        if path == source:
            swap.replace(source)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", substitute)
    with pytest.raises(operator.InvalidSnapshot):
        operator.source_copy(source, tmp_path / "store")


def test_interrupted_publication_keeps_previous_selection(
    tmp_path, source, monkeypatch
):
    key = add(tmp_path, source)
    first = active(tmp_path)
    original = Path.replace

    def interrupt(path, target):
        if target == first.parent / "current":
            raise OSError("publication interrupted")
        return original(path, target)

    monkeypatch.setattr(Path, "replace", interrupt)
    with pytest.raises(OSError, match="interrupted"):
        operator.manage(tmp_path, "", "--snapshot-refresh", key, str(source))
    assert active(tmp_path) == first
    assert entries(first)[0]["generation"] == 1


def test_only_app_overlay_enables_read_only_bind_and_existing_bounded_scratch():
    base = (ROOT / "compose.test.yaml").read_text()
    overlay = (ROOT / "dev/compose.snapshots.yaml").read_text()
    assert "SCHEMII_SQLITE" not in base and "/run/schemii/snapshots" not in base
    assert (
        "/tmp:size=16m,mode=1777"
        in base.split("\n  schemii:\n")[1].split("\n  ingress:\n")[0]
    )
    assert re.findall(r"^  (\S+):$", overlay, re.MULTILINE) == ["schemii"]
    assert "read_only: true" in overlay and "create_host_path: false" in overlay
    assert "target: /run/schemii/snapshots" in overlay
    assert "SCHEMII_SQLITE_SNAPSHOT_ROOT: /run/schemii/snapshots" in overlay
    assert (
        "SQLITE_TMPDIR: /tmp" in overlay and "SCHEMII_SNAPSHOT_READER_GID:?" in overlay
    )


def test_verified_external_copy_imports_into_fresh_store_with_new_identity(
    tmp_path, source
):
    key = add(tmp_path, source)
    root = active(tmp_path)
    backup = tmp_path / "external.sqlite3"
    backup.write_bytes((root / f"{key}.1.sqlite3").read_bytes())
    assert hashlib.sha256(backup.read_bytes()).hexdigest() == entries(root)[0]["sha256"]
    new = tmp_path / "fresh"
    new.mkdir()
    replacement = add(new, backup)
    assert replacement != key
    assert (
        active(new) / f"{replacement}.1.sqlite3"
    ).read_bytes() == source.read_bytes()
    run(tmp_path, "--snapshot-add", root / f"{key}.1.sqlite3", "Alias", success=False)


@pytest.mark.parametrize("at_limit", ["generation", "count"])
def test_snapshot_limits_precede_publication(tmp_path, source, at_limit):
    key = add(tmp_path, source)
    root = active(tmp_path)
    manifest = root / "manifest.json"
    inventory = entries(root)
    (entry,) = inventory
    root.chmod(0o700)
    if at_limit == "generation":
        entry["generation"] = 2**63 - 1
        (root / f"{key}.1.sqlite3").rename(root / operator.filename(entry))
        arguments = ("--snapshot-refresh", key, str(source))
    else:
        for index in range(127):
            extra = dict(entry, snapshot_id=f"snapshot_{index:032x}", label=str(index))
            operator.write_new(root / operator.filename(extra), source.read_bytes())
            inventory.append(extra)
        arguments = ("--snapshot-add", str(source), "Excess")
    manifest.chmod(0o600)
    manifest.write_text(json.dumps({"version": 1, "snapshots": inventory}))
    manifest.chmod(0o440)
    root.chmod(0o550)
    with pytest.raises(operator.InvalidSnapshot, match="limit reached"):
        operator.manage(tmp_path, "", *arguments)
    assert active(tmp_path) == root and entries(root) == inventory


def test_sidecar_created_during_copy_blocks_publication(tmp_path, source, monkeypatch):
    key = add(tmp_path, source)
    selected = active(tmp_path)
    original = operator.read_file

    def appeared(path, *args):
        data = original(path, *args)
        if path == source:
            Path(str(source) + "-journal").touch()
        return data

    monkeypatch.setattr(operator, "read_file", appeared)
    with pytest.raises(operator.InvalidSnapshot, match="sidecars"):
        operator.manage(tmp_path, "", "--snapshot-refresh", key, str(source))
    assert active(tmp_path) == selected


def test_primary_group_must_match_the_approved_reader(tmp_path, source, monkeypatch):
    add(tmp_path, source)
    monkeypatch.setattr(operator, "GID", operator.GID + 1)
    with pytest.raises(operator.InvalidSnapshot, match="permissions"):
        operator.manage(tmp_path, "", "--mount")


def test_corrupt_staged_copy_cannot_be_selected(tmp_path, source, monkeypatch):
    key = add(tmp_path, source)
    previous = active(tmp_path)
    original = operator.check_sqlite

    def damaged(path):
        original(path)
        path.chmod(0o600)
        path.write_bytes(b"changed")
        path.chmod(0o440)

    monkeypatch.setattr(operator, "check_sqlite", damaged)
    with pytest.raises(operator.InvalidSnapshot, match="checksum"):
        operator.manage(tmp_path, "", "--snapshot-refresh", key, str(source))
    assert active(tmp_path) == previous
