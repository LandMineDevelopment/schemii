"""Storage boundaries for opt-in, managed snapshot profiles."""

import re
from time import monotonic
from unittest.mock import Mock

from pydantic import ValidationError
import pytest

from schemii.common.connections.models import (
    SCHEMII_CONNECTION_OWNER_ID as POOL,
    ManagedSnapshotMetadata,
    ManagedSnapshotProfile,
    PostgresConnectionCreate,
    PostgresConnectionUpdate,
    ResolvedManagedSnapshot,
)
from schemii.common.connections.postgres_store import PostgresConnectionRepository
from schemii.common.connections.store import (
    ConnectionConflictError,
    ConnectionInUseError,
    ConnectionLimitError,
    ConnectionNotFoundError,
    ConnectionStorageUnavailableError,
    InMemoryConnectionRepository,
    ManagedSnapshotRepository,
)
from schemii.common.sqlite import reader
from tests.test_connection_repository import RecordingConnection


_SNAPSHOT = ManagedSnapshotMetadata(
    backend="sqlite",
    profile_version=1,
    name="México 2026",
    snapshot_id="snapshot_" + "a" * 32,
    generation=1,
)
_DIGEST = "b" * 64
_POSTGRES = PostgresConnectionCreate(
    name="PG", host="db.example", database="reports", username="reader", password="test"
)


def test_snapshot_binding_is_managed_frozen_and_redacted():
    repository = InMemoryConnectionRepository()
    assert isinstance(repository, ManagedSnapshotRepository)
    saved = repository.create_snapshot(_SNAPSHOT, sha256=_DIGEST)
    assert type(saved) is ManagedSnapshotProfile
    assert re.fullmatch("sqlite_[0-9a-f]{32}", saved.id)
    assert saved.id[7:] != saved.snapshot_id[9:]
    assert (saved.owner_id, saved.ownership, saved.revision) == (POOL, "schemii", 1)
    assert saved.mode == "read_only"
    assert repository.get_snapshot(saved.id) == saved
    resolved = repository.resolve_snapshot(saved.id)
    assert type(resolved) is ResolvedManagedSnapshot
    assert resolved.sha256 == _DIGEST
    assert resolved.model_dump() == saved.model_dump()
    assert not hasattr(saved, "sha256")
    assert set(saved.model_dump(by_alias=True)) == {
        "id",
        "ownerId",
        "ownership",
        "revision",
        "createdAt",
        "updatedAt",
        "mode",
        "name",
        "backend",
        "profileVersion",
        "snapshotId",
        "generation",
    }
    for item in (saved, resolved):
        assert _DIGEST not in repr(item)
        assert _DIGEST not in item.model_dump_json(by_alias=True)
        with pytest.raises(ValidationError):
            item.generation = 2
    with pytest.raises(ValidationError):
        resolved.sha256 = "f" * 64


def test_new_generation_needs_a_new_profile_and_does_not_change_saved_references():
    repository = InMemoryConnectionRepository()
    old = repository.create_snapshot(_SNAPSHOT, sha256=_DIGEST)
    new = repository.create_snapshot(
        _SNAPSHOT.model_copy(update={"generation": 2**63 - 1, "name": "April"}),
        sha256="c" * 64,
    )
    assert old.id != new.id and new.snapshot_id == old.snapshot_id
    assert repository.list_snapshots() == [new, old]
    with pytest.raises(ConnectionConflictError) as stale:
        repository.delete_snapshot(old.id, 2)
    assert stale.value.current_revision == 1
    assert repository.resolve_snapshot(old.id).sha256 == _DIGEST
    repository.delete_snapshot(old.id, 1)
    for operation in (repository.get_snapshot, repository.resolve_snapshot):
        with pytest.raises(ConnectionNotFoundError):
            operation(old.id)
    assert repository.list_snapshots() == [new]


