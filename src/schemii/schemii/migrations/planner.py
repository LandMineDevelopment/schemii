"""Reconcile baseline, authored design and live schema by stable object identity."""

from __future__ import annotations

import copy
import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Literal, Mapping

from schemii.common.backends import BackendUnavailableError, registry
from schemii.common.backends.ddl import DDLDialect, DDLPlanningError, MigrationWarning
from schemii.common.backends.design import DesignValidationError, SchemiiDesignContent
from schemii.common.backends.schema import SchemaModel
from schemii.schemii.designs.importer import ImportedDesign, import_catalog

from .models import MigrationConflict, MigrationExternalChange


_MISSING = object()


def _canonical(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def _identifier(prefix: str, *values: Any) -> str:
    digest = hashlib.sha256(
        "\0".join(_canonical(value) for value in values).encode("utf-8")
    ).hexdigest()[:32]
    return f"{prefix}_{digest}"


def _kind(path: str) -> Literal[
    "schema",
    "type",
    "table",
    "column",
    "constraint",
    "index",
    "relationship",
    "function",
    "procedure",
    "view",
    "materialized_view",
    "trigger",
]:
    if ".columns[" in path:
        return "column"
    if any(token in path for token in (".keys[", ".checks[")):
        return "constraint"
    if ".indexes[" in path:
        return "index"
    if path.startswith("types["):
        return "type"
    if path.startswith("tables["):
        return "table"
    if path.startswith("relationships["):
        return "relationship"
    if path.startswith("functions["):
        return "function"
    if path.startswith("views["):
        return "view"
    if path.startswith("triggers["):
        return "trigger"
    return "schema"


def _display_path(path: str) -> str:
    return path.replace("[", ".").replace("]", "").strip(".")


def _operation(before: Any, after: Any) -> Literal["added", "removed", "changed", "renamed"]:
    if before is _MISSING:
        return "added"
    if after is _MISSING:
        return "removed"
    return "changed"


def _value(value: Any) -> Any:
    return None if value is _MISSING else copy.deepcopy(value)


def _copy(value: Any) -> Any:
    return _MISSING if value is _MISSING else copy.deepcopy(value)


_UNORDERED_DEPENDENCY_FIELDS = {
    "column_ids",
    "expression_source_column_ids",
    "generated_source_column_ids",
    "predicate_column_ids",
}


def _unordered_dependency_path(path: str) -> bool:
    field = path.rsplit(".", 1)[-1]
    if field not in _UNORDERED_DEPENDENCY_FIELDS:
        return False
    if field == "column_ids":
        return ".checks[" in path
    return True


def _equivalent_value(
    path: str,
    left: Any,
    right: Any,
    dialect: DDLDialect,
    check_column_types: Mapping[str, Mapping[str, str]],
) -> bool:
    if left is _MISSING or right is _MISSING:
        return left is right
    if isinstance(left, str) and isinstance(right, str) and path.endswith(".expression"):
        match = re.fullmatch(r"tables\[([^]]+)\]\.checks\[[^]]+\]\.expression", path)
        if match and check_column_types and match[1] in check_column_types:
            return dialect.equivalent_checks(
                left, right, check_column_types[match[1]]
            )
    if (
        path.endswith(".columns")
        and _id_list(left)
        and _id_list(right)
    ):
        left_items = _item_map(left)
        right_items = _item_map(right)
        return left_items.keys() == right_items.keys() and all(
            _equivalent_value(
                f"{path}[{identifier}]",
                left_items[identifier],
                right_items[identifier],
                dialect, check_column_types,
            )
            for identifier in left_items
        )
    if (
        _unordered_dependency_path(path)
        and isinstance(left, list)
        and isinstance(right, list)
        and all(isinstance(item, str) for item in (*left, *right))
    ):
        return set(left) == set(right)
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            _equivalent_value(
                f"{path}.{key}" if path else key,
                left[key],
                right[key],
                dialect, check_column_types,
            )
            for key in left
        )
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _equivalent_value(
                f"{path}[{index}]", left_item, right_item, dialect, check_column_types
            )
            for index, (left_item, right_item) in enumerate(zip(left, right))
        )
    return left == right


