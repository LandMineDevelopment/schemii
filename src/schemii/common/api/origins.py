"""Exact, port-aware HTTPS authorities shared by routing and browser mutations."""

import os
import re

from starlette.datastructures import Headers
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_AUTHORITY = re.compile(rf"({_LABEL}(?:\.{_LABEL})*)(?::([1-9][0-9]{{0,4}}))?")


def public_authorities() -> frozenset[str]:
    # The launcher always supplies the complete list. An unconfigured in-process
    # application is local only. An explicitly empty configuration is invalid.
    origins = os.getenv(
        "SCHEMII_TRUSTED_ORIGINS", "https://localhost,https://127.0.0.1"
    )
    accepted: set[str] = set()
    for origin in origins.lower().split(","):
        scheme, _, authority = origin.partition("://")
        match = _AUTHORITY.fullmatch(authority)
        if (
            scheme != "https"
            or not match
            or len(match[1]) > 253
            or int(match[2] or 443) > 65535
        ):
            raise ValueError("SCHEMII_TRUSTED_ORIGINS requires exact HTTPS origins")
        accepted.add(authority)
        if match[2] in (None, "443"):
            accepted.update((match[1], match[1] + ":443"))
    return frozenset(accepted)


def same_origin(headers: Headers) -> bool:
    """Match the admitted Host. A second allowed host is still a different origin."""
    origins = headers.getlist("origin")
    if not origins:
        referers = headers.getlist("referer")
        if len(referers) != 1:
            return False
        source = re.match(r"https://[^/?#]+", referers[0], re.IGNORECASE)
        if not source:
            return False
        origins = [source[0]]
    if len(origins) != 1:
        return False
    host = headers["host"].lower()
    candidate = origins[0].lower()
    if candidate == "https://" + host:
        return True
    name, _, port = host.partition(":")
    return port in ("", "443") and candidate in (
        f"https://{name}",
        f"https://{name}:443",
    )


class PublicOriginMiddleware:
    def __init__(self, app: ASGIApp, *, authorities: frozenset[str]) -> None:
        self.app = app
        self.authorities = authorities

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in {"http", "websocket"}:
            hosts = Headers(scope=scope).getlist("host")
            # The image probes its own socket without passing through ingress.
            if (
                hosts == ["127.0.0.1:8000"]
                and scope.get("method") == "GET"
                and scope["path"] == "/api/v1/readiness"
                and scope.get("client")
                and scope["client"][0] == "127.0.0.1"
            ):
                return await self.app(scope, receive, send)
            if len(hosts) != 1 or hosts[0].lower() not in self.authorities:
                if scope["type"] == "websocket":
                    return await send({"type": "websocket.close", "code": 1008})
                return await PlainTextResponse("Invalid host header", status_code=400)(
                    scope, receive, send
                )
            # Public origins are always HTTPS. Use this contract for generated
            # redirects even on the private proxy hop. Never trust forwarded input.
            scope["scheme"] = "https" if scope["type"] == "http" else "wss"
        await self.app(scope, receive, send)
