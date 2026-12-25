"""Authenticate APIs and enforce product capabilities at the HTTP boundary."""
from collections.abc import Awaitable, Callable
import re
import os
from urllib.parse import urlsplit

from starlette.datastructures import MutableHeaders
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from starlette.responses import JSONResponse

from schemii.common.api.errors import metadata_storage_error_response
from schemii.common.errors import MetadataStorageUnavailableError
from schemii.common.metadata.models import Principal
from .service import COOKIE, PRODUCT_CAPABILITIES, SCHEMER_AUTHOR, PROVISION_CAPABILITY
from .sessions import SessionIdentity

# The tailnet preview routes only to the canonical desktop port.
CANONICAL_PORT = "8001"
CANONICAL_PREVIEW_ORIGIN = "https://omarchy.taile4f57f.ts.net"


def default_trusted_origins():
    port = os.getenv("SCHEMII_TEST_APP_PORT", CANONICAL_PORT)
    if not re.fullmatch(r"[0-9]{1,5}", port) or not 1024 <= int(port) <= 65535:
        return ""
    port = str(int(port))
    local_origin = f"https://localhost:{port}"
    return (
        f"{local_origin},{CANONICAL_PREVIEW_ORIGIN}"
        if port == CANONICAL_PORT
        else local_origin
    )


PUBLIC = {'/api/v1/auth/status','/api/v1/auth/setup','/api/v1/auth/login','/api/v1/readiness'}
REPORT_READ = re.compile(r'^/api/v1/schemer/dashboards(?:/[^/]+(?:/context)?)?$')
REPORT_RUN = re.compile(r'^/api/v1/schemer/dashboards/[^/]+/(?:parameter-values|executions(?:/stream)?|tiles/[^/]+/(?:plan|parameter-values|executions(?:/stream)?|export))$')
SCHEMER_AI = re.compile(r'^/api/v1/schemer/ai(?:/settings|/chats(?:/[^/]+(?:/(?:messages|preferences|approval|cancel))?)?)?$')
SELF_AI = re.compile(r'^/api/v1/ai/(?:status|credentials/[^/]+|prototype/(?:credentials|catalog|login|logins/[^/]+))$')
RESULT_READ = re.compile(r'^/api/v1/common/query-executions/[^/]+(?:/activity|/results/[^/]+(?:/rows|/export\.csv)?)?$')
ACCOUNT_ENDPOINTS = {'/api/v1/session','/api/v1/auth/me','/api/v1/auth/logout','/api/v1/auth/change-password'}
DEVELOPER_ENDPOINTS = {'/api-map','/db-map','/system-map','/openapi.json','/docs','/redoc'}


def permits_api(path, method, capabilities):
    rights = set(capabilities)
    author_products = bool(rights.intersection({'schemii:access','schemoo:access'})) or (
        'schemer:access' in rights and SCHEMER_AUTHOR in rights)
    if path in ACCOUNT_ENDPOINTS: return True
    if path.startswith(('/api/v1/admin/','/_developer/','/api/v1/developer')) or path in DEVELOPER_ENDPOINTS:
        return PROVISION_CAPABILITY in rights
    if path.startswith('/api/v1/schemii/'):
        return 'schemii:access' in rights
    if path.startswith('/api/v1/schemoo/'):
        return 'schemoo:access' in rights
    if path.startswith('/api/v1/schemer/'):
        if SCHEMER_AUTHOR in rights and 'schemer:access' in rights: return True
        if 'schemer:access' not in rights: return False
        if SCHEMER_AI.fullmatch(path): return True
        return ((method in {'GET','HEAD'} and bool(REPORT_READ.fullmatch(path)))
                or (method == 'POST' and bool(REPORT_RUN.fullmatch(path))))
    if path == '/api/v1/connections' or path.startswith('/api/v1/connections/'):
        return author_products
    if path.startswith('/api/v1/common/query-executions/'):
        return author_products or (method == 'DELETE' and 'schemer:access' in rights
                                   and bool(RESULT_READ.fullmatch(path)))
    if path == '/api/v1/ai' or path.startswith('/api/v1/ai/'):
        return author_products or ('schemer:access' in rights and bool(SELF_AI.fullmatch(path)))
    if path == '/api/v1/activity':
        return bool(rights.intersection(PRODUCT_CAPABILITIES))
    return False


def _session_identity(service, token):
    authorize = getattr(service, "authorize_session", None)
    if authorize is not None:
        return authorize(token)
    # Alternate identity adapters expose the two individual checks.
    user = service.resolve(token)
    return SessionIdentity(user, service.capabilities(user["id"])) if user else None


_Decision = tuple[SessionIdentity | None, bool]


class AuthenticationMiddleware:
    """Authorize before dispatch and pass through body frames without re-streaming."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        run_native: Callable[..., Awaitable[_Decision]],
        on_denied: Callable[[SessionIdentity], None] | None = None,
    ) -> None:
        self.app = app
        self.run_native = run_native
        self.on_denied = on_denied

    def _decision(self, service, token, path, method) -> _Decision:
        identity = _session_identity(service, token)
        if not identity:
            return None, False
        allowed = permits_api(path, method, identity.capabilities)
        if not allowed and self.on_denied is not None:
            # Keep denial and invalidation in one worker. A disconnect must
            # not drop a verified decision between two awaits.
            self.on_denied(identity)
        return identity, allowed

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["app"].state.auth.enabled:
            return await self.app(scope, receive, send)
        request = Request(scope)
        path = request.url.path
        if not (path.startswith(("/api/", "/_developer/")) or path in DEVELOPER_ENDPOINTS):
            return await self.app(scope, receive, send)
        denied = await self._authorize(request)
        if denied is not None:
            return await denied(scope, receive, send)

        async def no_store(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["Cache-Control"] = "no-store"
            await send(message)

        await self.app(scope, receive, no_store)

    async def _authorize(self, request: Request) -> JSONResponse | None:
        service = request.app.state.auth
        path = request.url.path
        if request.method not in {'GET','HEAD','OPTIONS'}:
            origin=request.headers.get('origin')
            referer=request.headers.get('referer')
            if not origin and referer:
                parsed=urlsplit(referer)
                origin=f'{parsed.scheme}://{parsed.netloc}'
            # Same-origin only. The TLS proxy preserves the browser Host header.
            expected='https://'+request.headers.get('host','')
            trusted = set(os.getenv("SCHEMII_TRUSTED_ORIGINS", default_trusted_origins()).split(","))
            if origin != expected and origin not in trusted:
                return JSONResponse({'detail':'Same-origin request required'},status_code=403)
        if path in PUBLIC:
            return None
        try:
            identity, allowed = await self.run_native(
                self._decision, service, request.cookies.get(COOKIE), path, request.method
            )
        except MetadataStorageUnavailableError as error:
            return metadata_storage_error_response(request, error)
        if not identity: return JSONResponse({'detail':'Sign in required'},status_code=401)
        request.state.principal = Principal(user_id=identity.user["id"], authentication_source="session")
        request.state.session_identity = identity
        if not allowed:
            return JSONResponse({'detail':'Your role does not permit this action'},status_code=403)
        return None
