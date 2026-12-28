"""Dispatch-only state never appears in the chat API or the model prompt."""

from __future__ import annotations

from dataclasses import dataclass, field
import secrets
from typing import TYPE_CHECKING
from pydantic import Field

from schemii.common.ai.turns import Attempt
from schemii.common.metadata.maintenance import Page
from .models import SchemiiStreamDelta, SchemiiTurn

if TYPE_CHECKING:
    from schemii.common.connections.operations import TargetBinding
    from . import working
    from .action_policy import ActionReference
    from .app_actions import InventoryBinding
    from .source_decision import ApprovedSource, LiveSource


@dataclass
class TurnStream:
    turn_id: str
    revision: int
    admission: Attempt | None = None
    # Approval can restart the same turn with entirely different text.
    stream_id: str = field(default_factory=lambda: secrets.token_hex(12))
    data: bytearray = field(default_factory=bytearray)
    truncated: bool = False
    binding: TargetBinding | None = None
    attached: working.WorkingSource | None = None
    sources: set[InventoryBinding | ActionReference | LiveSource | ApprovedSource] = (
        field(default_factory=set)
    )

    def delta(self, stream_id: str | None, offset: int) -> SchemiiStreamDelta:
        if (
            stream_id != self.stream_id
            or offset > len(self.data)
            or (offset < len(self.data) and self.data[offset] & 0xC0 == 0x80)
        ):
            offset = 0
        return SchemiiStreamDelta(
            turn_id=self.turn_id,
            stream_id=self.stream_id,
            start=offset,
            offset=len(self.data),
            text=self.data[offset:].decode(),
        )


class QueuedTurn(SchemiiTurn):
    admission: Attempt = Field(exclude=True, repr=False)


def interrupted(cursor, key):
    """Reconcile only this attempt. A later continuation may reuse its turn ID."""
    args = (key.actor, key.chat, key.id)
    cursor.execute(
        """
        WITH lost AS (
            UPDATE schemii.ai_operations SET revision=revision+1,status='uncertain',
                error_code='ai_server_restarted',updated_at=clock_timestamp(),
                error_message='The assistant was interrupted. Inspect the operation before continuing.'
            WHERE owner_id=%s AND chat_id=%s AND attempt=%s AND status='running'
            RETURNING proposal_id
        )
        UPDATE schemii.ai_proposals SET revision=revision+1,status='failed'
        WHERE id IN (SELECT proposal_id FROM lost) AND status='executing'
        """,
        args,
    )
    if key.approval:
        return
    cursor.execute(
        """
        WITH lost AS (
            UPDATE schemii.ai_turns SET status='failed',error_code='ai_server_restarted',
                error_message='The assistant was interrupted before this turn completed',
                completed_at=clock_timestamp()
            WHERE owner_id=%s AND chat_id=%s AND attempt=%s AND id=%s
                AND status IN ('queued','running') RETURNING chat_id
        )
        UPDATE schemii.ai_chats SET status='failed',updated_at=clock_timestamp()
            WHERE id IN (SELECT chat_id FROM lost) AND status='working'
        """,
        (*args, key.turn),
    )


def prune_chats(cursor, days, owner=None, workspace=None, *, chat_id=None, limit=None):
    # Request-time quota reclamation is scoped to one authorized workspace or
    # document. The scheduler does bounded deployment-wide housekeeping.
    cursor.execute(
        """
        DELETE FROM schemii.ai_chats WHERE id IN (
            SELECT id FROM schemii.ai_chats c
             WHERE (status = 'deleted' OR
                    (status <> 'working' AND updated_at < statement_timestamp() - %s * interval '1 day'))
               AND (%s::text IS NULL OR owner_id = %s)
               AND (%s::text IS NULL OR workspace_id = %s)
               AND (%s::text IS NULL OR id = %s)
               AND NOT EXISTS (SELECT FROM metadata.ai_attempts a
                   WHERE a.product = 'schemii' AND a.actor = c.owner_id AND a.chat_id = c.id)
             ORDER BY updated_at, id LIMIT %s FOR UPDATE OF c SKIP LOCKED
        )
        """,
        (days, owner, owner, workspace, workspace, chat_id, chat_id, limit),
    )
    return cursor.rowcount


def maintain_chats(cursor, turns, days):
    if turns.permits is None:
        raise RuntimeError("Shared retention requires an admitted assistant")
    stale = turns.interrupted(cursor, "schemii")
    for key in stale:
        interrupted(cursor, key)
    count = prune_chats(cursor, days, limit=64)
    return Page(count + len(stale), count == 64 or len(stale) == 64)


def recover_single(cursor):
    """The single-server startup lock includes pre-migration interrupted work."""
    cursor.execute(
        "SELECT owner_id,id,external_session_id FROM schemii.ai_chats WHERE external_session_id IS NOT NULL"
    )
    sessions = [
        (row["owner_id"], row["id"], row["external_session_id"])
        for row in cursor.fetchall()
    ]
    cursor.execute("""
        UPDATE schemii.ai_turns SET status='failed',error_code='ai_server_restarted',
            error_message='The assistant server restarted before this turn completed',
            completed_at=clock_timestamp() WHERE status IN ('queued','running')
        """)
    cursor.execute("""
        UPDATE schemii.ai_operations SET revision=revision+1,status='uncertain',
            error_code='ai_server_restarted',error_message='The server restarted while this operation was running',
            updated_at=clock_timestamp() WHERE status='running'
        """)
    cursor.execute(
        "UPDATE schemii.ai_proposals SET revision=revision+1,status='failed' WHERE status='executing'"
    )
    cursor.execute(
        "UPDATE schemii.ai_proposals SET revision=revision+1,status='expired' WHERE status='pending' AND expires_at<=clock_timestamp()"
    )
    cursor.execute(
        "UPDATE schemii.ai_chats SET status='failed',updated_at=clock_timestamp() WHERE status='working'"
    )
    return sessions


def recover_runtime(repository, runtime):
    sessions = repository.recover_interrupted()
    if runtime is not None:
        for owner, chat_id, session_id in sessions:
            try:
                runtime.cancel(owner, session_id)
                repository.clear_chat_runtime(owner, chat_id, session_id)
            except Exception:
                continue
