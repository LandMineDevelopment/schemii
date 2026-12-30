"""Bounded, request-owned report streams over the admitted read runtime."""
import asyncio
import anyio
import csv
from contextlib import aclosing
from datetime import datetime, timezone
from functools import partial
import io
import json
import os

from fastapi.responses import StreamingResponse
from starlette.requests import ClientDisconnect
from schemii.common.tasks import join
from schemii.common.admin_config import ConsoleResultPolicy
from schemii.common.api.errors import ApiProblem
from schemii.common.connections.operations import TargetOperation
from schemii.schemer import delivery
from schemii.schemer.delivery import encode
from schemii.schemer.access import OwnerReportAccess, ReportAccess, ReportConsole
from schemii.schemer.admission import defer_rejection, release_source, run_cleanup, run_native, send_busy
from schemii.schemer.pivot_delivery import PivotResult
from schemii.schemer.service import check_delivery, reserve_read
from schemii.schemoo.service import document


def _limit(name, default):
    value = int(os.environ.get(name, default))
    if value < 1:
        raise ValueError(f"{name} must be positive")
    return value


LIMITS = {"rows": _limit("SCHEMER_PREVIEW_ROWS", 10000),
          "bytes": _limit("SCHEMER_PREVIEW_BYTES", 8 * 1024 * 1024),
          "totalRows": _limit("SCHEMER_DASHBOARD_PREVIEW_ROWS", 50000),
          "totalBytes": _limit("SCHEMER_DASHBOARD_PREVIEW_BYTES", 32 * 1024 * 1024)}
STREAM_SECONDS = _limit("SCHEMER_STREAM_SECONDS", 120)
EXPORT_SECONDS = _limit("SCHEMER_EXPORT_SECONDS", 900)


def viewer_plan(plan, *, can_drill=False):
    """Return result metadata only. Compiler warnings can quote the author's schema."""
    result = {key: plan[key] for key in (
        "outputLabels", "rowLimit", "grain", "scalar", "drillAvailable", "drill",
        "timeAnalysis", "timeDimensionIndex", "computedOutputs", "filterCoverage"
    ) if key in plan}
    measure = plan.get("measure", {})
    if plan.get("scalar") is True and measure.get("outputIndex") == 0:
        # Schemer marks only proven KPIs as scalar. Keep the saved pin,
        # inputs and calculation graph out of the viewer response.
        result["kpiPresentation"] = {key: measure[key] for key in ("units", "displayFormat")}
    if measure:
        if measure["outputIndex"] and not plan.get("timeAnalysis"):
            # The compiler's grouping description contains internal model aliases.
            result["grain"] = "Grouped by the displayed dimensions"
        if not can_drill:
            result["drillAvailable"] = False
        elif measure.get("calculation") and "drillComponents" in plan:
            result["drillComponents"] = [
                {key: item[key] for key in ("componentIndex", "label", "role", "grain")}
                for item in plan["drillComponents"]
            ]
    if "pivot" in plan:
        result["pivot"] = plan["pivot"]
        if not can_drill:
            result["drillAvailable"] = False
    if "pivotScope" in plan:
        result["pivotScope"] = plan["pivotScope"]
    # Retain the affected measures for the repetition inspector, without join paths.
    result["repetitionDiagnostics"] = [
        {"code": "measure_repetition", "outputIndex": item["outputIndex"],
         "measure": {key: item["measure"][key] for key in ("label", "aggregate")},
         "relationships": []}
        for item in plan.get("repetitionDiagnostics", []) if item["code"] == "measure_repetition"
    ]
    result["warnings"] = []
    if result["repetitionDiagnostics"]:
        result["warnings"].append("Repeated records may affect aggregation.")
    if plan.get("drill") and any("repeat" in w or "DISTINCT" in w for w in plan.get("warnings", [])):
        result["warnings"].append("Related or repeated rows may differ from the measure count.")
    return result


async def reserve(services, owner, model, tiles, *, operation):
    return await reserve_read(services.console, owner, model,
                              [tile["plan"].statement for tile in tiles],
                              protect_result=True, operation=operation)


async def _close_result(console, owner, receipt, result, close_attempts):
    # A close may commit and then fail. Join it and surface that failure,
    # never replay the close against an uncertain result.
    close_attempts.add(result.id)
    await run_native(console.close_result, owner, None, receipt.id, result.id)


