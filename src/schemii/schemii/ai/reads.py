"""Server-owned AI reads: durable query references, transient result values.

The console remains the single SQL safety/execution boundary. A bundle uses
separate managed read transactions so one invalid query does not discard others.
"""
import json
import time
from secrets import token_hex
from types import SimpleNamespace

from schemii.common.ai.limits import limit_notice, record_ai_limit
from schemii.common.backends.console import ConsoleExecutionCreate
from schemii.common.backends.errors import ConsoleCancelledError
from schemii.common.backends.registry import console_dialect
from schemii.common.query_executions.cancellation import check_query_authority
from schemii.schemii.catalog.service import RelationBrowserService

from . import actions
from .tools import QueryActivity


def _error(status, code, message):
    from .service import AiServiceError
    return AiServiceError(status, code, message)


def direct_result(service, owner, chat, name, arguments, binding, sources, check):
    services = service.services
    if name == "schemii_query_activity":
        request = QueryActivity.model_validate(arguments)
        services.console.get(owner, chat.workspace_id, request.executionId, sources=sources, check_session=check)
        return services.console.activity(owner, request.executionId, check_session=check)
    if name == "schemii_list_relations":
        params = actions.RelationListAction.model_validate(arguments)
        browser = RelationBrowserService(
            workspaces=services.workspaces, connections=service.connection_access,
            expected=binding, check_access=check,
        )
        return browser.list(owner, chat.workspace_id, **params.model_dump()).model_dump(mode="json", by_alias=True)
    if name == "schemii_get_migration_plan":
        return actions.migration_plan(services, owner, chat.workspace_id,
            actions.MigrationPlanReference.model_validate(arguments)).model_dump(mode="json", by_alias=True)
    if name == "schemii_migration_status":
        return actions.migration_status(services, owner, chat.workspace_id,
            actions.MigrationStatusAction.model_validate(arguments)).model_dump(mode="json", by_alias=True)
    raise ValueError("Unknown database tool")


def execute_batch(service, owner, chat, proposal, operation, action, *, expected, sources):
    from .actions import RelationRead, relation_read_query
    from .action_policy import read_capabilities, requires_approval
    required = read_capabilities(action, expected)
    current = service.repository.get_chat(owner, chat.id)
    if current.revision != chat.revision or any(not getattr(current.capabilities, capability, False) for capability in required):
        raise _error(403, "ai_permission_changed", "Read permissions changed; no queries were run")
    workspace = service.services.workspaces.get(owner, chat.workspace_id)
    binding = service._action_target(owner, chat, workspace, "data_read", action, expected=expected)
    if action.get("structuredQueries"):
        browser = RelationBrowserService(
            workspaces=service.services.workspaces, connections=service.connection_access,
            expected=binding, check_access=check_query_authority,
        )
        queries = [relation_read_query(browser, owner, chat.workspace_id, RelationRead.model_validate(item),
                                       binding=binding) for item in action["structuredQueries"]]
    else:
        queries = action.get("queries") or [{"label": "Query", "sql": action["sql"]}]
    if len(queries) > service.policy.maximum_read_queries_per_batch:
        raise _error(422, "ai_read_batch_limit", "The read batch exceeds the configured query limit")
    results = []
    deadline = time.monotonic() + service.policy.tool_timeout_seconds
    for index, query in enumerate(queries):
        current = service.repository.get_chat(owner, chat.id)
        turn = service.repository.get_turn(owner, chat.id, proposal.turn_id)
        if current.revision != chat.revision or any(not getattr(current.capabilities, capability, False) for capability in required) or turn.status == "cancelled":
            raise _error(403, "ai_permission_changed", "Read permissions changed or the request was cancelled; remaining queries were not run")
        if time.monotonic() >= deadline:
            raise _error(429, "ai_read_time_limit", "The read batch reached its time limit; remaining queries were not run")
        workspace = service.services.workspaces.get(owner, chat.workspace_id)
        service._action_target(owner, chat, workspace, "data_read", action, expected=binding)
        try:
            execution = run_query(service, owner, chat.workspace_id, workspace.revision, query["sql"],
                                  expected=binding, sources=sources, check=check_query_authority)
            result = execution.results[0]
            rerun_ids = action.get("rerunOf", [])
            run = service.repository.create_read_run(owner, chat.id, proposal.turn_id, operation.id,
                query["sql"], query["label"], execution.id, result.id, result.row_count,
                result.has_more, rerun_ids[index] if index < len(rerun_ids) else None)
            results.append({"runId": run.id, "label": run.label, "executionId": execution.id,
                            "resultId": result.id, "rowCount": result.row_count, "hasMore": result.has_more})
        except ConsoleCancelledError:
            # A stop is not an individual failed read: end the whole batch.
            raise
        except Exception as error:
            # Database errors can contain actual row values. Persist a code only.
            record_ai_limit(getattr(getattr(service.services, "metadata", None), "limit_events", None),
                            error, service.policy, owner, "schemii_ai", workspace_id=chat.workspace_id)
            code = getattr(error, "code", "ai_query_failed")
            results.append({"label": query["label"], "errorCode": code,
                            "errorMessage": "This read reached a server capacity limit. Wait for other work to finish or narrow the query and retry."
                                if limit_notice(error, service.policy) else "This read failed. Check its SQL, target and database permissions."})
        service.repository.add_event(owner, chat.id, "operation", {"turnId": proposal.turn_id,
            "operationId": operation.id, "completedQueries": len(results), "totalQueries": len(queries)})
    check_query_authority()
    return {"results": results, "authorization": {
        "mode": "user_approved" if requires_approval(chat.capabilities, "data_read", action, binding) else "automatic_read_policy",
        "policyRevision": chat.revision,
        "proposalId": proposal.id,
    }}