def _id_list(value: Any) -> bool:
    return isinstance(value, list) and all(
        isinstance(item, dict) and isinstance(item.get("id"), str)
        for item in value
    )


def _item_map(value: Any) -> dict[str, dict[str, Any]]:
    if value is _MISSING:
        return {}
    return {item["id"]: item for item in value}


@dataclass(slots=True)
class ReconciliationResult:
    merged: SchemiiDesignContent | None
    live: SchemiiDesignContent
    external_changes: list[MigrationExternalChange]
    conflicts: list[MigrationConflict]
    warnings: list[MigrationWarning]
    import_complete: bool


class _Merger:
    def __init__(
        self,
        dialect: DDLDialect,
        resolutions: dict[str, str] | None = None,
        check_column_types: Mapping[str, Mapping[str, str]] | None = None,
    ) -> None:
        self.dialect = dialect
        self.external: list[MigrationExternalChange] = []
        self.conflicts: list[MigrationConflict] = []
        self.resolutions = resolutions or {}
        self.check_column_types = check_column_types or {}

    def merge(self, baseline: Any, desired: Any, live: Any, path: str) -> Any:
        if desired is _MISSING and live is _MISSING:
            return _MISSING
        if _equivalent_value(path, desired, live, self.dialect, self.check_column_types):
            return _copy(desired)

        if baseline is not _MISSING:
            if desired is _MISSING and live is not _MISSING:
                return self._conflict(path, baseline, desired, live, "structural")
            if live is _MISSING and desired is not _MISSING:
                return self._conflict(path, baseline, desired, live, "structural")

        if all(value is _MISSING or isinstance(value, dict) for value in (baseline, desired, live)):
            result: dict[str, Any] = {}
            keys: list[str] = []
            for source in (baseline, desired, live):
                if isinstance(source, dict):
                    keys.extend(key for key in source if key not in keys)
            for key in keys:
                merged = self.merge(
                    baseline.get(key, _MISSING) if isinstance(baseline, dict) else _MISSING,
                    desired.get(key, _MISSING) if isinstance(desired, dict) else _MISSING,
                    live.get(key, _MISSING) if isinstance(live, dict) else _MISSING,
                    f"{path}.{key}" if path else key,
                )
                if merged is not _MISSING:
                    result[key] = merged
            return result

        present_lists = [value for value in (baseline, desired, live) if value is not _MISSING]
        if present_lists and all(_id_list(value) for value in present_lists):
            baseline_items = _item_map(baseline)
            desired_items = _item_map(desired)
            live_items = _item_map(live)
            order = dict.fromkeys((*desired_items, *baseline_items, *live_items))
            result = []
            for identifier in order:
                merged = self.merge(
                    baseline_items.get(identifier, _MISSING),
                    desired_items.get(identifier, _MISSING),
                    live_items.get(identifier, _MISSING),
                    f"{path}[{identifier}]",
                )
                if merged is not _MISSING:
                    result.append(merged)
            return result

        if _equivalent_value(path, desired, baseline, self.dialect, self.check_column_types):
            if not _equivalent_value(path, live, baseline, self.dialect, self.check_column_types):
                self._external(path, baseline, live)
            return _copy(live)
        if _equivalent_value(path, live, baseline, self.dialect, self.check_column_types):
            return _copy(desired)

        return self._conflict(path, baseline, desired, live, "direct")

    def _external(self, path: str, baseline: Any, live: Any) -> None:
        identifier = _identifier("mec", path, _value(baseline), _value(live))
        operation = _operation(baseline, live)
        self.external.append(
            MigrationExternalChange(
                id=identifier,
                object_kind=_kind(path),
                object_path=_display_path(path),
                operation=operation,
                summary=f"PostgreSQL {operation} {_display_path(path)} outside Schemii",
                baseline_value=_value(baseline),
                live_value=_value(live),
            )
        )

    def _conflict(
        self,
        path: str,
        baseline: Any,
        desired: Any,
        live: Any,
        category: Literal["direct", "structural", "dependency", "opaque"],
    ) -> Any:
        identifier = _identifier(
            "mcf",
            path,
            _value(baseline),
            _value(desired),
            _value(live),
        )
        resolution = self.resolutions.get(identifier)
        if resolution == "pull_live":
            return _copy(live)
        if resolution == "keep_design":
            return _copy(desired)
        self.conflicts.append(
            MigrationConflict(
                id=identifier,
                category=category,
                object_kind=_kind(path),
                object_path=_display_path(path),
                summary=(
                    f"Schemii and PostgreSQL changed {_display_path(path)} differently"
                ),
                baseline_value=_value(baseline),
                design_value=_value(desired),
                live_value=_value(live),
            )
        )
        return _copy(desired)


