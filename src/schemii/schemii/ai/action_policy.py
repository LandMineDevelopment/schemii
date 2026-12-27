"""Product action authority and outcome vocabulary shared by API, tools and UI."""
from dataclasses import dataclass

from schemii.common.backends.registry import console_dialect
from schemii.common.connections.operations import TargetOperation

from .source_decision import ApprovedSource, LiveSource


@dataclass(frozen=True)
class ActionPolicy:
    capability: str
    approval_field: str | None
    label: str
    completed: str
    scope: str


ACTION_POLICIES = {
    "raw_console": ActionPolicy("raw_console", "raw_console_approval_required", "Use database console", "CONSOLE ACTION COMPLETED", "Uses the exact database session; check the execution and transaction status."),
    "app_action": ActionPolicy("app_actions", "app_approval_required", "Use application features", "APPLICATION ACTION COMPLETED", "Uses the existing application service with the current user identity."),
    "design_change": ActionPolicy("design_changes", "design_approval_required", "Edit workspace design", "SAVED TO DESIGN", "Changes are saved to the workspace design. Live migration is a separate action."),
    "migration_review": ActionPolicy("design_changes", None, "Prepare migration review", "REVIEW READY", "A migration review does not apply changes to PostgreSQL."),
    "migration_apply": ActionPolicy("migration_apply", "migration_approval_required", "Apply & recover migrations", "MIGRATION SUBMITTED", "The exact reviewed plan is submitted to the migration worker. Check its execution receipt for commit outcome."),
    "migration_resolve": ActionPolicy("migration_apply", "migration_approval_required", "Apply & recover migrations", "CONFLICT CHOICES SAVED", "Updates the saved design and baseline with the chosen conflict resolutions. No live SQL is applied. A fresh migration review is required."),
    "migration_reconcile": ActionPolicy("migration_apply", "migration_approval_required", "Apply & recover migrations", "OUTCOME CHECKED", "Checks transaction evidence without replaying migration SQL. May synchronize the baseline; the receipt can still report an uncertain outcome or a design synchronization conflict."),
    "design_history": ActionPolicy("design_history", "history_approval_required", "Undo, redo & reset design", "DESIGN HISTORY UPDATED", "Changes the saved design, not the live database."),
    "structured_query": ActionPolicy("structured_query", "structured_query_approval_required", "Browse table rows", "READ COMPLETED", "Runs a structured read; returned values are temporary bounded samples."),
    "data_read": ActionPolicy("raw_sql_read", "read_approval_required", "Run read SQL", "READ COMPLETED", "Runs read-only SQL; returned values are temporary bounded samples."),
    "sql_write": ActionPolicy("sql_write_execute", "write_approval_required", "Execute write SQL", "WRITE COMPLETED", "Runs the approved SQL batch in one transaction and commits on success; failure rolls it back."),
    "console_script": ActionPolicy("raw_sql_write", None, "Prepare write SQL", "DRAFT READY", "Prepares a Console draft only. No SQL is executed."),
}

# These receipts can include database metadata, SQL or migration details.
# Reads and raw sessions have their own result and historical status policies.
REVIEWED_ACTIONS = {
    "app_action", "sql_write", "migration_review", "migration_apply",
    "migration_resolve", "migration_reconcile",
}


def policy_kind(action_type, action):
    return "structured_query" if action_type == "data_read" and (action.get("structuredQueries") or action.get("structuredRead")) else action_type


def requires_approval(capabilities, action_type, action, binding):
    if action_type == "app_action" and action.get("operation") == "working_apply":
        return True
    modes = action_modes(capabilities)
    if action_type == "design_change" and "requiredActions" not in action:
        # Previously saved proposals lack the effect classification. Never
        # infer automatic authority from an absent marker; execution rechecks.
        return True
    return any(modes[key] == "ask" for key in required_action_ids(action_type, action, binding))


def read_capabilities(action, binding):
    """Infer diagnostics from SQL, retaining server-recorded replay origins.

    Replayed structured SQL must keep its structured authority rather than
    acquiring raw SQL permission. Diagnostic authority is always checked from
    SQL as well, including historical proposals without diagnostic markers.
    """
    origins = list(action.get("replayCapabilities") or [])
    if action.get("structuredQueries") or action.get("structuredRead"):
        origins.append("structured_query")
    else:
        queries = action.get("queries") or [{"sql": action.get("sql", "")}]
        dialect = console_dialect(binding.identity.resource.backend)
        for query in queries:
            for authority in dialect.query_authorities(query["sql"]):
                if authority == "read":
                    if not action.get("replayCapabilities"):
                        origins.append("raw_sql_read")
                else:
                    origins.append({"explain": "explain_queries", "analyze": "analyze_queries"}[authority])
    return tuple(dict.fromkeys(origins))


