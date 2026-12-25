"""Durable PostgreSQL adapter for owner-scoped connection profiles."""

from __future__ import annotations

import builtins
import secrets
from contextlib import contextmanager
from typing import Any, Callable, Iterator

from cryptography.exceptions import InvalidTag
from pydantic import SecretStr, ValidationError

from schemii.common.backends import BackendUnavailableError
from schemii.common.backends.files import SnapshotReadError
from schemii.common.metadata.crypto import CredentialCipher, EncryptedCredential
from schemii.common.metadata.users import ensure_local_metadata_user

from .models import (
    SCHEMII_CONNECTION_OWNER_ID,
    ConnectionProfile,
    FileProfile,
    ManagedFileProfile,
    ManagedMetadata,
    ManagedProfile,
    ManagedSnapshotProfile,
    ManagedWorkingProfile,
    PostgresConnectionCreate,
    PostgresConnectionMetadata,
    PostgresConnectionProfile,
    PostgresConnectionUpdate,
    ResolvedFile,
    ResolvedManagedFile,
    ResolvedManagedSnapshot,
    ResolvedPostgresConnection,
    ResolvedWorkingCopy,
)
from .policy import ConnectionTargetForbiddenError
from .store import (
    MAX_CONNECTIONS_PER_OWNER,
    ConnectionConflictError,
    ConnectionCredentialUnreadableError,
    ConnectionLimitError,
    ConnectionMutationGuard,
    ConnectionNotFoundError,
    ConnectionRepositoryError,
    ConnectionStorageUnavailableError,
    WriteCheck,
    new_file,
)

_NETWORK_COLUMNS = {"host", "port", "database_name", "username", "ssl_mode", "connect_timeout"}
_SNAPSHOT_COLUMNS = {"snapshot_id", "generation", "snapshot_sha256"}

# The ID namespace is enforced by both 0001 and 0049. PostgreSQL-only queries
# must also run against the common package, which has no backend column.
_PROFILE_SELECT = """
    SELECT connection.*, EXISTS (
        SELECT 1 FROM metadata.postgres_connection_credentials AS credential
        WHERE credential.owner_id = connection.owner_id
          AND credential.connection_id = connection.id
    ) AS credential_stored
    FROM metadata.postgres_connections AS connection
"""


