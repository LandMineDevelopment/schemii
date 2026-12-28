"""Select an attachment and fence its exact dispatch in the final claim."""

import json

from schemii.common.ai.placement import require_source
from schemii.common.ai.targets import check_source
from schemii.common.api.errors import ApiProblem
from schemii.common.backends.errors import ConsoleCancelledError
from schemii.common.backends.files import WorkingError
from schemii.common.query_executions.cancellation import check_query_stop
from schemii.schemii.migrations.working_service import AssistantApproval
from .repository import stored_action
from .models import WorkingSource
from .action_policy import action_modes
from schemii.common.ai.turns import current_attempt


def select_input(service, owner, chat, workspace, attachment):
    from .working import select

    if attachment is not None:
        binding = select(service.connection_access, owner, chat, attachment)
    elif workspace.connection_id:
        binding = check_source(service.connection_access, owner, workspace)
    else:
        binding = None
    require_source(
        service.services.connections,
        owner,
        "schemii",
        chat.id,
        [binding],
        revision=chat.revision,
        operations=AssistantApproval.operations if attachment and attachment.review else (),
    )
    return binding


def can_continue(service, owner, chat, state):
    # After dismissal on any member, keep the continuation available until a
    # Continue request has selected and revalidated the original file owner.
    if not state.get("workingSource") or service.services.connections.directory is None:
        return True
    try:
        source = WorkingSource.model_validate(state["workingSource"])
        select_input(service, owner, chat, None, source)
    except ApiProblem:
        return False
    return True


def check_stop():
    try:
        check_query_stop()
    except ConsoleCancelledError:
        raise WorkingError("working_cancelled") from None


def pin_approval(cursor, turns, owner, chat, proposal, operation):
    """Hold the approved request and active turn on the claim cursor until commit."""
    check_stop()
    key = turns.require(cursor, "schemii", owner, chat.id, proposal.turn_id)
    if key.approval != proposal.id:
        raise WorkingError("working_denied")
    cursor.execute(
        """
        SELECT 1 FROM schemii.ai_chats c
        JOIN schemii.ai_turns t ON t.chat_id=c.id AND t.owner_id=c.owner_id
        JOIN schemii.ai_proposals p ON p.chat_id=c.id AND p.turn_id=t.id AND p.owner_id=c.owner_id
        JOIN schemii.ai_operations o ON o.chat_id=c.id AND o.proposal_id=p.id AND o.owner_id=c.owner_id
        WHERE c.owner_id=%s AND c.id=%s AND c.revision=%s AND c.status='waiting_approval'
          AND t.id=%s AND t.status='waiting_approval'
          AND p.id=%s AND p.status='executing' AND p.action_type='app_action'
          AND p.capability='migration_apply' AND p.destructive AND p.revision=%s
          AND p.digest=%s AND p.action=%s::jsonb AND p.expires_at>clock_timestamp()
          AND o.id=%s AND o.kind='app_action' AND o.status='running' AND o.attempt=%s
        FOR SHARE OF c,t,p,o SKIP LOCKED
    """,
        (
            owner,
            chat.id,
            chat.revision,
            proposal.turn_id,
            proposal.id,
            proposal.revision,
            proposal.digest,
            json.dumps(stored_action(proposal.details, proposal.source_evidence)),
            operation.id,
            key.id,
        ),
    )
    if not cursor.fetchone():
        raise WorkingError("working_denied")
    check_stop()


def query_authorized(
    repository, owner, chat_id, turn_id, revision, required=(), *, admission=None
):
    try:
        if key := admission or current_attempt.get():
            key.match("schemii", owner, chat_id, turn_id)
            repository.turns.verify(key)
        chat = repository.get_chat(owner, chat_id)
        modes = action_modes(chat.capabilities) if required else {}
        return (
            chat.revision == revision
            and all(modes.get(key, "disabled") != "disabled" for key in required)
            and repository.get_turn(owner, chat_id, turn_id).status != "cancelled"
        )
    except Exception:
        return False