def run_query(service, owner, workspace_id, revision, sql, *, expected, sources, check):
    console = service.services.console
    check()
    execution = console.reserve(
        owner, workspace_id,
        ConsoleExecutionCreate(
            console_id=f"con_{token_hex(16)}",
            expected_workspace_revision=revision,
            expected_settings_revision=console.settings(owner).revision,
            mode="managed_read", statements=[sql],
        ),
        expected=expected, approved_sources=sources, check_session=check,
    )
    console.run(owner, execution.id, check_session=check)
    # Console persists a terminal cancellation receipt. Stop the batch too.
    check()
    completed = console.get(owner, workspace_id, execution.id, check_session=check)
    if completed.status != "succeeded" or not completed.results:
        raise _error(422, completed.error_code or "ai_query_failed", completed.error_message or "The query failed")
    return completed


def read_guard(service, owner, chat, operation, binding):
    def check():
        check_query_authority()
        current = service.repository.get_chat(owner, chat.id)
        if current.revision != chat.revision:
            raise _error(409, "ai_permission_changed", "Result access changed during inspection")
        fresh, _ = service._read_target(owner, current, operation)
        binding.require_current(fresh)

    return check


def _page(service, owner, chat, run, operation, binding):
    check = read_guard(service, owner, chat, operation, binding)
    page = service.services.console.page(owner, chat.workspace_id, run.execution_id, run.result_id, None, check_session=check)
    rows = service._bounded_rows(page.rows)
    compact_plan = not rows and bool(page.rows)
    if compact_plan:
        dialect = console_dialect(binding.identity.resource.backend)
        sampled_plan = dialect.plan_sample(page.columns, page.rows, max_rows=service.policy.result_context_rows)
        compact_plan = sampled_plan is not None
        if sampled_plan is not None:
            rows = service._bounded_rows(sampled_plan)
    check()
    return {"runId": run.id, "operationId": run.operation_id, "label": run.label, "sql": run.sql,
            "authorization": (operation.result_summary or {}).get("authorization"),
            "executedAt": run.executed_at.isoformat(), "columns": [c.model_dump(by_alias=True) for c in page.columns],
            "rows": rows, "rowCount": run.row_count, "hasMore": run.has_more or bool(page.next_cursor),
            "sampled": compact_plan or bool(page.next_cursor) or len(rows) < len(page.rows),
            "planNotice": "Plan exceeded the context budget. These are bounded node summaries with parent references; omitted fields and nodes are not evidence of absence." if compact_plan else None,
            "rerun": run.rerun_of is not None, "rerunOf": run.rerun_of,
            "freshnessNotice": "This is a new execution of an earlier query; data may have changed. It is not the original snapshot." if run.rerun_of else None}


def _bounded_bundle(service, results):
    # One context budget across the entire bundle, not one budget per query.
    budget = service.policy.result_context_bytes
    remaining_rows = service.policy.result_context_rows
    for index, result in enumerate(results):
        values = result.get("rows", [])
        kept = []
        share_rows = remaining_rows // max(1, len(results) - index)
        share_bytes = budget // max(1, len(results) - index)
        for row in values:
            size = len(json.dumps(row, default=str).encode())
            if len(kept) >= share_rows or size > share_bytes:
                break
            kept.append(row)
            remaining_rows -= 1
            budget -= size
            share_bytes -= size
        if len(kept) != len(values):
            result["sampled"] = True
        if "rows" in result:
            result["rows"] = kept
        result["returnedRows"] = len(kept)
    # Column headings, counts and diagnostics disclose live data even if a
    # query returned no rows or the entire sample exceeded the byte limit.
    return {"transientData": True, "results": results, "snapshot": "Each query is a separate read-only transaction.",
            "sampleNotice": "Values are bounded samples. Use aggregate queries for complete counts or comparisons."}


