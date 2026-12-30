"""Recognize dashboard calendar ranges without exposing the filtered column."""


def date_windows(model, controls, catalog):
    """Use only two unambiguous, independent bounds on one readable DATE.

    A pair of dates filtering a timestamp can have different midnight or
    timezone rules. Keep its original prompts until their semantics are known.
    """
    exposed = {
        (scope["id"], option["id"]): {item["id"] for item in option["inputs"]}
        for scope in controls for option in scope["alternatives"]
    }
    if not exposed:
        return []
    tables = {n.id: n.table for n in model.definition.nodes if not n.derivation}
    windows = []
    for scope in model.definition.scopes:
        if scope.kind != "required" and scope.requirement != "optional":
            continue
        if len({item.id for item in scope.alternatives}) != len(scope.alternatives):
            continue
        for option in scope.alternatives:
            if len(option.conditions) != 2 or len(option.inputs) != 2:
                continue
            start, end = option.conditions
            if start.operator != "gte":
                start, end = end, start
            if start.operator != "gte" or end.operator not in {"lt", "lte"}:
                continue
            if (start.table, start.column) != (end.table, end.column):
                continue
            if any(c.allowNull or c.domain or c.compareColumn or c.value not in (None, "")
                   for c in option.conditions):
                continue
            ids = {item.id for item in option.inputs if item.type == "date" and not item.domain}
            if len(ids) != 2 or ids != {start.parameterId, end.parameterId}:
                continue
            if exposed.get((scope.id, option.id)) != ids:
                continue
            table = tables.get(start.table)
            column = catalog.columns.get(table, {}).get(start.column) if table else None
            if column and column.family == "date":
                windows.append({
                    "scopeId": scope.id,
                    "alternativeId": option.id,
                    "startId": start.parameterId,
                    "endId": end.parameterId,
                    "endExclusive": end.operator == "lt",
                })
    return windows
