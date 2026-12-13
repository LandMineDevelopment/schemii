from __future__ import annotations

import threading
from datetime import datetime, timezone
from typing import Any

import pytest
from pydantic import ValidationError

from schemii.common.auth.service import AuthService
from schemii.common.connections.models import (
    SCHEMII_CONNECTION_OWNER_ID,
    PostgresConnectionCreate,
    PostgresConnectionProfile,
    PostgresConnectionUpdate,
    ResolvedPostgresConnection,
)
from schemii.common.connections.postgres_store import PostgresConnectionRepository
from schemii.common.connections.service import ConnectionService
from schemii.common.connections.store import (
    ConnectionConflictError,
    ConnectionInUseError,
    ConnectionLimitError,
    ConnectionNotFoundError,
    InMemoryConnectionRepository,
)
from schemii.common.metadata.crypto import CredentialCipher
from schemii.schemii.workspaces.models import WorkspaceCreateRecord
from schemii.schemii.workspaces.store import InMemoryWorkspaceRepository


class RecordingCursor:
    def __init__(self) -> None:
        now = datetime.now(timezone.utc)
        self.row = {
            "id": "pg_" + "1" * 32,
            "owner_id": "owner",
            "ownership": "user",
            "revision": 1,
            "name": "Reporting",
            "host": "localhost",
            "port": 5432,
            "database_name": "analytics",
            "username": "reader",
            "ssl_mode": "require",
            "connect_timeout": 10,
            "created_at": now,
            "updated_at": now,
        }
        self.statements: list[str] = []
        self._result: dict[str, Any] | None = None
        self.deleted = False

    def __enter__(self) -> RecordingCursor:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def execute(self, statement: str, parameters: object = None) -> None:
        del parameters
        normalized = " ".join(statement.split())
        self.statements.append(normalized)
        if normalized.startswith(
            (
                "SELECT * FROM metadata.postgres_connections",
                "SELECT revision FROM metadata.postgres_connections",
            )
        ):
            self._result = None if self.deleted else dict(self.row)
        elif normalized.startswith("SELECT connection.*"):
            self._result = None if self.deleted else {
                **self.row,
                "credential_stored": False,
            }
        elif normalized.startswith("UPDATE metadata.postgres_connections"):
            self.row["revision"] += 1
            self.row["updated_at"] = datetime.now(timezone.utc)
            self._result = dict(self.row)
        elif normalized.startswith("SELECT EXISTS"):
            self._result = {"credential_stored": False}
        elif normalized.startswith("DELETE FROM metadata.postgres_connections"):
            self.deleted = True
            self._result = None
        else:  # pragma: no cover - protects this focused adapter from query drift.
            raise AssertionError(f"unexpected statement: {normalized}")

    def fetchone(self) -> dict[str, Any] | None:
        return self._result


class RecordingConnection:
    def __init__(self) -> None:
        self.cursor_instance = RecordingCursor()
        self.commits = 0
        self.rollbacks = 0
        self.closed = False

    def cursor(self) -> RecordingCursor:
        return self.cursor_instance

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1

    def close(self) -> None:
        self.closed = True


def postgres_repository(
    connection: RecordingConnection,
) -> PostgresConnectionRepository:
    return PostgresConnectionRepository(
        lambda: connection,
        CredentialCipher(bytes(range(32))),
    )


def request(password: str | None = "secret") -> PostgresConnectionCreate:
    return PostgresConnectionCreate(
        name="Reporting",
        host="localhost",
        database="analytics",
        username="reader",
        password=password,
        ssl_mode="require",
    )


def test_connections_are_owner_scoped_and_profiles_are_redacted() -> None:
    repository = InMemoryConnectionRepository()
    profile = repository.create("owner-a", request())

    assert repository.list("owner-a") == [profile]
    assert profile.owner_id == "owner-a"
    assert profile.ownership == "user"
    assert repository.list("owner-b") == []
    assert "password" not in profile.model_dump()
    assert repository.resolve("owner-a", profile.id).password.get_secret_value() == "secret"

    try:
        repository.get("owner-b", profile.id)
    except ConnectionNotFoundError:
        pass
    else:  # pragma: no cover - assertion branch.
        raise AssertionError("another owner accessed the connection")


