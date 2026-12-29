"""Lossless, offline exchange of authored designs with no source authority."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from typing import Annotated, Any, Literal

from pydantic import Field, ValidationError, field_validator

from schemii.common.api.errors import ApiProblem
from schemii.common.api.models import ApiModel
from schemii.common.backends.design import (
    DesignValidationError,
    SchemiiDesignContent,
    authored_content_document,
    design_fingerprint,
)
from schemii.common.backends.registry import design_dialect
from schemii.schemii.workspaces.models import PortableWarnings, SchemiiWorkspace, WorkspaceName

from .models import DesignRevision, SchemiiDesign

MAX_FILE_BYTES = 4 * 1024 * 1024
_STRUCTURE = re.compile(r'["{}\[\],:]')
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class PortableDialect(ApiModel):
    engine: str = Field(min_length=1, max_length=64)
    version: int = Field(gt=0, strict=True)


class PortableHeader(ApiModel):
    format_version: Literal[2]
    name: WorkspaceName
    design_revision: DesignRevision = Field(le=2**31 - 1)
    dialect: PortableDialect
    fingerprint: Digest
    warnings: PortableWarnings

    @field_validator("name")
    @classmethod
    def normalized(cls, value: str) -> str:
        if value != value.strip():
            raise ValueError("Expected the saved workspace name")
        return value


class PortableDocument(PortableHeader):
    # Decode the authored payload only after checking the dialect and integrity.
    content: dict[str, Any]


def _invalid(message: str) -> ApiProblem:
    return ApiProblem(422, "invalid_design_file", message)


def _limit() -> ApiProblem:
    return ApiProblem(
        413,
        "design_file_limit",
        "Choose a smaller design. Portable files support 4 MiB and 5,000 objects including columns.",
    )


def _check_structure(text: str, *, wrapper: bool = False) -> None:
    """Bound containers and members before allocating a JSON tree or analyzing SQL."""
    depth = objects = tokens = start = 0
    decoder = json.JSONDecoder()
    while match := _STRUCTURE.search(text, start):
        start = match.end()
        token = match[0]
        if token == '"':
            value, start = decoder.raw_decode(text, match.start())
            if "\x00" in value:
                raise _invalid("Remove null characters from the design before importing.")
            if not wrapper and len(value) > 262_144:
                raise _limit()
            continue
        tokens += 1
        if token in "{[":
            depth += 1
            objects += token == "{"
        elif token in "}]":
            depth -= 1
        # The file has three non-authoring objects: envelope, dialect and content.
        if depth > (1 if wrapper else 8) or tokens > (12 if wrapper else 150_000) or objects > 5003:
            raise _limit()


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return fields


def _invalid_number(value: str) -> None:
    raise ValueError("Expected an integer")


def decode_json(text: str, *, wrapper: bool = False) -> dict[str, Any]:
    try:
        if not wrapper and (len(text) > MAX_FILE_BYTES or len(text.encode()) > MAX_FILE_BYTES):
            raise _limit()
        _check_structure(text, wrapper=wrapper)
        data = json.loads(
            text,
            object_pairs_hook=_unique,
            parse_constant=_invalid_number,
            parse_float=_invalid_number,
        )
        if not isinstance(data, dict):
            raise ValueError("Expected an object")
        return data
    except (ValueError, RecursionError):
        raise _invalid("Choose a valid UTF-8 JSON design file without duplicate fields.") from None


def _canonical(document: dict[str, Any]) -> bytes:
    return json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def _authored_dialect() -> PortableDialect:
    dialect = design_dialect({})
    return PortableDialect(engine=dialect.engine, version=dialect.version)


def _validate_portable(content: SchemiiDesignContent) -> None:
    try:
        design_dialect({}).validate_design(content)
    except DesignValidationError as error:
        raise _invalid(str(error)) from None


def export_document(workspace: SchemiiWorkspace, design: SchemiiDesign) -> str:
    _validate_portable(design.content)
    warnings = list(workspace.portable_warnings)
    summary = workspace.import_summary
    if summary:
        if not summary.complete:
            warnings.append("The original catalog import reported incomplete coverage.")
        warnings.extend(
            f"{issue.category} · {issue.object_name} · {issue.reason}" for issue in summary.issues
        )
    try:
        header = PortableHeader(
            format_version=2,
            name=workspace.name,
            design_revision=design.revision,
            dialect=_authored_dialect(),
            fingerprint=design.fingerprint,
            warnings=warnings,
        )
    except ValidationError:
        raise _invalid(
            "The source warnings exceed the portable limit of 128 warnings or 64 KiB. "
            "No warnings have been removed."
        ) from None
    document = header.model_dump(by_alias=True)
    document["content"] = authored_content_document(design.content, by_alias=True)
    document["checksum"] = hashlib.sha256(_canonical(document)).hexdigest()
    text = json.dumps(document, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    if len(text.encode()) > MAX_FILE_BYTES:
        raise _limit()
    _check_structure(text)
    return text


def load_document(text: str) -> tuple[PortableDocument, SchemiiDesignContent]:
    data = decode_json(text)
    version = data.get("formatVersion")
    if type(version) is int and version == 1:
        raise _invalid(
            "Version 1 has no dialect or source warnings. Open the original workspace "
            "and export a portable design file."
        )
    if type(version) is not int or version != 2:
        raise _invalid("Choose a version 2 portable Schemii design file.")
    try:
        checksum = data.pop("checksum", None)
        document = PortableDocument.model_validate(data, strict=True, by_name=False, by_alias=True)
        if document.dialect != _authored_dialect():
            raise _invalid("This design dialect or version is incompatible with the local editor.")
        if checksum != hashlib.sha256(_canonical(data)).hexdigest():
            raise _invalid("File checksum mismatch. Download the portable design again.")
        content = SchemiiDesignContent.model_validate(document.content)
        # Source-derived fields and historical aliases may be consumed or overwritten
        # by the editor's normal validators. Only the exact authored shape is portable.
        if _canonical(document.content) != _canonical(
            authored_content_document(content, by_alias=True)
        ):
            raise _invalid("The file contains missing or altered fields. Export the design again.")
        if design_fingerprint(content) != document.fingerprint:
            raise _invalid("Design fingerprint mismatch. Export the saved revision again.")
        _validate_portable(content)
    except (ValueError, RecursionError):
        raise _invalid(
            "Unsupported fields or definitions. Export a fresh portable design."
        ) from None
    return document, content


def fresh_content(content: SchemiiDesignContent) -> SchemiiDesignContent:
    """Rekey only identity fields in the validated authored schema, never string values."""
    mapping: dict[str, str] = {}

    def fresh(old: str) -> str:
        if old not in mapping:
            mapping[old] = old.split("_", 1)[0] + "_" + secrets.token_hex(16)
        return mapping[old]

    def remap(value: Any) -> None:
        if isinstance(value, list):
            for item in value:
                remap(item)
        elif isinstance(value, dict):
            for key, item in value.items():
                if key == "id" or key.endswith("_id"):
                    value[key] = fresh(item)
                elif key.endswith("_ids"):
                    value[key] = [fresh(identity) for identity in item]
                else:
                    remap(item)

    document = authored_content_document(content)
    remap(document)
    new_ids = set(mapping.values())
    if mapping.keys() & new_ids or len(new_ids) != len(mapping):
        raise ApiProblem(409, "design_id_conflict", "Review the file again to create fresh IDs.")
    return SchemiiDesignContent.model_validate(document)
