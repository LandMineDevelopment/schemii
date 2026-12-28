"""Owner-scoped encrypted Pi credentials with login/logout generation fencing."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import secrets
from threading import RLock
from typing import Any, Callable

from schemii.common.ai.credential_lease import (
    CredentialLease, available, memory_slot, postgres_slot,
)
from schemii.common.errors import MetadataStorageUnavailableError
from schemii.common.metadata.crypto import CredentialCipher, EncryptedCredential
from schemii.common.metadata.maintenance import Page


def _validate(owner: str, credential_id: str, provider_id: str | None = None) -> None:
    if not isinstance(owner, str) or not owner or "\0" in owner:
        raise ValueError("A valid credential owner is required")
    if not isinstance(credential_id, str) or not 1 <= len(credential_id) <= 128 or "\0" in credential_id:
        raise ValueError("Credential ID must contain 1 to 128 characters")
    if provider_id is not None and provider_id not in {"openai", "openai-codex"}:
        raise ValueError("Unsupported AI credential provider")


def _metadata(row: dict[str, Any]) -> dict[str, Any]:
    return {"credential_id": row["credential_id"], "provider_id": row["provider_id"],
            "generation": row["generation"], "connected": row["ciphertext"] is not None}


class _Encryption:
    _cipher: CredentialCipher

    def _encrypt(self, owner: str, credential_id: str, provider_id: str,
                 credential: dict[str, Any]) -> EncryptedCredential:
        if not isinstance(credential, dict) or not credential:
            raise ValueError("Credential must be a nonempty object")
        plaintext = json.dumps({"provider_id": provider_id, "credential": credential},
                               allow_nan=False, separators=(",", ":"))
        if len(plaintext.encode("utf-8")) > 65536:
            raise ValueError("Credential exceeds the maximum size")
        return self._cipher.encrypt(owner, "ai-credential:" + credential_id, plaintext)

    def lease(self, owner: str, credential_id: str, provider_id: str) -> CredentialLease:
        _validate(owner, credential_id, provider_id)
        return CredentialLease(self, provider_id, owner, credential_id)

    def _open(self, lease, encrypted: EncryptedCredential) -> dict:
        envelope = json.loads(self._cipher.decrypt(
            lease.owner, "ai-credential:" + lease.credential_id, encrypted))
        if envelope["provider_id"] != lease.provider_id or not isinstance(envelope["credential"], dict):
            raise ValueError("Encrypted credential provider does not match its record")
        return envelope["credential"]

    def _seal(self, lease, value):
        return self._encrypt(lease.owner, lease.credential_id, lease.provider_id, value)


def _retire(row):
    if row.pop("refresh_pending", False):
        row.update(ciphertext=None, nonce=None, key_version=None)
    row.pop("refresh_attempt", None)
    row.pop("refresh_until", None)


class MemoryAiCredentialStore(_Encryption):
    """Process-local test store; even retained in-memory values are encrypted."""

    def __init__(self, *, maximum_records: int = 20, cipher: CredentialCipher | None = None,
                 inactivity_days: int = 30, expiration_enabled: bool = True,
                 clock: Callable[[], datetime] | None = None) -> None:
        if maximum_records < 1:
            raise ValueError("maximum_records must be positive")
        self._maximum_records = maximum_records
        self._cipher = cipher or CredentialCipher(secrets.token_bytes(32))
        self._rows: dict[tuple[str, str], dict[str, Any]] = {}
        self._lock = RLock()
        if isinstance(inactivity_days, bool) or not isinstance(inactivity_days, int) or inactivity_days < 1:
            raise ValueError("inactivity_days must be a positive integer")
        if not isinstance(expiration_enabled, bool):
            raise ValueError("expiration_enabled must be a boolean")
        self._expiration_enabled = expiration_enabled
        self._inactivity_days = inactivity_days
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._activity: dict[str, datetime] = {}
        self._expired: set[str] = set()

    def _expire_owner(self, owner: str) -> bool:
        inactive = bool(self._expiration_enabled and (
            owner not in self._activity or self._activity[owner] <=
            self._clock() - timedelta(days=self._inactivity_days)))
        if inactive and owner not in self._expired:
            for (row_owner, _), row in self._rows.items():
                if row_owner == owner:
                    _retire(row)
                    row.update(generation=row["generation"] + 1, ciphertext=None,
                               nonce=None, key_version=None)
            self._expired.add(owner)
        return inactive

    def touch_activity(self, owner: str) -> None:
        with self._lock:
            self._expire_owner(owner)
            self._activity[owner] = self._clock()
            self._expired.discard(owner)

    def expire_inactive(self) -> int:
        with self._lock:
            before = sum(row["ciphertext"] is not None for row in self._rows.values())
            for owner in set(self._activity) | {key[0] for key in self._rows}:
                self._expire_owner(owner)
            return before - sum(row["ciphertext"] is not None for row in self._rows.values())

    def begin_login(self, owner: str, credential_id: str, provider_id: str,
                    *, reuse_generation: bool = False) -> dict[str, Any]:
        """API key saves share one generation until commit. OAuth reserves a fresh one."""
        _validate(owner, credential_id, provider_id)
        with self._lock:
            self.touch_activity(owner)
            previous = self._rows.get((owner, credential_id))
            if previous is not None and reuse_generation:
                return _metadata(previous)
            if previous is None and sum(key[0] == owner for key in self._rows) >= self._maximum_records:
                raise ValueError("Maximum AI credential records reached")
            row = {"credential_id": credential_id, "provider_id": provider_id,
                   "generation": previous["generation"] + 1 if previous else 1,
                   "ciphertext": None, "nonce": None, "key_version": None}
            if previous and previous["provider_id"] == provider_id and not previous.get("refresh_pending"):
                row.update({key: previous[key] for key in ("ciphertext", "nonce", "key_version")})
            self._rows[(owner, credential_id)] = row
            return _metadata(row)

    def install(self, owner: str, credential_id: str, provider_id: str,
             credential: dict[str, Any], expected_generation: int) -> bool:
        _validate(owner, credential_id, provider_id)
        encrypted = self._encrypt(owner, credential_id, provider_id, credential)
        with self._lock:
            if self._expire_owner(owner):
                return False
            row = self._rows.get((owner, credential_id))
            if row is None or row["generation"] != expected_generation or row["provider_id"] != provider_id:
                return False
            _retire(row)
            row.update(ciphertext=encrypted.ciphertext, nonce=encrypted.nonce,
                       key_version=encrypted.key_version)
            row["generation"] += 1
            return True

    @contextmanager
    def _slot(self, lease, *, read=False):
        with self._lock:
            self._expire_owner(lease.owner)
            row = self._rows.get((lease.owner, lease.credential_id))
            if row and row["provider_id"] != lease.provider_id:
                row = None
            with memory_slot(row, self._clock(), read) as slot:
                yield slot

    def list(self, owner: str) -> list[dict[str, Any]]:
        with self._lock:
            self._expire_owner(owner)
            return [_metadata(row) for key, row in sorted(self._rows.items())
                    if key[0] == owner and row["ciphertext"] is not None and available(row, self._clock())]

    def delete(self, owner: str, credential_id: str) -> int | None:
        """Clear the credential and return the last generation revoked by this delete."""
        _validate(owner, credential_id)
        with self._lock:
            self._expire_owner(owner)
            row = self._rows.get((owner, credential_id))
            if row is None:
                return None
            revoked = row["generation"]
            _retire(row)
            row.update(generation=revoked + 1, ciphertext=None, nonce=None, key_version=None)
            return revoked

    def fence_login(self, owner: str, credential_id: str, expected_generation: int) -> bool:
        """Cancel one login generation without removing a working credential."""
        _validate(owner, credential_id)
        with self._lock:
            row = self._rows.get((owner, credential_id))
            if row is None or row["generation"] != expected_generation:
                return False
            _retire(row)
            row["generation"] += 1
            return True


class PostgresAiCredentialStore(_Encryption):
    def __init__(self, connection_factory: Callable[[], Any], cipher: CredentialCipher,
                 *, maximum_records: int = 20, inactivity_days: int = 30,
                 expiration_enabled: bool = True) -> None:
        if maximum_records < 1:
            raise ValueError("maximum_records must be positive")
        self._connection_factory = connection_factory
        self._cipher = cipher
        self._maximum_records = maximum_records
        if isinstance(inactivity_days, bool) or not isinstance(inactivity_days, int) or inactivity_days < 1:
            raise ValueError("inactivity_days must be a positive integer")
        if not isinstance(expiration_enabled, bool):
            raise ValueError("expiration_enabled must be a boolean")
        self._expiration_enabled = expiration_enabled
        self._inactivity_days = inactivity_days

    def _owner_activity(self, cursor, owner: str, *, touch: bool = False) -> bool:
        # Every mutation locks the activity row before credential rows. This also
        # serializes expiration against login completion and token refresh.
        cursor.execute("""INSERT INTO metadata.users (id, display_name)
            VALUES (%s, 'Local user') ON CONFLICT (id) DO NOTHING""", (owner,))
        cursor.execute("""INSERT INTO metadata.ai_credential_activity(owner_id, last_active_at)
            VALUES (%s, '-infinity') ON CONFLICT DO NOTHING""", (owner,))
        cursor.execute("""SELECT credentials_expired,
            last_active_at <= clock_timestamp() - %s * interval '1 day' AS inactive
            FROM metadata.ai_credential_activity WHERE owner_id = %s FOR UPDATE""",
                       (self._inactivity_days, owner))
        activity = cursor.fetchone()
        inactive = bool(self._expiration_enabled and activity["inactive"])
        if inactive and not activity["credentials_expired"]:
            cursor.execute("""UPDATE metadata.ai_credentials SET generation = generation + 1,
                ciphertext = NULL, nonce = NULL, key_version = NULL, updated_at = clock_timestamp()
                WHERE owner_id = %s""", (owner,))
            cursor.execute("""UPDATE metadata.ai_credential_activity SET credentials_expired = TRUE
                WHERE owner_id = %s""", (owner,))
        if touch:
            cursor.execute("""UPDATE metadata.ai_credential_activity SET last_active_at = clock_timestamp(),
                credentials_expired = FALSE WHERE owner_id = %s""", (owner,))
        return inactive

    def touch_activity(self, owner: str) -> None:
        with self._transaction() as cursor:
            self._owner_activity(cursor, owner, touch=True)

    def maintain(self, cursor) -> Page:
        """One account per transaction. Never steal a pending rotation."""
        if not self._expiration_enabled:
            return Page(0)
        cursor.execute("""
            SELECT owner_id FROM metadata.ai_credential_activity
             WHERE NOT credentials_expired
               AND last_active_at <= statement_timestamp() - %s * interval '1 day'
             ORDER BY last_active_at, owner_id LIMIT 1 FOR UPDATE SKIP LOCKED
        """, (self._inactivity_days,))
        row = cursor.fetchone()
        if row and self._owner_activity(cursor, row["owner_id"]):
            return Page(1, more=True)
        return Page(0)

    def expire_inactive(self) -> int:
        if not self._expiration_enabled:
            return 0
        with self._transaction() as cursor:
            cursor.execute("""SELECT owner_id FROM metadata.ai_credential_activity
                WHERE NOT credentials_expired AND last_active_at <=
                clock_timestamp() - %s * interval '1 day' ORDER BY last_active_at, owner_id LIMIT 1000""",
                           (self._inactivity_days,))
            owners = [row["owner_id"] for row in cursor.fetchall()]
        count = 0
        # One owner per transaction: cleanup never holds unrelated users' locks.
        for owner in owners:
            with self._transaction() as cursor:
                cursor.execute("SELECT owner_id FROM metadata.ai_credential_activity WHERE owner_id = %s FOR UPDATE", (owner,))
                cursor.execute("SELECT count(*) AS count FROM metadata.ai_credentials WHERE owner_id = %s AND ciphertext IS NOT NULL", (owner,))
                connected = cursor.fetchone()["count"]
                if self._owner_activity(cursor, owner):
                    count += connected
        return count

    @contextmanager
    def _transaction(self):
        connection = None
        try:
            connection = self._connection_factory()
            with connection.cursor() as cursor:
                yield cursor
            connection.commit()
        except ValueError:
            if connection is not None:
                connection.rollback()
            raise
        except Exception as error:
            if connection is not None:
                connection.rollback()
            raise MetadataStorageUnavailableError("AI credential storage is temporarily unavailable") from error
        finally:
            if connection is not None:
                connection.close()

    def begin_login(self, owner: str, credential_id: str, provider_id: str,
                    *, reuse_generation: bool = False) -> dict[str, Any]:
        _validate(owner, credential_id, provider_id)
        with self._transaction() as cursor:
            self._owner_activity(cursor, owner, touch=True)
            # Holding the activity lock across observation and first reservation
            # prevents a delayed missing-key lookup from superseding a new key.
            cursor.execute("""SELECT credential_id, provider_id, generation, ciphertext IS NOT NULL AS connected
                FROM metadata.ai_credentials WHERE owner_id = %s AND credential_id = %s""", (owner, credential_id))
            previous = cursor.fetchone()
            if previous is not None and reuse_generation:
                return dict(previous)
            if previous is None:
                cursor.execute("SELECT count(*) AS count FROM metadata.ai_credentials WHERE owner_id = %s", (owner,))
                if cursor.fetchone()["count"] >= self._maximum_records:
                    raise ValueError("Maximum AI credential records reached")
            cursor.execute("""
                INSERT INTO metadata.ai_credentials (owner_id, credential_id, provider_id)
                VALUES (%s, %s, %s)
                ON CONFLICT (owner_id, credential_id) DO UPDATE SET
                    provider_id = EXCLUDED.provider_id,
                    generation = metadata.ai_credentials.generation + 1,
                    ciphertext = CASE WHEN metadata.ai_credentials.provider_id = EXCLUDED.provider_id
                        THEN metadata.ai_credentials.ciphertext END,
                    nonce = CASE WHEN metadata.ai_credentials.provider_id = EXCLUDED.provider_id
                        THEN metadata.ai_credentials.nonce END,
                    key_version = CASE WHEN metadata.ai_credentials.provider_id = EXCLUDED.provider_id
                        THEN metadata.ai_credentials.key_version END,
                    updated_at = clock_timestamp()
                RETURNING credential_id, provider_id, generation, ciphertext
                """, (owner, credential_id, provider_id))
            return _metadata(cursor.fetchone())

    def install(self, owner: str, credential_id: str, provider_id: str,
             credential: dict[str, Any], expected_generation: int, *, guard=None) -> bool:
        _validate(owner, credential_id, provider_id)
        encrypted = self._encrypt(owner, credential_id, provider_id, credential)
        with self._transaction() as cursor:
            if self._owner_activity(cursor, owner):
                return False
            if guard and not guard(cursor):
                return False
            cursor.execute("""
                UPDATE metadata.ai_credentials SET ciphertext = %s, nonce = %s,
                    key_version = %s, generation = generation + 1, updated_at = clock_timestamp()
                WHERE owner_id = %s AND credential_id = %s AND provider_id = %s
                    AND generation = %s
                RETURNING credential_id
                """, (encrypted.ciphertext, encrypted.nonce, encrypted.key_version,
                      owner, credential_id, provider_id, expected_generation))
            return cursor.fetchone() is not None

    @contextmanager
    def _slot(self, lease, *, read=False):
        with self._transaction() as cursor:
            self._owner_activity(cursor, lease.owner)
            with postgres_slot(cursor, lease.provider_id, read, lease.owner, lease.credential_id) as slot:
                yield slot

    def list(self, owner: str) -> list[dict[str, Any]]:
        with self._transaction() as cursor:
            self._owner_activity(cursor, owner)
            cursor.execute("""SELECT credential_id, provider_id, generation, TRUE AS connected
                FROM metadata.ai_credentials WHERE owner_id = %s AND ciphertext IS NOT NULL
                AND (NOT refresh_pending OR refresh_until > clock_timestamp())
                ORDER BY credential_id""", (owner,))
            return [dict(row) for row in cursor.fetchall()]

    def delete(self, owner: str, credential_id: str) -> int | None:
        _validate(owner, credential_id)
        with self._transaction() as cursor:
            # Serialize with first-time login creation so an uncommitted insert
            # cannot escape a logout that arrived after that login started.
            self._owner_activity(cursor, owner)
            cursor.execute("""UPDATE metadata.ai_credentials SET generation = generation + 1,
                ciphertext = NULL, nonce = NULL, key_version = NULL, updated_at = clock_timestamp()
                WHERE owner_id = %s AND credential_id = %s
                RETURNING generation - 1 AS revoked""", (owner, credential_id))
            row = cursor.fetchone()
            return row["revoked"] if row is not None else None

    def fence_login(self, owner: str, credential_id: str, expected_generation: int) -> bool:
        """Cancel one login generation without removing a working credential."""
        _validate(owner, credential_id)
        with self._transaction() as cursor:
            self._owner_activity(cursor, owner)
            cursor.execute("""UPDATE metadata.ai_credentials SET generation = generation + 1,
                updated_at = clock_timestamp()
                WHERE owner_id = %s AND credential_id = %s AND generation = %s
                RETURNING credential_id""", (owner, credential_id, expected_generation))
            return cursor.fetchone() is not None