def test_bulk_connection_metadata_is_owner_fenced_detached_and_credential_free() -> None:
    repository = InMemoryConnectionRepository()
    personal = repository.create("person-a", request("personal secret"))
    shared = repository.create(SCHEMII_CONNECTION_OWNER_ID, request("managed secret"))
    repository.create("person-b", request("peer secret"))
    selected = repository.list_for_owners(("person-a", SCHEMII_CONNECTION_OWNER_ID, "person-a", "absent"))
    assert {(item.owner_id, item.id) for item in selected} == {
        ("person-a", personal.id), (SCHEMII_CONNECTION_OWNER_ID, shared.id),
    }
    assert len(selected) == 2
    assert not any("password" in item.model_dump() for item in selected)
    selected[0].name = "Changed detached metadata"
    assert repository.get("person-a", personal.id).name == personal.name
    assert repository.get(SCHEMII_CONNECTION_OWNER_ID, shared.id).name == shared.name
    assert repository.list_for_owners(()) == []


def test_postgres_bulk_metadata_uses_one_parameterized_owner_selection() -> None:
    connection = RecordingConnection()
    cursor = connection.cursor_instance
    parameters = []
    execute = cursor.execute

    def record(statement, values=None):
        parameters.append(values)
        execute(statement, values)

    cursor.execute = record
    cursor.fetchall = lambda: [cursor.fetchone()]
    profiles = postgres_repository(connection).list_for_owners(("owner", "peer", "owner"))
    assert len(profiles) == 1 and profiles[0].owner_id == "owner"
    assert parameters == [(["owner", "peer"],)]
    assert len(cursor.statements) == 1
    assert "WHERE connection.owner_id = ANY(%s)" in cursor.statements[0]
    assert "ciphertext" not in cursor.statements[0] and "nonce" not in cursor.statements[0]
    assert connection.commits == 1 and connection.closed


def test_postgres_empty_bulk_metadata_does_not_open_a_connection() -> None:
    def forbidden_factory():
        raise AssertionError("empty metadata selection must not open PostgreSQL")

    repository = PostgresConnectionRepository(forbidden_factory, CredentialCipher(bytes(range(32))))
    assert repository.list_for_owners(()) == []


@pytest.mark.parametrize("count", [0, 1, 25])
def test_postgres_picker_batches_only_authorized_metadata(monkeypatch, count):
    connection = RecordingConnection()
    cursor = connection.cursor_instance
    auth = AuthService(lambda: connection, enabled=True, setup_token="unused")
    connections = ConnectionService(postgres_repository(connection), ())
    connections.set_authority(auth)
    ids = {f"pg_{index:032x}" for index in range(count)}
    reads = []

    def query(sql, parameters):
        reads.append((sql, parameters))
        if "SELECT r.capabilities" in sql:
            return [dict(capabilities=["schemer:access", "schemer:author"])]
        return [dict(connection_id=key) for key in ids]

    def execute(sql, parameters):
        reads.append((sql, parameters))

    rows = [{**cursor.row, "credential_stored": False}] + [
        {**cursor.row, "id": key, "owner_id": SCHEMII_CONNECTION_OWNER_ID,
         "ownership": "schemii", "credential_stored": True} for key in ids
    ]
    monkeypatch.setattr(auth.store, "query", query)
    monkeypatch.setattr(cursor, "execute", execute)
    monkeypatch.setattr(cursor, "fetchall", lambda: rows, raising=False)
    result = connections.for_product("schemer").list("owner")
    assert {item.id for item in result} == {cursor.row["id"], *ids}
    assert len(reads) == 3
    (_, actor), (grants, scope), (profiles, selection) = reads
    assert actor == ("owner",)
    assert scope == ("owner", SCHEMII_CONNECTION_OWNER_ID, "schemer:access", "schemer:author")
    assert "SELECT DISTINCT g.connection_id" in grants
    assert "NOT a.disabled" in grants and "g.allow_authoring" in grants
    assert "credential_stored" in profiles and "ciphertext" not in profiles and "nonce" not in profiles
    if count:
        assert selection[:2] == ("owner", SCHEMII_CONNECTION_OWNER_ID)
        assert set(selection[2]) == ids and "connection.id = ANY(%s)" in profiles
    else:
        assert selection == ("owner",)


