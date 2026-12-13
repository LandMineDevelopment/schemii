"""Connection profile compatibility, discrimination and disabled snapshot paths."""

from unittest.mock import Mock

from pydantic import TypeAdapter, ValidationError
import pytest

from schemii.common.connections.models import (
    ManagedSnapshotMetadata,
    PostgresConnectionCreate,
    PostgresConnectionMetadata,
    PostgresConnectionUpdate,
    TargetProfileMetadata,
)
from schemii.common.connections.policy import (
    ConnectionTargetForbiddenError,
    MetadataControlPlaneTargetPolicy,
)
from schemii.common.connections.postgres_store import PostgresConnectionRepository
from schemii.common.connections.service import ConnectionService
from schemii.common.connections.store import (
    ConnectionStorageUnavailableError,
    InMemoryConnectionRepository,
)
from tests.test_api import client
from tests.test_connection_repository import RecordingConnection


_LEGACY = {
    "name": " Reports ",
    "host": " db.example ",
    "database": " Sales.EU ",
    "username": " Read Only ",
}
_POSTGRES = {**_LEGACY, "backend": "postgresql", "profileVersion": 1}
_SNAPSHOT = {
    "name": "Reports",
    "backend": "sqlite",
    "profileVersion": 1,
    "snapshotId": "snapshot_" + "a" * 32,
    "generation": 3,
}
_METADATA = TypeAdapter(TargetProfileMetadata)


def test_legacy_and_tagged_input_keep_postgres_defaults_and_exact_identifiers():
    legacy = PostgresConnectionCreate.model_validate(_LEGACY)
    tagged = PostgresConnectionCreate.model_validate(_POSTGRES)
    assert tagged == legacy
    assert (legacy.name, legacy.host, legacy.port) == ("Reports", "db.example", 5432)
    assert legacy.database == " Sales.EU " and legacy.username == " Read Only "
    assert legacy.ssl_mode.value == "verify-full" and legacy.connect_timeout == 10
    assert isinstance(_METADATA.validate_python(_POSTGRES), PostgresConnectionMetadata)
    with pytest.raises(ValidationError):
        _METADATA.validate_python(_LEGACY)  # Only the PostgreSQL API accepts no tag.


@pytest.mark.parametrize(
    "fields",
    [
        {"backend": "postgresql"},
        {"profileVersion": 1},
        {"backend": "sqlite", "profileVersion": 1},
        {"backend": "postgres", "profileVersion": 1},
        {"backend": None, "profileVersion": 1},
        *[
            {"backend": "postgresql", "profileVersion": version}
            for version in (None, False, True, 0, 1.0, "1", 2)
        ],
        {"snapshotId": _SNAPSHOT["snapshotId"]},
        {"generation": 3},
    ],
)
def test_legacy_path_never_fills_a_partial_or_invalid_tag(fields):
    with pytest.raises(ValidationError):
        PostgresConnectionCreate.model_validate({**_LEGACY, **fields})


@pytest.mark.parametrize(
    "invalid",
    [
        {"host": "one,two"},
        {"port": True},
        {"port": 65536},
        {"database": "é" * 32},
        {"username": "bad\x00name"},
        {"sslMode": "off"},
        {"connectTimeout": 31},
        {"snapshotId": _SNAPSHOT["snapshotId"]},
        {"generation": 1},
    ],
)
def test_tagged_network_fields_keep_their_postgres_constraints(invalid):
    with pytest.raises(ValidationError):
        _METADATA.validate_python({**_POSTGRES, **invalid})


def test_managed_snapshot_identity_is_opaque_and_generation_bound():
    snapshot = _METADATA.validate_python(_SNAPSHOT)
    assert isinstance(snapshot, ManagedSnapshotMetadata)
    assert snapshot.model_dump(by_alias=True) == _SNAPSHOT
    assert snapshot != _METADATA.validate_python({**_SNAPSHOT, "generation": 4})
    assert snapshot != _METADATA.validate_python(
        {**_SNAPSHOT, "snapshotId": "snapshot_" + "b" * 32}
    )
    with pytest.raises(ValidationError):
        snapshot.generation = 4
    for field in _SNAPSHOT:
        with pytest.raises(ValidationError):
            _METADATA.validate_python(
                {k: v for k, v in _SNAPSHOT.items() if k != field}
            )


@pytest.mark.parametrize(
    "invalid",
    [
        {"backend": "unknown"},
        {"profileVersion": True},
        {"profileVersion": 2},
        *[{"generation": bad} for bad in (None, True, 0, -1, "3", 3.0, 2**63)],
        *[
            {"snapshotId": bad}
            for bad in (
                "",
                "../data",
                "/tmp/data",
                "file:db?mode=ro",
                "C:\\data.db",
                ":memory:",
            )
        ],
        {"path": "/data"},
        {"uri": "file:db"},
        {"ownerId": "other"},
        {"password": None},
        {"credentialStored": False},
        {"host": "db.example"},
        {"port": 5432},
        {"sslMode": "require"},
        {"database": "Sales"},
        {"username": "reader"},
        {"connectTimeout": 5},
    ],
)
def test_snapshot_rejects_network_options_credentials_and_untrusted_locations(invalid):
    with pytest.raises(ValidationError):
        _METADATA.validate_python({**_SNAPSHOT, **invalid})


