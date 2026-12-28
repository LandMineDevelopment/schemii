"""Stream one approved raw COPY operation under its session lease."""

from schemii.common.api.errors import ApiProblem
from schemii.common.backends.errors import ConsoleCancelledError
from schemii.common.query_executions.streaming import QueryExportStreamingResponse


class CopyDownload:
    """Close COPY and release its lease even if iteration never starts."""

    def __init__(
        self, manager, session, ticket, check_session, policy, *, verify_receipt=False
    ):
        self.manager, self.session, self.ticket = manager, session, ticket
        self.check_session = check_session
        self.policy = policy
        self.verify_receipt = verify_receipt
        self.released = False
        self.iterator = self.stream()

    def response(self):
        headers = {
            "Content-Disposition": 'attachment; filename="query-copy.dat"',
            "Cache-Control": "no-store",
        }
        if self.verify_receipt:
            headers["X-Schemii-Copy-Ticket"] = self.ticket["id"]
        return QueryExportStreamingResponse(
            self, media_type="application/octet-stream", headers=headers
        )

    def __iter__(self):
        return self

    def __next__(self):
        return next(self.iterator)

    def finish(self):
        with self.session["signalLock"]:
            if not self.released:
                self.released = True
                if self.ticket["status"] == "running":
                    self.ticket.update(
                        status="failed", errorMessage="COPY download interrupted"
                    )
                self.manager.release(self.session)

    def cancel(self):
        with self.session["signalLock"]:
            if not self.released:
                # The driver may still return buffered rows after the signal.
                self.session["cancelled"].set()
                self.session["raw"].cancel()

    def close(self):
        try:
            self.iterator.close()
        finally:
            self.finish()

    def stream(self):
        dispatched = False

        def authorize():
            self.manager.check_dispatch(
                self.session, self.check_session, ticket=self.ticket
            )

        try:
            self.manager.start_reserved(self.session)
            with self.manager.scoped(self.session, authorize) as scoped:
                self.manager.prepare_policy(self.session, self.policy, scoped)
                authorize()
                dispatched = True
                source = self.session["raw"].copy_download(
                    self.ticket["sql"], session=scoped
                )
                try:
                    for chunk in source:
                        # Both native reads and client backpressure can outlive approval.
                        authorize()
                        yield chunk
                        authorize()
                finally:
                    source.close()
                authorize()
            self.ticket["status"] = "succeeded"
        except BaseException as error:
            self.ticket.update(
                status="failed",
                errorMessage=str(error)[:2048] or "COPY download interrupted",
            )
            # Only a client that requires a success receipt can safely receive
            # EOF after Stop. Browser-managed downloads must still break the
            # transport so a partial file cannot appear complete.
            cancelled = isinstance(error, ConsoleCancelledError) or (
                isinstance(error, ApiProblem)
                and error.code == "console_session_cancelled"
            )
            if self.verify_receipt and cancelled and self.session["cancelled"].is_set():
                self.ticket["errorMessage"] = "COPY transfer interrupted."
                return
            raise
        finally:
            try:
                if dispatched:
                    self.manager.track_pending(
                        self.session,
                        self.ticket["sql"],
                        self.ticket["status"],
                        private=self.ticket.get("approvedSources") is not None,
                    )
            finally:
                self.finish()