def test_schemii_owned_profiles_are_explicit_and_separate_from_personal_profiles() -> None:
    repository = InMemoryConnectionRepository()
    shared = repository.create(SCHEMII_CONNECTION_OWNER_ID, request("shared secret"))
    personal = repository.create("person-a", request("personal secret"))

    assert shared.ownership == "schemii"
    assert shared.owner_id == SCHEMII_CONNECTION_OWNER_ID
    assert personal.ownership == "user"
    assert repository.list("person-a") == [personal]
    assert repository.list(SCHEMII_CONNECTION_OWNER_ID) == [shared]
    resolved = repository.resolve(SCHEMII_CONNECTION_OWNER_ID, shared.id)
    assert resolved.ownership == "schemii"
    assert resolved.owner_id == SCHEMII_CONNECTION_OWNER_ID
    assert resolved.password.get_secret_value() == "shared secret"
    with pytest.raises(ConnectionNotFoundError):
        repository.get("person-a", shared.id)
    with pytest.raises(ConnectionNotFoundError):
        repository.resolve(SCHEMII_CONNECTION_OWNER_ID, personal.id)

    updated = repository.update(
        SCHEMII_CONNECTION_OWNER_ID,
        shared.id,
        PostgresConnectionUpdate(expected_revision=1, name="Renamed shared"),
    )
    assert updated.ownership == "schemii"


def test_connection_models_reject_ownership_owner_mismatches() -> None:
    repository = InMemoryConnectionRepository()
    profile = repository.create("person-a", request())
    resolved = repository.resolve("person-a", profile.id)

    with pytest.raises(ValidationError, match="ownership does not match"):
        PostgresConnectionProfile.model_validate(
            {**profile.model_dump(), "ownership": "schemii"}
        )
    with pytest.raises(ValidationError, match="ownership does not match"):
        ResolvedPostgresConnection.model_validate(
            {**resolved.model_dump(), "owner_id": SCHEMII_CONNECTION_OWNER_ID}
        )


def test_update_preserves_replaces_and_removes_password() -> None:
    repository = InMemoryConnectionRepository()
    original = repository.create("owner", request())

    renamed = repository.update(
        "owner",
        original.id,
        PostgresConnectionUpdate(
            expected_revision=original.revision,
            name="Renamed",
        ),
    )
    assert renamed.revision == 2
    assert repository.resolve("owner", original.id).password.get_secret_value() == "secret"

    replaced = repository.update(
        "owner",
        original.id,
        PostgresConnectionUpdate(expected_revision=2, password="new secret"),
    )
    assert replaced.credential_stored is True
    assert repository.resolve("owner", original.id).password.get_secret_value() == "new secret"

    passwordless = repository.update(
        "owner",
        original.id,
        PostgresConnectionUpdate(expected_revision=3, password=None),
    )
    assert passwordless.credential_stored is False
    assert repository.resolve("owner", original.id).password is None


def test_stale_updates_and_deletes_fail_closed() -> None:
    repository = InMemoryConnectionRepository()
    profile = repository.create("owner", request())
    repository.update(
        "owner",
        profile.id,
        PostgresConnectionUpdate(expected_revision=1, name="Changed"),
    )

    for operation in (
        lambda: repository.update(
            "owner",
            profile.id,
            PostgresConnectionUpdate(expected_revision=1, name="Stale"),
        ),
        lambda: repository.delete("owner", profile.id, 1),
    ):
        try:
            operation()
        except ConnectionConflictError as error:
            assert error.current_revision == 2
        else:  # pragma: no cover - assertion branch.
            raise AssertionError("stale mutation was accepted")