async def _cleanup(console, owner, receipt, execution, pending, close_attempts, closing):
    # Interrupt any database call before joining its worker. Never close a cursor
    # concurrently with a worker that is still fetching from it.
    cancel_error = None
    try:
        await run_cleanup(console.cancel, owner, None, receipt.id)
    except Exception as error:
        cancel_error = error
    if pending is not None:
        try:
            await asyncio.shield(pending)
        except Exception as error:
            # A failed run/fetch already has a stream error or was interrupted.
            # Preserve a failed close even when cancellation raced its await.
            if closing:
                cancel_error = error
    if execution is None:
        try:
            execution = await run_native(console.get_owned, owner, receipt.id)
        except Exception:
            # The joined worker may have published local cursors before the
            # first receipt read failed. No result IDs or metadata are needed.
            await run_native(console.retire_read_target, owner, receipt.id)
            raise
    first_error = cancel_error
    for result in execution.results:
        if result.id in close_attempts:
            continue
        try:
            await _close_result(console, owner, receipt, result, close_attempts)
        except Exception as error:
            first_error = first_error or error
    if first_error:
        raise first_error


def _failure(error, tile_id):
    # Never expose database diagnostics or source values.
    return {"type": "error", "tileId": tile_id,
            "code": error.code if isinstance(error, ApiProblem) else "report_stream_failed",
            "message": error.message if isinstance(error, ApiProblem) else
                "The report stream stopped."}


async def events(services, owner, model, tiles, errors=(), *, export=False):
    """Every yielded batch is bounded; no source lease survives the stream."""
    snapshot_at = datetime.now(timezone.utc).isoformat()
    # The reservation below still needs the original compiled statements.
    access = getattr(services, "report_access", None)
    visible_tiles = []
    for tile in tiles:
        document_plan = tile["plan"].document
        if isinstance(access, ReportAccess):
            document_plan = viewer_plan(document_plan, can_drill=access.grant["can_drill"])
        visible_tiles.append({"tileId": tile["tileId"], "plan": document_plan})
    released = False
    console, receipt, execution, pending = services.console, None, None, None
    close_attempts: set[str] = set()
    closing = False
    tile_id = None
    total_bytes = 0
    total_rows = 0
    failure = None
    try:
        operation = TargetOperation.REPORT_EXPORT if export else TargetOperation.REPORT_READ
        if export and (len(tiles) != 1 or errors):
            raise ApiProblem(422, "invalid_export_request", "Choose a single result to export.")
        if (not isinstance(access, (OwnerReportAccess, ReportAccess))
                or access.operation is not operation or owner != access.actor):
            raise ApiProblem(403, "report_action_forbidden", "Your role does not allow this report action.")
        # A direct stream must also match its current grant before the
        # first frame, even when the sender has not supplied a check.
        await run_native(check_delivery, access, owner, model)
        yield {"type": "start", "snapshotAt": snapshot_at, "tiles": visible_tiles,
               "tileErrors": list(errors), "limits": LIMITS}
        if not tiles:
            await release_source()
            released = True
            yield {"type": "end"}
            return
        receipt = await reserve(services, owner, model, tiles, operation=operation)
        yield {"type": "execution", "executionId": receipt.id}
        pending = asyncio.create_task(run_native(console.run, owner, receipt.id))
        while not pending.done():
            await asyncio.wait({pending}, timeout=0.5)
            await run_native(access.check)
        await asyncio.shield(pending)
        pending = None
        execution = await run_native(console.get_owned, owner, receipt.id)
        if execution.status != "succeeded":
            raise ApiProblem(422, execution.error_code or "report_query_failed",
                             "The report query did not complete.")
        if len(execution.results) != len(tiles):
            raise ApiProblem(502, "report_result_missing", "The report did not return all result sets.")
        for index, (tile, result) in enumerate(zip(tiles, execution.results)):
            tile_id, cursor, count, byte_count, reason = tile["tileId"], None, 0, 0, None
            plan = tile["plan"].document
            pivot = PivotResult(plan["pivot"], export=export) if "pivot" in plan else None
            refusal = None
            while True:
                pending = asyncio.create_task(run_native(console.page, owner, None,
                    receipt.id, result.id, cursor))
                while not pending.done():
                    done, _ = await asyncio.wait({pending}, timeout=0.5)
                    # ReportConsole.page checks this authority on the worker
                    # immediately after fetching. Poll only while it is busy.
                    # The sender still checks every buffered frame/CSV chunk.
                    if done and isinstance(console, ReportConsole) and console.access is access:
                        break
                    await run_native(access.check)
                page = await asyncio.shield(pending)
                pending = None
                if pivot is not None:
                    try:
                        pivot.validate(page, result.row_count)
                    except ApiProblem as error:
                        if export:
                            raise
                        # Reject this result without discarding later dashboard
                        # tiles. The normal close still owns its retained cursor.
                        refusal = _failure(error, tile_id)
                        del page
                        break
                if export and page.truncated:
                    raise ApiProblem(422, "report_result_truncated", "The database stopped this result at a resource limit.")
                columns = [document(column) for column in page.columns]
                labels = plan.get("outputLabels", [])
                columns = [{**column, "name": labels[i] if i < len(labels) else column["name"]}
                           for i, column in enumerate(columns)]
                accepted = []
                for row in page.rows:
                    size = 0 if export else len(encode(row))
                    if not export:
                        if count >= LIMITS["rows"]:
                            reason = "row_limit"
                        elif total_rows >= LIMITS["totalRows"]:
                            reason = "dashboard_row_limit"
                        elif byte_count + size > LIMITS["bytes"]:
                            reason = "byte_limit"
                        elif total_bytes + size > LIMITS["totalBytes"]:
                            reason = "dashboard_byte_limit"
                    if reason:
                        break
                    accepted.append(row)
                    count += 1
                    total_rows += 1
                    byte_count += size
                    total_bytes += size
                if accepted or count == 0:
                    yield {"type": "rows", "tileId": tile_id, "columns": columns, "rows": accepted}
                cursor = page.next_cursor
                if page.truncated and cursor is None and not reason:
                    reason = "database_limit"
                del page, accepted
                if reason or cursor is None:
                    break
            if export and result.row_count is not None and result.row_count != count:
                raise ApiProblem(502, "report_result_missing", "The database did not return all rows.")
            # Keep the close and its ownership update together. If cancellation
            # arrives while the worker is closing, cleanup joins this task before
            # inspecting which results still belong to the stream.
            closing = True
            pending = asyncio.create_task(
                _close_result(console, owner, receipt, result, close_attempts)
            )
            await asyncio.shield(pending)
            pending = None
            closing = False
            if index == len(tiles) - 1:
                receipt = None  # All source results are closed before final completion.
                await release_source()
                released = True
            if refusal is not None:
                yield refusal
                continue
            yield {"type": "complete", "tileId": tile_id, "rowCount": count,
                   "limitReached": reason is not None, "reason": reason, "snapshotAt": snapshot_at}
    except asyncio.CancelledError:
        raise
    except Exception as error:
        failure = _failure(error, tile_id)
        if export and tiles and "pivot" in tiles[0]["plan"].document and isinstance(error, ApiProblem):
            failure["status"] = error.status_code
    finally:
        try:
            if receipt is not None:
                await join(asyncio.create_task(
                    _cleanup(console, owner, receipt, execution, pending, close_attempts, closing)
                ))
        finally:
            if not released:
                await release_source()
    if failure is not None:
        yield failure
    yield {"type": "end"}