def operation_context(service, owner, chat_id, operation_id, *, for_model=True, sources=None):
    operation = service.repository.get_operation(owner, chat_id, operation_id)
    chat = service.repository.get_chat(owner, chat_id)
    binding, proposal = service._read_target(owner, chat, operation, sources=sources)
    results = []
    for item in (operation.result_summary or {}).get("results", []):
        if "runId" not in item:
            results.append(dict(item))
            continue
        if for_model and not chat.capabilities.structured_data_read:
            results.append({**item, "permissionRequired": "Analyze query results", "message": "Enable Analyze query results in Assistant settings to let the assistant see query values."})
            continue
        run = service.repository.get_read_run(owner, chat_id, item["runId"])
        if run.operation_id != operation.id:
            raise _error(409, "ai_query_result_unavailable", "The read does not match this operation.")
        try:
            results.append(_page(service, owner, chat, run, operation, binding))
        except Exception as error:
            if getattr(error, "code", "") != "console_result_replay_required":
                raise
            results.append({"runId": run.id, "label": run.label, "sql": run.sql,
                            "released": True, "message": "Result released. Use schemii_get_read_results to request a new execution under current approval policy."})
    service._require_proposal_sources(owner, chat, proposal, binding)
    return {**_bounded_bundle(service, results),
            "authorization": (operation.result_summary or {}).get("authorization")}


def tool_result(service, owner, chat_id, name, arguments, turn_id, *, sources=None):
    chat = service.repository.get_chat(owner, chat_id)
    if sources is None:
        sources = set()
    if not chat.capabilities.structured_data_read:
        raise _error(403, "ai_permission_required", "Enable Analyze query results in Assistant settings")
    if name == "schemii_list_read_runs":
        runs = service.repository.list_read_runs(owner, chat_id)
        for operation_id in {run.operation_id for run in runs}:
            service._read_target(owner, chat, service.repository.get_operation(owner, chat_id, operation_id), sources=sources)
        return {"transientData": True, "runs": [run.model_dump(by_alias=True, mode="json") for run in runs]}
    ids = arguments.get("runIds", [])
    if not isinstance(ids, list) or not ids or len(ids) > service.policy.maximum_read_queries_per_batch or any(not isinstance(i, str) for i in ids):
        raise _error(422, "ai_read_batch_limit", f"Choose between 1 and {service.policy.maximum_read_queries_per_batch} known run IDs")
    results, released = [], []
    for run_id in dict.fromkeys(ids):
        from .repository import AiNotFoundError
        try:
            run = service.repository.get_read_run(owner, chat_id, run_id)
        except AiNotFoundError:
            raise _error(404, "ai_read_run_not_found", "A read reference is not available in this conversation. Call schemii_list_read_runs and use its exact run IDs; do not guess IDs or substitute execution/result IDs.") from None
        if arguments.get("refresh", False):
            released.append(run)
            continue
        try:
            operation = service.repository.get_operation(owner, chat_id, run.operation_id)
            binding, _ = service._read_target(owner, chat, operation, sources=sources)
            results.append(_page(service, owner, chat, run, operation, binding))
        except Exception as error:
            if getattr(error, "code", "") != "console_result_replay_required":
                raise
            released.append(run)
    if released:
        from .action_policy import read_capabilities, requires_approval
        from .tools import permission_label
        origins = set()
        binding = None
        for run in released:
            operation = service.repository.get_operation(owner, chat_id, run.operation_id)
            binding, original = service._read_target(owner, chat, operation, sources=sources)
            origins.update(read_capabilities(original.details, binding))
        missing = next((capability for capability in sorted(origins) if not getattr(chat.capabilities, capability, False)), None)
        if missing:
            return {**_bounded_bundle(service, results),
                    "permissionRequired": permission_label(missing),
                    "message": f"Earlier results were released. Enable {permission_label(missing)} to rerun them; historical values cannot be recovered."}
        proposal = service._save_tool_proposal(owner, chat, turn_id, "schemii_read_query",
            {"summary": "Rerun earlier reads; data may have changed", "queries": [{"label": run.label, "sql": run.sql} for run in released]},
            rerun_of=[run.id for run in released], replay_capabilities=origins, expected=binding, sources=sources)
        replay_action = service.repository.proposal_action(owner, chat_id, proposal.id)
        if requires_approval(chat.capabilities, "data_read", replay_action, binding):
            return {**_bounded_bundle(service, results), "approvalRequired": True, "proposalId": proposal.id}
        operation = service.execute(owner, chat_id, proposal.id, SimpleNamespace(expected_chat_revision=chat.revision,
            expected_proposal_revision=proposal.revision, proposal_digest=proposal.digest))
        results.extend(operation_context(service, owner, chat_id, operation.id)["results"])
    return _bounded_bundle(service, results)