def test_legacy_readers_writers_and_credentials_stay_postgres_only():
    repository = InMemoryConnectionRepository()
    pg = repository.create(POOL, _POSTGRES)
    saved = repository.create_snapshot(_SNAPSHOT, sha256=_DIGEST)
    assert repository.list(POOL) == [pg]
    assert repository.list_for_picker("user", {saved.id, pg.id}) == [pg]
    assert repository.list_for_owners(("user", POOL)) == [pg]
    assert repository.list_snapshots() == [saved]
    for operation in (
        lambda: repository.get(POOL, saved.id),
        lambda: repository.resolve(POOL, saved.id),
        lambda: repository.update(
            POOL,
            saved.id,
            PostgresConnectionUpdate(expected_revision=1, password="test"),
        ),
        lambda: repository.delete(POOL, saved.id, 1),
        lambda: repository.get_snapshot(pg.id),
        lambda: repository.resolve_snapshot(pg.id),
        lambda: repository.delete_snapshot(pg.id, 1),
    ):
        with pytest.raises(ConnectionNotFoundError):
            operation()
    assert repository.get_snapshot(saved.id) == saved
    assert repository.resolve(POOL, pg.id).password.get_secret_value() == "test"


def test_quota_is_shared_only_with_the_managed_owner():
    repository = InMemoryConnectionRepository(max_connections_per_owner=1)
    pg = repository.create(POOL, _POSTGRES)
    with pytest.raises(ConnectionLimitError):
        repository.create_snapshot(_SNAPSHOT, sha256=_DIGEST)
    repository.delete(POOL, pg.id, pg.revision)
    saved = repository.create_snapshot(_SNAPSHOT, sha256=_DIGEST)
    with pytest.raises(ConnectionLimitError):
        repository.create(POOL, _POSTGRES)
    assert repository.create("user", _POSTGRES).ownership == "user"
    repository.delete_snapshot(saved.id, 1)
    assert repository.create(POOL, _POSTGRES).ownership == "schemii"


@pytest.mark.parametrize(
    "change",
    [
        {"backend": "postgresql"},
        {"profile_version": 2},
        {"snapshot_id": "sqlite_" + "a" * 32},
        {"generation": True},
        {"generation": 2**63},
        {"password": "test"},
        {"path": "db.sqlite3"},
        {"name": "/tmp/db"},
        {"name": r"C:\private"},
        {"name": "file:db"},
        {"name": "two\nlines"},
        {"name": ":memory:"},
        {"name": " Leading"},
        {"name": "Trailing "},
        {"name": "．．"},
        {"name": "folder／name"},
        {"name": "folder＼name"},
        {"name": "Label： data"},
    ],
)
def test_invalid_or_forged_registration_fails_before_any_storage(change):
    forged = _SNAPSHOT.model_copy(update=change)
    factory, cipher = Mock(), Mock()
    durable = PostgresConnectionRepository(factory, cipher)
    assert isinstance(durable, ManagedSnapshotRepository)
    for repository in (InMemoryConnectionRepository(), durable):
        with pytest.raises(ValidationError):
            repository.create_snapshot(forged, sha256=_DIGEST)
    factory.assert_not_called()
    assert not cipher.mock_calls


@pytest.mark.parametrize(
    "digest", [None, "A" * 64, "a" * 63, "a" * 65, "g" * 64, b"a" * 64]
)
def test_digest_is_required_canonical_and_hidden_on_validation_failure(digest):
    factory = Mock()
    for repository in (
        InMemoryConnectionRepository(),
        PostgresConnectionRepository(factory, Mock()),
    ):
        with pytest.raises(ValidationError) as error:
            repository.create_snapshot(_SNAPSHOT, sha256=digest)
        assert "input_value=" not in str(error.value)
    factory.assert_not_called()


def _connection():
    connection = RecordingConnection()
    row = connection.cursor_instance.row
    row.update(
        **_SNAPSHOT.model_dump(),
        id="sqlite_" + "c" * 32,
        owner_id=POOL,
        ownership="schemii",
        snapshot_sha256=_DIGEST,
        host=None,
        port=None,
        username=None,
        database_name=None,
        ssl_mode=None,
        connect_timeout=None,
    )
    return connection


