"""Cross-cutting response safety for the shared API."""

import logging
import base64
import hashlib
import secrets
import time

from fastapi import FastAPI, Request
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from starlette.middleware.trustedhost import TrustedHostMiddleware
from schemii.common.frontend import COMMON_IMPORT_MAP
from schemii.schemer.frontend import SCHEMER_IMPORT_MAP

from .observability import (
    REQUEST_ID_PATTERN,
    emit_event,
    log_safe_exception,
    request_log_fields,
)


LOCAL_PROTOTYPE_HOSTS = ("127.0.0.1", "localhost")
FRONTEND_DOCUMENT_PATHS = frozenset(("/", "/api-map", "/db-map", "/system-map", "/ai-prototype", "/schemoo", "/schemer", "/login", "/account", "/admin"))
IMPORT_MAP_DIGEST = base64.b64encode(hashlib.sha256(COMMON_IMPORT_MAP.encode()).digest()).decode()
SCHEMER_IMPORT_MAP_DIGEST = base64.b64encode(hashlib.sha256(SCHEMER_IMPORT_MAP.encode()).digest()).decode()


FRONTEND_CONTENT_SECURITY_POLICY = "; ".join(
    (
        "default-src 'self'",
        "base-uri 'self'",
        "connect-src 'self'",
        "font-src 'self'",
        "form-action 'self'",
        "frame-ancestors 'none'",
        "img-src 'self' data:",
        "object-src 'none'",
        f"script-src 'self' 'sha256-{IMPORT_MAP_DIGEST}' 'sha256-{SCHEMER_IMPORT_MAP_DIGEST}'",
        "style-src 'self' 'unsafe-inline'",
    )
)
LOGGER = logging.getLogger("schemii.http")


def install_api_middleware(application: FastAPI) -> None:
    application.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=LOCAL_PROTOTYPE_HOSTS,
        www_redirect=False,
    )

    application.add_middleware(RequestContextMiddleware)


class RequestContextMiddleware:
    """Decorate headers only. The response producer owns the final body frame."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        request = Request(scope)
        incoming_request_id = request.headers.get("X-Request-ID", "")
        request_id = (
            incoming_request_id
            if REQUEST_ID_PATTERN.fullmatch(incoming_request_id)
            else secrets.token_hex(16)
        )
        request.state.request_id = request_id
        started = time.perf_counter()
        status_code = 500

        async def send_response(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
                self._set_headers(request, status_code, MutableHeaders(scope=message))
            await send(message)

        try:
            await self.app(scope, receive, send_response)
        except Exception as error:
            log_safe_exception(
                LOGGER,
                request,
                error,
                status_code=status_code,
                error_code="unhandled_request_error",
            )
            raise
        finally:
            emit_event(
                LOGGER,
                logging.DEBUG if request.url.path == "/api/v1/readiness" else logging.INFO,
                "request_complete",
                **request_log_fields(request),
                status_code=status_code,
                duration_ms=round((time.perf_counter() - started) * 1000, 3),
            )

    @staticmethod
    def _set_headers(request: Request, status_code: int, headers: MutableHeaders) -> None:
        path = request.url.path
        is_asset = path.startswith(("/assets/", "/schemoo-assets/", "/schemer-assets/"))
        if is_asset and status_code in (200, 206, 304):
            headers["Cache-Control"] = "public, max-age=0, must-revalidate"
        elif path in FRONTEND_DOCUMENT_PATHS:
            headers["Cache-Control"] = "no-store" if getattr(getattr(request.app.state, "auth", None), "enabled", False) else "no-cache"
        else:
            headers["Cache-Control"] = "no-store"
        headers["Permissions-Policy"] = (
            "camera=(), geolocation=(), microphone=(), payment=(), usb=()"
        )
        # Keep cross-origin referrers private while preserving a verifiable Origin
        # on same-origin POST forms (including streamed CSV downloads).
        headers["Referrer-Policy"] = "same-origin"
        headers["X-Content-Type-Options"] = "nosniff"
        headers["X-Frame-Options"] = "DENY"
        if path in FRONTEND_DOCUMENT_PATHS or is_asset:
            headers["Content-Security-Policy"] = FRONTEND_CONTENT_SECURITY_POLICY
        headers["X-Request-ID"] = request.state.request_id
