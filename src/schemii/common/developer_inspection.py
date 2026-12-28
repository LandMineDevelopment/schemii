"""One immutable, versioned developer-inspection snapshot per application run."""

from __future__ import annotations

from collections.abc import Generator
from dataclasses import dataclass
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
    document_digests = {name: _digest(document) for name, document in documents.items()}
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


@dataclass(frozen=True)
class _Document:
    """Only compressed bytes survive startup. Never retain a request or response."""

    compressed: bytes
    length: int
    etag: str

    def read(self, request: Request) -> Response:
        headers = {"Cache-Control": "no-store", "Vary": "Accept-Encoding"}
        encoding = select_encoding(request.headers)
        if encoding is None:
            return Response(status_code=406, headers=headers)
        headers["ETag"] = self.etag
        if matches_etag(request.headers, self.etag):
            return Response(status_code=304, headers=headers)
        if encoding == "gzip":
            headers["Content-Encoding"] = "gzip"
            return Response(
                self.compressed, media_type="application/json", headers=headers
            )
        headers["Content-Length"] = str(self.length)
        return StreamingResponse(
            _identity_chunks(self.compressed),
            media_type="application/json",
            headers=headers,
        )


def install_developer_inspection(application: FastAPI) -> None:
    """Install the original exports and a map index over the same immutable snapshot."""

    snapshot = build_developer_inspection_snapshot(application)
    snapshot_id = snapshot["snapshotId"]
    documents = snapshot["documents"]
    serializer = TypeAdapter(dict[str, Any])

    def pack(document: dict[str, Any], digest: str | None = None) -> _Document:
        body = serializer.dump_json(document)
        etag = digest or hashlib.sha256(body).hexdigest()
        return _Document(
            gzip.compress(body, compresslevel=3, mtime=0), len(body), f'W/"{etag}"'
        )

    def install(path: str, name: str, document: _Document) -> None:
        @application.get(path, name=name, include_in_schema=False)
        async def read_document(request: Request) -> Response:
            return document.read(request)

    for key, path in (
        ("system", system_inspection.DEVELOPER_SYSTEM_PATH),
        ("routes", route_inspection.DEVELOPER_ROUTES_PATH),
        ("database", DEVELOPER_DATABASE_PATH),
    ):
        install(
            path,
            f"developer_{key}",
            pack(documents[key], snapshot["documentDigests"][key]),
        )
    install(
        DEVELOPER_INSPECTION_PATH, "developer_inspection", pack(snapshot, snapshot_id)
    )

    # The picker needs contracts, names and call relationships. Journey trees and
    # tokenized definitions dominate the export but only one is displayed at a time.
    index = {name: dict(document) for name, document in documents.items()}
    sources: dict[str, dict[str, Any]] = {}
    for name in ("system", "routes", "database"):
        objects = []
        for item in documents[name]["objects"]:
            metadata = item.copy()
            source = metadata.pop("source")
            previous = sources.get(item["id"])
            # A definition may also appear in a document with a smaller source budget.
            if previous is None or len(source["text"] or "") > len(
                previous["text"] or ""
            ):
                sources[item["id"]] = source
            objects.append(metadata)
        index[name]["objects"] = objects

    journeys: dict[str, _Document] = {}
    routes = []
    for route in documents["system"]["routes"]:
        metadata = route.copy()
        journeys[route["id"]] = pack(metadata.pop("journey"))
        routes.append(metadata)
    index["system"]["routes"] = routes
    parts: dict[str, dict[str, _Document]] = {
        "journey": journeys,
        "source": {key: pack(source) for key, source in sources.items()},
    }
    install(
        "/_developer/map",
        "developer_map",
        pack(
            {
                "schemaVersion": 1,
                "generation": snapshot["generation"],
                "snapshotId": snapshot_id,
                "documents": index,
            },
            snapshot_id,
        ),
    )

    @application.get("/_developer/map/{kind}", include_in_schema=False)
    async def read_map_detail(
        request: Request, kind: str, revision: str, item: str
    ) -> Response:
        # AuthenticationMiddleware authorizes every read before dispatch. Keep the
        # detail pinned to the index even if the server restarts between requests.
        if revision != snapshot_id:
            return Response(status_code=409, headers={"Cache-Control": "no-store"})
        detail = parts.get(kind, {}).get(item)
        if detail is None:
            return Response(status_code=404, headers={"Cache-Control": "no-store"})
        return detail.read(request)