def _identity_maps(content: dict[str, Any]) -> dict[str, dict[Any, str]]:
    maps: dict[str, dict[Any, str]] = {
        "types": {},
        "tables": {},
        "functions": {},
        "views": {},
        "triggers": {},
        "relationships": {},
    }
    table_names: dict[str, str] = {}
    for item in content.get("types", []):
        maps["types"][(item.get("kind"), item.get("name"))] = item["id"]
    for table in content.get("tables", []):
        maps["tables"][table.get("name")] = table["id"]
        table_names[table["id"]] = table.get("name")
        for category in ("columns", "keys", "checks", "indexes"):
            maps.setdefault(category, {})[(table.get("name"),)] = {
                child.get("name"): child["id"] for child in table.get(category, [])
            }
    for item in content.get("functions", []):
        maps["functions"][(
            item.get("kind"), item.get("name"), item.get("identity_arguments")
        )] = item["id"]
    for item in content.get("views", []):
        maps["views"][(item.get("kind"), item.get("name"))] = item["id"]
    for item in content.get("triggers", []):
        maps["triggers"][(item.get("relation_name"), item.get("name"))] = item["id"]
    for item in content.get("relationships", []):
        source_name = table_names.get(item.get("source_table_id"))
        maps["relationships"][(source_name, item.get("name"))] = item["id"]
    return maps


def _aligned_content(
    source: SchemiiDesignContent,
    *references: SchemiiDesignContent,
) -> SchemiiDesignContent:
    """Align live imported IDs to baseline/desired identities by source names."""

    document = source.model_dump(mode="json")
    reference_maps = [
        _identity_maps(reference.model_dump(mode="json")) for reference in references
    ]
    replacements: dict[str, str] = {}

    def candidate(category: str, key: Any) -> str | None:
        for mapping in reference_maps:
            found = mapping.get(category, {}).get(key)
            if isinstance(found, str):
                return found
        return None

    live_table_names = {table["id"]: table.get("name") for table in document["tables"]}
    for item in document["types"]:
        replacement = candidate("types", (item.get("kind"), item.get("name")))
        if replacement:
            replacements[item["id"]] = replacement
    for table in document["tables"]:
        table_name = table.get("name")
        replacement = candidate("tables", table_name)
        if replacement:
            replacements[table["id"]] = replacement
        for category in ("columns", "keys", "checks", "indexes"):
            for child in table.get(category, []):
                matched = None
                for mapping in reference_maps:
                    names = mapping.get(category, {}).get((table_name,), {})
                    if isinstance(names, dict) and isinstance(names.get(child.get("name")), str):
                        matched = names[child.get("name")]
                        break
                if matched:
                    replacements[child["id"]] = matched
    for item in document["functions"]:
        replacement = candidate(
            "functions",
            (item.get("kind"), item.get("name"), item.get("identity_arguments")),
        )
        if replacement:
            replacements[item["id"]] = replacement
    for item in document["views"]:
        replacement = candidate("views", (item.get("kind"), item.get("name")))
        if replacement:
            replacements[item["id"]] = replacement
    for item in document["triggers"]:
        replacement = candidate("triggers", (item.get("relation_name"), item.get("name")))
        if replacement:
            replacements[item["id"]] = replacement
    for item in document["relationships"]:
        source_name = live_table_names.get(item.get("source_table_id"))
        replacement = candidate("relationships", (source_name, item.get("name")))
        if replacement:
            replacements[item["id"]] = replacement

    def replace(value: Any) -> Any:
        if isinstance(value, str):
            return replacements.get(value, value)
        if isinstance(value, list):
            return [replace(item) for item in value]
        if isinstance(value, dict):
            return {key: replace(item) for key, item in value.items()}
        return value

    return SchemiiDesignContent.model_validate(replace(document))