class ReportStreamingResponse(StreamingResponse):
    """Keep delivery charged until the last send or a fully joined discard."""

    def __init__(self, *args, lifetime_seconds, budget, size, preview, download_check=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.lifetime_seconds = lifetime_seconds
        self.budget, self.size, self.preview = budget, size, preview
        self.download_check = download_check

    async def __call__(self, scope, receive, send):
        # ASGI 2.4 may report a disconnect on receive before a blocked send
        # can fail. Listen throughout, including while waiting for first data.
        async def listen():
            await self.listen_for_disconnect(receive)
            connected.cancel()

        async def send_to_client(message):
            try:
                await send(message)
            except OSError as error:
                raise ClientDisconnect() from error

        with anyio.CancelScope() as connected:
            listener = asyncio.create_task(listen())
            try:
                await self.stream_response(send_to_client)
            except delivery.DeliveryFull:
                # No producer started. Drop all references to the prepared
                # model and plan even if the caller retains this response.
                self.preview = None
                await self.body_iterator.aclose()
                if not await defer_rejection(self.lifetime_seconds):
                    await send_busy(scope, receive, send_to_client, self.lifetime_seconds)
            finally:
                listener.cancel()
                with anyio.CancelScope(shield=True):
                    await asyncio.wait({listener})
                if not listener.cancelled():
                    listener.result()

    async def _close(self):
        try:
            await self.body_iterator.aclose()
        finally:
            if self.preview is not None:
                await self.preview.close()

    async def stream_response(self, send):
        with self.budget.reserve(self.size):
            try:
                with anyio.fail_after(self.lifetime_seconds):
                    if self.preview is not None:
                        # Even the response headers may block.
                        self.preview.start()
                    if self.download_check is not None:
                        send = _defer_download(send, self.download_check)
                    await super().stream_response(send)
            finally:
                with anyio.CancelScope(shield=True):
                    await join(asyncio.create_task(self._close()))


def _defer_download(send, check):
    """Commit a pivot attachment only after the first page passes validation."""
    start = None

    async def write(message):
        nonlocal start
        if message["type"] == "http.response.start":
            start = message
            return
        if start is not None:
            await send(start)
            start = None
            # The grant may have changed during the header write.
            await run_native(check)
        await send(message)

    return write


async def _deliver(preview, check):
    async with aclosing(aiter(preview)) as frames:
        async for frame in frames:
            try:
                await run_native(check)
            except Exception as error:
                # Do not send even the buffered plan, execution ID or tile
                # name. Stop and join the source before reporting denial.
                await join(asyncio.create_task(preview.close()))
                yield encode(_failure(error, None))
                yield encode({"type": "end"})
                return
            yield frame


async def _csv(source, check, page_bytes, finish):
    header = complete = ended = False
    count = 0
    async with aclosing(source):
        async for event in source:
            if event["type"] == "error":
                # A partial CSV must never look like a successful download.
                if not header and "status" in event:
                    raise ApiProblem(event["status"], event["code"], event["message"])
                raise RuntimeError(event["message"])
            if ended or (complete and event["type"] != "end"):
                raise RuntimeError("Unexpected data after export completion.")
            if event["type"] == "end":
                if not complete:
                    raise RuntimeError("The report export did not complete.")
                ended = True
                continue
            if event["type"] == "complete":
                if not header or event["limitReached"] or event["rowCount"] != count:
                    raise RuntimeError("The report export did not return all rows.")
                complete = True
                continue
            if event["type"] != "rows":
                continue
            buffer = io.StringIO(newline="")
            writer = csv.writer(buffer)
            if not header:
                writer.writerow([column["name"] for column in event["columns"]])
                header = True
            for row in event["rows"]:
                writer.writerow([_csv_value(value) for value in row])
            count += len(event["rows"])
            chunk = buffer.getvalue().encode("utf-8")
            buffer.close()
            if len(chunk) > 2 * page_bytes + delivery.METADATA_BYTES:
                raise RuntimeError("Report export exceeded the batch limit.")
            await run_native(check)
            yield chunk
            del chunk
    if not ended:
        raise RuntimeError("The report export ended unexpectedly.")
    # The final socket write can block after the source has released its lease.
    await run_native(finish)


def response(services, owner, model, tiles, errors=(), *, export=False):
    access = getattr(services, "report_access", None)
    if not isinstance(access, (OwnerReportAccess, ReportAccess)):
        raise ApiProblem(403, "report_action_forbidden", "A fresh report grant is required.")
    fingerprint = tiles[0]["plan"].statement.catalog_fingerprint if tiles else None
    check = partial(check_delivery, access, owner, model, fingerprint)
    source = events(services, owner, model, tiles, errors, export=export)
    policy = getattr(getattr(services, "admin_config", None), "console_results", None)
    page_bytes = (policy or ConsoleResultPolicy()).page_memory_bytes
    headers = {"Cache-Control": "no-store", "X-Accel-Buffering": "no"}
    if export:
        headers["Content-Disposition"] = 'attachment; filename="schemer-full-results.csv"'
        headers["X-Schemer-Snapshot"] = "fresh"
        return ReportStreamingResponse(
            _csv(source, access.check, page_bytes, check), lifetime_seconds=EXPORT_SECONDS,
            budget=delivery.EXPORTS, size=6 * page_bytes + 2 * delivery.METADATA_BYTES,
            download_check=access.check if tiles and "pivot" in tiles[0]["plan"].document else None,
            preview=None, media_type="text/csv", headers=headers)
    preview = delivery.Preview(source, len(tiles), LIMITS, page_bytes)
    return ReportStreamingResponse(
        _deliver(preview, check), lifetime_seconds=STREAM_SECONDS,
        budget=delivery.PREVIEWS, size=preview.size, preview=preview,
        media_type="application/x-ndjson", headers=headers)


def _csv_value(value):
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False)
    # Prevent spreadsheet formula execution for textual source values.
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value
