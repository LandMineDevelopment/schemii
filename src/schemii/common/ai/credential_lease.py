"""Short metadata transactions fence each private Pi credential exchange.

One durable writer per OAuth storage row. API keys are immutable and may run
concurrently. No cursor or activity lock is held while contacting Pi.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from schemii.common.metadata.crypto import EncryptedCredential


class CredentialChanged(ValueError):
    """Missing, revoked, replaced or possibly rotated. Never retry a transport."""


class CredentialBusy(ValueError):
    """A live OAuth exchange already owns this storage identity."""


@dataclass
class Slot:
    now: datetime
    generation: int
    encrypted: EncryptedCredential | None
    attempt: UUID | None = None
    until: datetime | None = None
    pending: bool = False
    cursor: Any = None

    @property
    def active(self) -> bool:
        return self.until is not None and self.until > self.now


def envelope(row):
    return EncryptedCredential(
        bytes(row["ciphertext"]), bytes(row["nonce"]), row["key_version"]
    )


def available(row, now):
    return not row.get("refresh_pending") or row["refresh_until"] > now


@contextmanager
def memory_slot(row, now, read):
    if not row or not (row.get("encrypted") or row.get("ciphertext")):
        yield None
        return
    slot = Slot(
        now,
        row["generation"],
        (row.get("encrypted") or envelope(row)) if read else None,
        row.get("refresh_attempt"),
        row.get("refresh_until"),
        row.get("refresh_pending", False),
    )
    before = replace(slot)
    yield slot
    if slot == before:
        return
    row.update(
        refresh_attempt=slot.attempt,
        refresh_until=slot.until,
        refresh_pending=slot.pending,
    )
    if slot.encrypted is None:
        return
    if "encrypted" in row:
        row["encrypted"] = slot.encrypted
    else:
        row.update(vars(slot.encrypted))


@contextmanager
def postgres_slot(cursor, provider, read, owner=None, credential_id=None):
    args: tuple[Any, ...]
    if owner is None:
        table = "metadata.ai_instance_provider_credentials"
        identity = "provider_id=%s"
        args = (provider,)
    else:
        table = "metadata.ai_credentials"
        identity = "owner_id=%s AND credential_id=%s AND provider_id=%s"
        args = (owner, credential_id, provider)
    fields = ", ciphertext, nonce, key_version" if read else ""
    cursor.execute(
        f"""SELECT generation, refresh_attempt, refresh_until, refresh_pending {fields}
            FROM {table} WHERE {identity} AND ciphertext IS NOT NULL FOR UPDATE""",
        args,
    )
    row = cursor.fetchone()
    if not row:
        yield None
        return
    # Take database time after obtaining the row, including any lock wait.
    cursor.execute("SELECT clock_timestamp() AS now")
    slot = Slot(
        cursor.fetchone()["now"],
        row["generation"],
        envelope(row) if read else None,
        row["refresh_attempt"],
        row["refresh_until"],
        row["refresh_pending"],
        cursor,
    )
    prior = replace(slot)
    yield slot
    if slot == prior:
        return
    rotation = ""
    values: tuple[Any, ...] = ()
    if slot.encrypted is not None and slot.encrypted != prior.encrypted:
        rotation = (
            ", ciphertext=%s, nonce=%s, key_version=%s, updated_at=clock_timestamp()"
        )
        values = (
            slot.encrypted.ciphertext,
            slot.encrypted.nonce,
            slot.encrypted.key_version,
        )
    # Acquisition may replace a dead *unstarted* holder. Every subsequent
    # transition checks both the exact prior attempt and its database deadline.
    cursor.execute(
        f"""UPDATE {table} SET refresh_attempt=%s, refresh_until=%s, refresh_pending=%s
                {rotation} WHERE {identity} AND generation=%s
                AND refresh_attempt IS NOT DISTINCT FROM %s
                AND (%s OR refresh_until > clock_timestamp())""",
        (
            slot.attempt,
            slot.until,
            slot.pending,
            *values,
            *args,
            prior.generation,
            prior.attempt,
            slot.attempt not in (None, prior.attempt),
        ),
    )
    if cursor.rowcount != 1:
        raise CredentialChanged()


class CredentialLease:
    """A single exchange. Only the lease holds a decrypted copy."""

    def __init__(self, store, provider_id, owner=None, credential_id=None):
        self.owner = owner
        self.credential_id = credential_id or (
            "instance-codex" if provider_id == "openai-codex" else "instance-opencode"
        )
        self.provider_id = provider_id
        self.attempt = uuid4()
        self.generation = 0
        self.credential: dict = {}
        self._store = store
        self._mutable = provider_id == "openai-codex"
        self._started = self._finished = False
        self._duration = timedelta(seconds=30)

    def __enter__(self):
        if self.generation:
            raise CredentialChanged()
        with self._store._slot(self) as slot:
            if slot is not None:
                if self._mutable:
                    if slot.active:
                        raise CredentialBusy()
                    if slot.pending:
                        raise CredentialChanged()
                    slot.attempt, slot.until = self.attempt, slot.now + self._duration
                self.generation = slot.generation
        if slot is None:
            raise CredentialChanged()
        # Decryption is strictly after the short acquisition transaction commits.
        try:
            with self._locked(read=True) as held:
                self.credential = self._store._open(self, held.encrypted)
            return self
        except BaseException:
            self.close()
            raise

    @contextmanager
    def _locked(self, *, read=False):
        with self._store._slot(self, read=read) as slot:
            if slot is not None:
                if slot.generation != self.generation or (
                    self._mutable and (slot.attempt != self.attempt or not slot.active)
                ):
                    raise CredentialChanged()
                yield slot
        if slot is None:
            # Let the activity transaction commit an inactivity retirement.
            raise CredentialChanged()

    def check(self):
        with self._locked() as slot:
            if self._mutable and slot.until - slot.now < self._duration / 2:
                slot.until = slot.now + self._duration

    def dispatch(self, timeout=10, *, bind=None):
        # Bound quiet reads by the actual transport timeout. Long streams renew
        # at existing authority checkpoints, without a thread per credential.
        if self._started or self._finished:
            raise CredentialChanged()
        with self._locked() as slot:
            if bind:
                bind(slot.cursor)
            if self._mutable:
                if slot.pending:
                    raise CredentialChanged()
                self._duration = timedelta(seconds=timeout + 20)
                slot.until, slot.pending = slot.now + self._duration, True
        self._started = True

    def withdraw_unsent(self):
        """End a bound attempt that never entered the transport."""
        if not self._started or self._finished:
            raise CredentialChanged()
        if self._mutable:
            with self._locked() as slot:
                slot.pending = False
        self._finished = True

    def publish(self, event, *, finish=None):
        # Cancellation and provider errors may also return rotated credentials.
        if not self._started or self._finished:
            raise CredentialChanged()
        value = event.get("credential")
        if self._mutable or "credential" in event:
            if event.get("generation") != self.generation or not isinstance(
                value, dict
            ):
                raise CredentialChanged()
            if self._mutable and value.get("type") != "oauth":
                raise CredentialChanged()
            if not self._mutable and value != self.credential:
                raise CredentialChanged()
        with self._locked() as slot:
            if self._mutable:
                if not slot.pending:
                    raise CredentialChanged()
                slot.encrypted = self._store._seal(self, value)
                slot.pending = False
            deliver = finish(slot.cursor) if finish else True
        self._finished = True
        if not deliver:
            # A confirmed stop may return a rotated credential. Commit the
            # rotation while withholding the cancelled result.
            raise CredentialChanged()

    def share(self, installation):
        """Pin the authenticated source through installation provisioning."""
        if self.owner is None or not self._mutable or self._started:
            raise CredentialChanged()
        with self._locked() as slot:
            if self.credential.get("type") != "oauth":
                raise CredentialChanged()
            result = installation._install(
                slot.cursor, self.provider_id, self.credential
            )
            if slot.cursor is not None:
                # Installation may have waited for another writer. Both rows
                # are still locked on this same transaction until publication.
                slot.cursor.execute(
                    "SELECT clock_timestamp() < %s AS live", (slot.until,)
                )
                if not slot.cursor.fetchone()["live"]:
                    raise CredentialChanged()
            return result

    def close(self):
        self.credential.clear()
        self._finished = True
        if self._mutable:
            with self._store._slot(self) as slot:
                if (
                    slot
                    and slot.generation == self.generation
                    and slot.attempt == self.attempt
                    and slot.active
                ):
                    if slot.pending:
                        # Unconfirmed transport. Keep its attempt as a fence
                        # until a fresh login installs a new generation.
                        slot.until = slot.now
                    else:
                        slot.attempt = slot.until = None

    def __exit__(self, *exc):
        self.close()
