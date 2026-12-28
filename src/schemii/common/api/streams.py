"""OpenAPI content declarations for responses and request streams owned by handlers."""

from typing import Any


def _file_content(media_type: str) -> dict[str, Any]:
    return {media_type: {"schema": {"type": "string", "format": "binary"}}}


CSV_DOWNLOAD: dict[int | str, dict[str, Any]] = {
    200: {"description": "UTF-8 CSV download", "content": _file_content("text/csv")}
}
BINARY_DOWNLOAD: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "File download",
        "content": _file_content("application/octet-stream"),
    }
}
BINARY_UPLOAD = {
    "requestBody": {
        "required": True,
        "content": _file_content("application/octet-stream"),
    }
}
NDJSON_STREAM: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "Newline-delimited JSON. Decode each nonempty line as a separate event.",
        "content": {"application/x-ndjson": {"schema": {"type": "string"}}},
    }
}
