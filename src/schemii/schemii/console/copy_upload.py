"""A COPY upload owns both the native statement and a cancellable body iterator."""

import asyncio

import anyio

from schemii.common.api.errors import ApiProblem
from schemii.common.backends import TargetOperation
from schemii.common.backends.errors import (
    CommitUncertainError,
    ConsoleCancelledError,
    GatewayError,
)
from schemii.common.errors import MetadataStorageUnavailableError
from schemii.common.query_executions.commands import interruptible, upload_outcome
from schemii.common.query_executions.errors import ConsoleServiceError


class Upload:
    def __init__(self, request):
        self.stream = request.stream()
        self.loop = asyncio.get_running_loop()
        self.stopped = asyncio.Event()

    def interrupt(self):
        self.loop.call_soon_threadsafe(self.stopped.set)

    async def read(self):
        # Wake immediately when the peer withholds the next chunk, then join
        # the outstanding receive before closing the stream or native lease.
        read = asyncio.create_task(anext(self.stream))
        wake = asyncio.create_task(self.stopped.wait())
        try:
            await asyncio.wait((read, wake), return_when=asyncio.FIRST_COMPLETED)
            if self.stopped.is_set():
                raise ConsoleCancelledError()
            return read.result()
        finally:
            read.cancel()
            wake.cancel()
            await asyncio.gather(read, wake, return_exceptions=True)


async def transfer(
    manager, session, ticket, request, check_session, policy, access_errors
):
    body = Upload(request)

    def authorize():
        manager.check_dispatch(session, check_session, ticket=ticket)

    def start():
        manager._check_access(session, TargetOperation.BULK_IMPORT)
        manager.authorize_ticket(ticket)
        with session["signalLock"]:
            if ticket["status"] != "ready":
                raise ApiProblem(
                    409, "console_copy_used", "COPY transfer has already started"
                )
            manager.claim(session, ticket.get("expectedRevision"))
            ticket["status"] = "running"

    def chunks():
        try:
            while True:
                try:
                    chunk = anyio.from_thread.run(body.read)
                except StopAsyncIteration:
                    return
                authorize()
                yield chunk
        finally:
            anyio.from_thread.run(body.stream.aclose)

    def upload():
        dispatched = False
        start()
        revision = session["revision"]

        def stop():
            body.interrupt()
            manager.cancel(session, revision=revision)

        try:
            with interruptible(stop), manager.scoped(session, authorize) as scoped:
                manager.prepare_policy(session, policy, scoped)
                authorize()
                dispatched = True
                accepted = session["raw"].copy_upload(
                    ticket["sql"], chunks(), session=scoped
                )
        except CommitUncertainError as error:
            # The safe outcome remains available even if the data grant just ended.
            message = "COPY upload outcome is unknown. Check the target table before uploading again to avoid duplicate rows."
            upload_outcome(accepted=False)
            ticket.update(status="uncertain", errorMessage=message)
            raise ApiProblem(
                502, "console_copy_uncertain", message, details={"status": "uncertain"}
            ) from error
        except BaseException as error:
            # A database diagnostic may contain input values or protected schema
            # details. Keep the ticket generic until every delivery check passes.
            ticket.update(status="failed", errorMessage="COPY upload interrupted")
            if isinstance(error, ApiProblem) or not isinstance(error, Exception):
                raise
            try:
                with access_errors():
                    authorize()
            except ConsoleCancelledError as stopped:
                raise ApiProblem(
                    409, "console_session_cancelled", "COPY upload stopped."
                ) from stopped
            if isinstance(error, GatewayError):
                ticket["errorMessage"] = str(error)[:2048]
            raise ApiProblem(
                422, "console_copy_failed", ticket["errorMessage"]
            ) from error
        else:
            # Preserve the accepted write, but withhold its details after a late denial.
            upload_outcome(accepted=True)
            ticket["status"] = "succeeded"
            result = manager.ticket_view(ticket)
            try:
                authorize()
            except (
                ApiProblem,
                ConsoleServiceError,
                MetadataStorageUnavailableError,
                ConsoleCancelledError,
            ):
                return result
            return result | accepted
        finally:
            try:
                if dispatched:
                    manager.track_pending(
                        session,
                        ticket["sql"],
                        ticket["status"],
                        private=ticket.get("approvedSources") is not None,
                    )
            finally:
                manager.release(session)

    return await anyio.to_thread.run_sync(upload)
