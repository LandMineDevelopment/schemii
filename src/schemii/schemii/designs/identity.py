"""Match authored objects by their scoped names and rekey only identity fields."""

from collections.abc import Callable
from typing import Any

from schemii.common.backends.design import SchemiiDesignContent, authored_content_document


def identities(content: SchemiiDesignContent) -> dict[tuple[str, ...], str]:
    """Preserve overloads, table-local names and relation-local triggers."""
    result: dict[tuple[str, ...], str] = {}
    tables = {table.id: table.name for table in content.tables}
    for item in content.types:
        result["types", item.kind, item.name] = item.id
    for table in content.tables:
        result["tables", table.name] = table.id
        for category in ("columns", "keys", "checks", "indexes"):
            for child in getattr(table, category):
                result[category, table.name, child.name] = child.id
    for routine in content.functions:
        result["functions", routine.kind, routine.name, routine.identity_arguments] = routine.id
    for view in content.views:
        result["views", view.kind, view.name] = view.id
    for trigger in content.triggers:
        result["triggers", trigger.relation_name, trigger.name] = trigger.id
    for relation in content.relationships:
        result["relationships", tables[relation.source_table_id], relation.name] = relation.id
    return result


def remap_content(
    content: SchemiiDesignContent, identity: Callable[[str], str],
) -> SchemiiDesignContent:
    """Names, SQL, enum labels and other authored text can themselves look like IDs."""
    def remap(value: Any) -> None:
        if isinstance(value, list):
            for item in value:
                remap(item)
        elif isinstance(value, dict):
            for key, item in value.items():
                if key == "id" or key.endswith("_id"):
                    value[key] = identity(item)
                elif key.endswith("_ids"):
                    value[key] = [identity(identifier) for identifier in item]
                else:
                    remap(item)

    document = authored_content_document(content)
    remap(document)
    return SchemiiDesignContent.model_validate(document)


def aligned_content(
    source: SchemiiDesignContent, *references: SchemiiDesignContent,
    new_id: Callable[[str], str] | None = None,
) -> SchemiiDesignContent:
    """Prefer earlier references, e.g. baseline before desired for live imports."""
    known = {}
    for reference in reversed(references):
        known.update(identities(reference))
    replacements = {
        old: known[key] if key in known else new_id(old) if new_id else old
        for key, old in identities(source).items()
    }
    return remap_content(source, replacements.__getitem__)