def read_operations(action, binding):
    capabilities = read_capabilities(action, binding)
    operations = [TargetOperation.CONSOLE_READ]
    if "structured_query" in capabilities:
        operations.extend((TargetOperation.BROWSE_ROWS, TargetOperation.INSPECT_CATALOG, TargetOperation.INSPECT_READABLE))
    if {"explain_queries", "analyze_queries"}.intersection(capabilities):
        operations.append(TargetOperation.EXPLAIN)
    return operations


@dataclass(frozen=True)
class ActionReference:
    """Keep the exact review, without retaining arguments, results or live handles."""

    proposal_id: str
    digest: str


HISTORICAL_ACTIONS = REVIEWED_ACTIONS | {"data_read", "raw_console"}


def source_evidence(sources):
    """Flat, bounded references only. Never serialize a connection, SQL or result."""
    entries = []
    for source in sources:
        if isinstance(source, ApprovedSource):
            # A retained receipt can come from a different or deleted chat.
            # Profile IDs and operation names have no pipe delimiters.
            entries.append(("retained", "|".join((source.profile_id, *source.operations)), source.digest))
        elif isinstance(source, LiveSource) and source.result is not None:
            entries.append(("result", source.result.value, source.digest))
        elif isinstance(source, LiveSource):
            entries.append(("live", source.tool or "", source.digest))
        elif isinstance(source, InventoryBinding):
            entries.append(("inventory", source.operation, source.digest))
        elif isinstance(source, ActionReference):
            entries.append(("action", source.proposal_id, source.digest))
        else:
            raise ValueError("Unknown assistant source")
    return tuple(sorted(entries))


def restore_sources(evidence):
    sources = set()
    for kind, key, digest in evidence:
        if kind == "retained":
            profile, *operations = key.split("|")
            sources.add(ApprovedSource(profile, digest, tuple(operations)))
        elif kind == "result":
            sources.add(LiveSource(digest, result=TargetOperation(key)))
        elif kind == "live":
            sources.add(LiveSource(digest, key or None))
        elif kind == "inventory":
            sources.add(InventoryBinding(key, digest))
        elif kind == "action":
            sources.add(ActionReference(key, digest))
        else:
            raise ValueError("Unknown assistant source")
    return sources


def target_action(proposal):
    if getattr(proposal, "source_evidence", ()):
        return True
    if proposal.action_type == "raw_console":
        return proposal.details.get("operation") not in {"close", "cancel"}
    if proposal.action_type == "app_action":
        return targets_database(proposal.details.get("operation"))
    return proposal.action_type in HISTORICAL_ACTIONS


TEMPORARY_ANSWER = "This answer used temporary database information. Ask again to check the current source."


def historical_messages(messages, proposals, operations):
    # Older turns may have saved a model's entire answer without its source
    # evidence. Never reuse those answers as durable text in the next prompt.
    results = {item.proposal_id: item.result_summary or {} for item in operations if item.kind == "app_action"}
    protected = set()
    for proposal in proposals:
        if proposal.action_type in {"data_read", "raw_console"} or getattr(proposal, "source_evidence", ()):
            if target_action(proposal):
                protected.add(proposal.turn_id)
        if proposal.status != "succeeded":
            continue
        if proposal.action_type == "app_action":
            name = proposal.details.get("operation")
            if name in WORKSPACE_METADATA:
                summary = results.get(proposal.id, {})
                if "connectionId" in summary and summary["connectionId"] is None:
                    continue
            if name in INVENTORIES:
                protected.add(proposal.turn_id)
        if target_action(proposal):
            protected.add(proposal.turn_id)
    return [item.model_copy(update={"text": TEMPORARY_ANSWER})
            if item.role == "assistant" and item.turn_id in protected else item
            for item in messages]


def historical_operation(operation, *, authorized=True, app_action=None):
    # Older application receipts persisted entire inventories. Never expose
    # those copies through history, progress, or delayed approval responses.
    if operation.kind == "raw_console":
        summary = operation.result_summary or {}
        if not authorized or summary.get("effect") != "browser_copy_handoff":
            return operation.model_copy(update={
                "result_summary": raw_status(summary) if summary else None,
                "error_message": None,
            })
    if not authorized or (operation.kind == "app_action"
                          and {"connections", "workspaces"}.intersection(operation.result_summary or {})):
        return operation.model_copy(update={"result_summary": None, "resource_id": None,
                                            "resource_kind": None, "error_message": None})
    if operation.kind == "app_action" and app_action:
        summary = historical_workspace_result(app_action, operation.result_summary)
        if summary is not operation.result_summary:
            return operation.model_copy(update={"result_summary": summary})
    return operation


