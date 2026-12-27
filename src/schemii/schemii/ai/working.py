"""One explicitly attached working source. Model calls cannot select or edit a plan."""

import json
from uuid import UUID

from schemii.common.ai.pi import PiError
from schemii.common.ai.reviews import inspect_file
from schemii.common.ai.targets import assistant_session, check_target
from schemii.common.api.errors import ApiProblem
from schemii.common.backends import TargetOperation as Op
from schemii.common.backends.budgets import ReadBudget
from schemii.common.backends.errors import ConsoleCancelledError
from schemii.common.backends.files import WorkingError
from schemii.common.connections.operations import required_grants
from schemii.common.connections.routes import discovery_errors
from schemii.common.query_executions.cancellation import check_query_stop
from schemii.schemii.catalog.service import visible_catalog_document
from schemii.schemii.console.working_service import WorkingOutcomes
from schemii.schemii.designs.delivery import RevisionGuard, _errors
from schemii.schemii.migrations.working_models import ApplyRequest
from schemii.schemii.migrations.working_repository import WorkingRepository
from schemii.schemii.migrations.working_service import AssistantApproval, WorkingChanges
from schemii.schemii.workspaces.snapshot_service import SnapshotWorkspaceService

from .action_policy import action_modes
from .models import SchemiiProposalExecutionCreate, WorkingSource
from .repository import stored_action
from .source_decision import CATALOG_OPERATIONS
from .tools import ToolProposal

CATALOG = "schemii_working_catalog"
APPLY = "schemii_apply_working_review"
ACTIONS = {CATALOG: "working_catalog", APPLY: "working_apply"}


def _denied():
    return ApiProblem(
        403,
        "working_denied",
        "Check this working copy and review your assistant permissions.",
    )


def select(access, owner, chat, source, *, expected=None):
    # A provider assigned to the host workspace has no implicit working-file scope.
    if (
        chat.provider_id not in {"openai", "openai-codex"}
        or not assistant_session.get()
    ):
        raise _denied()
    return check_target(
        access, owner, source.connection_id, *CATALOG_OPERATIONS, expected=expected
    )


def _unapproved(cursor):
    raise WorkingError("working_denied")


def _review(service, binding, source, *, pin=_unapproved, budget=None):
    ref = source.review
    if ref is None or binding.identity.profile_id != source.connection_id:
        raise _denied()
    actor = binding.actor_id
    access = service.connection_access
    auth = service.services.connections._auth
    login = assistant_session.get()
    if login is None:
        raise _denied()
    with discovery_errors():
        budget = budget or ReadBudget.start()
        _, rights = access.check_permissions(
            actor,
            source.connection_id,
            Op.MIGRATION_APPLY,
            also=AssistantApproval.operations,
            expected=binding,
            write_session=login,
            deadline=budget.deadline,
            cancel=budget.cancel,
        )
    required = required_grants(binding.product, AssistantApproval.operations)

    def check_session():
        _check_stop()
        if rights.revoked or not login.connection_access(
            auth,
            actor,
            source.connection_id,
            binding.product,
            role_id=rights.role_id,
            required=required,
        ):
            raise WorkingError("working_denied")

    workspaces = SnapshotWorkspaceService(
        actor, service.services.workspaces, access, login
    )
    outcomes = WorkingOutcomes(service.services.metadata.connection_factory)
    changes = WorkingChanges(
        actor,
        budget,
        lambda key: RevisionGuard(workspaces, key, check_session, budget),
        WorkingRepository(outcomes.factory, auth, login),
        outcomes,
        AssistantApproval(rights, pin),
    )
    with _errors():
        review = changes.load(UUID(ref.review_id))
        if (
            review.operation is not Op.MIGRATION_APPLY
            or review.binding != binding
            or review.role_id != rights.role_id
            or review.digest != ref.digest
            or review.workspace_id != ref.workspace_id
            or review.revision != ref.revision
        ):
            raise WorkingError("working_stale")
        saved = workspaces.store.get_snapshot_summary(actor, ref.workspace_id)
        if (
            saved.binding != binding
            or saved.revision != ref.revision
            or saved.fingerprint != review.source_fingerprint
        ):
            raise WorkingError("working_stale")
        check_session()
    return changes, review


def validate_calls(calls, offered):
    names = {item["name"] for item in offered}
    if any(
        name not in names or args != {} or (name == APPLY and len(calls) != 1)
        for name, args in calls
    ):
        raise PiError(
            "permission_changed",
            "Use a single reviewed rebuild or the available catalog tool.",
            status=409,
        )


def resolution(service, owner, chat, turn, state, source, binding):
    # Rebuilding invalidates every previous schema observation in this turn.
    # Deliver the owner's status locally without replaying evidence or invoking Pi.
    for call in state.get("pendingCalls", ()):
        if call.get("name") != APPLY or not call.get("proposalId"):
            continue
        proposal = service.repository.get_proposal(owner, chat.id, call["proposalId"])
        if (
            proposal.turn_id != turn.id
            or proposal.details.get("operation") != "working_apply"
            or proposal.details.get("args") != source.model_dump(by_alias=True)
        ):
            raise _denied()
        _review(service, binding, source)
        if proposal.status == "succeeded":
            return "The rebuild committed. Inspect the working copy again for the updated schema."
        if proposal.status in {"dismissed", "expired"}:
            return "This rebuild was not approved."
        return "The rebuild is unconfirmed. Check its outcome before making another change."