def test_connection_targets_are_exact_and_single_host() -> None:
    exact = PostgresConnectionCreate(
        name=" Reporting ",
        host=" localhost ",
        database=" analytics ",
        username=" reader ",
    )

    assert exact.name == "Reporting"
    assert exact.host == "localhost"
    assert exact.database == " analytics "
    assert exact.username == " reader "
    assert exact.ssl_mode.value == "verify-full"

    with pytest.raises(ValidationError):
        PostgresConnectionCreate(
            name="Reporting",
            host="primary,replica",
            database="analytics",
            username="reader",
        )

    with pytest.raises(ValidationError, match="4096 UTF-8 bytes"):
        PostgresConnectionCreate(
            name="Reporting",
            host="localhost",
            database="analytics",
            username="reader",
            password="\N{SNOWMAN}" * 4096,
        )

    with pytest.raises(ValidationError):
        PostgresConnectionCreate(
            name="Reporting",
            host="localhost",
            port=True,
            database="analytics",
            username="reader",
        )


def test_connection_repository_has_a_bounded_owner_capacity() -> None:
    repository = InMemoryConnectionRepository(max_connections_per_owner=1)
    repository.create("owner", request())

    with pytest.raises(ConnectionLimitError) as caught:
        repository.create("owner", request())

    assert caught.value.limit == 1


@pytest.mark.parametrize("operation", ["update", "delete"])
def test_postgres_mutation_guard_runs_after_row_lock_and_before_change(
    operation: str,
) -> None:
    connection = RecordingConnection()
    repository = postgres_repository(connection)
    callback_cursors: list[RecordingCursor] = []

    def guard(cursor, owner_id, connection_id, guarded_operation, changed_fields) -> None:
        assert cursor is connection.cursor_instance
        assert owner_id == "owner"
        assert connection_id == connection.cursor_instance.row["id"]
        assert guarded_operation == operation
        assert changed_fields == ({"name"} if operation == "update" else set())
        assert cursor.statements[-1].endswith("FOR UPDATE")
        assert not any(
            statement.startswith(("UPDATE", "DELETE"))
            for statement in cursor.statements
        )
        callback_cursors.append(cursor)

    repository.set_mutation_guard(guard)
    connection_id = connection.cursor_instance.row["id"]

    if operation == "update":
        updated = repository.update(
            "owner",
            connection_id,
            PostgresConnectionUpdate(expected_revision=1, name="Renamed"),
        )
        assert updated.revision == 2
    else:
        repository.delete("owner", connection_id, expected_revision=1)
        assert connection.cursor_instance.deleted is True

    assert callback_cursors == [connection.cursor_instance]
    assert connection.commits == 1
    assert connection.rollbacks == 0


def test_postgres_mutation_guard_veto_rolls_back_without_revision_change() -> None:
    connection = RecordingConnection()
    repository = postgres_repository(connection)

    def veto(*_args: object) -> None:
        raise ConnectionInUseError({"activeWork": 1})

    repository.set_mutation_guard(veto)

    with pytest.raises(ConnectionInUseError) as caught:
        repository.update(
            "owner",
            connection.cursor_instance.row["id"],
            PostgresConnectionUpdate(expected_revision=1, name="Must not apply"),
        )

    assert caught.value.dependencies == {"activeWork": 1}
    assert connection.cursor_instance.row["revision"] == 1
    assert not any(
        statement.startswith("UPDATE")
        for statement in connection.cursor_instance.statements
    )
    assert connection.commits == 0
    assert connection.rollbacks == 1


