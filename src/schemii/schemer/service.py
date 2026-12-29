"""Short-lived, bounded reports on the shared admitted read runtime.

Rows exist only during the request. The shared cursor is an execution detail:
all results are released before returning, including on failure or disconnect.
"""

import asyncio
import secrets
import threading
import time

import anyio

from schemii.common.tasks import join
from schemii.common.api.errors import ApiProblem
from schemii.common.backends import BackendUnavailableError, TargetOperation
from schemii.common.backends.budgets import ReadBudget
from schemii.common.backends.errors import ConsoleCancelledError
from schemii.common.backends.files import SnapshotError, SnapshotReadError, WorkingError
from schemii.common.connections.access import checked_decision
from schemii.common.connections.file_http import snapshot_problem, working_problem
from schemii.common.connections.models import is_file_id, is_working_id
from schemii.common.connections.store import ConnectionNotFoundError
from schemii.schemoo.service import QueryPlanner, document, load_model, model_catalog
from .access import OwnerReportAccess, ReportAccess
from .admission import run_cleanup, run_native
from .tile_measures import base_field


def report_plan(services, owner, body, *, fresh=False, bounded=True):
    model = load_model(services, owner, body.model_id, body.expected_revision)
    pin = body.explore.measure
    if not pin and body.explore.root and body.explore.root != model.definition.root:
        raise ApiProblem(422, "report_root_changed", "Reports must use the model's starting table.")
    catalog = model_catalog(services, owner, model, fresh=fresh or bool(pin), require_readable=bool(pin))
    if pin:
        model = load_model(services, owner, model.id, model.revision)
    planner = QueryPlanner(catalog, model.definition, model.catalog_fingerprint,
                           model_revision=model.revision if pin else None)
    if pin:
        base_field(planner, pin)
    return model, planner.plan(body.explore, bounded=bounded).render()


def check_delivery(access, owner, model, fingerprint=None):
    """Buffered rows can outlive both the last page check and the source lease."""
    try:
        if isinstance(access, OwnerReportAccess) and model is not None:
            access.check_source(owner, model.connection_id, model.database, model.connection_owner_id or owner)
        else:
            access.check()
        if not fingerprint or not isinstance(access, (OwnerReportAccess, ReportAccess)):
            return
        binding = access.binding
        key = binding.identity.profile_id
        if not is_file_id(key):
            return
        if is_working_id(key):
            # Compare schema only. A concurrent data edit must not replay the report.
            with access.use_operation(owner, key, TargetOperation.INSPECT_READABLE, expected=binding) as target:
                with target.adapter.session(model.namespace) as session:
                    if session.inspect_readable().schema.fingerprint != fingerprint:
                        raise ApiProblem(409, "report_connection_changed", "The report schema changed. Reload the report.")
        else:
            # Validate immutable bytes without contending with the producer's profile lock.
            connections = access.services.connections
            selected = checked_decision(connections, (binding, access.permissions), access.operation)
            selected.validate_file(connections, ReadBudget.start())
            access.check()
    except (BackendUnavailableError, ConnectionNotFoundError, SnapshotError, SnapshotReadError, WorkingError) as error:
        if isinstance(error, (SnapshotError, SnapshotReadError, WorkingError)) and error.code.endswith(
            ("_limit", "_busy", "_timeout", "_cancelled")
        ):
            raise (working_problem(error) if isinstance(error, WorkingError) else snapshot_problem(error)) from error
        raise ApiProblem(409, "report_connection_changed", "The report source is unavailable. Reload the report.") from error


