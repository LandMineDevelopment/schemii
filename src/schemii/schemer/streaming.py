"""Bounded, request-owned report streams over the admitted read runtime."""
import asyncio
import anyio
import csv
from contextlib import aclosing
from datetime import datetime, timezone
import io
import json
import os

from fastapi.responses import StreamingResponse
from starlette.requests import ClientDisconnect
from schemii.common.admin_config import ConsoleResultPolicy
from schemii.common.api.errors import ApiProblem
from schemii.common.connections.store import ConnectionNotFoundError
from schemii.schemer import delivery
from schemii.schemer.delivery import encode
from schemii.schemer.access import OwnerReportAccess, ReportAccess, ReportConsole
from schemii.schemer.admission import defer_rejection, join, release_source, run_cleanup, run_native, send_busy
from schemii.schemer.service import reserve_read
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


def viewer_plan(plan):
    """Return result metadata only. Compiler warnings can quote the author's schema."""
    result = {key: plan[key] for key in (
        "outputLabels", "rowLimit", "grain", "drill", "timeAnalysis", "timeDimensionIndex", "computedOutputs"
    ) if key in plan}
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


async def reserve(services, owner, model, tiles):
    return await reserve_read(services.console, owner, model,
                              [tile["plan"]["sql"] for tile in tiles], protect_result=True)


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
                "The report stream stopped. Refresh to try again."}


async def events(services, owner, model, tiles, errors=(), *, export=False, check=None):
    """Every yielded batch is bounded; no source lease survives the stream."""
    snapshot_at = datetime.now(timezone.utc).isoformat()
    # The reservation below still needs the original compiled statements.
    visible_tiles = tiles
    access = getattr(services, "report_access", None)
    if isinstance(access, ReportAccess):
        visible_tiles = [{"tileId": tile["tileId"], "plan": viewer_plan(tile["plan"])} for tile in tiles]
    released = False
    console, receipt, execution, pending = services.console, None, None, None
    close_attempts: set[str] = set()
    closing = False
    tile_id = None
    total_bytes = 0
    total_rows = 0
    failure = None
    try:
        if check is not None and isinstance(access, OwnerReportAccess):
            # Bind the author's current connection revision before the first
            # send can stall. Shared viewers already have a bound ReportAccess.
            await run_native(check)
        yield {"type": "start", "snapshotAt": snapshot_at, "tiles": visible_tiles,
               "tileErrors": list(errors), "limits": LIMITS}
        if not tiles:
            release_source()
            released = True
            yield {"type": "end"}
            return
        receipt = await reserve(services, owner, model, tiles)
        yield {"type": "execution", "executionId": receipt.id}
        pending = asyncio.create_task(run_native(console.run, owner, receipt.id))
        while access is not None and not pending.done():
            await asyncio.wait({pending}, timeout=0.5)
            await run_native(access.check)
        await asyncio.shield(pending)
        pending = None
        execution = await run_native(console.get_owned, owner, receipt.id)
        if execution.status != "succeeded":
            raise ApiProblem(422, execution.error_code or "report_query_failed",
                             "The report query did not complete. Refresh to try again.")
        if len(execution.results) != len(tiles):
            raise ApiProblem(502, "report_result_missing", "The report did not return all result sets.")
        for index, (tile, result) in enumerate(zip(tiles, execution.results)):
            tile_id, cursor, count, byte_count, reason = tile["tileId"], None, 0, 0, None
            while True:
                pending = asyncio.create_task(run_native(console.page, owner, None,
                    receipt.id, result.id, cursor))
                while access is not None and not pending.done():
                    done, _ = await asyncio.wait({pending}, timeout=0.5)
                    # ReportConsole.page checks this authority on the worker
                    # immediately after fetching. Poll only while it is busy.
                    # The sender still checks every buffered frame/CSV chunk.
                    if done and isinstance(console, ReportConsole) and console.access is access:
                        break
                    await run_native(access.check)
                page = await asyncio.shield(pending)
                pending = None
                columns = [document(column) for column in page.columns]
                labels = tile["plan"].get("outputLabels", [])
                columns = [{**column, "name": labels[i] if i < len(labels) else column["name"]}
                           for i, column in enumerate(columns)]
                accepted = []
                for row in page.rows:
                    size = len(encode(row))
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
                if page.truncated:
                    raise ApiProblem(422, "report_result_truncated", "The database stopped this result at a resource limit.")
                cursor = page.next_cursor
                del page, accepted
                if reason or cursor is None:
                    break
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
                release_source()
                released = True
            yield {"type": "complete", "tileId": tile_id, "rowCount": count,
                   "limitReached": reason is not None, "reason": reason, "snapshotAt": snapshot_at}
    except asyncio.CancelledError:
        raise
    except Exception as error:
        failure = _failure(error, tile_id)
    finally:
        try:
            if receipt is not None:
                await join(asyncio.create_task(
                    _cleanup(console, owner, receipt, execution, pending, close_attempts, closing)
                ))
        finally:
            if not released:
                release_source()
    if failure is not None:
        yield failure
    yield {"type": "end"}


