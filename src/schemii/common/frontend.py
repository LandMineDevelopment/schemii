"""Install frontend primitives shared by every product."""

from functools import lru_cache
import gzip
import os
from pathlib import Path
import re

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.staticfiles import NotModifiedResponse
from starlette.types import Scope


# This exact document is repeated in the static HTML entrypoints. Tests verify
# equality so the strict CSP can authorize only this import map by its digest.
COMMON_IMPORT_MAP = '{"imports":{"#common/":"/assets/common/"}}'


def accepts_gzip(value: str) -> bool:
    for item in value.split(","):
        match = re.fullmatch(r"gzip(?:\s*;\s*q=([01](?:\.[0-9]{0,3})?))?", item.strip(), re.I)
        if match:
            return 0 < float(match[1] or "1") <= 1
    return False


def matches_etag(request: Headers, etag: str) -> bool:
    """GET and HEAD use weak comparison, including across repeated header fields."""
    target = etag.removeprefix("W/")
    return any(
        tag.strip() == "*" or tag.strip().removeprefix("W/") == target
        for field in request.getlist("if-none-match")
        for tag in field.split(",")
    )


def _compress(path: str, revision: str) -> bytes:
    return gzip.compress(Path(path).read_bytes(), compresslevel=5, mtime=0)


class PackagedAssets(StaticFiles):
    """Keep Starlette's path checks and range support for every public mount."""

    def __init__(self, directory: Path) -> None:
        super().__init__(directory=directory)
        # Only packaged text assets, bounded per mount. Never cache HTTP responses.
        self._compressed = lru_cache(maxsize=64)(_compress)

    def file_response(
        self,
        full_path: str | os.PathLike[str],
        stat_result: os.stat_result,
        scope: Scope,
        status_code: int = 200,
    ) -> Response:
        if stat_result.st_size < 512 or not str(full_path).endswith((".js", ".css", ".svg", ".html")):
            return super().file_response(full_path, stat_result, scope, status_code)

        request = Headers(scope=scope)
        encoded = "range" not in request and accepts_gzip(request.get("accept-encoding", ""))
        # Different bytes need different validators. A same-size replacement
        # preserving mtime must also invalidate the compressed representation.
        revision = (
            f"{stat_result.st_ino:x}-{stat_result.st_mtime_ns:x}-"
            f"{stat_result.st_ctime_ns:x}-{stat_result.st_size:x}"
        )
        variant = "-gzip" if encoded else ""
        headers = {"vary": "Accept-Encoding", "etag": f'"{revision}{variant}"'}
        # A warm module graph needs only its fresh stat and variant, not a
        # FileResponse (media type, dates, range setup) per matching validator.
        if matches_etag(request, headers["etag"]):
            return NotModifiedResponse(Headers(headers))
        response = FileResponse(
            full_path, status_code=status_code, stat_result=stat_result, headers=headers,
        )
        if "if-none-match" not in request and self.is_not_modified(response.headers, request):
            return NotModifiedResponse(response.headers)
        if encoded:
            response.headers["content-encoding"] = "gzip"
        return response

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        if not isinstance(response, FileResponse) or "content-encoding" not in response.headers:
            return response
        body = await run_in_threadpool(self._compressed, str(response.path), response.headers["etag"])
        headers = response.headers
        headers["content-length"] = str(len(body))
        del headers["accept-ranges"]
        return Response(
            b"" if scope["method"] == "HEAD" else body,
            status_code=response.status_code,
            headers=headers,
        )


def install_common_frontend(application: FastAPI) -> None:
    """Mount before product assets so the more specific shared prefix wins."""
    assets = Path(__file__).resolve().parent / "web" / "assets"
    if not assets.is_dir():
        raise RuntimeError("Packaged common frontend assets are unavailable")
    packaged = PackagedAssets(assets)
    application.mount("/assets/common", packaged, name="common-assets")

    async def account_page(request: Request) -> Response:
        response = await packaged.get_response("accounts.html", request.scope)
        response.headers["Cache-Control"] = "no-store"
        return response

    for route in ("/login", "/account", "/admin"):
        application.add_api_route(route, account_page, methods=["GET", "HEAD"], include_in_schema=False)