def operation_receipt(operation):
    policy = ACTION_POLICIES[operation.kind]
    return {"operationId": operation.id, "kind": operation.kind, "status": operation.status,
            "resourceKind": operation.resource_kind, "resourceId": operation.resource_id,
            "outcome": operation.result_summary, "meaning": policy.scope,
            "error": operation.error_code if operation.status != "succeeded" else None}


def _camel(value):
    first, *rest = value.split("_")
    return first + "".join(part.title() for part in rest)


def policy_descriptors():
    return [{"kind": kind, "capability": _camel(policy.capability),
             "approvalField": _camel(policy.approval_field) if policy.approval_field else None,
             "label": policy.label, "completed": policy.completed, "scope": policy.scope}
            for kind, policy in ACTION_POLICIES.items()]


DESIGN_COLLECTIONS = ("tables", "columns", "keys", "checks", "indexes", "relationships", "types", "functions", "views", "triggers")
PERMISSIONS = {
    **{f"{collection}.{verb}": (f"{verb.title()} {collection}", "Design", "design_changes", "design_approval_required")
       for collection in DESIGN_COLLECTIONS for verb in ("create", "update", "delete")},
    "migration.review": ("Prepare migration review", "Migrations", "design_changes", None),
    "migration.apply": ("Apply migration", "Migrations", "migration_apply", "migration_approval_required"),
    "migration.resolve": ("Resolve migration conflicts", "Migrations", "migration_apply", "migration_approval_required"),
    "migration.reconcile": ("Reconcile migration outcome", "Migrations", "migration_apply", "migration_approval_required"),
    **{f"history.{verb}": (f"{verb.title()} design", "History", "design_history", "history_approval_required") for verb in ("undo", "redo", "reset")},
    "query.browse": ("Browse table rows", "Queries", "structured_query", "structured_query_approval_required"),
    "query.explain": ("Explain query plans", "Queries", "explain_queries", "explain_approval_required"),
    "query.analyze": ("Run & analyze query plans", "Queries", "analyze_queries", "analyze_approval_required"),
    "query.read": ("Run read SQL", "Queries", "raw_sql_read", "read_approval_required"),
    "query.write": ("Execute write SQL", "Queries", "sql_write_execute", "write_approval_required"),
    "query.draft": ("Prepare SQL draft", "Queries", "raw_sql_write", None),
}


from .raw_actions import OPERATIONS, raw_status
PERMISSIONS.update({f"console.{op}": (op.replace("_", " ").title() + " console", "Database console", "raw_console", "raw_console_approval_required") for op in OPERATIONS})
from .app_actions import APP_PERMISSIONS, INVENTORIES, InventoryBinding, WORKSPACE_METADATA, historical_workspace_result, targets_database
PERMISSIONS.update(APP_PERMISSIONS)