def tools(service, chat, source, binding):
    modes = action_modes(chat.capabilities)
    choices = {}
    if modes["workspace.catalog"] != "disabled":
        choices[CATALOG] = (
            "Inspect readable relations and columns on the attached working copy."
        )
    if source.review and CATALOG in choices and modes["migration.apply"] != "disabled":
        try:
            _inspect(service, binding, source, True)
        except ApiProblem:
            pass
        else:
            choices[APPLY] = (
                "Request human approval to apply only the attached reviewed schema rebuild. Never repeat a request."
            )
    return [
        {
            "name": name,
            "description": label,
            "parameters": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        }
        for name, label in choices.items()
    ]


def _inspect(service, binding, source, apply):
    if not apply:
        return inspect_file(service.connection_access, binding)
    changes, review = _review(service, binding, source)
    digest, readable = inspect_file(
        service.connection_access,
        binding,
        also=AssistantApproval.operations,
        expected_permissions=changes.approval.permissions,
    )
    if readable.schema.fingerprint != review.source_fingerprint:
        raise _denied()
    return digest, readable


def propose(service, owner, chat, source, binding, name, arguments):
    if (
        arguments != {}
        or name not in ACTIONS
        or binding is None
        or binding.actor_id != owner
    ):
        raise _denied()
    apply = name == APPLY
    if not apply:
        source = WorkingSource(connection_id=source.connection_id)
    select(service.connection_access, owner, chat, source, expected=binding)
    schema, readable = _inspect(service, binding, source, apply)
    action = dict(
        operation=ACTIONS[name], args=source.model_dump(by_alias=True), schema=schema
    )
    if not apply:
        return ToolProposal(
            "app_actions", "app_action", "Inspect the attached working catalog", action
        )
    changes, review = _review(service, binding, source)
    with _errors():
        plan = changes.preview_rebuild(review)
    if any(
        (plan.table, column) not in readable.allowed_columns for column in plan.columns
    ):
        raise _denied()
    action["reviewContext"] = dict(
        actorId=owner,
        table=plan.table,
        columns=list(plan.columns),
        additions=list(plan.additions),
        existingRows=plan.rows,
        requiredBytes=plan.required_bytes,
    )
    return ToolProposal(
        "migration_apply",
        "app_action",
        f"Rebuild {plan.table} on the attached working copy",
        action,
        True,
    )


def target(service, owner, chat, action, expected):
    source = WorkingSource.model_validate(action["args"])
    binding = select(service.connection_access, owner, chat, source, expected=expected)
    digest, _ = _inspect(
        service, binding, source, action["operation"] == "working_apply"
    )
    if action.get("schema") != digest:
        raise _denied()
    return binding


def _check_stop():
    try:
        check_query_stop()
    except ConsoleCancelledError:
        raise WorkingError("working_cancelled") from None


def _pin(cursor, owner, chat, proposal, operation):
    """Hold the approved request and active turn on the claim cursor until commit."""
    _check_stop()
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
          AND o.id=%s AND o.kind='app_action' AND o.status='running'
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
        ),
    )
    if not cursor.fetchone():
        raise WorkingError("working_denied")
    _check_stop()


def dispatch(service, owner, chat, proposal, operation, action, binding, body, budget):
    if proposal.details != action or binding.actor_id != owner:
        raise _denied()
    source = WorkingSource.model_validate(action["args"])
    if action["operation"] == "working_catalog":
        digest, readable = _inspect(service, binding, source, False)
        if digest != action["schema"]:
            raise _denied()
        visible = visible_catalog_document(readable.visible())
        visible.pop("database", None)
        return {
            "catalog": visible,
            "engine": readable.schema.engine,
            "version": readable.schema.version,
        }
    if (
        action["operation"] != "working_apply"
        or budget is None
        or type(body) is not SchemiiProposalExecutionCreate
        or body.confirmed is not True
        or body.proposal_digest != proposal.digest
        or not proposal.destructive
    ):
        raise _denied()
    changes, review = _review(
        service,
        binding,
        source,
        budget=budget,
        pin=lambda cursor: _pin(cursor, owner, chat, proposal, operation),
    )
    with _errors():
        result = changes.outcome(
            review,
            ApplyRequest(actorId=owner, digest=source.review.digest, confirmed=True),
        )
    return result.model_dump(mode="json", by_alias=True)


def context(binding):
    from schemii.common.backends.registry import dialect, file_namespace

    engine = binding.identity.resource.backend
    codec = dialect(engine)
    return {
        "engine": engine,
        "version": codec.version,
        "namespace": file_namespace(engine),
        "identifierExample": codec.quote_identifier("Order Detail"),
        "scope": "One attached working copy. Use only the offered actions. Do not request SQL, credentials, or row data.",
    }


def authorized(service, owner, chat, action, binding, approved, delivery):
    # Provider rechecks run inside a file permit. Do not enter another reader there.
    from .source_decision import check_approved_sources

    try:
        check_approved_sources(service.connection_access, owner, approved)
        if delivery:
            if action["operation"] == "working_apply":
                # A committed migration invalidates its own schema fingerprint.
                # Only the immutable operation status can pass this branch.
                _review(service, binding, WorkingSource.model_validate(action["args"]))
            else:
                target(service, owner, chat, action, binding)
        return True
    except Exception:
        return False


def status(action, summary):
    if action.get("operation") != "working_apply":
        return "succeeded"
    return {"committed": "succeeded", "uncertain": "uncertain"}.get(
        summary["outcome"], "failed"
    )