def test_http_create_and_patch_keep_only_postgres_writable_and_redact_secrets():
    api, gateway = client()
    path = "/api/v1/connections"
    for inputs in (_LEGACY, _POSTGRES):
        response = api.post(path, json={**inputs, "password": "test-secret"})
        assert response.status_code == 201
        saved = response.json()
        assert saved["backend"] == "postgresql" and saved["profileVersion"] == 1
        assert saved["id"].startswith("pg_") and saved["credentialStored"]
        assert "password" not in saved and "test-secret" not in response.text
        endpoint = f"{path}/{saved['id']}"
        for patch in ({"backend": "sqlite"}, {"profileVersion": 2}, {"generation": 1}):
            assert (
                api.patch(
                    endpoint, json={"expectedRevision": 1, "name": "New", **patch}
                ).status_code
                == 422
            )
        assert api.get(endpoint).json() == saved
    for rejected in (_SNAPSHOT, {**_SNAPSHOT, **_LEGACY, "password": "test-secret"}):
        response = api.post(path, json=rejected)
        assert response.status_code == 422 and "test-secret" not in response.text
    assert len(api.get(path).json()["connections"]) == 2
    assert gateway.connections == []


def test_tagged_requests_keep_target_policy_and_immutable_backend_on_resolution():
    service = ConnectionService(
        InMemoryConnectionRepository(),
        (),
        target_policy=MetadataControlPlaneTargetPolicy.from_dsn(
            "host=metadata.example dbname=control"
        ),
    )
    with pytest.raises(ConnectionTargetForbiddenError):
        service.create(
            "actor",
            PostgresConnectionCreate.model_validate(
                {**_POSTGRES, "host": "Metadata.Example."}
            ),
        )
    profile = service.create(
        "actor", PostgresConnectionCreate.model_validate(_POSTGRES)
    )
    with pytest.raises(ConnectionTargetForbiddenError):
        service.update(
            "actor",
            profile.id,
            PostgresConnectionUpdate(expected_revision=1, host="metadata.example"),
        )
    with service.use("actor", profile.id) as resolved:
        for target in (profile, resolved):
            assert (target.backend, target.profile_version) == ("postgresql", 1)
            with pytest.raises(ValidationError):
                target.backend = "sqlite"
            with pytest.raises(ValidationError):
                target.profile_version = 2


def test_repositories_reject_invalid_copies_before_persisting_or_encrypting():
    factory, cipher = Mock(), Mock()
    durable = PostgresConnectionRepository(factory, cipher)
    request = PostgresConnectionCreate.model_validate(
        {**_POSTGRES, "password": "unused"}
    )
    forged = request.model_copy(update={"backend": "sqlite"})
    for repository in (InMemoryConnectionRepository(), durable):
        with pytest.raises(ValidationError):
            repository.create("actor", forged)
    factory.assert_not_called()
    cipher.encrypt.assert_not_called()


def test_row_reader_accepts_only_complete_network_profiles_and_legacy_private_rows():
    row = dict(RecordingConnection().cursor_instance.row, credential_stored=True)
    tagged = dict(row, backend="postgresql", profile_version=1)
    migrated = dict(tagged, snapshot_id=None, generation=None, snapshot_sha256=None)
    read = PostgresConnectionRepository.profile_from_row
    assert read(tagged) == read(row)
    assert read(migrated) == read(tagged)
    for field, value in (
        ("snapshot_id", _SNAPSHOT["snapshotId"]),
        ("generation", 1),
        ("snapshot_sha256", "a" * 64),
    ):
        with pytest.raises(ConnectionStorageUnavailableError):
            read({**migrated, field: value})
        with pytest.raises(ConnectionStorageUnavailableError):
            read({key: val for key, val in migrated.items() if key != field})
    assert read(tagged) == read({k: v for k, v in row.items() if k != "ownership"})
    for field in (
        "owner_id",
        "ownership",
        "host",
        "port",
        "database_name",
        "username",
        "ssl_mode",
        "connect_timeout",
        "backend",
        "profile_version",
    ):
        with pytest.raises(ConnectionStorageUnavailableError):
            read({k: v for k, v in tagged.items() if k != field})
    for invalid in (
        {"backend": "sqlite"},
        {"backend": "unknown"},
        {"profile_version": True},
        {"profile_version": 2},
        {"snapshot_id": _SNAPSHOT["snapshotId"]},
        {"generation": 3},
    ):
        with pytest.raises(ConnectionStorageUnavailableError):
            read({**tagged, **invalid})


@pytest.mark.parametrize(
    "operation", ["get", "list", "picker", "owners", "resolve", "update", "delete"]
)
def test_incompatible_row_blocks_all_readers_before_decryption_or_mutation(operation):
    connection = RecordingConnection()
    cursor = connection.cursor_instance
    cursor.row.update(backend="sqlite", profile_version=1)
    if operation == "resolve":
        cursor.row.update(ciphertext=b"unused", nonce=bytes(12), key_version=1)
    cursor.fetchall = lambda: [cursor.fetchone()]
    cipher, guard = Mock(), Mock()
    repository = PostgresConnectionRepository(lambda: connection, cipher)
    repository.set_mutation_guard(guard)
    profile_id = cursor.row["id"]
    calls = {
        "get": lambda: repository.get("owner", profile_id),
        "list": lambda: repository.list("owner"),
        "picker": lambda: repository.list_for_picker("owner", set()),
        "owners": lambda: repository.list_for_owners(("owner",)),
        "resolve": lambda: repository.resolve("owner", profile_id),
        "update": lambda: repository.update(
            "owner",
            profile_id,
            PostgresConnectionUpdate(expected_revision=1, name="New"),
        ),
        "delete": lambda: repository.delete("owner", profile_id, 1),
    }
    with pytest.raises(
        ConnectionStorageUnavailableError, match="invalid or unsupported"
    ):
        calls[operation]()
    assert connection.rollbacks == 1 and connection.commits == 0
    assert len(cursor.statements) == 1 and not cursor.deleted
    cipher.decrypt.assert_not_called()
    guard.assert_not_called()