def catalog_design(
    catalog: SchemaModel,
    *references: SchemiiDesignContent,
) -> tuple[SchemiiDesignContent, list[MigrationWarning], bool]:
    imported = import_catalog(catalog)
    content = _aligned_content(imported.content, *references)
    return content, import_warnings(imported), imported.summary.complete


def import_warnings(imported: ImportedDesign) -> list[MigrationWarning]:
    """Report unrepresented objects consistently on import and later inspections."""

    return [
        MigrationWarning(
            code="unrepresented_postgresql_object",
            message=issue.reason,
            object_path=f"{issue.category}.{issue.object_name}",
        )
        for issue in imported.summary.issues
    ]


def reconcile_designs(
    baseline: SchemiiDesignContent,
    desired: SchemiiDesignContent,
    catalog: SchemaModel,
    *,
    resolutions: dict[str, str] | None = None,
) -> ReconciliationResult:
    live, warnings, complete = catalog_design(catalog, baseline, desired)
    check_column_types: dict[str, dict[str, str]] = {}
    dialect = registry.design_dialect({"engine": catalog.engine, "version": catalog.version})
    if not isinstance(dialect, DDLDialect):
        raise BackendUnavailableError()
    live_tables = {table.id: table for table in live.tables}
    for table in desired.tables:
        live_table = live_tables.get(table.id)
        if live_table is None:
            continue
        live_columns = {column.name: column for column in live_table.columns}
        check_column_types[table.id] = {
            column.name: column.data_type
            for column in table.columns
            if column.name in live_columns
            and dialect.assess_type_change(
                column.data_type, live_columns[column.name].data_type
            ).disposition == "equivalent"
        }
    merger = _Merger(dialect, resolutions, check_column_types)
    merged_document = merger.merge(
        baseline.model_dump(mode="json"),
        desired.model_dump(mode="json"),
        live.model_dump(mode="json"),
        "",
    )
    merged: SchemiiDesignContent | None = None
    try:
        merged = SchemiiDesignContent.model_validate(merged_document)
        dialect.validate_design(merged)
    except (ValueError, DesignValidationError) as error:
        if merged == desired and resolutions is None:
            raise DDLPlanningError("invalid_design", str(error)) from error
        merged = None
        merger.conflicts.append(
            MigrationConflict(
                id=_identifier("mcf", "schema.structure", str(error)),
                category="structural",
                object_kind="schema",
                object_path="schema.structure",
                summary=f"The combined schema is invalid: {error}",
                allowed_resolutions=["pull_live"],
            )
        )
    if not complete:
        merger.conflicts.append(
            MigrationConflict(
                id=_identifier("mcf", "schema.coverage", catalog.fingerprint),
                category="opaque",
                object_kind="schema",
                object_path="schema.coverage",
                summary="PostgreSQL contains objects the desired-design model cannot preserve losslessly",
                baseline_value=None,
                design_value=None,
                live_value=[warning.model_dump(mode="json") for warning in warnings],
                allowed_resolutions=["pull_live"],
            )
        )
    return ReconciliationResult(
        merged=merged,
        live=live,
        external_changes=merger.external,
        conflicts=merger.conflicts,
        warnings=warnings,
        import_complete=complete,
    )


def preserve_column_display_order(
    inspected: SchemiiDesignContent,
    preferred: SchemiiDesignContent,
) -> SchemiiDesignContent:
    """Keep app-owned column order while retaining PostgreSQL-derived column facts."""

    document = inspected.model_dump(mode="json")
    preferred_tables = {table.id: table for table in preferred.tables}
    for table in document["tables"]:
        preferred_table = preferred_tables.get(table["id"])
        if preferred_table is None:
            continue
        by_id = {column["id"]: column for column in table["columns"]}
        ordered = [
            by_id[column.id]
            for column in preferred_table.columns
            if column.id in by_id
        ]
        ordered_ids = {column["id"] for column in ordered}
        ordered.extend(
            column for column in table["columns"] if column["id"] not in ordered_ids
        )
        table["columns"] = ordered
    return SchemiiDesignContent.model_validate(document)