class PostgresConnectionRepository:
    """Store profiles and authenticated-encrypted passwords in metadata PostgreSQL."""

    def __init__(
        self,
        connection_factory: Callable[[], Any],
        cipher: CredentialCipher,
        *,
        max_connections_per_owner: int = MAX_CONNECTIONS_PER_OWNER,
    ) -> None:
        if max_connections_per_owner < 1:
            raise ValueError("max_connections_per_owner must be positive")
        self._connection_factory = connection_factory
        self._cipher = cipher
        self._max_connections_per_owner = max_connections_per_owner
        self._mutation_guard: ConnectionMutationGuard | None = None

    def set_mutation_guard(self, guard: ConnectionMutationGuard) -> None:
        """Register the product dependency check run under each mutation lock."""

        if self._mutation_guard is not None:
            raise RuntimeError("a connection mutation guard is already registered")
        self._mutation_guard = guard

    def list(self, owner_id: str) -> list[PostgresConnectionProfile]:
        with self._transaction() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    _PROFILE_SELECT + """
                    WHERE connection.owner_id = %s
                      AND connection.id ~ '^pg_'
                    ORDER BY lower(connection.name), connection.id
                    """,
                    (owner_id,),
                )
                return [self._postgres_from_row(row) for row in cursor.fetchall()]

    def list_for_picker(
        self, actor_id: str, managed_ids: set[str],
    ) -> builtins.list[ConnectionProfile]:
        """Fetch the actor's own profiles and only the granted pool metadata."""
        with self._transaction() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    _PROFILE_SELECT + """
                    WHERE (connection.owner_id = %s
                       OR (connection.owner_id = %s AND connection.id = ANY(%s)))
                      AND connection.id ~ '^(pg|file)_'
                    """,
                    (actor_id, SCHEMII_CONNECTION_OWNER_ID, list(managed_ids)),
                )
                return [self.profile_from_row(row) for row in cursor.fetchall()]

    def get(self, owner_id: str, connection_id: str) -> ConnectionProfile:
        if connection_id.startswith("file_") and owner_id == SCHEMII_CONNECTION_OWNER_ID:
            target = self.resolve_file(connection_id)
            if type(target) is not ResolvedManagedFile:
                raise ConnectionStorageUnavailableError("Saved file metadata is invalid")
            return target.public_profile()
        with self._transaction() as connection:
            with connection.cursor() as cursor:
                return self._select_profile(cursor, owner_id, connection_id)

    def list_for_owners(self, owner_ids: tuple[str, ...]) -> builtins.list[ConnectionProfile]:
        """Read selected owners' metadata in one transaction, never credentials."""
        if not owner_ids:
            return []
        with self._transaction() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    _PROFILE_SELECT + """
                    WHERE connection.owner_id = ANY(%s)
                      AND connection.id ~ '^(pg|file)_'
                    ORDER BY connection.owner_id, lower(connection.name), connection.id
                    """,
                    (list(dict.fromkeys(owner_ids)),),
                )
                return [self.profile_from_row(row) for row in cursor.fetchall()]

    def _lock_capacity(
        self, cursor: Any, owner_id: str, *, check: Callable[[], None] | None = None,
    ) -> None:
        """Serialize quota checks across all managed profiles."""
        if owner_id == SCHEMII_CONNECTION_OWNER_ID:
            cursor.execute(
                "SELECT id FROM metadata.users WHERE id = %s FOR UPDATE",
                (owner_id,),
            )
            owner = cursor.fetchone()
            if check is not None:
                check()
            if owner is None:
                raise ConnectionStorageUnavailableError(
                    "Schemii-owned connection identity is unavailable"
                )
        else:
            ensure_local_metadata_user(cursor, owner_id)
        cursor.execute(
            """
            SELECT count(*) AS connection_count
            FROM metadata.postgres_connections
            WHERE owner_id = %s
            """,
            (owner_id,),
        )
        if int(cursor.fetchone()["connection_count"]) >= self._max_connections_per_owner:
            raise ConnectionLimitError(self._max_connections_per_owner)

    def create(
        self,
        owner_id: str,
        request: PostgresConnectionCreate,
        *, authorize: WriteCheck | None = None,
    ) -> PostgresConnectionProfile:
        request = PostgresConnectionCreate.model_validate(request)
        connection_id = f"pg_{secrets.token_hex(16)}"
        encrypted = self._encrypt(owner_id, connection_id, request.password)
        with self._transaction() as connection:
            with connection.cursor() as cursor:
                managed = owner_id == SCHEMII_CONNECTION_OWNER_ID
                self._lock_capacity(cursor, owner_id)
                if authorize is not None:
                    authorize(cursor)
                # Private writes also work against the common-only 0001 schema.
                # 0042 defaults ownership to user, 0048 to PostgreSQL v1.
                cursor.execute(
                    f"""
                    INSERT INTO metadata.postgres_connections (
                        id, owner_id, name, host, port, database_name, username,
                        ssl_mode, connect_timeout{", ownership" if managed else ""}
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s{", 'schemii'" if managed else ""})
                    RETURNING *
                    """,
                    (
                        connection_id,
                        owner_id,
                        request.name,
                        request.host,
                        request.port,
                        request.database,
                        request.username,
                        request.ssl_mode.value,
                        request.connect_timeout,
                    ),
                )
                row = cursor.fetchone()
                if encrypted is not None:
                    self._store_credential(cursor, owner_id, connection_id, encrypted)
                row["credential_stored"] = encrypted is not None
                return self._postgres_from_row(row)

    def update(
        self,
        owner_id: str,
        connection_id: str,
        request: PostgresConnectionUpdate,
        *, authorize: WriteCheck | None = None,
    ) -> PostgresConnectionProfile:
        with self._transaction() as connection:
            with connection.cursor() as cursor:
                current = self._select_profile(cursor, owner_id, connection_id, lock=True)
                if current.revision != request.expected_revision:
                    raise ConnectionConflictError(current.revision)
                changes = request.model_dump(
                    exclude_unset=True,
                    exclude={"expected_revision", "password"},
                )
                settings = current.model_dump(include=set(PostgresConnectionMetadata.model_fields))
                metadata = PostgresConnectionMetadata.model_validate({**settings, **changes})
                changed_fields = frozenset(
                    field
                    for field in PostgresConnectionMetadata.model_fields
                    if getattr(current, field) != getattr(metadata, field)
                )
                if self._mutation_guard is not None:
                    self._mutation_guard(
                        cursor,
                        owner_id,
                        connection_id,
                        "update",
                        changed_fields,
                    )
                if authorize is not None:
                    authorize(cursor)
                cursor.execute(
                    """
                    UPDATE metadata.postgres_connections
                    SET revision = revision + 1,
                        name = %s,
                        host = %s,
                        port = %s,
                        database_name = %s,
                        username = %s,
                        ssl_mode = %s,
                        connect_timeout = %s,
                        updated_at = clock_timestamp()
                    WHERE owner_id = %s AND id = %s
                    RETURNING *
                    """,
                    (
                        metadata.name,
                        metadata.host,
                        metadata.port,
                        metadata.database,
                        metadata.username,
                        metadata.ssl_mode.value,
                        metadata.connect_timeout,
                        owner_id,
                        connection_id,
                    ),
                )
                row = cursor.fetchone()
                if "password" in request.model_fields_set:
                    if request.password is None:
                        cursor.execute(
                            """
                            DELETE FROM metadata.postgres_connection_credentials
                            WHERE owner_id = %s AND connection_id = %s
                            """,
                            (owner_id, connection_id),
                        )
                    else:
                        encrypted = self._encrypt(
                            owner_id,
                            connection_id,
                            request.password,
                        )
                        assert encrypted is not None
                        self._store_credential(
                            cursor,
                            owner_id,
                            connection_id,
                            encrypted,
                        )
                cursor.execute(
                    """
                    SELECT EXISTS (
                        SELECT 1
                        FROM metadata.postgres_connection_credentials
                        WHERE owner_id = %s AND connection_id = %s
                    ) AS credential_stored
                    """,
                    (owner_id, connection_id),
                )
                row["credential_stored"] = cursor.fetchone()["credential_stored"]
                return self._postgres_from_row(row)

    def delete(
        self, owner_id: str, connection_id: str, expected_revision: int, *, authorize: WriteCheck | None = None,
    ) -> None:
        with self._transaction() as connection:
            with connection.cursor() as cursor:
                current = self._select_profile(cursor, owner_id, connection_id, lock=True)
                self._delete_locked(
                    cursor, owner_id, connection_id, current.revision, expected_revision,
                    authorize=authorize,
                )

    def _delete_locked(
        self,
        cursor: Any,
        owner_id: str,
        connection_id: str,
        revision: int,
        expected_revision: int,
        *,
        authorize: WriteCheck | None = None,
        check: Callable[[], None] | None = None,
    ) -> None:
        if check is not None:
            check()
        if revision != expected_revision:
            raise ConnectionConflictError(revision)
        if self._mutation_guard is not None:
            self._mutation_guard(cursor, owner_id, connection_id, "delete", frozenset())
        if authorize is not None:
            authorize(cursor)
        if check is not None:
            check()
        cursor.execute(
            """
            DELETE FROM metadata.postgres_connections
            WHERE owner_id = %s AND id = %s
            """,
            (owner_id, connection_id),
        )

    def create_file(
        self, request: ManagedMetadata, *, sha256: str | None = None,
        check: Callable[[], None] | None = None, authorize: WriteCheck | None = None,
    ) -> ManagedProfile:
        profile = new_file(request, sha256=sha256)
        with self._transaction(check=check) as connection, connection.cursor() as cursor:
            self._lock_capacity(cursor, profile.owner_id, check=check)
            if authorize is not None:
                authorize(cursor)
            if check is not None:
                check()
            if type(profile) is ResolvedManagedFile:
                # Enroll only the fixed registry's validated version, atomically
                # with the first registration. Never trust a tag from storage.
                cursor.execute(
                    "INSERT INTO metadata.target_profile_versions (backend, profile_version)"
                    " VALUES (%s, %s) ON CONFLICT DO NOTHING",
                    (profile.backend, profile.profile_version),
                )
            cursor.execute(
                """
                INSERT INTO metadata.postgres_connections (
                    id, owner_id, ownership, name, backend, profile_version,
                    snapshot_id, generation, snapshot_sha256, writable_id, resource_id, created_at, updated_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    profile.id, profile.owner_id, profile.ownership,
                    profile.name, profile.backend, profile.profile_version,
                    getattr(profile, "snapshot_id", None), getattr(profile, "generation", None),
                    sha256, getattr(profile, "writable_id", None), getattr(profile, "resource_id", None),
                    profile.created_at, profile.updated_at,
                ),
            )
            return profile.public_profile()

    def list_files(self, profile_type: type[FileProfile]) -> builtins.list[FileProfile]:
        prefix = {ManagedWorkingProfile: "^work_", ManagedSnapshotProfile: "^sqlite_", ManagedFileProfile: "^file_"}
        with self._transaction() as connection, connection.cursor() as cursor:
            cursor.execute(
                _PROFILE_SELECT + """
                WHERE connection.owner_id = %s AND connection.id ~ %s
                ORDER BY lower(connection.name), connection.id
                """,
                (SCHEMII_CONNECTION_OWNER_ID, prefix[profile_type]),
            )
            return [profile_type.model_validate(self._file_from_row(row).public_profile()) for row in cursor.fetchall()]

    def resolve_file(self, connection_id: str) -> ResolvedFile:
        with self._transaction() as connection, connection.cursor() as cursor:
            return self._select_file(cursor, connection_id)

    @contextmanager
    def pin_working(self, profile: ResolvedWorkingCopy) -> Iterator[Any]:
        # No nested metadata checkout while SQLite holds a writer lock. The
        # authority pins the account, session and role using this same cursor.
        with self._connection_factory() as connection, connection.cursor() as cursor:
            current = self._select_file(cursor, profile.id, lock=" FOR SHARE SKIP LOCKED")
            if type(current) is not ResolvedWorkingCopy or current != profile:
                raise ConnectionNotFoundError("Working copy was not found")
            yield cursor

    def delete_file(
        self, connection_id: str, expected_revision: int, *,
        check: Callable[[], None] | None = None,
        authorize: WriteCheck | None = None,
    ) -> None:
        with self._transaction(check=check) as connection, connection.cursor() as cursor:
            current = self._select_file(cursor, connection_id, lock=" FOR UPDATE")
            self._delete_locked(
                cursor, current.owner_id, connection_id, current.revision, expected_revision,
                check=check, authorize=authorize,
            )

    def _select_file(self, cursor: Any, connection_id: str, *, lock: str = "") -> ResolvedFile:
        cursor.execute(
            _PROFILE_SELECT
            + " WHERE connection.owner_id = %s AND connection.id = %s"
            + " AND connection.id ~ '^(file|sqlite|work)_'"
            + lock,
            (SCHEMII_CONNECTION_OWNER_ID, connection_id),
        )
        row = cursor.fetchone()
        if row is None:
            raise ConnectionNotFoundError("Managed file profile was not found")
        return self._file_from_row(row)

    @staticmethod
    def _file_from_row(row: dict[str, Any]) -> ResolvedFile:
        omitted = _NETWORK_COLUMNS | _SNAPSHOT_COLUMNS | {"writable_id", "resource_id"}
        fields = {key: row[key] for key in row.keys() - {"credential_stored"}}
        if (
            row.get("credential_stored") is not False
            or not omitted <= fields.keys()
            or any(fields[key] is not None for key in _NETWORK_COLUMNS)
            or "sha256" in fields or "database" in fields
        ):
            raise ConnectionStorageUnavailableError("Saved file metadata is invalid")
        for key in omitted:
            if fields[key] is None:
                del fields[key]
        try:
            if "writable_id" in fields:
                return ResolvedWorkingCopy.model_validate(fields)
            if "resource_id" in fields:
                return ResolvedManagedFile.model_validate(dict(fields, database=fields["resource_id"]))
            fields["sha256"] = fields.pop("snapshot_sha256", None)
            return ResolvedManagedSnapshot.model_validate(fields)
        except ValidationError:
            raise ConnectionStorageUnavailableError("Saved file metadata is invalid or unsupported") from None

    def resolve(self, owner_id: str, connection_id: str) -> ResolvedPostgresConnection:
        with self._transaction() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT connection.*,
                           credential.ciphertext,
                           credential.nonce,
                           credential.key_version
                    FROM metadata.postgres_connections AS connection
                    LEFT JOIN metadata.postgres_connection_credentials AS credential
                      ON credential.owner_id = connection.owner_id
                     AND credential.connection_id = connection.id
                    WHERE connection.owner_id = %s AND connection.id = %s
                      AND connection.id ~ '^pg_'
                    """,
                    (owner_id, connection_id),
                )
                row = cursor.fetchone()
                if row is None:
                    raise ConnectionNotFoundError("PostgreSQL connection was not found")
                # Validate the complete non-secret profile before handling a
                # credential. Unknown engines cannot inherit PostgreSQL defaults.
                ciphertext = row.pop("ciphertext")
                nonce = row.pop("nonce")
                key_version = row.pop("key_version")
                row["credential_stored"] = ciphertext is not None
                profile = self._postgres_from_row(row)
                password = None
                if ciphertext is not None:
                    encrypted = EncryptedCredential(
                        ciphertext=bytes(ciphertext),
                        nonce=bytes(nonce),
                        key_version=key_version,
                    )
                    try:
                        password = SecretStr(
                            self._cipher.decrypt(owner_id, connection_id, encrypted)
                        )
                    except (InvalidTag, UnicodeDecodeError, ValueError) as error:
                        raise ConnectionCredentialUnreadableError(
                            "The saved PostgreSQL password must be entered again"
                        ) from error
                return ResolvedPostgresConnection(
                    **profile.model_dump(include=set(ResolvedPostgresConnection.model_fields)),
                    password=password,
                )

    def _select_profile(
        self,
        cursor: Any,
        owner_id: str,
        connection_id: str,
        *,
        lock: bool = False,
    ) -> PostgresConnectionProfile:
        cursor.execute(
            _PROFILE_SELECT
            + " WHERE connection.owner_id = %s AND connection.id = %s"
            + " AND connection.id ~ '^pg_'"
            + (" FOR UPDATE" if lock else ""),
            (owner_id, connection_id),
        )
        row = cursor.fetchone()
        if row is None:
            raise ConnectionNotFoundError("PostgreSQL connection was not found")
        return self._postgres_from_row(row)

    def _store_credential(
        self,
        cursor: Any,
        owner_id: str,
        connection_id: str,
        encrypted: EncryptedCredential,
    ) -> None:
        cursor.execute(
            """
            INSERT INTO metadata.postgres_connection_credentials (
                owner_id, connection_id, ciphertext, nonce, key_version
            )
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (connection_id) DO UPDATE
            SET ciphertext = EXCLUDED.ciphertext,
                nonce = EXCLUDED.nonce,
                key_version = EXCLUDED.key_version,
                updated_at = clock_timestamp()
            """,
            (
                owner_id,
                connection_id,
                encrypted.ciphertext,
                encrypted.nonce,
                encrypted.key_version,
            ),
        )

    def _encrypt(
        self,
        owner_id: str,
        connection_id: str,
        password: SecretStr | None,
    ) -> EncryptedCredential | None:
        if password is None:
            return None
        return self._cipher.encrypt(
            owner_id,
            connection_id,
            password.get_secret_value(),
        )

    @contextmanager
    def _transaction(self, *, check: Callable[[], None] | None = None) -> Iterator[Any]:
        try:
            connection = self._connection_factory()
        except Exception as error:
            raise ConnectionStorageUnavailableError(
                "Saved PostgreSQL connections are temporarily unavailable"
            ) from error
        try:
            if check is not None:
                check()
            yield connection
            # Check after cursor cleanup while rollback is still possible.
            # A synchronous commit already in progress cannot be cancelled here.
            if check is not None:
                check()
            connection.commit()
        except (ConnectionRepositoryError, BackendUnavailableError, ConnectionTargetForbiddenError, SnapshotReadError):
            connection.rollback()
            raise
        except Exception as error:
            connection.rollback()
            raise ConnectionStorageUnavailableError(
                "Saved PostgreSQL connections are temporarily unavailable"
            ) from error
        finally:
            connection.close()

    @staticmethod
    def profile_from_row(row: dict[str, Any]) -> ConnectionProfile:
        if row.get("resource_id") is not None:
            target = PostgresConnectionRepository._file_from_row(row)
            if type(target) is not ResolvedManagedFile:
                raise ConnectionStorageUnavailableError("Saved file metadata is invalid")
            return target.public_profile()
        return PostgresConnectionRepository._postgres_from_row(row)

    @staticmethod
    def _postgres_from_row(row: dict[str, Any]) -> PostgresConnectionProfile:
        # Untagged legacy rows may use the pre-0042 private ownership default.
        if (
            not row.get("owner_id")
            or not _NETWORK_COLUMNS <= row.keys()
            or "database" in row
            or ("backend" in row and "ownership" not in row)
        ):
            raise ConnectionStorageUnavailableError("Saved connection metadata is incomplete")
        fields = dict(row)
        if (
            "backend" in fields
            and _SNAPSHOT_COLUMNS <= fields.keys()
            and all(fields[key] is None for key in _SNAPSHOT_COLUMNS)
        ):
            for key in _SNAPSHOT_COLUMNS:
                del fields[key]
            for key in ("writable_id", "resource_id"):
                if fields.get(key) is None:
                    fields.pop(key, None)
        fields["database"] = fields.pop("database_name")
        try:
            return PostgresConnectionProfile.model_validate(fields)
        except ValidationError:
            raise ConnectionStorageUnavailableError(
                "Saved connection metadata is invalid or unsupported"
            ) from None