def _materialize(console, owner, receipt, plan, limit, stopped):
    started = time.monotonic()
    try:
        if stopped.is_set():
            console.cancel(owner, None, receipt.id)
        console.run(owner, receipt.id)
        execution = console.get_owned(owner, receipt.id)
        if execution.status != "succeeded":
            raise ApiProblem(409 if execution.status == "cancelled" else 422,
                             execution.error_code or "report_query_failed",
                             execution.error_message or "The report query did not complete.")
        if len(execution.results) != 1:
            raise ApiProblem(502, "report_result_missing", "The report did not return one result set.")
        result = execution.results[0]
        rows, columns, cursor = [], [], None
        truncated = False
        while len(rows) < limit:
            if stopped.is_set():
                raise ApiProblem(499, "report_cancelled", "The report request was cancelled.")
            page = console.page(owner, None, receipt.id, result.id, cursor)
            columns = [document(column) for column in page.columns]
            rows.extend(page.rows[:limit - len(rows)])
            truncated = truncated or page.truncated
            cursor = page.next_cursor
            if cursor is None:
                break
        warnings = list(plan.get("warnings", []))
        if truncated:
            warnings.append("The database result reached an execution resource limit.")
        return {"plan": plan, "columns": columns, "rows": rows,
                "elapsedMs": round((time.monotonic() - started) * 1000, 3),
                "rowLimit": limit, "limitReached": truncated or len(rows) >= limit,
                "warnings": warnings}
    finally:
        # Fetch final state because even failed runs may have produced results.
        try:
            execution = console.get_owned(owner, receipt.id)
        except Exception:
            # The worker owns this read even when metadata cannot list its cursors.
            console.retire_read_target(owner, receipt.id)
            raise
        first_error = None
        for result in execution.results:
            try:
                console.close_result(owner, None, receipt.id, result.id)
            except Exception as error:
                first_error = first_error or error
        if first_error:
            raise first_error


async def query_report(services, owner, body, request):
    started = time.monotonic()
    model, plan = await run_native(report_plan, services, owner, body, fresh=True)
    return await execute_prepared(services, owner, model, plan, body.explore.limit, request, started=started)


async def reserve_read(console, owner, model, statements, **options):
    """A late successful reservation still belongs to the cancelling request."""
    if console is None:
        raise ApiProblem(503, "console_unavailable", "Report execution is unavailable.")
    reservation = asyncio.create_task(run_native(
        console.reserve_read_target, owner, connection_id=model.connection_id,
        database=model.database, namespace=model.namespace,
        console_id=f"con_{secrets.token_hex(16)}", statements=statements, **options))
    try:
        return await asyncio.shield(reservation)
    except asyncio.CancelledError:
        async def retire():
            try:
                receipt = await reservation
            except Exception:
                return  # No reservation to retire.
            await run_cleanup(console.cancel, owner, None, receipt.id)

        await join(asyncio.create_task(retire()))
        raise


async def _stop_materializing(console, owner, receipt, work):
    try:
        await run_cleanup(console.cancel, owner, None, receipt.id)
    finally:
        try:
            await work  # Includes the worker's final result closes.
        except ApiProblem as error:
            # Only the expected stop may be superseded by the caller's error.
            if error.code not in {"report_cancelled", ConsoleCancelledError.code}:
                raise


async def execute_prepared(services, owner, model, plan, row_limit, request, *, started=None):
    """Execute trusted, server-compiled SQL and release its result before returning."""
    # FastAPI has consumed the JSON body. Only materialized reports own this
    # receiver. Streaming responses manage their own disconnect listeners.
    async def listen():
        while (await request.receive())["type"] != "http.disconnect":
            continue
        disconnected.cancel()

    with anyio.CancelScope() as disconnected:
        listener = asyncio.create_task(listen())
        try:
            return await _execute(services, owner, model, plan, row_limit, started)
        finally:
            listener.cancel()
            with anyio.CancelScope(shield=True):
                await asyncio.wait({listener})
            if not listener.cancelled():
                listener.result()
    raise ApiProblem(499, "report_cancelled", "The report request was cancelled.")


async def _execute(services, owner, model, plan, row_limit, started):
    started = time.monotonic() if started is None else started
    console = services.console
    receipt = await reserve_read(console, owner, model, [plan.statement])
    stopped = threading.Event()
    work = asyncio.create_task(run_native(
        _materialize, console, owner, receipt, plan.document, row_limit, stopped))
    access = getattr(services, "report_access", None)
    try:
        while not work.done():
            if access is not None:
                await run_native(access.check)
            await asyncio.wait({work}, timeout=0.1 if access is not None else None)
    except BaseException:
        stopped.set()
        await join(asyncio.create_task(_stop_materializing(console, owner, receipt, work)))
        raise
    response = work.result()
    if access is not None:
        await run_native(check_delivery, access, owner, model, plan.statement.catalog_fingerprint)
    response["elapsedMs"] = round((time.monotonic() - started) * 1000, 3)
    return response