def permission_descriptors():
    descriptions = {
        "migration.review": "Prepare a plan without changing PostgreSQL.",
        "migration.apply": "Submit the reviewed plan to change the live database.",
        "migration.resolve": "Save external-change conflict choices; requires a fresh migration review.",
        "migration.reconcile": "Check an uncertain outcome and synchronize metadata without replaying SQL.",
        "history.undo": "Undo a saved design revision, including its object changes; does not undo live SQL.",
        "history.redo": "Restore an undone design revision, including its object changes; does not execute live SQL.",
        "history.reset": "Reset the saved design to its baseline; may discard all pending design edits.",
        "query.browse": "Run structured table reads using filters, sorting and counts.",
        "query.read": "Run read-only SQL, including joins and aggregates. Query plans require their separate permissions.",
        "query.explain": "Request estimated PostgreSQL plans without running the query. Result inspection is controlled separately.",
        "query.analyze": "Execute a query to measure its PostgreSQL plan. Managed reads remain read-only; raw console analysis also requires console execution authority and can modify data. Result inspection is controlled separately.",
        "query.write": "Execute SQL in one managed transaction and commit on success. Can change data or schema independently of design-edit permissions; does not grant access to the human Console session or transaction controls.",
        "query.draft": "Prepare SQL in the Console without executing it.",
    }
    descriptions.update({key: entry[0] + ". Uses the existing application operation with your user identity and current resource revisions." for key, entry in APP_PERMISSIONS.items()})
    descriptions.update({key: descriptions[key] + " Passwords stay in the dedicated connection credential form and are never returned to the assistant." for key in APP_PERMISSIONS if key.startswith("connection.")})
    descriptions.update({f"console.{op}": "Use the existing user-owned database session. Session revisions protect reviewed work; returned row values need Analyze query results." for op in OPERATIONS})
    descriptions.update({"console.execute": "Execute exact SQL using the database credentials. Transaction controls, auto-commit and diagnostics require their separate permissions.", "console.close": "Close a database session and roll back its pending work.", "console.commit": "Commit the reviewed transaction or allow an explicitly selected automatic commit policy.", "console.rollback": "Roll back pending work in the reviewed transaction.", "console.copy_upload": "Prepare an authorized COPY FROM STDIN browser upload; the user selects a file.", "console.copy_download": "Prepare an authorized COPY TO STDOUT browser download; rows are not sent to the model."})
    return [{"id": key, "label": entry[0], "group": entry[1],
             "description": descriptions.get(key, "Saved design only. Contained object changes require their own permissions."),
             "destructive": key.endswith(".delete") or key in {"history.reset", "query.write", "migration.apply", "console.execute", "console.commit", "console.rollback", "console.close", "console.copy_upload"}}
            for key, entry in PERMISSIONS.items()]


def action_modes(capabilities):
    explicit = getattr(capabilities, "action_modes", None)
    if explicit is not None:
        return {key: explicit.get(key, "disabled") for key in PERMISSIONS}
    return {key: ("disabled" if not getattr(capabilities, enabled, False) else
                  "ask" if approval and getattr(capabilities, approval, True) else "automatic")
            for key, (_, _, enabled, approval) in PERMISSIONS.items()}


def required_action_ids(kind, action, binding):
    if kind == "raw_console":
        from .raw_actions import required_actions
        return required_actions(action, binding)
    if kind == "app_action":
        from .app_actions import permission_id
        if action.get("operation") == "working_apply":
            return ("workspace.catalog", "migration.apply")
        return (permission_id(action),)
    if kind == "design_change":
        # Actual effects are classified by the server against the current design.
        return tuple(action.get("requiredActions", ()))
    if kind == "design_history":
        return ("history.reset" if action.get("reset") else f"history.{action.get('direction', 'undo')}",)
    if kind == "data_read":
        return tuple({"structured_query": "query.browse", "raw_sql_read": "query.read",
                      "explain_queries": "query.explain", "analyze_queries": "query.analyze"}[origin]
                     for origin in read_capabilities(action, binding))
    if kind == "sql_write":
        dialect = console_dialect(binding.identity.resource.backend)
        diagnostics = dict.fromkeys("query." + authority for sql in action["statements"]
                                    for authority in dialect.query_authorities(sql)
                                    if authority in {"explain", "analyze"})
        return ("query.write", *diagnostics)
    return ({"migration_review": "migration.review", "migration_apply": "migration.apply",
             "migration_resolve": "migration.resolve", "migration_reconcile": "migration.reconcile",
             "structured_query": "query.browse", "console_script": "query.draft"}[kind],)


def disabled_action_ids(capabilities, kind, action, binding=None):
    modes = action_modes(capabilities)
    return tuple(key for key in required_action_ids(kind, action, binding) if modes.get(key, "disabled") == "disabled")


def target_operations(kind, action, binding):
    """Require these grants on the same binding, always in addition to AI_READ."""
    if kind == "app_action":
        from .app_actions import target_operations as app_operations
        return app_operations(action["operation"])
    if kind == "raw_console" and action["operation"] not in {"close", "cancel"}:
        from .raw_actions import target_operations as raw_operations
        return raw_operations(action, binding)
    if kind == "data_read":
        return read_operations(action, binding)
    if kind == "sql_write":
        operations = [TargetOperation.RAW_SESSION, TargetOperation.AI_WRITE]
        if {"query.explain", "query.analyze"}.intersection(required_action_ids(kind, action, binding)):
            operations.append(TargetOperation.EXPLAIN)
        return operations
    if kind == "migration_apply":
        return (TargetOperation.AI_WRITE, TargetOperation.MIGRATION_APPLY)
    if kind in {"migration_review", "migration_resolve", "migration_reconcile"}:
        return (TargetOperation.MIGRATION_REVIEW,)
    return ()