class ReportStreamingResponse(StreamingResponse):
    """Keep delivery charged until the last send or a fully joined discard."""

    def __init__(self, *args, lifetime_seconds, budget, size, preview, **kwargs):
        super().__init__(*args, **kwargs)
        self.lifetime_seconds = lifetime_seconds
        self.budget, self.size, self.preview = budget, size, preview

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
                if not defer_rejection(self.lifetime_seconds):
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
                    await super().stream_response(send)
            finally:
                with anyio.CancelScope(shield=True):
                    await join(asyncio.create_task(self._close()))


def _delivery_check(access, owner, model):
    if not isinstance(access, OwnerReportAccess) or model is None:
        return access.check if access is not None else None

    # Author rights alone do not confer access to a role-managed connection.
    revision = None

    def check():
        nonlocal revision
        try:
            source_owner, database, current = access.source_identity(owner, model.connection_id)
        except ConnectionNotFoundError as error:
            raise ApiProblem(403, "report_access_revoked", "Your report access has been removed.") from error
        if (source_owner != (model.connection_owner_id or owner) or database != model.database
                or (revision is not None and current != revision)):
            raise ApiProblem(409, "report_connection_changed", "The report connection changed. Reload the report.")
        revision = current
    return check


async def _deliver(preview, check):
    async with aclosing(aiter(preview)) as frames:
        async for frame in frames:
            if check is not None:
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


async def _csv(source, check, page_bytes):
    header = False
    async with aclosing(source):
        async for event in source:
            if event["type"] == "error":
                # A partial CSV must never look like a successful download.
                raise RuntimeError(event["message"])
            if event["type"] != "rows":
                continue
            buffer = io.StringIO(newline="")
            writer = csv.writer(buffer)
            if not header:
                writer.writerow([column["name"] for column in event["columns"]])
                header = True
            for row in event["rows"]:
                writer.writerow([_csv_value(value) for value in row])
            chunk = buffer.getvalue().encode("utf-8")
            buffer.close()
            if len(chunk) > 2 * page_bytes + delivery.METADATA_BYTES:
                raise RuntimeError("Report export exceeded the batch limit.")
            if check is not None:
                await run_native(check)
            yield chunk
            del chunk


def response(services, owner, model, tiles, errors=(), *, export=False):
    check = _delivery_check(getattr(services, "report_access", None), owner, model)
    source = events(services, owner, model, tiles, errors, export=export, check=check)
    policy = getattr(getattr(services, "admin_config", None), "console_results", None)
    page_bytes = (policy or ConsoleResultPolicy()).page_memory_bytes
    headers = {"Cache-Control": "no-store", "X-Accel-Buffering": "no"}
    if export:
        headers["Content-Disposition"] = 'attachment; filename="schemer-full-results.csv"'
        headers["X-Schemer-Snapshot"] = "fresh"
        return ReportStreamingResponse(
            _csv(source, check, page_bytes), lifetime_seconds=EXPORT_SECONDS,
            budget=delivery.EXPORTS, size=6 * page_bytes + 2 * delivery.METADATA_BYTES,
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