@pytest.mark.parametrize(
    "change",
    [
        {"owner_id": "user"},
        {"ownership": "user"},
        {"id": "pg_" + "c" * 32},
        {"profile_version": True},
        {"backend": "other"},
        {"generation": 0},
        {"snapshot_sha256": None},
        {"sha256": "c" * 64},
        {"snapshot_id": "/tmp/db"},
        {"credential_stored": True},
        {"password": None},
        {"host": "db"},
        {"port": 1},
        {"username": "role"},
        {"database_name": "db"},
        {"ssl_mode": "require"},
        {"connect_timeout": 1},
        {"mode": "write"},
    ],
)
def test_invalid_stored_snapshot_blocks_resolution_and_deletion(change):
    connection = _connection()
    cursor = connection.cursor_instance
    row = {**cursor.row, "credential_stored": False, **change}
    cursor.fetchone = lambda: row
    cipher, guard = Mock(), Mock()
    repository = PostgresConnectionRepository(lambda: connection, cipher)
    repository.set_mutation_guard(guard)
    for operation in (
        lambda: repository.resolve_snapshot(row["id"]),
        lambda: repository.delete_snapshot(row["id"], 1),
    ):
        with pytest.raises(ConnectionStorageUnavailableError) as error:
            operation()
        assert _DIGEST not in str(error.value)
    assert connection.rollbacks == 2 and not cursor.deleted
    guard.assert_not_called()
    assert not cipher.mock_calls


def test_durable_snapshot_delete_checks_revision_then_dependencies_under_lock():
    connection = _connection()
    cursor = connection.cursor_instance
    repository = PostgresConnectionRepository(lambda: connection, Mock())
    key = cursor.row["id"]
    assert repository.resolve_snapshot(key).sha256 == _DIGEST
    assert repository.get_snapshot(key).name == _SNAPSHOT.name

    def veto(*args):
        assert args == (cursor, POOL, key, "delete", frozenset())
        assert cursor.statements[-1].endswith("FOR UPDATE")
        raise ConnectionInUseError({"account_roles": 1})

    repository.set_mutation_guard(veto)
    with pytest.raises(ConnectionConflictError):
        repository.delete_snapshot(key, 2)
    with pytest.raises(ConnectionInUseError):
        repository.delete_snapshot(key, 1)
    assert not cursor.deleted and connection.rollbacks == 2


@pytest.mark.parametrize("delete", [False, True])
@pytest.mark.parametrize("stage", ["lock", "guard", "write"])
@pytest.mark.parametrize("code", ["snapshot_cancelled", "snapshot_timeout"])
def test_snapshot_writer_rolls_back_on_stop(monkeypatch, delete, stage, code):
    connection = _connection()
    cursor = connection.cursor_instance
    execute = cursor.execute
    now = monotonic()
    monkeypatch.setattr(reader, "monotonic", lambda: now)
    budget = reader.ReadBudget.start()
    steps = []

    def reached(step):
        nonlocal now
        steps.append(step)
        if stage == step:
            if code == "snapshot_cancelled":
                budget.cancel.cancel()
            else:
                now = budget.deadline

    def query(sql, parameters):
        statement = " ".join(sql.split())
        if statement.startswith("SELECT id FROM metadata.users"):
            cursor._result = {"id": POOL}
        elif statement.startswith("SELECT count(*)"):
            cursor._result = {"connection_count": 0}
            reached("guard")
        elif statement.startswith("INSERT INTO metadata.postgres_connections"):
            reached("write")
        else:
            execute(sql, parameters)
            if cursor.deleted:
                reached("write")
        if statement.endswith("FOR UPDATE"):
            reached("lock")

    monkeypatch.setattr(cursor, "execute", query)
    store = PostgresConnectionRepository(lambda: connection, Mock())
    store.set_mutation_guard(lambda *_: reached("guard"))
    with pytest.raises(reader.SnapshotReadError) as error:
        if delete:
            store.delete_snapshot(cursor.row["id"], 1, check=budget.check)
        else:
            store.create_snapshot(_SNAPSHOT, sha256=_DIGEST, check=budget.check)
    assert error.value.code == code
    assert steps[-1] == stage
    assert connection.closed and connection.rollbacks == 1 and not connection.commits
