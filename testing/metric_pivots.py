"""Shared metric CSV checks and the independent oracle for pivot grains."""

import csv
from decimal import Decimal
from math import isclose

REGION = dict(table="fact", column="region")
DAY = dict(table="fact", column="sold_on")
LEVELS = [
    REGION,
    dict(table="fact", column="tenant"),
    DAY,
    dict(table="fact", column="item"),
]
# Cell, row, column and grand totals over six non-NULL units in four cells.
PIVOTS = {
    "matrix": [[1, 1, 6, 10], [5, 9, 6, 10], [4, 9, 4, 10], [0, 0, 6, 10]],
    "avg": [
        [1 / 2, 1 / 2, 6 / 5, 10 / 6],
        [5 / 2, 3, 6 / 5, 10 / 6],
        [4, 3, 4, 10 / 6],
        [0, 0, 6 / 5, 10 / 6],
    ],
    "count_distinct": [[2, 2, 3, 3], [2, 2, 3, 3], [1, 2, 1, 3], [1, 1, 3, 3]],
}


def ratio(value, expected):
    # Exact decimal results may arrive as text. Require binary64 agreement.
    assert type(value) in (str, float) and isclose(
        float(value), expected, rel_tol=1e-14
    )


def download(viewer, path, body, labels):
    response = viewer.post("/api/v1" + path + "/export", json=body)
    assert (
        response.status_code == 200
        and response.headers["x-schemer-snapshot"] == "fresh"
    )
    assert response.headers["content-type"].startswith("text/csv")
    header, *rows = csv.reader(response.iter_lines(), strict=True)
    assert header == labels
    return rows


def pivot_values(row, totals, *, export=False):
    for value, expected in zip(row[2:6], totals, strict=True):
        if export:
            value = value.removeprefix("'")
        if isinstance(expected, float):
            ratio(value, expected)
        else:
            assert Decimal(value) == expected
    assert list(map(int, row[6:])) == [3, 2, 1, 0, 0, 0, 0, 0, 0, 0, 4]


def pivot_contributors(viewer, path, body, csv_null):
    # The preview contains only East. Grand totals and CSV cover every
    # matching fact, including distinct West items with identical values.
    labels = [
        "row",
        "column",
        "value",
        "rowTotal",
        "columnTotal",
        "grandTotal",
        "rowCount",
        "columnCount",
        "cellPresent",
        "rowIsNull",
        "columnIsNull",
        "valueIsNull",
        "rowTotalIsNull",
        "columnTotalIsNull",
        "grandTotalIsNull",
        "oversized",
        "occupiedCount",
    ]
    for tile, expected in PIVOTS.items():
        rows = download(viewer, path + "/" + tile, body, labels)
        assert [row[:2] for row in rows] == [
            ["East", "2024-02-29"],
            ["West", "2024-02-29"],
            ["West", "2024-03-01"],
            ["Zero", "2024-02-29"],
        ]
        for row, totals in zip(rows, expected, strict=True):
            pivot_values(row, totals, export=True)
    east = [["East", "1", "2"], ["East", "0", csv_null]]
    february = east + [["West", "4", "40"], ["West", "1", "10"], ["Zero", "0", "0"]]
    march = [["West", "4", "40"]]
    region, day = dict(REGION, value="East"), dict(DAY, value="2024-02-29")
    for scope, dimensions, facts in [
        ("cell", [region, day], east),
        ("row", [region], east),
        ("column", [day], february),
        ("grand", [], february + march),
    ]:
        point = dict(pivotScope=scope, dimensions=dimensions, measureIndex=0)
        drill = dict(body, selection=point)
        for tile in PIVOTS if scope == "grand" else ("matrix",):
            detail = download(
                viewer,
                path + "/" + tile,
                drill,
                ["Fact.region", "Fact.units", "Fact.visits"],
            )
            assert sorted(detail) == sorted(facts)
    _nested_export(viewer, path + "/nested", body, labels, east, csv_null)
    return drill


def nested_preview(row):
    # First occupied cell is East, tenant 1, leap day, item 1. Parent averages
    # include the filtered facts outside this preview and ignore one NULL.
    assert row[:2] == ["East", "2024-02-29"]
    assert list(map(int, row[6:19])) == [5, 5, 1, 0, 0, 0, 0, 0, 0, 0, 7, 1, 1]
    assert list(map(int, row[24:])) == [0] * 7
    for value, expected in zip(
        [*row[2:6], *row[19:24]],
        [1, 1 / 2, 1, 10 / 6, 1, 1 / 2, 1 / 2, 1 / 2, 6 / 5],
        strict=True,
    ):
        assert isclose(float(str(value).removeprefix("'")), expected, rel_tol=1e-14)


def _nested_export(viewer, path, body, labels, east, csv_null):
    extra = [
        "rowChild",
        "columnChild",
        "rowSubtotal",
        "columnSubtotal",
        "groupSubtotal",
        "rowSubtotalTotal",
        "columnSubtotalTotal",
    ]
    rows = download(
        viewer, path, body, labels + extra + [name + "IsNull" for name in extra]
    )
    assert len(rows) == 7
    nested_preview(rows[0])
    assert rows[2][2] == csv_null and rows[2][11] == "1"
    selection = dict(
        pivotScope="groupSubtotal",
        measureIndex=0,
        dimensions=[dict(REGION, value="East"), dict(DAY, value="2024-02-29")],
    )
    records = download(
        viewer,
        path,
        dict(body, selection=selection),
        ["Fact.region", "Fact.units", "Fact.visits"],
    )
    assert sorted(records) == sorted(east)