def test_service_registers_durable_product_guard() -> None:
    connection = RecordingConnection()
    repository = postgres_repository(connection)
    calls: list[tuple[RecordingCursor, str]] = []

    class Provider:
        dependency_name = "workspaces"

        def count_for_connection(self, owner_id: str, connection_id: str) -> int:
            del owner_id, connection_id
            return 0

        def guard_connection_mutation(
            self, cursor, owner_id, connection_id, operation, changed_fields
        ) -> None:
            del owner_id, connection_id
            assert changed_fields == frozenset()
            calls.append((cursor, operation))

    ConnectionService(repository, (Provider(),))
    repository.delete(
        "owner",
        connection.cursor_instance.row["id"],
        expected_revision=1,
    )

    assert calls == [(connection.cursor_instance, "delete")]


def test_in_memory_dependency_check_and_live_use_lock_are_preserved() -> None:
    repository = InMemoryConnectionRepository()
    profile = repository.create("owner", request())

    class Dependency:
        dependency_name = "workspaces"

        def __init__(self) -> None:
            self.count = 1

        def count_for_connection(self, owner_id: str, connection_id: str) -> int:
            assert (owner_id, connection_id) == ("owner", profile.id)
            return self.count

    dependency = Dependency()
    service = ConnectionService(repository, (dependency,))
    with pytest.raises(ConnectionInUseError):
        service.delete("owner", profile.id, expected_revision=1)
    assert repository.get("owner", profile.id).revision == 1

    dependency.count = 0
    started = threading.Event()
    completed = threading.Event()

    def update() -> None:
        started.set()
        service.update(
            "owner",
            profile.id,
            PostgresConnectionUpdate(expected_revision=1, name="Renamed"),
        )
        completed.set()

    with service.use("owner", profile.id):
        worker = threading.Thread(target=update)
        worker.start()
        assert started.wait(1)
        assert not completed.wait(0.05)

    worker.join(timeout=1)
    assert completed.is_set()
    assert repository.get("owner", profile.id).name == "Renamed"


def test_workspace_dependency_snapshot_reports_lifecycle_blocker() -> None:
    workspaces = InMemoryWorkspaceRepository()
    workspace = workspaces.create(
        "owner",
        WorkspaceCreateRecord(
            name="analytics.public",
            connection_id="pg_" + "1" * 32,
            database="analytics",
            namespace="public",
        ),
        expected_connection_revision=1,
    )
    workspaces.set_mutation_guard(
        lambda owner_id, workspace_id: (
            owner_id == "owner" and workspace_id == workspace.id
        )
    )

    dependencies = workspaces.dependencies_for_connection(
        "owner",
        "pg_" + "1" * 32,
    )

    assert len(dependencies) == 1
    assert dependencies[0].resource_id == workspace.id
    assert dependencies[0].target == "analytics.public"
    assert dependencies[0].deletion_blocked is True
    assert dependencies[0].blocking_reason is not None


def test_composed_dependency_guards_register_once_and_include_late_providers():
    class OnceRegistrar:
        def __init__(self):
            self.guard = None

        def set_mutation_guard(self, guard):
            if self.guard is not None:
                raise RuntimeError('a connection mutation guard is already registered')
            self.guard = guard

    calls = []

    class Provider:
        def __init__(self, name):
            self.dependency_name = name

        def guard_connection_mutation(self, cursor, owner, connection, operation, changed_fields):
            calls.append((self.dependency_name, owner, connection, operation))

    repository = OnceRegistrar()
    service = ConnectionService(repository, (Provider('workspaces'),))
    original_guard = repository.guard
    service.register_dependency_provider(Provider('account_roles'))
    assert repository.guard is original_guard
    repository.guard(None, 'owner', 'connection', 'delete', frozenset())
    assert calls == [('workspaces', 'owner', 'connection', 'delete'),
                     ('account_roles', 'owner', 'connection', 'delete')]

    # A service with no initial transactional dependencies still installs the
    # one dynamic guard needed by later composed account services.
    empty_repository = OnceRegistrar()
    empty_service = ConnectionService(empty_repository, ())
    empty_service.register_dependency_provider(Provider('late'))
    empty_repository.guard(None, 'owner', 'connection', 'delete', frozenset())
    assert calls[-1] == ('late', 'owner', 'connection', 'delete')
