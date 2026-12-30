"""Resolve a chat's authorized source before its turn is admitted.

The application composes product-specific selectors here. The owner receives
the original HTTP request only after an exact re-selection. Neither prompts
nor reviewed actions are replicated in the routing tables.
"""

from __future__ import annotations

from schemii.common.backends import TargetOperation as Op
from schemii.common.backends.placement import SessionTrait
from schemii.common.connections.handoff import Action
from schemii.common.connections.models import is_working_id
from schemii.common.connections.store import ConnectionNotFoundError
from schemii.schemii.ai.repository import _action_payload
from schemii.schemii.ai.source_decision import CATALOG_OPERATIONS
from schemii.schemii.migrations.working_service import AssistantApproval
from schemii.schemer.report_decision import placed_report, report_placement

_HISTORY = {"activity", "proposals", "operations", "transient-responses"}


def _workspace(cursor, actor, chat, verb, item):
    cursor.execute(
        """
        SELECT revision,provider_id,status FROM schemii.ai_chats
          WHERE id=%s AND owner_id=%s AND status<>'deleted' FOR SHARE
    """,
        (chat, actor),
    )
    row = cursor.fetchone()
    if not row:
        raise PermissionError
    versions: tuple[str | int, ...] = (chat, row["revision"])
    actions: tuple[Op, ...] = (Op.AI_READ, *CATALOG_OPERATIONS)
    if verb in {"messages", "review"} and item:
        if verb == "review":
            actions = AssistantApproval.operations
        profile, verb = item, "messages"
    elif verb == "execute" and item:
        cursor.execute(
            """
            SELECT p.action,p.digest,p.revision,p.action_type,
                   s.state->'workingSource'->'review' AS review
              FROM schemii.ai_proposals p
              LEFT JOIN schemii.ai_turn_continuations s ON s.turn_id=p.turn_id
             WHERE p.id=%s AND p.chat_id=%s AND p.owner_id=%s FOR SHARE OF p
        """,
            (item, chat, actor),
        )
        proposal = cursor.fetchone()
        if not proposal:
            raise PermissionError
        if proposal["action_type"] != "app_action":
            return None
        payload = _action_payload(proposal["action"])
        if payload.get("operation") not in {"working_catalog", "working_apply"}:
            return None
        if payload["operation"] == "working_apply" or proposal["review"]:
            actions = AssistantApproval.operations
        profile = payload["args"]["connectionId"]
        versions += (item, proposal["revision"], proposal["digest"])
        verb = f"proposals/{item}/executions"
    elif (verb == "continue" or verb in _HISTORY) and item is None:
        if row["status"] != "waiting_approval":
            return None
        cursor.execute(
            """
            SELECT t.id,s.state->'workingSource'->>'connectionId' AS profile,
                   s.state->'workingSource'->'review' AS review
              FROM schemii.ai_turns t JOIN schemii.ai_turn_continuations s ON s.turn_id=t.id
             WHERE t.owner_id=%s AND t.chat_id=%s AND t.status='waiting_approval'
             FOR SHARE OF t,s
        """,
            (actor, chat),
        )
        saved = cursor.fetchone()
        if not saved or not saved["profile"]:
            return None
        if saved["review"]:
            actions = AssistantApproval.operations
        profile = saved["profile"]
        versions += (saved["id"],)
    else:
        raise PermissionError
    if row["provider_id"] not in {"openai", "openai-codex"} or not is_working_id(
        profile
    ):
        if verb in _HISTORY:
            return None
        raise PermissionError
    return profile, actions, versions, verb


def _report(sources, cursor, actor, session, key, model):
    cursor.execute(
        """
        SELECT revision,model_id FROM schemer.dashboards
         WHERE id=%s AND owner_id=%s FOR SHARE
    """,
        (key, actor),
    )
    owned = cursor.fetchone()
    if owned:
        plan, versions = model(
            sources,
            cursor,
            actor,
            session,
            owned["model_id"],
            "schemer",
            assistant=True,
        )
        return plan, (*versions, owned["revision"])
    # A viewer has no implicit model or connection authoring privilege.
    row = placed_report(cursor, actor, session, key, export=False, drill=False)
    return report_placement(sources, actor, row, export=False, assistant=True), (
        row["model_id"],
        row["model_revision"],
        row["dashboard_revision"],
    )


def resolve_assistant(sources, cursor, actor, session, intent, *, author, model):
    _, product, verb = intent.purpose.split(".", 2)
    chat, item = intent.resource, intent.item
    path = f"/api/v1/{product}/ai/chats/{chat}"
    if product == "schemii":
        work = _workspace(cursor, actor, chat, verb, item)
        if not work:
            return None
        profile, actions, versions, verb = work
        reading = verb in _HISTORY
        try:
            plan = author(sources, cursor, actor, session, product, profile, actions)
        except (ConnectionNotFoundError, PermissionError):
            # The chat already belongs to this actor. Its history handler
            # redacts a revoked or deleted attachment, preserving Dismiss.
            if reading:
                return None
            raise
        return Action(plan, f"{path}/{verb}", versions, method="GET" if reading else "POST")
    if (
        product not in {"schemoo", "schemer"}
        or (verb not in {"messages", "approval", "open"}
            and (product, verb) != ("schemer", "explain"))
        or (verb == "approval") != bool(item)
    ):
        raise PermissionError
    cursor.execute(
        """
        SELECT subject_id,document->>'sourceConnectionId' AS profile,
               document->'pending'->>'id' AS pending,document->>'revision' AS revision
          FROM metadata.ai_conversations
         WHERE owner_id=%s AND product=%s AND id=%s FOR SHARE
    """,
        (actor, product, chat),
    )
    row = cursor.fetchone()
    if not row or (item and row["pending"] != item):
        raise PermissionError
    if verb == "open" and not row["pending"]:
        return None
    subject = row["subject_id"]
    if product == "schemer":
        plan, source = _report(sources, cursor, actor, session, subject, model)
    elif subject:
        plan, source = model(
            sources,
            cursor,
            actor,
            session,
            subject,
            product,
            assistant=True,
            retained=True,
        )
    elif row["profile"]:
        plan = author(
            sources,
            cursor,
            actor,
            session,
            product,
            row["profile"],
            (Op.AI_READ, Op.LIST_NAMESPACES, Op.MODEL_READ),
            traits=frozenset({SessionTrait.RETAINED}),
        )
        source = ()
    else:
        # A detached conversation can do metadata-only work. File operations
        # still require their own complete placement before tool dispatch.
        return None
    # A displayed result never has an approval row. Pin the exact role that
    # supplied its placement instead of accepting any grant for that profile.
    decision = plan.role_id if verb == "explain" else item
    versions = (chat, int(row["revision"]), decision or "", *source)
    if verb == "open":
        return Action(plan, path, versions, method="GET")
    return Action(plan, f"{path}/{verb}", versions)
