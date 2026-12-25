"""One immutable, versioned developer-inspection snapshot per application run."""

from __future__ import annotations

from collections.abc import Generator
import gzip
import hashlib
from io import BytesIO
import json
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import TypeAdapter

from schemii.common import system_inspection
from schemii.common.api import inspection as route_inspection
from schemii.common.frontend import matches_etag, select_encoding
from schemii.common.source_inspection import SourceAnalysis


DEVELOPER_INSPECTION_PATH = "/_developer/inspection"
DEVELOPER_DATABASE_PATH = "/_developer/database"


def _digest(value: Any) -> str:
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def build_developer_inspection_snapshot(application: FastAPI) -> dict[str, Any]:
    """Build all related documents against the same registered application graph."""

    analysis = SourceAnalysis(system_inspection.MAX_OBJECTS)
    documents = {
        "routes": route_inspection.build_developer_route_document(
            application, analysis=analysis
        ),
        "database": application.state.services.backends.diagnostics(
            application=application,
            analysis=analysis,
        ),
        "system": system_inspection.build_developer_system_document(
            application, analysis=analysis
        ),
        "openapi": application.openapi(),
    }
    document_digests = {
        name: _digest(document) for name, document in documents.items()
    }
    return {
        "schemaVersion": 1,
        "generation": "application-startup",
        "snapshotId": _digest(document_digests),
        "documentDigests": document_digests,
        "documents": documents,
    }


def _identity_chunks(compressed: bytes) -> Generator[bytes, None, None]:
    # StreamingResponse advances a synchronous iterator in its worker pool.
    # Keep only a bounded decompressor and one chunk per active reader.
    with gzip.GzipFile(fileobj=BytesIO(compressed), mode="rb") as stream:
        while chunk := stream.read(256 * 1024):
            yield chunk


def install_developer_inspection(application: FastAPI) -> None:
    """Install one canonical snapshot and compatibility views of its documents."""

    snapshot = build_developer_inspection_snapshot(application)
    serializer = TypeAdapter(dict[str, Any])

    def install(path: str, name: str, document: dict[str, Any], digest: str) -> None:
        # Only immutable, startup-derived data. Retain bytes instead of the much
        # larger Python graphs. Never share a Response or any request headers.
        body = serializer.dump_json(document)
        length = str(len(body))
        compressed = gzip.compress(body, compresslevel=3, mtime=0)
        # A weak validator describes the same JSON across content encodings.
        etag = f'W/"{digest}"'

        @application.get(path, name=name, include_in_schema=False)
        async def read_document(request: Request) -> Response:
            # AuthenticationMiddleware authorizes every request before dispatch.
            headers = {"Cache-Control": "no-store", "Vary": "Accept-Encoding"}
            encoding = select_encoding(request.headers)
            if encoding is None:
                return Response(status_code=406, headers=headers)
            headers["ETag"] = etag
            if matches_etag(request.headers, etag):
                return Response(status_code=304, headers=headers)
            if encoding == "gzip":
                headers["Content-Encoding"] = "gzip"
                return Response(compressed, media_type="application/json", headers=headers)
            headers["Content-Length"] = length
            return StreamingResponse(
                _identity_chunks(compressed), media_type="application/json", headers=headers,
            )

    # Pack the largest component first, before allocating the full envelope.
    for key, path in (
        ("system", system_inspection.DEVELOPER_SYSTEM_PATH),
        ("routes", route_inspection.DEVELOPER_ROUTES_PATH),
        ("database", DEVELOPER_DATABASE_PATH),
    ):
        install(path, f"developer_{key}", snapshot["documents"][key], snapshot["documentDigests"][key])
    install(DEVELOPER_INSPECTION_PATH, "developer_inspection", snapshot, snapshot["snapshotId"])
